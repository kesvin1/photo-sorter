/* =============================================================================
 * 照片筛选器 · 手机端触控 UI + 连接密码解锁 + 手机连接入口 + 轻量配对引导页
 *
 * 职责：
 *   1. 自动检测窄屏 / ?mobile=1，给 html/body 加 mobile-ui（桌面宽屏不启用）；
 *   2. 拦截 401：弹出连接密码解锁弹层，登录成功记住 Token（Cookie + localStorage）
 *      并自动重新载入图库；
 *   3. 预览/分拣页底部固定大按钮栏（上一张/下一张/分类/收藏/删除/撤回）+ 左右滑动手势；
 *   4. 桌面顶栏「手机连接」入口：展示直连地址、PIN 与纯搭桥配对状态；
 *   5. /connect 配对引导页：解析候选地址，按「局域网 IPv4 优先 → 全局 IPv6」探测直连。
 * ========================================================================== */
(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const nativeFetch = window.fetch.bind(window);
  const TOKEN_KEY = 'ps_lan_token';
  const BRIDGE_KEY = 'ps_bridge_url';
  const isConnectPage = !!(document.body && document.body.classList.contains('connect-page'));
  const query = new URLSearchParams(location.search);

  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

  const storageGet = (key) => {
    try { return localStorage.getItem(key) || ''; } catch (_) { return ''; }
  };
  const storageSet = (key, value) => {
    try {
      if (value) localStorage.setItem(key, value);
      else localStorage.removeItem(key);
    } catch (_) { /* 隐私模式/禁用 localStorage 时靠服务端 Cookie */ }
  };
  const getToken = () => storageGet(TOKEN_KEY);

  const isReadonlyMode = () => {
    try {
      if (document.documentElement.classList.contains('ps-readonly')) return true;
      if (window.P2PClient && typeof window.P2PClient.isReadonly === 'function'
          && window.P2PClient.isReadonly()) return true;
    } catch (_) {}
    return false;
  };

  function mobileToast(text, kind = '') {
    try {
      const host = document.getElementById('toast-wrap') || document.body;
      if (!host) return;
      const el = document.createElement('div');
      el.className = 'toast' + (kind ? ' ' + kind : '');
      el.textContent = String(text || '');
      host.appendChild(el);
      setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .25s'; }, 3200);
      setTimeout(() => el.remove(), 3800);
    } catch (_) { /* toast 失败不影响主流程 */ }
  }

  // --------------------------------------------------------------- fetch 包装：自动带 Token + 捕获 401
  if (!window.__psFetchWrapped) {
    window.__psFetchWrapped = true;
    window.fetch = function patchedFetch(input, init) {
      const rawUrl = typeof input === 'string' ? input : ((input && input.url) || '');
      let sameOrigin = true;
      try {
        sameOrigin = !/^https?:\/\//i.test(rawUrl) || rawUrl.startsWith(location.origin);
      } catch (_) { sameOrigin = false; }
      const opts = Object.assign({}, init || {});
      if (opts.credentials === undefined) opts.credentials = 'same-origin';
      const isApi = sameOrigin && /(^|\/)api\//.test(rawUrl);
      if (isApi && !rawUrl.includes('/api/lan/auth')) {
        const token = getToken();
        if (token) {
          try {
            const headers = new Headers(opts.headers
              || (typeof Request !== 'undefined' && input instanceof Request ? input.headers : undefined));
            if (!headers.has('Authorization')) headers.set('Authorization', 'Bearer ' + token);
            opts.headers = headers;
          } catch (_) { /* 保留原 headers */ }
        }
      }
      return nativeFetch(input, opts).then((res) => {
        if (res && res.status === 401 && isApi && !rawUrl.includes('/api/lan/auth')) {
          if (!isConnectPage) showPinOverlay();
        }
        return res;
      });
    };
  }

  // --------------------------------------------------------------- 选路纯函数（与 lan_access.py 同规则）
  function candidateHost(entry) {
    if (entry && typeof entry === 'object') {
      if (entry.host) return String(entry.host).trim();
      entry = entry.url || '';
    }
    const text = String(entry || '').trim();
    if (!text) return '';
    if (/^https?:\/\//i.test(text)) {
      try { return new URL(text).hostname.replace(/^\[|\]$/g, ''); } catch (_) { return ''; }
    }
    if (text.startsWith('[')) {
      const end = text.indexOf(']');
      return end > 0 ? text.slice(1, end) : text;
    }
    if (text.split(':').length === 2) {
      const parts = text.split(':');
      if (/^\d+$/.test(parts[1])) return parts[0];
    }
    return text;
  }

  function candidateKind(entry) {
    const host = candidateHost(entry).toLowerCase().replace(/%.*$/, '');
    if (!host) return 'other';
    if (host === 'localhost') return 'loopback';
    if (/^\d+\.\d+\.\d+\.\d+$/.test(host)) {
      const parts = host.split('.').map(Number);
      if (parts.some((n) => n < 0 || n > 255)) return 'other';
      if (parts[0] === 10) return 'lan_ipv4';
      if (parts[0] === 172 && parts[1] >= 16 && parts[1] <= 31) return 'lan_ipv4';
      if (parts[0] === 192 && parts[1] === 168) return 'lan_ipv4';
      return 'other';
    }
    if (host.includes(':')) {
      if (host === '::1' || host.startsWith('fe80:') || host.startsWith('fc') || host.startsWith('fd')) {
        return 'other';
      }
      return 'global_ipv6';
    }
    return 'other';
  }

  function candidateRank(entry) {
    if (entry && typeof entry === 'object') {
      if (entry.virtual) return 3;
      if (typeof entry.rank === 'number') return entry.rank;
    }
    const kind = candidateKind(entry);
    if (kind === 'lan_ipv4') return 0;
    if (kind === 'global_ipv6') return 1;
    return 2;
  }

  function rankCandidates(candidates) {
    return (candidates || []).map((item, index) => ({ item, index }))
      .sort((a, b) => (candidateRank(a.item) - candidateRank(b.item)) || (a.index - b.index))
      .map((x) => x.item);
  }

  function candidateUrl(entry) {
    if (entry && typeof entry === 'object') {
      if (entry.url) return String(entry.url);
      const host = String(entry.host || '');
      const port = Number(entry.port) || 0;
      const h = host.includes(':') && !host.startsWith('[') ? `[${host}]` : host;
      return `http://${h}${port ? ':' + port : ''}/`;
    }
    return String(entry || '');
  }

  const kindLabel = (kind) => (kind === 'lan_ipv4' ? '局域网 IPv4'
    : (kind === 'global_ipv6' ? '全局 IPv6' : '其它地址'));

  function withMobileParam(url) {
    try {
      const u = new URL(url, location.href);
      u.searchParams.set('mobile', '1');
      return u.toString();
    } catch (_) {
      return String(url || '').replace(/\/?$/, '/') + '?mobile=1';
    }
  }

  async function probeCandidate(url, timeoutMs = 1800) {
    const base = String(url || '').trim().replace(/\/+$/, '');
    if (!base || typeof AbortController === 'undefined') return false;
    const controller = new AbortController();
    const timer = setTimeout(() => { try { controller.abort(); } catch (_) {} }, timeoutMs);
    try {
      await nativeFetch(`${base}/api/health`, {
        method: 'GET',
        mode: 'no-cors',
        cache: 'no-store',
        credentials: 'omit',
        signal: controller.signal,
      });
      return true;
    } catch (_) {
      return false;
    } finally {
      clearTimeout(timer);
    }
  }

  // --------------------------------------------------------------- 手机端模式检测
  let mobileOn = false;
  const forceMobile = query.get('mobile') === '1' || query.get('mobile') === 'true';

  function isNarrow() {
    try { return window.matchMedia('(max-width: 767px)').matches; } catch (_) { return window.innerWidth < 768; }
  }

  function applyMobileMode() {
    if (isConnectPage) return;
    mobileOn = forceMobile || isNarrow();
    document.documentElement.classList.toggle('mobile-ui', mobileOn);
    if (document.body) document.body.classList.toggle('mobile-ui', mobileOn);
    updateActionBar();
  }

  // --------------------------------------------------------------- 连接密码解锁弹层
  let pinOverlayEl = null;
  let pinBusy = false;

  function ensurePinOverlay() {
    if (pinOverlayEl) return pinOverlayEl;
    const el = document.createElement('div');
    el.id = 'mobile-pin-overlay';
    el.className = 'mobile-pin-overlay hidden';
    el.innerHTML = `
      <div class="mobile-pin-card" role="dialog" aria-modal="true" aria-labelledby="mobile-pin-title">
        <h3 id="mobile-pin-title">输入连接密码</h3>
        <p>这台电脑开启了局域网保护。请输入桌面顶栏「手机连接」里显示的连接密码（4-64 位字母/数字/符号）。</p>
        <input id="mobile-pin-input" type="password"
               maxlength="64" autocomplete="current-password" placeholder="连接密码（4-64 位）" aria-label="连接密码">
        <p class="mobile-pin-error" id="mobile-pin-error"></p>
        <button class="btn primary" id="mobile-pin-submit" type="button">解锁</button>
      </div>`;
    document.body.appendChild(el);
    pinOverlayEl = el;
    const input = $('#mobile-pin-input', el);
    const submit = $('#mobile-pin-submit', el);
    input.addEventListener('input', () => {
      if (input.value.length > 64) input.value = input.value.slice(0, 64);
      $('#mobile-pin-error', el).textContent = '';
    });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); submitPin(); }
    });
    submit.addEventListener('click', () => { submitPin(); });
    return el;
  }

  function showPinOverlay() {
    if (isConnectPage) return;
    const el = ensurePinOverlay();
    el.classList.remove('hidden');
    document.body.classList.add('pin-locked');
    updateActionBar();
    setTimeout(() => {
      const input = $('#mobile-pin-input', el);
      if (input) { try { input.focus(); input.select(); } catch (_) {} }
    }, 0);
  }

  function hidePinOverlay() {
    if (!pinOverlayEl) return;
    pinOverlayEl.classList.add('hidden');
    document.body.classList.remove('pin-locked');
    updateActionBar();
  }

  async function submitPin() {
    if (pinBusy || !pinOverlayEl) return;
    const input = $('#mobile-pin-input', pinOverlayEl);
    const errorEl = $('#mobile-pin-error', pinOverlayEl);
    const submit = $('#mobile-pin-submit', pinOverlayEl);
    const pin = String(input.value || '').trim();
    if (!/^[\x21-\x7e]{4,64}$/.test(pin)) {
      errorEl.textContent = '请输入连接密码（4-64 位字母/数字/符号，不含空格）';
      return;
    }
    pinBusy = true;
    submit.disabled = true;
    errorEl.textContent = '';
    try {
      const res = await nativeFetch('/api/lan/auth', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
        body: JSON.stringify({ pin }),
      });
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (res.ok && data && data.ok && data.token) {
        storageSet(TOKEN_KEY, data.token);
        errorEl.textContent = '';
        submit.textContent = '解锁成功，正在载入图库…';
        hidePinOverlay();
        location.reload();
        return;
      }
      const msg = (data && data.error) || (`解锁失败（HTTP ${res.status}）`);
      errorEl.textContent = msg;
      try { input.select(); } catch (_) {}
    } catch (e) {
      errorEl.textContent = '连不上服务：' + (e && e.message ? e.message : String(e));
    } finally {
      pinBusy = false;
      submit.disabled = false;
    }
  }

  // 供 app.js 在 api() 收到 401 时通知
  window.__psAuthRequired = function onAuthRequired() {
    if (!isConnectPage) showPinOverlay();
  };

  // --------------------------------------------------------------- 底部拇指大按钮栏
  const ACTIONS = [
    { action: 'prev', icon: '‹', label: '上一张' },
    { action: 'next', icon: '›', label: '下一张' },
    { action: 'classify', icon: '▦', label: '分类' },
    { action: 'favorite', icon: '★', label: '收藏' },
    { action: 'delete', icon: '✕', label: '删除' },
    { action: 'undo', icon: '↶', label: '撤回' },
  ];
  const ACTIONS_READONLY = [
    { action: 'prev', icon: '‹', label: '上一张' },
    { action: 'next', icon: '›', label: '下一张' },
    { action: 'download', icon: '⬇️', label: '下载' },
    { action: 'delete', icon: '🗑️', label: '删除' },
  ];
  let actionBarEl = null;

  function ensureActionBar() {
    if (actionBarEl) return actionBarEl;
    const bar = document.createElement('div');
    bar.id = 'mobile-action-bar';
    bar.className = 'mobile-action-bar hidden';
    bar.setAttribute('role', 'toolbar');
    bar.setAttribute('aria-label', '手机分拣操作栏');
    const readonlyMode = isReadonlyMode();
    bar.dataset.mode = readonlyMode ? 'readonly' : 'full';
    (readonlyMode ? ACTIONS_READONLY : ACTIONS).forEach((item) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.dataset.action = item.action;
      btn.innerHTML = `<span class="mab-ico" aria-hidden="true">${item.icon}</span>`
        + `<span class="mab-label">${item.label}</span>`;
      btn.title = item.label;
      bar.appendChild(btn);
    });
    document.body.appendChild(bar);
    actionBarEl = bar;
    bar.addEventListener('click', onActionBarClick);
    return bar;
  }

  function currentPreviewPhoto() {
    const ps = window.photoSorter;
    const P = ps && ps.preview;
    if (!P || !P.items || !P.items.length) return null;
    return P.items[P.cursor] || null;
  }

  async function downloadPhotoItem(photo) {
    if (!photo || !photo.id) {
      mobileToast('没有可下载的照片或视频', 'error');
      return null;
    }
    if (!window.P2PClient || typeof window.P2PClient.downloadMedia !== 'function') {
      mobileToast('当前页面不支持下载', 'error');
      return null;
    }
    try {
      const res = await window.P2PClient.downloadMedia(photo);
      if (res && res.mode === 'android') {
        const where = res.savedPath || ('Download/PhotoSorter/' + (res.filename || ''));
        mobileToast(`已保存到 ${where}`, 'ok');
      } else {
        mobileToast(`已开始下载：${(res && res.filename) || photo.name || ''}`, 'ok');
      }
      return res;
    } catch (err) {
      mobileToast('下载失败：' + (err && err.message ? err.message : String(err)), 'error');
      return null;
    }
  }

  async function downloadCurrentPreview() {
    return downloadPhotoItem(currentPreviewPhoto());
  }

  function collectPhotoMap() {
    const ps = window.photoSorter;
    const map = {};
    if (!ps) return map;
    const addItems = (items) => {
      (items || []).forEach((p) => { if (p && p.id) map[p.id] = p; });
    };
    if (ps.preview && ps.preview.items) addItems(ps.preview.items);
    if (ps.timeline) addItems(ps.timeline.items);
    if (ps.unclassified) addItems(ps.unclassified.items);
    if (ps.favorites) addItems(ps.favorites.items);
    if (ps.browse) addItems(ps.browse.items);
    return map;
  }

  function selectedPhotoIds() {
    const ps = window.photoSorter;
    if (!ps || !Array.isArray(ps.selection)) return [];
    return ps.selection.filter((key) => typeof key === 'string' && key.startsWith('photo:'))
      .map((key) => key.slice('photo:'.length));
  }

  async function downloadSelectedPhotos() {
    const ids = selectedPhotoIds();
    if (!ids.length) {
      mobileToast('请先点「选择」勾选要下载的照片/视频', 'error');
      return 0;
    }
    const map = collectPhotoMap();
    let done = 0;
    for (let i = 0; i < ids.length; i += 1) {
      const id = ids[i];
      const photo = map[id] || { id, name: 'photo-' + id };
      mobileToast(`正在下载 ${i + 1}/${ids.length}：${photo.name || id}`, '');
      const result = await downloadPhotoItem(photo);
      if (result) done += 1;
    }
    if (done) mobileToast(`已逐个下载 ${done}/${ids.length} 个文件`, 'ok');
    return done;
  }

  let previewDownloadBound = false;
  function ensurePreviewDownloadButton() {
    if (previewDownloadBound) return;
    const actions = $('.preview-head-actions');
    if (!actions) return;
    previewDownloadBound = true;
    if (!isReadonlyMode()) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'preview-download-mobile';
    btn.className = 'btn ghost small';
    btn.textContent = '⬇️ 下载';
    btn.title = '下载当前原图/视频';
    const closeBtn = $('#preview-close', actions);
    if (closeBtn) actions.insertBefore(btn, closeBtn);
    else actions.appendChild(btn);
    btn.addEventListener('click', () => { downloadCurrentPreview(); });
  }

  let gridToolbarEl = null;

  function ensureGridToolbar() {
    if (gridToolbarEl) return gridToolbarEl;
    if (!document.body) return null;
    const bar = document.createElement('div');
    bar.id = 'ps-grid-toolbar';
    bar.className = 'ps-grid-toolbar hidden';
    bar.setAttribute('role', 'toolbar');
    bar.setAttribute('aria-label', '手机网格选择操作栏');
    bar.innerHTML = `
      <button type="button" id="ps-grid-select" class="ps-gt-btn">选择</button>
      <span id="ps-grid-count" class="ps-gt-count">已选 0</span>
      <button type="button" id="ps-grid-download" class="ps-gt-btn primary" disabled>⬇️ 下载</button>
      <button type="button" id="ps-grid-delete" class="ps-gt-btn danger" disabled>🗑️ 删除</button>`;
    document.body.appendChild(bar);
    gridToolbarEl = bar;
    const selectBtn = $('#ps-grid-select', bar);
    const downloadBtn = $('#ps-grid-download', bar);
    const deleteBtn = $('#ps-grid-delete', bar);
    selectBtn.addEventListener('click', () => {
      const ps = window.photoSorter;
      const hiddenMulti = document.getElementById('btn-multiselect');
      if (!ps) return;
      if (hiddenMulti) hiddenMulti.click();
      else if (typeof ps.setMulti === 'function') ps.setMulti(!ps.multi);
      updateGridToolbar();
    });
    downloadBtn.addEventListener('click', async () => {
      if (downloadBtn.disabled) return;
      downloadBtn.disabled = true;
      try { await downloadSelectedPhotos(); } finally { updateGridToolbar(); }
    });
    deleteBtn.addEventListener('click', () => {
      if (deleteBtn.disabled) return;
      if (!selectedPhotoIds().length) { mobileToast('请先勾选要删除的照片/视频', 'error'); return; }
      const hiddenDel = document.getElementById('btn-delete-selected');
      if (hiddenDel) hiddenDel.click();
    });
    return bar;
  }

  function updateGridToolbar() {
    if (!isReadonlyMode() || !mobileOn) {
      if (gridToolbarEl) gridToolbarEl.classList.add('hidden');
      return;
    }
    const bar = ensureGridToolbar();
    if (!bar) return;
    const ps = window.photoSorter;
    if (!ps || !ps.state) { bar.classList.add('hidden'); return; }
    const gridView = ['timeline', 'unclassified', 'favorites', 'browse'].includes(ps.view);
    const previewOpen = previewVisible();
    const locked = document.body.classList.contains('pin-locked');
    const visible = gridView && !previewOpen && !locked;
    bar.classList.toggle('hidden', !visible);
    if (!visible) return;
    const ids = selectedPhotoIds();
    const countEl = $('#ps-grid-count', bar);
    if (countEl) countEl.textContent = `已选 ${ids.length}`;
    const selectBtn = $('#ps-grid-select', bar);
    if (selectBtn) selectBtn.textContent = ps.multi ? '完成' : '选择';
    const downloadBtn = $('#ps-grid-download', bar);
    if (downloadBtn) downloadBtn.disabled = !ps.multi || !ids.length;
    const deleteBtn = $('#ps-grid-delete', bar);
    if (deleteBtn) deleteBtn.disabled = !ps.multi || !ids.length;
  }

  function setBarDisabled(action, disabled) {
    if (!actionBarEl) return;
    const btn = actionBarEl.querySelector(`button[data-action="${action}"]`);
    if (btn) btn.disabled = !!disabled;
  }

  function previewVisible() {
    const el = $('#preview-modal');
    return !!el && !el.classList.contains('hidden');
  }

  function updateActionBar() {
    if (isConnectPage) return;
    if (!actionBarEl) return;
    const ps = window.photoSorter;
    const locked = document.body.classList.contains('pin-locked');
    const inPreview = previewVisible();
    const inSort = !!(ps && ps.view === 'sort');
    const active = !!mobileOn && !locked && (inPreview || inSort);
    actionBarEl.classList.toggle('hidden', !active);
    if (document.body) document.body.classList.toggle('has-mobile-bar', active);
    if (!active) return;
    actionBarEl.dataset.context = inPreview ? 'preview' : 'sort';
    if (inPreview) {
      const P = ps ? ps.preview : null;
      const has = !!(P && P.items && P.items.length);
      setBarDisabled('prev', !has || P.cursor <= 0);
      setBarDisabled('next', !has);
      setBarDisabled('classify', !has);
      setBarDisabled('favorite', !has || !!(P.source && P.source.kind === 'favorites'));
      setBarDisabled('download', !has);
      setBarDisabled('delete', !has);
      setBarDisabled('undo', false);
    } else {
      const R = ps ? ps.sort : null;
      const has = !!(R && R.items && R.items.length);
      setBarDisabled('prev', !has || R.cursor <= 0);
      setBarDisabled('next', !has);
      setBarDisabled('classify', !has);
      setBarDisabled('favorite', !has || !!(R.source && R.source.kind === 'favorites'));
      setBarDisabled('delete', !has);
      setBarDisabled('undo', false);
    }
  }

  function closeMobileSheet() {
    const sheet = $('#mobile-classify-sheet');
    if (sheet) sheet.remove();
  }

  function openMobileSortClassify() {
    const ps = window.photoSorter;
    if (!ps || !ps.sort) return;
    closeMobileSheet();
    const overlay = document.createElement('div');
    overlay.id = 'mobile-classify-sheet';
    overlay.className = 'mobile-sheet-overlay';
    overlay.innerHTML = `
      <div class="mobile-sheet" role="dialog" aria-modal="true" aria-label="选择分类图库">
        <h3>归到哪个图库？</h3>
        <div class="ms-modes" id="ms-modes"></div>
        <div class="ms-targets" id="ms-targets"><div class="ms-empty">正在读取分类…</div></div>
        <button type="button" class="ms-cancel" id="ms-cancel">取消</button>
      </div>`;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', (e) => {
      if (e.target === overlay) closeMobileSheet();
    });
    $('#ms-cancel', overlay).addEventListener('click', closeMobileSheet);

    const source = (ps.sort && ps.sort.source) || {};
    let modes = ['move', 'copy'];
    if (source.kind === 'timeline') modes = ['copy'];
    else if (source.kind === 'unclassified') modes = ['move'];
    let mode = modes.includes(ps.sort.mode) ? ps.sort.mode : modes[0];
    const modeLabels = { move: '移动到图库', copy: '复制到图库（原图保留）' };
    const renderModes = () => {
      const host = $('#ms-modes', overlay);
      host.innerHTML = '';
      if (modes.length <= 1) { host.classList.add('hidden'); return; }
      modes.forEach((m) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = mode === m ? 'is-active' : '';
        btn.textContent = modeLabels[m] || m;
        btn.addEventListener('click', () => { mode = m; renderModes(); });
        host.appendChild(btn);
      });
    };
    renderModes();
    Promise.resolve(ps.targets ? ps.targets() : []).then((targets) => {
      const host = $('#ms-targets', overlay);
      if (!host) return;
      host.innerHTML = '';
      if (!targets || !targets.length) {
        host.innerHTML = '<div class="ms-empty">还没有分类：先在桌面端主画布添加分类，再回来分拣。</div>';
        return;
      }
      targets.forEach((t) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'ms-target';
        const pad = t.depth > 1 ? '　'.repeat(Math.min(t.depth - 1, 4)) : '';
        btn.innerHTML = `${esc(pad + (t.name || t.path))}<small>${esc(t.path || '')}</small>`;
        btn.addEventListener('click', async () => {
          closeMobileSheet();
          if (typeof ps.sortClassifyTarget === 'function') {
            await ps.sortClassifyTarget(t.path, mode);
            setTimeout(updateActionBar, 60);
          }
        });
        host.appendChild(btn);
      });
    }).catch((err) => {
      const host = $('#ms-targets', overlay);
      if (host) host.innerHTML = `<div class="ms-empty">读取分类失败：${esc(err && err.message ? err.message : err)}</div>`;
    });
  }

  async function onActionBarClick(e) {
    const btn = e.target instanceof Element ? e.target.closest('button[data-action]') : null;
    if (!btn || btn.disabled) return;
    const ps = window.photoSorter;
    if (!ps) return;
    const action = btn.dataset.action;
    try {
      if (previewVisible()) {
        if (action === 'prev') await ps.previewStep(-1);
        else if (action === 'next') await ps.previewStep(1);
        else if (action === 'download') await downloadCurrentPreview();
        else if (action === 'classify') await ps.previewClassify();
        else if (action === 'favorite') await ps.previewFavorite();
        else if (action === 'delete') await ps.previewDelete();
        else if (action === 'undo') await ps.previewUndo();
      } else if (ps.view === 'sort') {
        if (action === 'prev') await ps.moveSort(-1);
        else if (action === 'next') await ps.moveSort(1);
        else if (action === 'classify') openMobileSortClassify();
        else if (action === 'favorite') await ps.favoriteCurrent();
        else if (action === 'delete') await ps.trashCurrent();
        else if (action === 'undo') await ps.undoLast();
      }
    } finally {
      setTimeout(updateActionBar, 80);
    }
  }

  // --------------------------------------------------------------- 左右滑动手势
  function installSwipe(el, onSwipe) {
    if (!el || el.dataset.psSwipeBound) return;
    el.dataset.psSwipeBound = '1';
    let startX = 0;
    let startY = 0;
    let startAt = 0;
    let tracking = false;
    el.addEventListener('touchstart', (e) => {
      if (!mobileOn || !e.touches || e.touches.length !== 1) return;
      const target = e.target;
      if (target && target.closest && target.closest('video, input, textarea, select, a')) return;
      const t = e.touches[0];
      startX = t.clientX;
      startY = t.clientY;
      startAt = Date.now();
      tracking = true;
    }, { passive: true });
    el.addEventListener('touchend', (e) => {
      if (!tracking) return;
      tracking = false;
      const t = (e.changedTouches && e.changedTouches[0]) || null;
      if (!t || Date.now() - startAt > 1000) return;
      const dx = t.clientX - startX;
      const dy = t.clientY - startY;
      if (Math.abs(dx) < 50 || Math.abs(dx) < Math.abs(dy) * 1.2) return;
      onSwipe(dx < 0 ? 1 : -1);
    }, { passive: true });
    el.addEventListener('touchcancel', () => { tracking = false; }, { passive: true });
  }

  async function handleSwipe(delta) {
    const ps = window.photoSorter;
    if (!ps || !mobileOn) return;
    if (previewVisible()) {
      if (typeof ps.previewStep === 'function') await ps.previewStep(delta);
    } else if (ps.view === 'sort') {
      if (typeof ps.moveSort === 'function') await ps.moveSort(delta);
    }
    setTimeout(updateActionBar, 80);
  }

  // --------------------------------------------------------------- 桌面「手机连接」入口
  let connectModalEl = null;

  function ensureConnectModal() {
    if (connectModalEl) return connectModalEl;
    const modal = document.createElement('div');
    modal.id = 'mobile-connect-modal';
    modal.className = 'modal hidden';
    modal.innerHTML = `
      <div class="modal-backdrop" data-mobile-connect-cancel="1"></div>
      <div class="modal-card wide" role="dialog" aria-modal="true" aria-labelledby="mobile-connect-title">
        <h3 id="mobile-connect-title">手机连接（局域网 / 配对码）</h3>
        <div id="mobile-connect-body" class="mobile-connect-body"><p class="muted">正在读取连接信息…</p></div>
        <div class="modal-actions">
          <button class="btn ghost small" id="mobile-connect-open-page" type="button">打开配对引导页</button>
          <button class="btn primary small hidden" id="mobile-bridge-register" type="button">生成配对码并登记到桥接</button>
          <div class="spacer"></div>
          <button class="btn ghost" id="mobile-connect-close" type="button">关闭</button>
        </div>
      </div>`;
    document.body.appendChild(modal);
    connectModalEl = modal;
    $('#mobile-connect-close', modal).addEventListener('click', () => modal.classList.add('hidden'));
    $$('[data-mobile-connect-cancel="1"]', modal).forEach((el) => {
      el.addEventListener('click', () => modal.classList.add('hidden'));
    });
    $('#mobile-connect-open-page', modal).addEventListener('click', () => {
      window.open('/connect', '_blank', 'noopener');
    });
    $('#mobile-bridge-register', modal).addEventListener('click', async () => {
      const btn = $('#mobile-bridge-register', modal);
      const body = $('#mobile-connect-body', modal);
      btn.disabled = true;
      try {
        const res = await window.fetch('/api/lan/bridge/register', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
          body: '{}',
        });
        let data = null;
        try { data = await res.json(); } catch (_) { data = null; }
        if (!res.ok || (data && data.ok === false)) {
          throw new Error((data && data.error) || `登记失败（HTTP ${res.status}）`);
        }
        await loadConnectInfo(modal);
      } catch (err) {
        const p = document.createElement('p');
        p.className = 'form-error';
        p.textContent = '登记到桥接服务失败：' + (err && err.message ? err.message : String(err));
        body.appendChild(p);
      } finally {
        btn.disabled = false;
      }
    });
    window.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      if (!modal.classList.contains('hidden')) {
        e.preventDefault();
        e.stopPropagation();
        modal.classList.add('hidden');
      }
    }, true);
    return modal;
  }

  function renderConnectInfo(modal, info) {
    const body = $('#mobile-connect-body', modal);
    const enabled = !!(info && info.enabled);
    const bridge = (info && info.bridge) || {};
    const p2p = (info && info.p2p) || null;
    let html = '';
    if (enabled) {
      html += `<span class="mc-status mc-on">局域网模式已开启</span>
        <span class="muted" style="margin-left:8px;font-size:12px">端口 ${esc(info.port || '')}</span>`;
      html += `<div class="mc-pin-row"><span>连接密码</span><b class="mc-pin" id="mc-pin">${esc(info.pin || '')}</b></div>`;
      html += '<div class="mc-section"><h4>直连地址（同一 Wi-Fi 下优先局域网 IPv4）</h4>';
      const addrs = info.addresses || [];
      if (addrs.length) {
        html += '<ul class="mc-addr-list">' + addrs.map((a) => (
          `<li><span class="mc-kind">${a.kind === 'lan_ipv4' ? '局域网 IPv4' : '全局 IPv6'}</span>`
          + `<a href="${esc(withMobileParam(a.url))}" target="_blank" rel="noopener">${esc(a.url)}</a></li>`
        )).join('') + '</ul>';
      } else {
        html += '<p class="muted">没有探测到可用的局域网 IPv4 或全局 IPv6（请检查网络连接）。</p>';
      }
      html += '</div>';
    } else {
      html += `<span class="mc-status mc-off">局域网模式未开启</span>
        <p>默认仍只监听 127.0.0.1，本机桌面免密码。要启用手机访问：用 <code>--lan</code> 启动
        <code>server.py</code> / <code>client_app.py</code>，或设置环境变量
        <code>PHOTO_SORTER_LAN=1</code> 后重启。</p>`;
    }
    html += '<div class="mc-section"><h4>纯搭桥配对状态（只换地址，不中转照片/视频）</h4>';
    if (bridge.configured) {
      const reach = bridge.reachable === true ? `在线（活跃房间 ${esc(bridge.active_rooms ?? 0)}）`
        : (bridge.reachable === false ? '离线/不可达' : '状态未知');
      html += `<p>桥接服务：<code>${esc(bridge.url || '')}</code> · ${reach}</p>`;
    } else {
      html += '<p class="muted">未配置桥接服务（可选：设置环境变量 '
        + '<code>PHOTO_SORTER_BRIDGE_URL=http://桥接地址:8799</code> 后重启）。</p>';
    }
    if (bridge.last) {
      const last = bridge.last;
      html += `<p>最近配对码：<b class="mc-code">${esc(last.code || '')}</b>`
        + `${last.expired ? '（已过期）' : '（有效）'} · ${(last.candidates || []).length} 个候选地址</p>`;
      if (last.url) {
        const pageUrl = `${String(last.url).replace(/\/+$/, '')}/connect?code=${encodeURIComponent(last.code || '')}`;
        html += `<p>手机配对页：<a href="${esc(pageUrl)}" target="_blank" rel="noopener">${esc(pageUrl)}</a></p>`;
      }
    } else if (bridge.configured) {
      html += '<p class="muted">还没有登记配对码；点下方按钮生成并登记。</p>';
    }
    html += '</div>';
    if (p2p) {
      html += '<div class="mc-section"><h4>手机连接（配对码 = 信令加密密钥）</h4>';
      if (p2p.enabled) {
        const sigMode = p2p.signal_mode || 'custom';
        const isPublic = sigMode === 'public';
        html += `<p>信标模式：<b id="mc-signal-mode">${isPublic ? '公共免费信令（默认 · 端到端加密）' : '自定义信标服务器'}</b>`
          + ` · ${p2p.registered ? '已登记在线' : '未登记'} · 后台宿主页：${p2p.host_page_ready ? '就绪' : (p2p.host_page_alive ? '启动中' : '未运行')}</p>`;
        html += `<div class="mc-code-row"><span>配对码（机器码）</span><b class="mc-code" id="mc-p2p-code">${esc(p2p.code || '')}</b>`
          + `<button class="btn ghost small" id="mobile-p2p-copy-code" type="button">复制</button>`
          + `<button class="btn ghost small" id="mobile-p2p-reset-code" type="button">刷新配对码</button></div>`;
        html += `<div class="mc-code-row"><span>连接密码</span><b class="mc-code" id="mc-p2p-pin">${esc(p2p.pin || info.pin || '')}</b>`
          + `<button class="btn ghost small" id="mobile-p2p-copy-pin" type="button">复制</button>`
          + `<button class="btn ghost small" id="mobile-p2p-random-pin" type="button">随机生成</button></div>`;
        html += `<div class="mc-pin-edit"><input id="mobile-p2p-pin-input" type="text" maxlength="64" autocomplete="off" spellcheck="false" placeholder="自定义连接密码：字母/数字/符号，4-64 位">`
          + `<button class="btn ghost small" id="mobile-p2p-save-pin" type="button">保存密码</button></div>`;
        html += '<div class="mc-qr-wrap"><div id="mc-qr" class="mc-qr"></div><p class="muted" style="font-size:11.5px;margin:6px 0 0">手机 App 点「扫码连接」扫这个二维码（只含信标模式 + 配对码，不含密码，安全）</p></div>';
        html += '<div class="mc-mode-row">'
          + `<button class="btn small ${isPublic ? 'primary' : 'ghost'}" id="mobile-signal-public" type="button">公共免费信令</button>`
          + `<button class="btn small ${!isPublic ? 'primary' : 'ghost'}" id="mobile-signal-custom" type="button">自定义信标服务器</button></div>`;
        html += `<div class="mc-custom-row"><input id="mobile-p2p-bridge-url" type="url" spellcheck="false" autocomplete="off" placeholder="http://your-server:8799" value="${esc(p2p.custom_bridge_url || (isPublic ? '' : (p2p.bridge_url || '')))}">`
          + `<button class="btn ghost small" id="mobile-p2p-start" type="button">保存并使用</button></div>`;
        if (p2p.last_error) html += `<p class="form-error">${esc(p2p.last_error)}</p>`;
        html += `<p class="muted" style="font-size:11.5px">已鉴权手机会话：${Number(p2p.authed_sessions) || 0} 个 · 只交换地址/信令，不中转照片视频</p>`;
      } else {
        html += '<p class="muted">手机连接宿主未开启：请用 <code>--lan</code> 启动（默认即启用公共免费信令），'
          + '或在下方切到「自定义信标服务器」并填写自建 <code>bridge_server.py</code> 地址。</p>';
        html += '<div class="mc-mode-row">'
          + '<button class="btn small primary" id="mobile-signal-public" type="button">公共免费信令</button>'
          + '<button class="btn small ghost" id="mobile-signal-custom" type="button">自定义信标服务器</button></div>';
        html += '<div class="mc-custom-row"><input id="mobile-p2p-bridge-url" type="url" spellcheck="false" autocomplete="off" placeholder="http://your-server:8799" value="">'
          + '<button class="btn small primary" id="mobile-p2p-start" type="button">保存并使用</button></div>';
      }
      html += '</div>';
    }
    html = '<div id="mc-wizard" class="mc-wizard"></div>' + html;
    body.innerHTML = html;
    const regBtn = $('#mobile-bridge-register', modal);
    if (regBtn) regBtn.classList.toggle('hidden', !(enabled && bridge.configured));
    const showErr = (text) => {
      const p = document.createElement('p');
      p.className = 'form-error';
      p.textContent = text;
      body.appendChild(p);
    };
    const copyText = async (text, label) => {
      const value = String(text || '').trim();
      if (!value) return;
      try { await navigator.clipboard.writeText(value); } catch (_) {}
      try { if (typeof toast === 'function') toast(label + '已复制：' + value, 'ok'); } catch (_) {}
    };
    const codeEl = $('#mc-p2p-code', modal);
    const pinEl = $('#mc-p2p-pin', modal);
    const copyCodeBtn = $('#mobile-p2p-copy-code', modal);
    if (copyCodeBtn) copyCodeBtn.addEventListener('click', () => copyText(codeEl ? codeEl.textContent : '', '配对码'));
    const copyPinBtn = $('#mobile-p2p-copy-pin', modal);
    if (copyPinBtn) copyPinBtn.addEventListener('click', () => copyText(pinEl ? pinEl.textContent : '', '连接密码'));
    const qrEl = $('#mc-qr', modal);
    if (qrEl && p2p) {
      const isPublicMode = (p2p.signal_mode || 'custom') === 'public';
      const uri = isPublicMode
        ? ('photosorter://pair?mode=public&code=' + encodeURIComponent(p2p.code || ''))
        : ('photosorter://pair?mode=custom&bridge=' + encodeURIComponent(p2p.custom_bridge_url || p2p.bridge_url || '')
           + '&code=' + encodeURIComponent(p2p.code || ''));
      try {
        const factory = window.qrcode || (typeof qrcode !== 'undefined' ? qrcode : null);
        if (factory && p2p.code) {
          const qr = factory(0, 'M');
          qr.addData(uri, 'Byte');
          qr.make();
          qrEl.innerHTML = qr.createSvgTag({ cellSize: 4, margin: 1, scalable: true });
          const svg = qrEl.querySelector('svg');
          if (svg) { svg.removeAttribute('width'); svg.removeAttribute('height'); svg.style.width = '180px'; svg.style.height = '180px'; svg.style.display = 'block'; }
        } else {
          qrEl.textContent = '二维码组件未加载';
        }
      } catch (e) {
        qrEl.textContent = '二维码生成失败：' + (e && e.message ? e.message : e);
      }
    }
    const resetCodeBtn = $('#mobile-p2p-reset-code', modal);
    if (resetCodeBtn) {
      resetCodeBtn.addEventListener('click', async () => {
        resetCodeBtn.disabled = true;
        resetCodeBtn.textContent = '正在刷新…';
        try {
          const res = await window.fetch('/api/p2p/reset-code', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
            body: '{}',
          });
          let data = null;
          try { data = await res.json(); } catch (_) { data = null; }
          if (!res.ok || !data || data.ok === false) {
            throw new Error((data && data.error) || `刷新失败（HTTP ${res.status}）`);
          }
          await loadConnectInfo(modal);
        } catch (err) {
          resetCodeBtn.disabled = false;
          resetCodeBtn.textContent = '刷新配对码';
          showErr('刷新配对码失败：' + (err && err.message ? err.message : String(err)));
        }
      });
    }
    const savePassword = async (password, btn) => {
      const pwd = String(password || '').trim();
      if (!/^[!-~]{4,64}$/.test(pwd) || /\s/.test(pwd)) {
        showErr('密码需为 4-64 位字母/数字/符号（不含空格）');
        return;
      }
      if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
      try {
        const res = await window.fetch('/api/p2p/password', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
          body: JSON.stringify({ password: pwd }),
        });
        let data = null;
        try { data = await res.json(); } catch (_) { data = null; }
        if (!res.ok || !data || data.ok === false) {
          throw new Error((data && data.error) || `保存失败（HTTP ${res.status}）`);
        }
        await loadConnectInfo(modal);
      } catch (err) {
        if (btn) { btn.disabled = false; btn.textContent = '保存密码'; }
        showErr('保存密码失败：' + (err && err.message ? err.message : String(err)));
      }
    };
    const savePinBtn = $('#mobile-p2p-save-pin', modal);
    const pinEditInput = $('#mobile-p2p-pin-input', modal);
    if (savePinBtn && pinEditInput) {
      savePinBtn.addEventListener('click', () => savePassword(pinEditInput.value, savePinBtn));
      pinEditInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); savePassword(pinEditInput.value, savePinBtn); } });
    }
    const randomPinBtn = $('#mobile-p2p-random-pin', modal);
    if (randomPinBtn) {
      randomPinBtn.addEventListener('click', () => {
        const alphabet = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789';
        const symbols = '!@#$%^&*-_=+';
        const bytes = new Uint8Array(14);
        (window.crypto || {}).getRandomValues && window.crypto.getRandomValues(bytes);
        let pwd = '';
        for (let i = 0; i < 12; i += 1) pwd += alphabet[bytes[i] % alphabet.length];
        pwd += symbols[bytes[12] % symbols.length] + String(2 + (bytes[13] % 7));
        savePassword(pwd, randomPinBtn);
      });
    }
    const switchSignalMode = async (mode, bridgeUrl, btn) => {
      if (btn) { btn.disabled = true; }
      try {
        const res = await window.fetch('/api/p2p/signal-mode', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
          body: JSON.stringify({ mode, bridge_url: bridgeUrl || '' }),
        });
        let data = null;
        try { data = await res.json(); } catch (_) { data = null; }
        if (!res.ok || !data || data.ok === false) {
          throw new Error((data && data.error) || `切换失败（HTTP ${res.status}）`);
        }
        await loadConnectInfo(modal);
      } catch (err) {
        if (btn) { btn.disabled = false; }
        showErr('切换信标模式失败：' + (err && err.message ? err.message : String(err)));
      }
    };
    const pubBtn = $('#mobile-signal-public', modal);
    if (pubBtn) pubBtn.addEventListener('click', () => switchSignalMode('public', '', pubBtn));
    const customBtn = $('#mobile-signal-custom', modal);
    if (customBtn) customBtn.addEventListener('click', () => {
      const input = $('#mobile-p2p-bridge-url', modal);
      if (input) input.focus();
    });
    const p2pBtn = $('#mobile-p2p-start', modal);
    if (p2pBtn) {
      p2pBtn.addEventListener('click', () => {
        const input = $('#mobile-p2p-bridge-url', modal);
        const bridgeUrl = String(input ? input.value : '').trim().replace(/\/+$/, '');
        if (!/^https?:\/\//i.test(bridgeUrl)) {
          if (input) input.focus();
          showErr('请填写 http:// 或 https:// 开头的自建信标服务器地址');
          return;
        }
        switchSignalMode('custom', bridgeUrl, p2pBtn);
      });
    }
    renderMobileWizard(modal, info, p2p);
  }

  // --------------------------------------------------------------- 手机外网连接分步配置向导（5 步，每步可跳过）
  let wizardStateCache = null;
  function loadWizardState() {
    if (wizardStateCache) return wizardStateCache;
    const base = { step: 1, skipped: { 1: false, 2: false, 3: false, 4: false, 5: false }, done: false, flash: '' };
    try {
      const raw = localStorage.getItem('ps_mobile_wizard_v1');
      if (raw) {
        const parsed = JSON.parse(raw) || {};
        Object.assign(base, parsed);
        base.skipped = Object.assign({ 1: false, 2: false, 3: false, 4: false, 5: false }, parsed.skipped || {});
      }
    } catch (_) {}
    base.step = Math.max(1, Math.min(6, Number(base.step) || 1));
    wizardStateCache = base;
    return base;
  }
  function saveWizardState() {
    try { localStorage.setItem('ps_mobile_wizard_v1', JSON.stringify(wizardStateCache)); } catch (_) {}
  }
  function wizardPost(url, body) {
    return window.fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
      body: JSON.stringify(body || {}),
    }).then(async (res) => {
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (!res.ok || (data && data.ok === false)) {
        throw new Error((data && data.error) || ('HTTP ' + res.status));
      }
      return data || {};
    });
  }

  function renderMobileWizard(modal, info, p2p) {
    const host = $('#mc-wizard', modal);
    if (!host) return;
    const st = loadWizardState();
    const p = p2p || {};
    const udp = p.udp_tunnel || {};
    const ports = udp.ports || { ipv4: udp.port, ipv6: udp.port };
    const srflx4 = udp.srflx && udp.srflx.ipv4 ? udp.srflx.ipv4 : null;
    const signalMode = p.signal_mode || (info && info.p2p_enabled ? 'custom' : 'public');
    const isPublic = signalMode === 'public';
    const customUrl = p.custom_bridge_url || (!isPublic ? (p.bridge_url || '') : '');
    const code = p.code || '';
    const pin = p.pin || (info && info.pin) || '';
    const turn = (info && info.turn) || { configured: false, urls: [], has_secret: false };
    const ipv6Addrs = [];
    const pushV6 = (val) => {
      const s = String(val || '').trim();
      if (!s) return;
      const bare = s.replace(/^\[|\]$/g, '').split('%')[0];
      if (!/^[0-9a-f:]+$/i.test(bare) || bare.indexOf(':') < 0) return;
      if (/^(fe80:|::1$|fd|fc)/i.test(bare)) return;
      if (!ipv6Addrs.includes(bare)) ipv6Addrs.push(bare);
    };
    for (const c of (udp.candidates || [])) {
      if (c && c.kind === 'global_ipv6') pushV6(c.host);
    }
    for (const a of ((info && info.addresses) || [])) {
      if (a && a.kind === 'global_ipv6') pushV6(a.host || a.address || a.url);
    }
    if (udp.srflx && udp.srflx.ipv6 && udp.srflx.ipv6.ip) pushV6(udp.srflx.ipv6.ip);
    const layers = [
      { id: 1, name: '信标服务器', ready: !!(p.enabled && p.registered),
        detail: isPublic ? '公共免费信令（端到端加密，零配置可用）' : ('自定义信标服务器：' + (customUrl || '未填写')),
        skipDetail: '已使用默认公共免费信令' },
      { id: 2, name: '连接密码 & 配对码二维码', ready: !!(code && pin),
        detail: '配对码 ' + (code || '—') + ' · 连接密码已设置（二维码可扫）',
        skipDetail: '使用默认密码/配对码' },
      { id: 3, name: '锥型 NAT IPv4（原生加密 UDP 打洞）', ready: !!udp.enabled,
        detail: udp.enabled
          ? ('UDP 端口 ' + (udp.port || ports.ipv4 || '—') + (srflx4 ? (' · STUN 公网映射 ' + srflx4.ip + ':' + srflx4.port) : ''))
          : '原生 UDP 隧道未就绪（不影响局域网/IPv6 直连）',
        skipDetail: '跳过后仍可走局域网/IPv6/WebRTC' },
      { id: 4, name: '对称型 NAT IPv4 兜底（TURN 中继）', ready: !!(turn && turn.configured),
        detail: turn && turn.configured ? ('TURN：' + (turn.urls || []).join(' , ') + (turn.has_secret ? '（已填凭据）' : '（无凭据）')) : '未配置（默认留空）',
        skipDetail: '已跳过（默认留空，不影响前 3 层）' },
      { id: 5, name: 'IPv6 公网直连（最强兜底）', ready: ipv6Addrs.length > 0,
        detail: ipv6Addrs.length ? ('已检测到公网 IPv6：' + ipv6Addrs[0] + (ipv6Addrs.length > 1 ? (' 等 ' + ipv6Addrs.length + ' 个') : '')) : '未检测到公网 IPv6（手机 5G 通常自带）',
        skipDetail: '已跳过（未检测到公网 IPv6）' },
    ];
    const layerById = (id) => layers.find((x) => x.id === id) || layers[0];
    const step = st.step;

    const dotsHtml = layers.map((l) => (
      `<button type="button" class="mc-wiz-dot${step === l.id ? ' is-active' : ''}${l.ready ? ' is-ready' : ''}" data-wiz-step="${l.id}" title="${esc(l.name)}">${l.id}</button>`
    )).join('<span class="mc-wiz-line"></span>');

    host.innerHTML = `
      <div class="mc-wiz-head">
        <div class="mc-wiz-title-row"><b>手机外网连接配置向导</b><span class="mc-wiz-badge">5 步 · 每步可跳过</span></div>
        <p class="mc-wiz-tip">每多配置一层，外网就多一个兜底通道；暂时用不到可直接跳过。之后随时可点「配置向导」补配或修改。</p>
      </div>
      <div class="mc-wiz-steps">${dotsHtml}<span class="mc-wiz-line"></span><button type="button" class="mc-wiz-dot${step === 6 ? ' is-active' : ''}" data-wiz-step="6" title="汇总状态">✓</button></div>
      <div id="mc-wiz-body" class="mc-wiz-body"></div>
      <div class="mc-wiz-actions">
        <button class="btn ghost small" id="mc-wiz-prev" type="button">上一步</button>
        <button class="btn ghost small" id="mc-wiz-skip" type="button">跳过</button>
        <button class="btn primary small" id="mc-wiz-next" type="button">下一步</button>
      </div>
      <p id="mc-wiz-status" class="mc-wiz-status"></p>`;

    const body = $('#mc-wiz-body', modal);
    const statusEl = $('#mc-wiz-status', modal);
    const setStatus = (text, isErr) => {
      if (!statusEl) return;
      statusEl.textContent = text || '';
      statusEl.classList.toggle('is-error', !!isErr);
    };
    if (st.flash) { setStatus(st.flash.text || '', !!st.flash.error); st.flash = ''; saveWizardState(); }

    const qrRender = (el, data) => {
      if (!el) return;
      const pub = (data.signal_mode || 'public') === 'public';
      const uri = pub
        ? ('photosorter://pair?mode=public&code=' + encodeURIComponent(data.code || ''))
        : ('photosorter://pair?mode=custom&bridge=' + encodeURIComponent(data.custom_bridge_url || data.bridge_url || '')
           + '&code=' + encodeURIComponent(data.code || ''));
      try {
        const factory = window.qrcode || (typeof qrcode !== 'undefined' ? qrcode : null);
        if (factory && data.code) {
          const qr = factory(0, 'M');
          qr.addData(uri, 'Byte');
          qr.make();
          el.innerHTML = qr.createSvgTag({ cellSize: 4, margin: 1, scalable: true });
          const svg = el.querySelector('svg');
          if (svg) { svg.removeAttribute('width'); svg.removeAttribute('height'); svg.style.width = '200px'; svg.style.height = '200px'; svg.style.display = 'block'; }
        } else {
          el.textContent = data.code ? '二维码组件未加载' : '暂未获取到配对码';
        }
      } catch (e) { el.textContent = '二维码生成失败：' + (e && e.message ? e.message : e); }
    };
    const copyText = async (text, label) => {
      const value = String(text || '').trim();
      if (!value) return;
      try { await navigator.clipboard.writeText(value); } catch (_) {}
      setStatus(label + '已复制：' + value, false);
    };
    const reloadWith = (text, isErr) => {
      st.flash = { text: text || '', error: !!isErr };
      saveWizardState();
      loadConnectInfo(modal);
    };

    const bindStepEvents = () => {
      if (step === 1) {
        const pubBtn = $('#mc-wiz-public', modal);
        const cusBtn = $('#mc-wiz-custom', modal);
        const box = $('#mc-wiz-custom-box', modal);
        const urlInput = $('#mc-wiz-bridge-url', modal);
        if (pubBtn) pubBtn.addEventListener('click', () => {
          wizardPost('/api/p2p/signal-mode', { mode: 'public', bridge_url: '' })
            .then(() => reloadWith('已切换为公共免费信令（端到端加密）', false))
            .catch((e) => setStatus('切换失败：' + (e && e.message ? e.message : e), true));
        });
        if (cusBtn) cusBtn.addEventListener('click', () => {
          if (box) box.classList.remove('hidden');
          if (urlInput) urlInput.focus();
        });
        const testBtn = $('#mc-wiz-test', modal);
        if (testBtn) testBtn.addEventListener('click', () => {
          const url = String(urlInput ? urlInput.value : '').trim();
          if (!/^https?:\/\//i.test(url)) { setStatus('请先填写 http:// 或 https:// 开头的自建信标地址', true); if (urlInput) urlInput.focus(); return; }
          testBtn.disabled = true; testBtn.textContent = '测试中…';
          wizardPost('/api/p2p/signal-test', { bridge_url: url.replace(/\/+$/, '') }).then((data) => {
            const h = (data && data.health) || {};
            setStatus('✓ 信标可达：' + (h.service || 'photo-sorter-bridge') + (h.version ? (' v' + h.version) : '') + (h.active_rooms !== undefined ? (' · 活跃房间 ' + h.active_rooms) : ''), false);
          }).catch((e) => setStatus('✗ ' + (e && e.message ? e.message : e), true))
            .finally(() => { testBtn.disabled = false; testBtn.textContent = '测试连通性'; });
        });
        const saveBtn = $('#mc-wiz-save-custom', modal);
        if (saveBtn) saveBtn.addEventListener('click', () => {
          const url = String(urlInput ? urlInput.value : '').trim().replace(/\/+$/, '');
          if (!/^https?:\/\//i.test(url)) { setStatus('请先填写 http:// 或 https:// 开头的自建信标地址', true); if (urlInput) urlInput.focus(); return; }
          saveBtn.disabled = true;
          wizardPost('/api/p2p/signal-mode', { mode: 'custom', bridge_url: url })
            .then(() => reloadWith('已保存并使用自定义信标：' + url, false))
            .catch((e) => { saveBtn.disabled = false; setStatus('保存失败：' + (e && e.message ? e.message : e), true); });
        });
      } else if (step === 2) {
        const codeEl = $('#mc-wiz-code', modal);
        const pinEl = $('#mc-wiz-pin', modal);
        const copyCode = $('#mc-wiz-copy-code', modal);
        if (copyCode) copyCode.addEventListener('click', () => copyText(codeEl && codeEl.textContent, '配对码'));
        const copyPin = $('#mc-wiz-copy-pin', modal);
        if (copyPin) copyPin.addEventListener('click', () => copyText(pinEl && pinEl.textContent, '连接密码'));
        const refresh = $('#mc-wiz-refresh-code', modal);
        if (refresh) refresh.addEventListener('click', () => {
          refresh.disabled = true;
          wizardPost('/api/p2p/reset-code', {})
            .then(() => reloadWith('已刷新配对码与二维码（手机端需重新扫码）', false))
            .catch((e) => { refresh.disabled = false; setStatus('刷新失败：' + (e && e.message ? e.message : e), true); });
        });
        const savePin = (pwd, btn) => {
          const val = String(pwd || '').trim();
          if (!/^[!-~]{4,64}$/.test(val) || /\s/.test(val)) { setStatus('密码需为 4-64 位字母/数字/符号（不含空格）', true); return; }
          if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
          wizardPost('/api/p2p/password', { password: val })
            .then(() => reloadWith('连接密码已保存并立即生效', false))
            .catch((e) => { if (btn) { btn.disabled = false; btn.textContent = '保存密码'; } setStatus('保存失败：' + (e && e.message ? e.message : e), true); });
        };
        const pinInput = $('#mc-wiz-pin-input', modal);
        const saveBtn = $('#mc-wiz-save-pin', modal);
        if (saveBtn && pinInput) {
          saveBtn.addEventListener('click', () => savePin(pinInput.value, saveBtn));
          pinInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); savePin(pinInput.value, saveBtn); } });
        }
        const randomBtn = $('#mc-wiz-random-pin', modal);
        if (randomBtn) randomBtn.addEventListener('click', () => {
          const alphabet = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789';
          const symbols = '!@#$%^&*-_=+';
          const bytes = new Uint8Array(14);
          (window.crypto || {}).getRandomValues && window.crypto.getRandomValues(bytes);
          let pwd = '';
          for (let i = 0; i < 12; i += 1) pwd += alphabet[bytes[i] % alphabet.length];
          pwd += symbols[bytes[12] % symbols.length] + String(2 + (bytes[13] % 7));
          savePin(pwd, randomBtn);
        });
        const qrEl = $('#mc-wiz-qr', modal);
        qrRender(qrEl, p);
      } else if (step === 3) {
        const fwBtn = $('#mc-wiz-copy-fw', modal);
        if (fwBtn) {
          const portText = String(udp.port || ports.ipv4 || ports.ipv6 || '8795');
          const cmd = 'New-NetFirewallRule -DisplayName "PhotoSorter UDP ' + portText + '" -Direction Inbound -Protocol UDP -LocalPort ' + portText + ' -Action Allow';
          fwBtn.addEventListener('click', () => copyText(cmd, '防火墙放行命令（管理员 PowerShell）'));
        }
      } else if (step === 4) {
        const saveBtn = $('#mc-wiz-save-turn', modal);
        const clearBtn = $('#mc-wiz-clear-turn', modal);
        const urlsInput = $('#mc-wiz-turn-urls', modal);
        const secretInput = $('#mc-wiz-turn-secret', modal);
        if (saveBtn) saveBtn.addEventListener('click', () => {
          const urls = String(urlsInput ? urlsInput.value : '').trim();
          const secret = String(secretInput ? secretInput.value : '').trim();
          const payload = { urls };
          if (secret) payload.secret = secret;   // 留空 = 保持已保存凭据不变
          saveBtn.disabled = true;
          wizardPost('/api/p2p/turn', payload)
            .then(() => reloadWith(urls ? 'TURN 兜底已保存（对称 NAT 时 WebRTC 自动使用）' : '已清空 TURN（该层可跳过）', false))
            .catch((e) => { saveBtn.disabled = false; setStatus('保存失败：' + (e && e.message ? e.message : e), true); });
        });
        if (clearBtn) clearBtn.addEventListener('click', () => {
          wizardPost('/api/p2p/turn', { urls: '', secret: '' })
            .then(() => reloadWith('已清空 TURN 配置', false))
            .catch((e) => setStatus('清空失败：' + (e && e.message ? e.message : e), true));
        });
      } else if (step === 5) {
        const ipBtn = $('#mc-wiz-copy-ip', modal);
        if (ipBtn) ipBtn.addEventListener('click', () => copyText('ipconfig /all', '检查命令'));
      } else if (step === 6) {
        const recheck = $('#mc-wiz-recheck', modal);
        if (recheck) recheck.addEventListener('click', () => reloadWith('已重新检测 5 层配置状态', false));
        const redo = $('#mc-wiz-redo', modal);
        if (redo) redo.addEventListener('click', () => {
          st.step = 1; st.done = false;
          st.skipped = { 1: false, 2: false, 3: false, 4: false, 5: false };
          reloadWith('已回到第 1 步：按向导逐步配置，每步都可跳过', false);
        });
      }
    };

    // 渲染当前步骤正文
    if (step === 1) {
      body.innerHTML = `
        <div class="mc-wiz-step-title">第 1 步 · 信标服务器</div>
        <p class="mc-wiz-desc">默认「公共免费信令」零配置即可用（公共 MQTT 只传端到端加密信令，看不到 IP/端口/SDP，不中转照片）；也可填自建 <code>bridge_server.py</code> 地址并测试连通性。</p>
        <div class="mc-wiz-current">当前：<b>${isPublic ? '公共免费信令（端到端加密）' : '自定义信标服务器：' + esc(customUrl || '')}</b>${p.registered ? ' · 已登记' : ' · 未登记'}</div>
        <div class="mc-mode-row">
          <button class="btn small ${isPublic ? 'primary' : 'ghost'}" id="mc-wiz-public" type="button">公共免费信令（默认）</button>
          <button class="btn small ${!isPublic ? 'primary' : 'ghost'}" id="mc-wiz-custom" type="button">自定义信标服务器</button>
        </div>
        <div id="mc-wiz-custom-box" class="${isPublic && !customUrl ? 'hidden' : ''}">
          <div class="mc-custom-row"><input id="mc-wiz-bridge-url" type="url" spellcheck="false" autocomplete="off" placeholder="http://your-server:8799" value="${esc(customUrl)}"><button class="btn ghost small" id="mc-wiz-test" type="button">测试连通性</button></div>
          <div class="mc-custom-row"><button class="btn primary small" id="mc-wiz-save-custom" type="button">保存并使用自定义信标</button></div>
        </div>`;
    } else if (step === 2) {
      body.innerHTML = `
        <div class="mc-wiz-step-title">第 2 步 · 连接密码 &amp; 配对码二维码</div>
        <p class="mc-wiz-desc">配对码既是房间号也是信令加密密钥（可刷新）；连接密码支持 4-64 位字母/数字/符号，可自定义或一键随机生成。手机扫码后请勾选「记住密码 / 自动登录」。</p>
        <div class="mc-code-row"><span>配对码</span><b class="mc-code" id="mc-wiz-code">${esc(code)}</b><button class="btn ghost small" id="mc-wiz-copy-code" type="button">复制</button><button class="btn ghost small" id="mc-wiz-refresh-code" type="button">刷新配对码</button></div>
        <div class="mc-code-row"><span>连接密码</span><b class="mc-code" id="mc-wiz-pin">${esc(pin)}</b><button class="btn ghost small" id="mc-wiz-copy-pin" type="button">复制</button><button class="btn ghost small" id="mc-wiz-random-pin" type="button">随机生成</button></div>
        <div class="mc-pin-edit"><input id="mc-wiz-pin-input" type="text" maxlength="64" autocomplete="off" spellcheck="false" placeholder="自定义连接密码：字母/数字/符号，4-64 位"><button class="btn ghost small" id="mc-wiz-save-pin" type="button">保存密码</button></div>
        <div class="mc-qr-wrap"><div id="mc-wiz-qr" class="mc-qr"></div><p class="muted" style="font-size:11.5px;margin:6px 0 0">手机 App「扫码连接」扫这个二维码（只含信标模式 + 配对码，不含密码，安全）</p></div>`;
    } else if (step === 3) {
      const portText = String(udp.port || ports.ipv4 || ports.ipv6 || '—');
      body.innerHTML = `
        <div class="mc-wiz-step-title">第 3 步 · 锥型 NAT IPv4（原生加密 UDP 打洞）</div>
        <p class="mc-wiz-desc">电脑与手机各自通过 STUN 得到公网 IPv4 映射（ip:port）；锥型 NAT 下同一内网端口对外映射稳定，双方互向对方公网映射发包即可打洞直连，并对端口规律做预测提高命中率。原生隧道端到端 AES-256-GCM 加密。</p>
        <ul class="mc-wiz-list">
          <li>原生 UDP 隧道：<b>${udp.enabled ? '已启用 ✓' : '未启用'}</b></li>
          <li>本地 UDP 端口：<b>${esc(String(udp.port || '—'))}</b>（IPv4 ${esc(String(ports.ipv4 || '—'))} / IPv6 ${esc(String(ports.ipv6 || '—'))}）</li>
          <li>STUN 探测到的公网 IPv4 映射：<b>${srflx4 ? (esc(srflx4.ip + ':' + srflx4.port) + ' <span class="muted">（' + esc(srflx4.server || '') + '）</span>') : '未探测到（检查网络/STUN）'}</b></li>
          <li>公钥指纹：<code>${esc(udp.pubkey_fingerprint || '—')}</code></li>
        </ul>
        <p class="mc-wiz-desc">Windows 防火墙放行自检：首次启动如弹出「Windows 安全中心」提示，请勾选「专用网络/公用网络」并允许；也可用<b>管理员 PowerShell</b> 一键放行当前 UDP 端口：</p>
        <button class="btn ghost small" id="mc-wiz-copy-fw" type="button">复制防火墙放行命令</button>`;
    } else if (step === 4) {
      body.innerHTML = `
        <div class="mc-wiz-step-title">第 4 步 · 对称型 NAT IPv4 兜底（可选 TURN 中继）</div>
        <p class="mc-wiz-desc">对称型 NAT 下两端 IPv4 映射随目标地址变化，UDP 打洞可能失败；这时可配置 TURN 服务器做中继兜底。<b>默认留空即可跳过，不影响前 3 层；绝不硬编码任何私人服务器。</b></p>
        <div class="mc-wiz-current">当前 TURN：<b>${turn && turn.configured ? esc((turn.urls || []).join(' , ')) + (turn.has_secret ? '（已填凭据）' : '（无凭据）') : '未配置（已跳过）'}</b></div>
        <label for="mc-wiz-turn-urls">TURN 服务器地址（多个用逗号分隔，如 turn:your-turn-server:3478?transport=udp）</label>
        <input id="mc-wiz-turn-urls" type="text" autocomplete="off" spellcheck="false" placeholder="turn:your-turn-server:3478?transport=udp" value="${esc((turn && turn.urls ? turn.urls.join(',') : ''))}">
        <label for="mc-wiz-turn-secret">TURN 凭据（user:pass 静态凭据，或共享 secret 自动生成临时凭据；可留空${turn && turn.has_secret ? '，留空保持已保存凭据' : ''}）</label>
        <input id="mc-wiz-turn-secret" type="password" autocomplete="off" spellcheck="false" placeholder="user:pass 或 shared-secret（可留空）">
        <div class="mc-custom-row"><button class="btn primary small" id="mc-wiz-save-turn" type="button">保存 TURN</button><button class="btn ghost small" id="mc-wiz-clear-turn" type="button">清空并跳过</button></div>`;
    } else if (step === 5) {
      body.innerHTML = `
        <div class="mc-wiz-step-title">第 5 步 · IPv6 公网直连（最强兜底）</div>
        <p class="mc-wiz-desc">手机 5G 通常自带公网 IPv6；电脑若也有公网 IPv6，可直接 host↔host 直连，绕开所有 IPv4 NAT 限制。</p>
        ${ipv6Addrs.length
          ? `<div class="mc-wiz-current">已检测到公网 IPv6：</div><ul class="mc-wiz-list mono">${ipv6Addrs.map((a) => `<li><code>${esc(a)}</code></li>`).join('')}</ul>`
          : `<p class="mc-wiz-warn">未检测到公网 IPv6。检查建议：① 路由器/光猫开启 IPv6（推荐光猫桥接、由路由器拨号）；② 确认路由器 IPv6 防火墙未拦截入站；③ Windows 防火墙放行当前程序；④ 手机 5G 打开移动数据即可自带 IPv6。</p>`}
        <button class="btn ghost small" id="mc-wiz-copy-ip" type="button">复制检查命令（ipconfig /all）</button>`;
    } else {
      const rows = layers.map((l) => {
        const ok = !!(l.ready);
        const skippedFlag = !!st.skipped[l.id];
        const statusText = ok ? '已就绪' : (skippedFlag ? '已跳过' : '未配置');
        const detail = ok ? l.detail : (skippedFlag ? l.skipDetail : l.detail);
        return `<li class="mc-wiz-sum-item ${ok ? 'is-ready' : 'is-skipped'}">
          <span class="mc-wiz-sum-no">${l.id}</span>
          <div class="mc-wiz-sum-main"><b>${esc(l.name)}</b><span>${esc(detail || '')}</span></div>
          <span class="mc-wiz-sum-state">${statusText}</span>
        </li>`;
      }).join('');
      body.innerHTML = `
        <div class="mc-wiz-step-title">配置汇总（5 层兜底状态）</div>
        <p class="mc-wiz-desc">每多配置一层，外网就多一个兜底通道；之后随时可点【配置向导】补配或修改。</p>
        <ul class="mc-wiz-sum-list">${rows}</ul>
        <div class="mc-custom-row"><button class="btn ghost small" id="mc-wiz-recheck" type="button">重新检测状态</button><button class="btn primary small" id="mc-wiz-redo" type="button">重新配置向导</button></div>`;
    }
    bindStepEvents();

    // 底部导航
    const prevBtn = $('#mc-wiz-prev', modal);
    const skipBtn = $('#mc-wiz-skip', modal);
    const nextBtn = $('#mc-wiz-next', modal);
    if (prevBtn) {
      prevBtn.disabled = step <= 1;
      prevBtn.addEventListener('click', () => {
        st.step = Math.max(1, step === 6 ? 5 : step - 1);
        saveWizardState();
        loadConnectInfo(modal);
      });
    }
    if (skipBtn) {
      if (step === 6) skipBtn.classList.add('hidden');
      skipBtn.textContent = step === 5 ? '跳过（完成）' : '跳过';
      skipBtn.addEventListener('click', () => {
        st.skipped[step] = true;
        st.step = step >= 5 ? 6 : step + 1;
        if (st.step === 6) st.done = true;
        saveWizardState();
        loadConnectInfo(modal);
      });
    }
    if (nextBtn) {
      if (step === 6) {
        nextBtn.classList.add('hidden');
      } else {
        nextBtn.textContent = step === 5 ? '完成（查看汇总）' : '下一步';
        nextBtn.addEventListener('click', () => {
          st.skipped[step] = false;
          st.step = step >= 5 ? 6 : step + 1;
          if (st.step === 6) st.done = true;
          saveWizardState();
          loadConnectInfo(modal);
        });
      }
    }
    host.querySelectorAll('.mc-wiz-dot').forEach((dot) => {
      dot.addEventListener('click', () => {
        const n = Number(dot.dataset.wizStep) || 1;
        st.step = Math.max(1, Math.min(6, n));
        if (st.step === 6) st.done = true;
        saveWizardState();
        loadConnectInfo(modal);
      });
    });
  }

  async function loadConnectInfo(modal) {
    const body = $('#mobile-connect-body', modal);
    try {
      const res = await window.fetch('/api/lan/info', { cache: 'no-store' });
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (!res.ok || !data || data.ok === false) {
        throw new Error((data && data.error) || `HTTP ${res.status}`);
      }
      renderConnectInfo(modal, data);
    } catch (err) {
      body.innerHTML = `<p class="form-error">读取连接信息失败：${esc(err && err.message ? err.message : err)}</p>`;
    }
  }

  function openConnectModal() {
    const modal = ensureConnectModal();
    modal.classList.remove('hidden');
    loadConnectInfo(modal);
  }

  function ensureConnectEntry() {
    if ($('#btn-mobile-connect')) return;
    const pill = $('.actions-pill');
    if (!pill) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'btn-mobile-connect';
    btn.className = 'pill-btn';
    btn.textContent = '手机连接';
    btn.title = '手机连接（局域网直连地址 / 连接密码 / 配对码）';
    const settings = $('#btn-settings', pill);
    if (settings) pill.insertBefore(btn, settings);
    else pill.appendChild(btn);
    btn.addEventListener('click', openConnectModal);
  }

  // --------------------------------------------------------------- /connect 配对引导页
  function initConnectPage() {
    const bridgeInput = $('#connect-bridge');
    const codeInput = $('#connect-code');
    const submitBtn = $('#connect-submit');
    const statusEl = $('#connect-status');
    const listEl = $('#connect-candidates');
    const directCard = $('.connect-direct');
    const directLink = $('#connect-direct-link');
    const p2pCard = $('#connect-p2p-card');
    const p2pPinInput = $('#connect-pin');
    const p2pSubmitBtn = $('#connect-p2p-submit');
    const p2pStatusEl = $('#connect-p2p-status');
    if (!bridgeInput || !codeInput || !submitBtn) return;

    const showP2P = (note) => {
      if (p2pCard) p2pCard.classList.remove('hidden');
      if (p2pStatusEl && note) {
        p2pStatusEl.textContent = note;
        p2pStatusEl.classList.remove('is-ok');
        p2pStatusEl.classList.add('is-error');
      }
      if (p2pPinInput) setTimeout(() => { try { p2pPinInput.focus(); } catch (_) {} }, 0);
    };

    if (p2pSubmitBtn) {
      p2pSubmitBtn.addEventListener('click', async () => {
        const bridge = String(bridgeInput.value || '').trim().replace(/\/+$/, '');
        const code = String(codeInput.value || '').trim().toUpperCase();
        const pin = String(p2pPinInput ? p2pPinInput.value : '').trim().slice(0, 64);
        const setP2P = (text, cls) => {
          if (!p2pStatusEl) return;
          p2pStatusEl.textContent = text;
          p2pStatusEl.classList.remove('is-error', 'is-ok');
          if (cls) p2pStatusEl.classList.add(cls);
        };
        if (!window.P2PClient) { setP2P('当前页面没有加载 WebRTC 客户端脚本', 'is-error'); return; }
        if (!bridge || !code) { setP2P('请先填写桥接服务地址和配对码', 'is-error'); return; }
        if (!/^[\x21-\x7e]{4,64}$/.test(pin)) { setP2P('请输入连接密码（4-64 位字母/数字/符号，不含空格）', 'is-error'); return; }
        p2pSubmitBtn.disabled = true;
        setP2P('正在通过搭桥服务器交换 SDP/ICE，建立 WebRTC P2P 只读通道…');
        try {
          const inst = window.P2PClient.create({
            bridgeUrl: bridge, code, pin, forceP2P: true, allowDirect: false,
            readonly: true, mediaProxy: false, setCurrent: false,
          });
          const res = await inst.connect({ pin });
          if (!res || res.mode !== 'p2p') throw new Error('未能建立 P2P 通道');
          let appStatus = 0;
          try {
            const head = await nativeFetch(`${bridge}/app`, { cache: 'no-store', credentials: 'omit' });
            appStatus = head.status;
          } catch (_) { appStatus = 0; }
          if (appStatus === 200) {
            if (window.P2PClient && window.P2PClient.storePin) {
              window.P2PClient.storePin(bridge, code, pin);
            }
            setP2P('已通过 WebRTC P2P 连通，正在打开只读图库…', 'is-ok');
            // 连接密码放 URL fragment：不会随 HTTP 请求/Referer 上送服务端，落地 /app 读取后立即清除
            window.location.href = `${bridge}/app?p2p=1&readonly=1&bridge=${encodeURIComponent(bridge)}`
              + `&code=${encodeURIComponent(code)}#pin=${encodeURIComponent(pin)}`;
            return;
          }
          setP2P('已通过 WebRTC P2P 连通（只读）。当前桥接服务未部署网页资源，请使用手机 App 或切回同一 Wi-Fi 直连。', 'is-ok');
          try { inst.close(); } catch (_) {}
        } catch (err) {
          const msg = (err && err.authFailed)
            ? (err.message || '连接密码不正确')
            : ('P2P 连接失败：' + (err && err.message ? err.message : String(err)));
          setP2P(msg, 'is-error');
        } finally {
          p2pSubmitBtn.disabled = false;
        }
      });
    }
    if (window.PS_BRIDGE_DEFAULT) {
      bridgeInput.value = String(window.PS_BRIDGE_DEFAULT).replace(/\/+$/, '');
      if (directCard) directCard.classList.add('hidden');
    } else {
      if (directLink) directLink.href = './?mobile=1';
      const saved = storageGet(BRIDGE_KEY);
      if (saved) bridgeInput.value = saved;
    }
    const queryBridge = query.get('bridge');
    if (queryBridge) bridgeInput.value = queryBridge.replace(/\/+$/, '');
    const queryCode = query.get('code');
    if (queryCode) codeInput.value = queryCode.trim();

    const setStatus = (text, cls = '') => {
      statusEl.textContent = text;
      statusEl.classList.remove('is-error', 'is-ok');
      if (cls) statusEl.classList.add(cls);
    };

    const renderCandidate = (url, state, note) => {
      const row = document.createElement('div');
      row.className = 'connect-candidate' + (state ? ' is-' + state : '');
      row.dataset.url = url;
      row.innerHTML = `<span class="cc-kind">${esc(kindLabel(candidateKind(url)))}</span>`
        + `<span class="cc-url">${esc(url)}</span>`
        + `<span class="cc-state">${esc(note || '待探测')}</span>`;
      listEl.appendChild(row);
      return row;
    };

    let busy = false;
    async function resolveAndConnect() {
      if (busy) return;
      const bridge = String(bridgeInput.value || '').trim().replace(/\/+$/, '');
      const code = String(codeInput.value || '').trim();
      if (!bridge) {
        setStatus('请填写桥接服务地址（或直接使用下方「直接打开图库」）', 'is-error');
        return;
      }
      if (!code) {
        setStatus('请输入配对码', 'is-error');
        return;
      }
      busy = true;
      submitBtn.disabled = true;
      listEl.innerHTML = '';
      setStatus('正在通过桥接服务查找电脑直连地址…');
      storageSet(BRIDGE_KEY, bridge);
      let data = null;
      try {
        const res = await nativeFetch(`${bridge}/bridge/resolve?code=${encodeURIComponent(code)}`, {
          cache: 'no-store',
          credentials: 'omit',
        });
        try { data = await res.json(); } catch (_) { data = null; }
        if (!res.ok || !data || data.ok === false) {
          const msg = res.status === 404
            ? '配对码不存在或已过期（配对码默认 15 分钟内有效，请在电脑端重新生成）'
            : (res.status === 429 ? '尝试过于频繁，请稍后再试'
              : ((data && data.error) || `桥接服务返回 HTTP ${res.status}`));
          setStatus(msg, 'is-error');
          busy = false;
          submitBtn.disabled = false;
          return;
        }
      } catch (e) {
        setStatus('连不上桥接服务：' + (e && e.message ? e.message : String(e)) + '（检查地址与网络）', 'is-error');
        busy = false;
        submitBtn.disabled = false;
        return;
      }
      const rawCandidates = Array.isArray(data.candidates) ? data.candidates : [];
      const ranked = rankCandidates(rawCandidates);
      if (!ranked.length) {
        setStatus('配对码对应的候选地址为空，请在电脑端重新登记。', 'is-error');
        busy = false;
        submitBtn.disabled = false;
        return;
      }
      const rows = ranked.map((item) => ({ item, url: candidateUrl(item), row: renderCandidate(candidateUrl(item), '', '待探测') }));
      setStatus(`正在并发探测 ${rows.length} 个候选地址（局域网 IPv4 → 全局 IPv6）…`);
      const flags = await Promise.all(rows.map((entry) => {
        const stateEl = entry.row.querySelector('.cc-state');
        if (stateEl) stateEl.textContent = '探测中…';
        return probeCandidate(entry.url, 1500);
      }));
      let best = -1;
      rows.forEach((entry, idx) => {
        const stateEl = entry.row.querySelector('.cc-state');
        entry.row.classList.remove('is-ok', 'is-fail');
        if (flags[idx]) {
          entry.row.classList.add('is-ok');
          if (stateEl) stateEl.textContent = '可达';
          if (best < 0) best = idx;
        } else {
          entry.row.classList.add('is-fail');
          if (stateEl) stateEl.textContent = '不可达';
        }
      });
      if (best >= 0) {
        setStatus(`已连上电脑直连地址（${kindLabel(candidateKind(rows[best].item))}），正在跳转…`, 'is-ok');
        window.location.href = withMobileParam(rows[best].url);
        return;
      }
      setStatus('当前网络可能无公网 IPv6 或处于对称 NAT，待后续 WebRTC P2P 阶段支持，或请切回同一局域网 Wi-Fi；也可直接使用下方 WebRTC P2P 只读连接', 'is-error');
      showP2P('局域网 / IPv6 直连不可达：请输入电脑端显示的连接密码，通过 WebRTC P2P 只读接入。');
      busy = false;
      submitBtn.disabled = false;
    }

    submitBtn.addEventListener('click', resolveAndConnect);
    codeInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); resolveAndConnect(); } });
    bridgeInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); resolveAndConnect(); } });
    window.PSConnect = {
      rankCandidates,
      candidateKind,
      candidateUrl,
      probeCandidate,
      resolveAndConnect,
      withMobileParam,
    };
    if (bridgeInput.value && codeInput.value) {
      setTimeout(resolveAndConnect, 30);
    }
  }

  // --------------------------------------------------------------- 启动
  function installAndroidBackHandler() {
    window.__psHandleAndroidBack = function handleAndroidBack() {
      const visible = (sel) => {
        const el = document.querySelector(sel);
        return !!el && !el.classList.contains('hidden');
      };
      const click = (sel) => {
        const el = document.querySelector(sel);
        if (el) { try { el.click(); } catch (_) {} return true; }
        return false;
      };
      if (visible('#preview-modal')) {
        const ps = window.photoSorter;
        if (ps && typeof ps.previewClose === 'function') { try { ps.previewClose(); return true; } catch (_) {} }
        return click('#preview-close');
      }
      if (visible('#modal')) return click('#modal-cancel');
      if (visible('#prompt-modal')) return click('#prompt-cancel');
      if (visible('#choice-modal')) return click('#choice-cancel');
      if (visible('#classify-modal')) return click('#classify-cancel');
      if (visible('#feed-modal')) return click('#feed-close');
      if (visible('#hotkey-modal')) return click('#hotkey-cancel');
      if (visible('#mobile-classify-sheet')) { closeMobileSheet(); return true; }
      const ps = window.photoSorter;
      const view = ps && ps.view;
      if (view === 'browse') return click('#browse-back');
      if (view === 'timeline') return click('#timeline-back');
      if (view === 'unclassified') return click('#unclassified-back');
      if (view === 'favorites') return click('#favorites-back');
      if (view === 'trash') return click('#trash-back');
      if (view === 'sort') return click('#sort-back');
      return false;
    };
  }

  // 手机端菜单栏常驻入口：扫码连接 / 切换电脑（APK 回 entry 管理档案与扫码；移动网页打开电脑「手机连接」）
  function ensureSwitchMachineButton() {
    if ($('#btn-mobile-switch')) return;
    if (!mobileOn && !window.PhotoSorterAndroid && !isReadonlyMode()) return;
    const btn = document.createElement('button');
    btn.id = 'btn-mobile-switch';
    btn.type = 'button';
    btn.className = 'mobile-switch-btn';
    btn.textContent = '📷 扫码 / 切换电脑';
    btn.title = '重新扫码或切换到另一台电脑（多设备管理 / 自动登录）';
    btn.addEventListener('click', () => {
      try {
        if (window.PhotoSorterAndroid && /\/assets\/index\.html$/.test(location.pathname)) {
          location.href = 'entry.html?reason=switch';
          return;
        }
      } catch (_) {}
      openConnectModal();
    });
    document.body.appendChild(btn);
  }

  function isApkPage() {
    try {
      if (String(location.origin || '') === 'https://appassets.androidplatform.net') return true;
      if (window.PhotoSorterAndroid && /\/assets\/index\.html$/.test(location.pathname)) return true;
      if (window.PhotoSorterAndroid && typeof window.PhotoSorterAndroid.nativeTunnelClose === 'function'
          && /\.html$/.test(location.pathname) === false) return true;
    } catch (_) {}
    return !!(window.PhotoSorterAndroid && /\/assets\//.test(location.pathname));
  }

  // 退出连接：断开通道 + 清本次会话临时态 + 带一次性 manual=1 回入口页/连接页，防自动登录回弹
  function performMobileLogout() {
    try { const old = $('#mobile-conn-sheet'); if (old) old.remove(); } catch (_) {}
    if (window.P2PClient && typeof window.P2PClient.logout === 'function') {
      try { return window.P2PClient.logout(); } catch (_) {}
    }
    try {
      sessionStorage.setItem('ps_manual_logout', '1');
      sessionStorage.removeItem('ps_lan_token');
    } catch (_) {}
    try { localStorage.removeItem('ps_lan_token'); } catch (_) {}
    try {
      const nb = window.PhotoSorterAndroid;
      if (nb && typeof nb.nativeTunnelClose === 'function') nb.nativeTunnelClose();
      if (nb && typeof nb.setPref === 'function') nb.setPref('ps_lan_token', '');
    } catch (_) {}
    const target = isApkPage() ? 'entry.html?manual=1' : '/connect?manual=1';
    try { location.replace(target); } catch (_) { location.href = target; }
    return { ok: true, target };
  }
  window.__psMobileLogout = performMobileLogout;

  function openMobileConnectionSheet() {
    const old = $('#mobile-conn-sheet');
    if (old) old.remove();
    let info = null;
    try {
      if (window.P2PClient && typeof window.P2PClient.connectionInfo === 'function') {
        info = window.P2PClient.connectionInfo();
      }
    } catch (_) {}
    const text = (info && info.text) || (isApkPage() ? '已连接电脑图库' : '已连接');
    const el = document.createElement('div');
    el.id = 'mobile-conn-sheet';
    el.className = 'mobile-sheet-overlay';
    el.innerHTML = `
      <div class="mobile-sheet" role="dialog" aria-modal="true" aria-label="连接状态">
        <h3>连接状态</h3>
        <p class="mc-conn-status" id="mobile-conn-sheet-status">${esc(text)}</p>
        <p class="mc-conn-hint">退出后会断开当前通道并回到${isApkPage() ? '设备列表页' : '连接页'}；已保存的电脑档案、名称与记住的密码不会被删除，本次也不会自动登录回弹。</p>
        <div class="mc-sheet-actions">
          <button type="button" class="btn ghost" id="mobile-conn-switch">📷 扫码 / 切换电脑</button>
          <button type="button" class="btn" id="mobile-conn-logout">⏏ 退出连接</button>
          <button type="button" class="btn primary" id="mobile-conn-close">继续浏览</button>
        </div>
      </div>`;
    document.body.appendChild(el);
    el.addEventListener('click', (e) => { if (e.target === el) el.remove(); });
    $('#mobile-conn-close', el).addEventListener('click', () => el.remove());
    $('#mobile-conn-logout', el).addEventListener('click', () => performMobileLogout());
    $('#mobile-conn-switch', el).addEventListener('click', () => {
      el.remove();
      try {
        if (isApkPage()) { location.href = 'entry.html?reason=switch'; return; }
      } catch (_) {}
      openConnectModal();
    });
  }

  function isPhoneViewport() {
    try {
      if (window.matchMedia && window.matchMedia('(max-width: 767px)').matches) return true;
    } catch (_) {}
    return Number(window.innerWidth || 0) > 0 && Number(window.innerWidth) <= 767;
  }

  function isMobileLogoutContext() {
    return !!(mobileOn || window.PhotoSorterAndroid || isApkPage() || isPhoneViewport());
  }

  function ensureMobileLogoutButton() {
    if ($('#btn-mobile-logout')) return;
    if (!isMobileLogoutContext()) return;
    const btn = document.createElement('button');
    btn.id = 'btn-mobile-logout';
    btn.type = 'button';
    btn.className = 'mobile-logout-btn';
    btn.textContent = '⏏ 退出连接';
    btn.title = '断开当前连接并回到设备列表/连接页（保留已保存的电脑档案与记住的密码，本次不自动登录）';
    btn.addEventListener('click', () => performMobileLogout());
    document.body.appendChild(btn);
  }

  function ensureConnectionSheetEntry() {
    // 仅手机视口 / APK 才把顶部状态与徽标变成「连接状态」弹窗入口；桌面只读页保持徽标 pointer-events:none 不拦截按钮
    if (!isMobileLogoutContext()) return;
    const bind = (el) => {
      if (!el || el.dataset.connSheetBound === '1') return;
      el.dataset.connSheetBound = '1';
      el.style.cursor = 'pointer';
      el.style.pointerEvents = 'auto';
      el.title = '查看连接状态 / 退出连接';
      el.addEventListener('click', (e) => {
        try { e.preventDefault(); e.stopPropagation(); } catch (_) {}
        openMobileConnectionSheet();
      });
    };
    // 只绑定顶部状态条 #heartbeat：p2p-readonly-badge 居中悬浮且 pointer-events:none，
    // 保持穿透以免遮挡预览关闭按钮；退出连接另有右上角固定按钮与状态弹窗内按钮。
    bind($('#heartbeat'));
  }

  function initAppMobile() {
    ensureConnectEntry();
    ensureSwitchMachineButton();
    ensureMobileLogoutButton();
    ensureConnectionSheetEntry();
    setInterval(ensureConnectionSheetEntry, 500);
    ensureActionBar();
    ensurePreviewDownloadButton();
    ensurePinOverlay();
    if (isReadonlyMode()) ensureGridToolbar();
    installAndroidBackHandler();
    installSwipe($('#preview-modal .preview-stage'), handleSwipe);
    installSwipe($('#sort-stage'), handleSwipe);
    applyMobileMode();
    window.addEventListener('resize', applyMobileMode);
    try {
      window.matchMedia('(max-width: 767px)').addEventListener('change', applyMobileMode);
    } catch (_) { /* 老浏览器忽略 */ }
    setInterval(updateActionBar, 250);
    setInterval(updateGridToolbar, 250);
    updateGridToolbar();
    window.PSMobile = {
      version: 1,
      isMobile: () => mobileOn,
      isReadonly: () => isReadonlyMode(),
      showPinOverlay,
      hidePinOverlay,
      openConnectModal,
      openMobileConnectionSheet,
      logout: performMobileLogout,
      updateActionBar,
      updateGridToolbar,
      downloadPhoto: downloadPhotoItem,
      downloadCurrentPreview,
      downloadSelectedPhotos,
      rankCandidates,
      candidateKind,
    };
  }

  if (document.body) {
    if (isConnectPage) initConnectPage();
    else initAppMobile();
  } else {
    document.addEventListener('DOMContentLoaded', () => {
      if (isConnectPage) initConnectPage();
      else initAppMobile();
    });
  }
})();
