/* =============================================================================
 * 照片筛选器 · 前端（主画布「我的图库」+ 大图分拣页 + 连续缩略图胶片条）
 *
 * 只做四件事：把服务端 JSON 画出来、把左键/右键/多选翻译成 API 调用、
 * 维护数量不限的快捷键槽位与胶片条（只在「开始分类」分拣页出现）、维持页面心跳。
 * 所有文件名/分类名都经 esc() 转义后再进 innerHTML，防止文件名里的 < > & 变成 HTML。
 * ========================================================================== */
(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const SORT_EMPTY = {
    unclassified: ['没有未分类照片了', '投喂图库或把新照片/视频丢进图库，点「重新扫描」就能扫出来。'],
    category: ['这个分类还是空的', '回「我的图库」先进「未分类」，用顶部「分类」或右键把照片/视频放进来。'],
    dir: ['这个文件夹还没有照片', '点左上角「← 返回」回到文件夹列表；也可以去「未分类」挑照片/视频，或从顶栏「投喂图库」加进来。'],
    timeline: ['这个图库里还没有照片或视频', '支持图片 .jpg / .jpeg / .png / .webp / .gif / .bmp；视频 .mp4 / .mov / .mkv / .avi / .webm / .m4v。'],
    favorites: ['收藏夹里还没有照片', '在时间/未分类/分类视图选中照片/视频点「收藏」（复制），或在大图分拣页按 F。'],
  };

  const ICONS = {
    clock: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2a10 10 0 1 0 10 10A10 10 0 0 0 12 2Zm1 10.6 3.9 2.3-1 1.7-4.9-2.9V6h2Z"/></svg>',
    sort: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h7v7H4V5Zm9 0h7v7h-7V5ZM4 14h7v5H4v-5Zm9 0h7v5h-7v-5Z"/></svg>',
    folder: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 6.5A1.5 1.5 0 0 1 4.5 5H9l2 2h8.5A1.5 1.5 0 0 1 21 8.5v9A1.5 1.5 0 0 1 19.5 19h-15A1.5 1.5 0 0 1 3 17.5v-11Z"/></svg>',
    star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1-5.4-2.9-5.4 2.9 1-6.1-4.4-4.3 6.1-.9L12 3Z"/></svg>',
    trash: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 4h6l1 2h4v2H4V6h4l1-2Zm-3 5h12l-1 11a1 1 0 0 1-1 .9H8a1 1 0 0 1-1-.9L6 9Zm4 2v8h2v-8h-2Zm4 0v8h2v-8h-2Z"/></svg>',
  };

  const S = {
    view: 'empty',
    state: null,
    multi: false,
    selection: new Set(),
    anchorKey: '',
    cards: {},
    browse: null,
    timeline: null,
    unclassified: null,
    favorites: null,
    preview: null,
    sort: null,
    trash: null,
    classifyMode: 'move',
    targetsCache: null,
    targetsCacheAt: 0,
    warningsShown: new Set(),
    mediaFilter: 'all',
  };

  // --------------------------------------------------------------- 小工具
  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

  const pad2 = (n) => String(n).padStart(2, '0');
  const fmtDate = (ts) => {
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return '';
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  };
  const fmtSize = (n) => {
    n = Number(n) || 0;
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`;
    return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`;
  };

  const UNCLASSIFIED = '未分类';
  const RESERVED_BARE = new Set([
    'A', 'D', 'F',
    'ARROWLEFT', 'ARROWRIGHT', 'ARROWUP', 'ARROWDOWN',
    'DELETE', 'BACKSPACE', 'ESCAPE', 'ENTER', 'SPACE', 'TAB',
    'HOME', 'END', 'PAGEUP', 'PAGEDOWN',
  ]);
  const NAMED_KEYS = new Map([
    ['ArrowLeft', 'ArrowLeft'], ['ArrowRight', 'ArrowRight'],
    ['ArrowUp', 'ArrowUp'], ['ArrowDown', 'ArrowDown'],
    ['Delete', 'Delete'], ['Backspace', 'Backspace'], ['Escape', 'Escape'],
    ['Enter', 'Enter'], [' ', 'Space'], ['Tab', 'Tab'],
    ['Home', 'Home'], ['End', 'End'], ['PageUp', 'PageUp'], ['PageDown', 'PageDown'],
    ['Insert', 'Insert'],
  ]);

  function keyNameFromEvent(e) {
    const code = e.code || '';
    let m = /^Key([A-Z])$/.exec(code);
    if (m) return m[1];
    m = /^Digit([0-9])$/.exec(code);
    if (m) return m[1];
    m = /^F([1-9]|1[0-9]|2[0-4])$/.exec(code);
    if (m) return 'F' + m[1];
    if (NAMED_KEYS.has(e.key)) return NAMED_KEYS.get(e.key);
    if (e.key && e.key.length === 1) return e.key.toUpperCase();
    return e.key || '';
  }

  // 把键盘事件翻译成和后端一致的规范串：Ctrl+1 / Shift+A / Q / 1
  function hotkeyFromEvent(e) {
    const mods = [];
    if (e.ctrlKey) mods.push('Ctrl');
    if (e.altKey) mods.push('Alt');
    if (e.shiftKey) mods.push('Shift');
    const key = keyNameFromEvent(e);
    if (!mods.length && RESERVED_BARE.has(String(key).toUpperCase())) {
      return { hotkey: '', reserved: key };
    }
    const ok = /^[A-Z0-9]$/.test(key) || /^F([1-9]|1[0-9]|2[0-4])$/.test(key)
      || ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Delete', 'Backspace',
        'Escape', 'Enter', 'Space', 'Tab', 'Home', 'End', 'PageUp', 'PageDown',
        'Insert'].includes(key);
    if (!ok) return { hotkey: '', invalid: key || '未知键' };
    return { hotkey: mods.concat([key]).join('+') };
  }

  // 图库（分类/子图库）与快捷键已彻底解耦：enabled 的图库即使没绑快捷键也要正常显示/浏览，
  // 只有「分拣页快捷键栏」和「按快捷键归类」才需要 c.hotkey。
  const enabledCategories = () => ((S.state && S.state.counts && S.state.counts.categories) || [])
    .filter((c) => c.enabled);
  const hotkeySlots = () => enabledCategories().filter((c) => !!String(c.hotkey || '').trim());
  const topCategories = () => enabledCategories()
    .filter((c) => c.is_top !== false && !String(c.folder || '').includes('/'));

  function matchHotkey(e) {
    const result = hotkeyFromEvent(e);
    if (!result.hotkey) return null;
    const low = result.hotkey.toLowerCase();
    return hotkeySlots().find((c) => String(c.hotkey || '').toLowerCase() === low) || null;
  }

  // --------------------------------------------------------------- API
  async function api(method, path, opts = {}) {
    const { params, body } = opts;
    let url = path;
    if (params) {
      const qs = new URLSearchParams();
      Object.entries(params).forEach(([k, v]) => {
        if (v !== undefined && v !== null && v !== '') qs.set(k, v);
      });
      const s = qs.toString();
      if (s) url += '?' + s;
    }
    const headers = { 'Cache-Control': 'no-store' };
    if (method !== 'GET') headers['X-PhotoSorter'] = '1';
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const res = await fetch(url, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: 'no-store',
    });
    let data = null;
    try { data = await res.json(); } catch (_) { /* 非 JSON */ }
    if (res.status === 401 && typeof window.__psAuthRequired === 'function') {
      try { window.__psAuthRequired(path); } catch (_) { /* 解锁弹层由 mobile.js 接管 */ }
    }
    if (!res.ok || (data && data.ok === false)) {
      const msg = (data && data.error) || `请求失败（HTTP ${res.status}）`;
      const err = new Error(msg);
      err.status = res.status;
      err.data = data || {};       // 409 删除分类时会带 count/dirs，供选择弹窗使用
      throw err;
    }
    return data || {};
  }
  const GET = (p, params) => api('GET', p, { params });
  const POST = (p, body) => api('POST', p, { body: body === undefined ? {} : body });

  const thumbUrl = (photo, w = 320) => `/api/thumb?id=${encodeURIComponent(photo.id)}&w=${w}`;
  const fileUrl = (photo) => `/api/file?id=${encodeURIComponent(photo.id)}`;

  // --------------------------------------------------------------- 媒体类型 / 播放器释放
  const VIDEO_EXT_RE = /\.(mp4|mov|mkv|avi|webm|m4v)$/i;
  const MEDIA_LABELS = { all: '全部', image: '仅图片', video: '仅视频' };
  const isVideo = (photo) => !!photo && (photo.media_type === 'video'
    || VIDEO_EXT_RE.test(String(photo.name || photo.rel || '')));
  const mediaLabel = (value = S.mediaFilter) => MEDIA_LABELS[value] || '全部';
  const photoMatchesFilter = (photo, value = S.mediaFilter) => {
    if (!value || value === 'all') return true;
    return (isVideo(photo) ? 'video' : 'image') === value;
  };

  // Win11 防文件锁死：离开/切换/移动/删除视频前，必须先 pause()、移除 src 并 load()，
  // 再给浏览器一小段释放句柄的时间；服务端还有 WinError 32 短重试兜底。
  function blurIfActive(el) {
    if (el && document.activeElement === el) {
      try { el.blur(); } catch (_) { /* 元素已销毁 */ }
    }
  }
  function releaseMediaEl(el) {
    if (!el) return false;
    blurIfActive(el);
    const had = !!(el.getAttribute('src') || el.getAttribute('poster') || el.currentSrc);
    try { el.pause(); } catch (_) { /* 没在播放 */ }
    try {
      while (el.firstChild) el.removeChild(el.firstChild);
      el.removeAttribute('src');
      el.removeAttribute('poster');
      el.load();
    } catch (_) { /* 元素已销毁 */ }
    return had;
  }
  const waitMediaRelease = (ms = 90) => new Promise((resolve) => setTimeout(resolve, ms));
  async function releaseMediaFor(el, dwell = 90) {
    const had = releaseMediaEl(el);
    if (had && dwell > 0) await waitMediaRelease(dwell);
    return had;
  }
  async function releasePreviewVideo() {
    const vid = $('#preview-video');
    blurIfActive(vid);
    if (S.preview) S.preview.videoId = '';
    return releaseMediaFor(vid, 100);
  }
  async function releaseSortVideo() {
    const vid = $('#sort-video');
    blurIfActive(vid);
    if (S.sort) S.sort.videoId = '';
    return releaseMediaFor(vid, 100);
  }

  // --------------------------------------------------------------- Toast / 弹窗
  function toast(msg, kind = '') {
    const el = document.createElement('div');
    el.className = 'toast' + (kind ? ' ' + kind : '');
    el.textContent = String(msg || '');
    $('#toast-wrap').appendChild(el);
    setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .25s'; }, 2800);
    setTimeout(() => el.remove(), 3300);
  }

  // 弹窗遮罩关闭：要求 mousedown 与 click 都发生在遮罩自身，防止双击穿透/拖选划出弹窗误关。
  let modalDownTarget = null;
  function bindBackdropDismiss(backdrop, closeFn) {
    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop && modalDownTarget === backdrop) {
        modalDownTarget = null;
        closeFn();
      }
    });
  }

  let confirmResolve = null;
  function confirmDialog(title, text, okLabel = '确定') {
    $('#modal-title').textContent = title;
    $('#modal-text').textContent = text;
    $('#modal-ok').textContent = okLabel;
    $('#modal').classList.remove('hidden');
    return new Promise((resolve) => { confirmResolve = resolve; });
  }
  function closeConfirm(result) {
    $('#modal').classList.add('hidden');
    if (confirmResolve) { confirmResolve(result); confirmResolve = null; }
  }

  let promptState = null;
  function promptDialog({ title, label, value = '', okLabel = '确定', onSubmit }) {
    return new Promise((resolve) => {
      promptState = { resolve, onSubmit, busy: false };
      $('#prompt-title').textContent = title;
      $('#prompt-label').textContent = label || '';
      $('#prompt-input').value = value;
      $('#prompt-error').textContent = '';
      $('#prompt-ok').textContent = okLabel;
      $('#prompt-ok').disabled = false;
      $('#prompt-modal').classList.remove('hidden');
      setTimeout(() => { const el = $('#prompt-input'); el.focus(); el.select(); }, 0);
    });
  }
  function closePromptEl() {
    $('#prompt-modal').classList.add('hidden');
    $('#prompt-error').textContent = '';
  }
  async function submitPrompt() {
    if (!promptState || promptState.busy) return;
    const value = $('#prompt-input').value;
    promptState.busy = true;
    $('#prompt-ok').disabled = true;
    try {
      const result = await promptState.onSubmit(value);
      const st = promptState;
      promptState = null;
      closePromptEl();
      st.resolve(result);
    } catch (e) {
      $('#prompt-error').textContent = e.message || String(e);
      promptState.busy = false;
      $('#prompt-ok').disabled = false;
    }
  }
  function cancelPrompt() {
    if (!promptState) return;
    const st = promptState;
    promptState = null;
    closePromptEl();
    st.resolve(null);
  }

  // 二选一弹窗：删除非空分类时让用户选「移回未分类 / 移入回收站」
  let choiceResolve = null;
  function choiceDialog({ title, text, aLabel, bLabel }) {
    $('#choice-title').textContent = title;
    $('#choice-text').textContent = text;
    $('#choice-a').textContent = aLabel;
    $('#choice-b').textContent = bLabel;
    $('#choice-modal').classList.remove('hidden');
    return new Promise((resolve) => { choiceResolve = resolve; });
  }
  function closeChoice(value) {
    $('#choice-modal').classList.add('hidden');
    if (choiceResolve) { choiceResolve(value); choiceResolve = null; }
  }

  // 分类卡片右键菜单
  let ctxCat = null;
  function openCardMenu(cat, x, y) {
    ctxCat = cat;
    const menu = $('#ctx-menu');
    menu.classList.remove('hidden');
    const rect = menu.getBoundingClientRect();
    const left = Math.max(8, Math.min(x, window.innerWidth - rect.width - 8));
    const top = Math.max(8, Math.min(y, window.innerHeight - rect.height - 8));
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;
    const first = menu.querySelector('button');
    if (first) first.focus();
  }
  function closeCardMenu() {
    $('#ctx-menu').classList.add('hidden');
    ctxCat = null;
  }

  // --------------------------------------------------------------- 状态
  function applyState(st) {
    if (!st) return;
    S.state = st;
    $('#app-version').textContent = 'v' + (st.version || '1.3.0');
    const input = $('#library-path');
    if (document.activeElement !== input) input.value = st.root || '';
    $('#hotkey-lib-path').textContent = st.root || '未选择';
    (st.warnings || []).forEach((w) => {
      if (S.warningsShown.has(w)) return;
      S.warningsShown.add(w);
      toast(w, 'error');
    });
    if (S.view === 'cards') renderCards();
    if (S.view === 'sort') renderHotkeys();
    if (S.view === 'unclassified') renderUnclassified();
    if (S.view === 'favorites') renderFavorites();
    if (S.view === 'trash') syncRetentionControls(st.settings.retention_days);
  }

  async function refreshState() {
    try { applyState(await GET('/api/state')); } catch (e) { toast(e.message, 'error'); }
  }

  function isMobileBridgeContext() {
    try {
      if (document.documentElement.classList.contains('ps-readonly')) return true;
      if (window.P2PClient && window.P2PClient.current) return true;
      if (window.P2PClient && typeof window.P2PClient.isReadonly === 'function'
          && window.P2PClient.isReadonly()) return true;
      const q = new URLSearchParams(location.search);
      if (q.get('p2p') === '1' || q.get('readonly') === '1') return true;
      if (q.get('bridge') && q.get('code')) return true;
      if (String(location.origin || '') === 'https://appassets.androidplatform.net') return true;
    } catch (_) {}
    return false;
  }

  function isMobileUiContext() {
    try {
      if (new URLSearchParams(location.search).get('mobile') === '1') return true;
      if (window.matchMedia && window.matchMedia('(max-width: 767px)').matches) return true;
    } catch (_) {}
    return false;
  }

  function directLinkLabel() {
    try {
      const host = String(location.hostname || '').replace(/^\[|\]$/g, '');
      return host.includes(':') ? 'IPv6 直连' : '局域网直连';
    } catch (_) { return '局域网直连'; }
  }

  function mobileBridgeStatus() {
    try {
      if (window.P2PClient && typeof window.P2PClient.connectionInfo === 'function') {
        return window.P2PClient.connectionInfo();
      }
    } catch (_) {}
    return { mode: 'bad', text: '正在连接电脑…' };
  }

  // 手机桥接态：连接就绪（或断网后自动重连成功）时把 /api/state 拉起来/刷新一次
  let bridgeReady = false;
  let bridgeLost = false;
  let bridgeSyncBusy = false;

  async function syncMobileBridgeState() {
    let info = null;
    try {
      info = window.P2PClient && window.P2PClient.connectionInfo
        ? window.P2PClient.connectionInfo() : null;
    } catch (_) {}
    const ready = !!(info && (info.state === 'direct' || info.state === 'p2p'
      || info.state === 'native'));
    if (!ready) {
      if (bridgeReady) bridgeLost = true;
      bridgeReady = false;
      return;
    }
    if (bridgeReady || bridgeSyncBusy) return;
    bridgeReady = true;
    if (S.state && !bridgeLost) return;      // 初次连接时 boot() 自己会拉
    bridgeLost = false;
    bridgeSyncBusy = true;
    try {
      applyState(await GET('/api/state'));
      if (S.state && S.state.root) await showCards();
      else showEmpty();
    } catch (_) {
      bridgeLost = true;
      bridgeReady = false;
    } finally {
      bridgeSyncBusy = false;
    }
  }

  function setHeartbeat(mode, text) {
    const box = $('#heartbeat');
    if (!box) return;
    // 手机 / APK / P2P 模式下没有「本地服务」这个概念：显示真实连接状态（局域网直连 / IPv6 直连 / P2P 中转…）
    if (isMobileBridgeContext()) {
      const info = mobileBridgeStatus();
      box.classList.remove('ok', 'bad');
      if (info.mode) box.classList.add(info.mode);
      $('#hb-text').textContent = info.text || '正在连接电脑…';
      return;
    }
    box.classList.remove('ok', 'bad');
    if (mode) box.classList.add(mode);
    $('#hb-text').textContent = text;
  }

  // --------------------------------------------------------------- 视图切换
  function showView(name) {
    const changed = S.view !== name;
    const oldView = S.view;
    if (changed) {
      try {
        if (window.P2PClient && typeof window.P2PClient.cancelDetachedMedia === 'function') {
          window.P2PClient.cancelDetachedMedia();
        }
      } catch (_) {}
    }
    S.view = name;
    $$('.view').forEach((v) => v.classList.toggle('hidden', v.id !== 'view-' + name));
    if (changed && S.preview) closePreview();
    if (changed && oldView === 'sort') releaseMediaEl($('#sort-video'));
    if (changed) closePhotoMenu();
    if (changed) clearSelection();          // 跨视图绝不带着 cat:/photo: 选择走
    if (name !== 'browse' && name !== 'timeline' && name !== 'unclassified'
        && name !== 'favorites') {
      setMulti(false, { silent: true });
    }
    syncMediaFilterControls();
    // 已经在分拣页里就把「开始分类」点亮：再点它只提示、绝不静默换掉当前来源。
    const startBtn = $('#btn-start-classify');
    if (startBtn) {
      const inSort = name === 'sort';
      startBtn.classList.toggle('is-active', inSort);
      startBtn.setAttribute('aria-pressed', inSort ? 'true' : 'false');
      startBtn.title = inSort
        ? '正在分类当前视图（快捷键直接归类，Esc 返回上一层）'
        : '把当前文件夹变成单张快捷分类模式（主画布默认从「未分类」开始）';
    }
  }

  function syncMediaFilterControls() {
    $$('.media-filter-btn').forEach((btn) => {
      const on = btn.dataset.media === S.mediaFilter;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  async function setMediaFilter(value) {
    const next = ['all', 'image', 'video'].includes(value) ? value : 'all';
    if (next === S.mediaFilter) return;
    S.mediaFilter = next;
    clearSelection();
    syncMediaFilterControls();
    try {
      if (S.view === 'browse' && S.browse) await loadBrowse(true);
      else if (S.view === 'unclassified') await loadUnclassified(true);
      else if (S.view === 'favorites') await loadFavorites(true);
      else if (S.view === 'timeline') await loadTimeline(true);
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  function showEmpty() { showView('empty'); }

  async function showCards() {
    if (!S.state || !S.state.root) { showEmpty(); return; }
    showView('cards');
    renderCards();
  }

  // --------------------------------------------------------------- 主画布卡片
  function makeCard({ kind, hotkey, title, sub, count, badge, tone, icon }) {
    const card = document.createElement('div');
    card.className = 'cat-card tone-' + (tone || 'blue');
    card.dataset.kind = kind;
    card.dataset.count = String(Number(count) || 0);
    if (hotkey !== undefined) card.dataset.hotkey = String(hotkey);
    card.dataset.title = title;
    card.tabIndex = 0;
    card.setAttribute('role', 'button');
    card.innerHTML = `
      <div class="card-preview">
        <span class="preview-icon">${ICONS[icon] || ICONS.folder}</span>
        <span class="cat-badge${String(badge).startsWith('[') ? '' : ' plain'}">${esc(badge)}</span>
      </div>
      <div class="card-body">
        <h3>${esc(title)}</h3>
        <div class="cat-sub">${esc(sub)}</div>
        <div class="cat-count"><b>${Number(count) || 0}</b><span>个媒体</span></div>
      </div>`;
    return card;
  }

  // 卡片顶部的照片拼贴：最多 3 张缩略图；没有照片时保留极简图标。
  let previewToken = 0;
  let prefetchToken = 0;

  // 渲染完列表 1.2s 后预取「首屏之后的一屏」缩略图到手机端缓存（滚动到那里直接命中缓存秒出）
  function prefetchNextScreen(photos) {
    try {
      if (!window.P2PClient || typeof window.P2PClient.prefetchThumbs !== 'function') return;
      const list = (photos || []).filter((p) => p && p.id && !isVideo(p));
      if (list.length <= 12) return;
      const slice = list.slice(12, 39);
      if (!slice.length) return;
      const token = ++prefetchToken;
      setTimeout(() => {
        if (token !== prefetchToken) return;
        try { window.P2PClient.prefetchThumbs(slice, 256); } catch (_) {}
      }, 1200);
    } catch (_) {}
  }

  function flattenGroups(groups) {
    const out = [];
    (groups || []).forEach((g) => (g.photos || []).forEach((p) => out.push(p)));
    return out;
  }

  function paintPreview(card, photos) {
    const preview = card.querySelector('.card-preview');
    if (!preview || !photos.length) return;
    const collage = document.createElement('div');
    collage.className = 'preview-collage';
    for (let i = 0; i < 3; i += 1) {
      const tile = document.createElement('div');
      tile.className = 'preview-tile';
      const photo = photos[i];
      if (photo) {
        const img = document.createElement('img');
        img.loading = 'lazy';
        img.alt = '';
        img.src = photo.thumb || thumbUrl(photo, 192);   // 卡片拼贴小图：192px/q62 够用且更小
        img.addEventListener('error', () => img.remove());
        tile.appendChild(img);
      } else {
        tile.classList.add('is-empty');
      }
      collage.appendChild(tile);
    }
    const old = preview.querySelector('.preview-collage');
    if (old) old.remove();
    preview.appendChild(collage);
    preview.classList.add('has-photos');
  }

  async function hydrateCardPreviews(grid) {
    const token = ++previewToken;
    const cards = Array.from(grid.querySelectorAll('.cat-card[data-kind]'))
      .filter((c) => c.dataset.kind !== 'add' && Number(c.dataset.count) > 0);
    await Promise.allSettled(cards.map(async (card) => {
      const kind = card.dataset.kind;
      let photos = [];
      try {
        if (kind === 'timeline') {
          const d = await GET('/api/timeline', { limit: 3 });
          photos = flattenGroups(d.groups);
        } else if (kind === 'unclassified') {
          const d = await GET('/api/unclassified', { limit: 3 });
          photos = d.photos || [];
        } else if (kind === 'category') {
          // 分类可以完全不绑快捷键：预览按目录递归取（照片全在深层子图库时也有图）
          const d = await GET('/api/browse', { dir: card.dataset.dir, limit: 3, recursive: 1 });
          photos = (d.photos || []).slice(0, 3);
        } else if (kind === 'trash') {
          const d = await GET('/api/trash', { limit: 3 });
          photos = (d.items || []).map((it) => ({
            thumb: `/api/trash/thumb?id=${encodeURIComponent(it.id)}&w=180`,
          }));
        } else if (kind === 'favorites') {
          const d = await GET('/api/favorites', { limit: 3 });
          photos = d.photos || [];
        }
      } catch (_) {
        return;                                   // 预览失败就保留图标，不影响卡片
      }
      if (token !== previewToken || !card.isConnected) return;
      if (photos.length) paintPreview(card, photos);
    }));
  }

  function renderCards() {
    const st = S.state;
    if (!st || !st.root) { showEmpty(); return; }
    const grid = $('#card-grid');
    grid.innerHTML = '';
    const counts = st.counts || {};
    const cats = counts.categories || [];
    const enabled = cats.filter((c) => c.enabled);

    const timeCard = makeCard({
      kind: 'timeline', title: '时间分类', icon: 'clock', tone: 'blue', badge: '时间',
      sub: '按文件最后修改时间倒序 · 全部照片', count: counts.total,
    });
    timeCard.addEventListener('click', () => openTimeline());
    grid.appendChild(timeCard);

    const looseCard = makeCard({
      kind: 'unclassified', title: '未分类', icon: 'sort', tone: 'amber', badge: '待分拣',
      sub: '没有放进任何分类的照片', count: counts.unclassified,
    });
    looseCard.addEventListener('click', () => openUnclassified());
    grid.appendChild(looseCard);

    const favCard = makeCard({
      kind: 'favorites', title: '收藏夹', icon: 'star', tone: 'violet', badge: '收藏',
      sub: '收藏 = 复制进来 · 原照片留在原处', count: counts.favorites,
    });
    favCard.addEventListener('click', () => openFavorites());
    grid.appendChild(favCard);

    const trashCard = makeCard({
      kind: 'trash', title: '回收站', icon: 'trash', tone: 'red', badge: '回收站',
      sub: st.trash_expired > 0 ? `${st.trash_expired} 张已到期（需手动确认清理）` : '删除的照片先来这里',
      count: counts.trash,
    });
    trashCard.addEventListener('click', () => openTrash());
    grid.appendChild(trashCard);

    const tones = ['blue', 'green', 'violet', 'pink', 'cyan', 'amber', 'slate'];
    const tops = enabled.filter((c) => c.is_top !== false && !String(c.folder || '').includes('/'));
    tops.forEach((c, i) => {
      const key = DIR_KEY(c.folder);
      const card = makeCard({
        kind: 'category', hotkey: c.hotkey, title: c.name, icon: 'folder',
        tone: tones[i % tones.length], badge: '分类',
        sub: '目录：' + c.folder, count: c.count,
      });
      card.dataset.slotId = c.id || '';
      card.dataset.dir = c.folder;
      card.classList.toggle('is-selectable', S.multi);
      const pick = document.createElement('span');
      pick.className = 'pick';
      pick.textContent = S.selection.has(key) ? '✓' : '';
      card.appendChild(pick);
      if (S.selection.has(key)) card.classList.add('is-selected');
      card.addEventListener('click', () => {
        if (S.multi) { toggleSelect(key, card); return; }
        openCategory(c);
      });
      card.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        openDirMenu(c.folder, c.name, e.clientX, e.clientY);
      });
      card.addEventListener('keydown', (e) => {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        e.preventDefault();
        if (S.multi) toggleSelect(key, card);
        else openCategory(c);
      });
      grid.appendChild(card);
    });

    const add = document.createElement('div');
    add.className = 'cat-card is-add';
    add.dataset.kind = 'add';
    add.tabIndex = 0;
    add.setAttribute('role', 'button');
    add.innerHTML = `<span class="plus">＋</span><span class="add-text">添加分类</span>
      <span class="add-sub">数量不限 · 目录自动安全创建</span>`;
    add.addEventListener('click', () => addCategory());
    add.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); addCategory(); }
    });
    grid.appendChild(add);

    const mc = st.media_counts || {};
    $('#cards-sub').textContent =
      `共 ${Number(counts.total) || 0} 个媒体（图片 ${Number(mc.images) || 0} / 视频 ${Number(mc.videos) || 0}）`
      + ` · ${tops.length} 个分类 · 收藏 ${Number(counts.favorites) || 0} 个 · 图库：${st.root}`;
    hydrateCardPreviews(grid);
  }

  async function openCategory(cat) {
    try {
      try {
        await GET('/api/browse', { dir: cat.folder, limit: 1 });   // 目录存在就先进普通网格
      } catch (e) {
        if (e.status !== 403) throw e;
        // 配置里有这个分类、磁盘上还没建（或被手动移走）：安全补建空目录后
        // 进普通文件夹视图；绝不因为目录不存在就跳去带快捷键的分拣页。
        const made = await POST('/api/dir/ensure', { rel: cat.folder });
        if (made.created) {
          toast(`分类「${cat.name}」的文件夹还没建，已安全创建空目录`, '');
        }
        S.targetsCache = null;
      }
      await openBrowse([{ rel: cat.folder, title: cat.name, hotkey: cat.hotkey }]);
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  // --------------------------------------------------------------- 目录浏览
  let browseToken = 0;

  async function openBrowse(history) {
    const token = ++browseToken;
    clearSelection();
    S.browse = {
      history: history.map((h) => ({ ...h })),
      rel: history[history.length - 1].rel,
      title: history[history.length - 1].title,
      hotkey: history[history.length - 1].hotkey || '',
      dirs: [], items: [], total: 0, hasMore: false, loading: false,
      media: S.mediaFilter, allTotal: 0, allImages: 0, allVideos: 0, seq: 0,
    };
    showView('browse');
    $('#browse-dirs').innerHTML = '';
    $('#browse-photos').innerHTML = '';
    $('#browse-empty').classList.add('hidden');
    await loadBrowse(true, token);
  }

  async function loadBrowse(reset, token = browseToken) {
    const B = S.browse;
    if (!B) return;
    if (!reset && (B.loading || !B.hasMore)) return;
    if (reset) clearSelection();
    const seq = (B.seq = (B.seq || 0) + 1);
    const media = S.mediaFilter;
    B.loading = true;
    try {
      const data = await GET('/api/browse', {
        dir: B.rel, offset: reset ? 0 : B.items.length, limit: 200, media,
      });
      if (token !== browseToken || seq !== B.seq) return; // 旧请求作废，别把新视图刷成旧数据
      if (reset) { B.dirs = data.dirs || []; B.items = []; }
      const known = new Set(B.items.map((p) => p.id));
      (data.photos || []).forEach((p) => { if (!known.has(p.id)) B.items.push(p); });
      B.total = Number(data.total) || 0;
      B.hasMore = !!data.has_more;
      B.media = data.media || media;
      B.allTotal = Number(data.all_total ?? data.total) || 0;
      B.allImages = Number(data.all_images) || 0;
      B.allVideos = Number(data.all_videos) || 0;
      renderBrowse();
    } catch (e) {
      if (token !== browseToken || seq !== B.seq) return;
      toast(e.message, 'error');
      if (reset) await showCards();
    } finally {
      if (seq === B.seq) B.loading = false;
    }
  }

  function renderBrowse() {
    const B = S.browse;
    if (!B) return;
    $('#browse-title').textContent = B.title;
    const filterActive = S.mediaFilter !== 'all';
    $('#browse-sub').textContent = filterActive
      ? `${mediaLabel(S.mediaFilter)} ${B.total} 个（全部 ${B.allTotal} 个） · ${B.rel || '图库根目录'}`
      : `${B.total} 个媒体 · ${B.rel || '图库根目录'}`;
    $('#browse-back').textContent = B.history.length > 1 ? '← 上一级' : '← 返回我的图库';
    $('#btn-add-subalbum').classList.toggle('hidden', !canAddSubalbum(B.rel));

    const dirsHost = $('#browse-dirs');
    dirsHost.innerHTML = '';
    B.dirs.forEach((d) => {
      const card = makeCard({
        kind: 'subdir', title: d.name, sub: '左键进入 · 右键更多操作',
        count: d.count, badge: `${Number(d.count) || 0} 张`, tone: 'slate', icon: 'folder',
      });
      card.classList.add('subdir-card');
      card.dataset.rel = d.rel;
      card.dataset.dir = d.rel;
      const key = DIR_KEY(d.rel);
      card.classList.toggle('is-selectable', S.multi);
      const pick = document.createElement('span');
      pick.className = 'pick';
      pick.textContent = S.selection.has(key) ? '✓' : '';
      card.appendChild(pick);
      if (S.selection.has(key)) card.classList.add('is-selected');
      const enter = () => openBrowse(
        B.history.concat([{ rel: d.rel, title: d.name, hotkey: B.hotkey }]));
      card.addEventListener('click', () => {
        if (S.multi) { toggleSelect(key, card); return; }
        enter();
      });
      // 任意层级的子图库卡片都能右键：单选重命名/删除，多选批量分类▸/收藏/删除。
      card.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        openDirMenu(d.rel, d.name, e.clientX, e.clientY);
      });
      card.addEventListener('keydown', (e) => {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        e.preventDefault();
        if (S.multi) toggleSelect(key, card);
        else enter();
      });
      dirsHost.appendChild(card);
    });

    renderBrowsePhotos();

    // 仅有子目录、直属文件被筛选掉时目录本身并不空：不误显「没有图片/视频」空态
    const empty = !B.items.length && !B.dirs.length;
    $('#browse-empty').classList.toggle('hidden', !empty);
    if (empty) {
      const titleEl = $('#browse-empty-title') || $('#browse-empty h3');
      const textEl = $('#browse-empty-text') || $('#browse-empty p');
      if (filterActive && B.allTotal > 0) {
        const other = S.mediaFilter === 'video' ? '仅图片' : '仅视频';
        if (titleEl) titleEl.textContent = `当前筛选「${mediaLabel(S.mediaFilter)}」下这个文件夹没有内容`;
        if (textEl) {
          textEl.textContent =
            `这个文件夹里共有 ${B.allTotal} 个文件（图片 ${B.allImages} / 视频 ${B.allVideos}）。`
            + `切回「全部」或换成「${other}」就能看到它们。`;
        }
      } else if (filterActive) {
        if (titleEl) titleEl.textContent = `当前筛选「${mediaLabel(S.mediaFilter)}」下这个文件夹没有内容`;
        if (textEl) {
          textEl.textContent = `这个文件夹里没有图片/视频文件；切回「全部」或从顶栏「投喂图库」加进来。`;
        }
      } else {
        if (titleEl) titleEl.textContent = '这个文件夹还是空的';
        if (textEl) {
          textEl.textContent =
            '照片/视频放进图库后点右上角「重新扫描」；也可以点「开始分类」一张张挑进图库。';
        }
      }
    }
    $('#browse-more').classList.toggle('hidden', !B.hasMore);
  }

  function canAddSubalbum(rel) {
    const text = String(rel || '').trim();
    if (!text) return false;
    const top = text.split('/')[0].toLowerCase();
    return topCategories().some((c) => String(c.folder || '').toLowerCase() === top);
  }

  let ctxSub = null;
  function openSubMenu(dir, x, y) {
    ctxSub = dir;
    const menu = $('#sub-ctx-menu');
    menu.classList.remove('hidden');
    const rect = menu.getBoundingClientRect();
    menu.style.left = `${Math.max(8, Math.min(x, window.innerWidth - rect.width - 8))}px`;
    menu.style.top = `${Math.max(8, Math.min(y, window.innerHeight - rect.height - 8))}px`;
    const first = menu.querySelector('button');
    if (first) first.focus();
  }
  function closeSubMenu() {
    $('#sub-ctx-menu').classList.add('hidden');
    ctxSub = null;
  }

  async function addSubalbumAt(parentRel) {
    try {
      await promptDialog({
        title: '添加子图库',
        label: `在「${parentRel}」下新建子图库（可多级）`,
        value: '',
        okLabel: '创建',
        onSubmit: async (name) => {
          const data = await POST('/api/subalbum/add', { parent: parentRel, name });
          applyState(data.state);
          toast(`已创建子图库「${data.rel}」`, 'ok');
          S.targetsCache = null;
          if (S.browse) await loadBrowse(true);
          return data;
        },
      });
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function renameSubalbum(dir) {
    try {
      await promptDialog({
        title: '重命名子图库',
        label: '新名字（只改这一级目录；同名绝不合并）',
        value: dir.name,
        okLabel: '重命名',
        onSubmit: async (name) => {
          const data = await POST('/api/subalbum/rename', { rel: dir.rel, name });
          applyState(data.state);
          toast(`已重命名为「${data.changed.rel}」`, 'ok');
          S.targetsCache = null;
          if (S.browse) {
            const history = S.browse.history.map((h) => (
              h.rel === dir.rel || h.rel.startsWith(dir.rel + '/')
                ? { ...h, rel: data.changed.rel + h.rel.slice(dir.rel.length), title: h.rel === dir.rel ? name : h.title }
                : { ...h }
            ));
            await openBrowse(history);
          }
          return data;
        },
      });
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function deleteSubalbum(dir) {
    try {
      let data = null;
      try {
        data = await POST('/api/subalbum/delete', { rel: dir.rel });
      } catch (e) {
        if (e.status !== 409 || !e.data || e.data.count === undefined) throw e;
        const d = e.data;
        const bits = [`${Number(d.count) || 0} 张照片`];
        if (Number(d.dirs)) bits.push(`${d.dirs} 个子文件夹`);
        const mode = await choiceDialog({
          title: `删除子图库「${dir.name}」`,
          text: `这个子图库里还有 ${bits.join('、')}。\n请选择怎么处理（都不会直接物理删除）：\n` +
            '· 移回未分类 = 平铺进 `未分类` 文件夹，同名自动加序号\n' +
            '· 移入回收站 = 进内置回收站，随时能还原',
          aLabel: '移回未分类',
          bLabel: '移入回收站',
        });
        if (!mode) return;
        data = await POST('/api/subalbum/delete', { rel: dir.rel, mode });
      }
      const moved = Number(data.moved_count) || 0;
      const trashed = Number(data.trashed_count) || 0;
      const extra = moved ? `，${moved} 张已移回未分类`
        : (trashed ? `，${trashed} 张已移入回收站` : '');
      toast(`已删除子图库「${dir.name}」${extra}`, 'ok');
      applyState(data.state);
      S.targetsCache = null;
      if (S.browse) await loadBrowse(true);
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  function renderBrowsePhotos() {
    const B = S.browse;
    if (!B) return;
    const host = $('#browse-photos');
    host.innerHTML = '';
    const shown = B.items.filter((photo) => photoMatchesFilter(photo));
    shown.forEach((photo) => {
      host.appendChild(makePhotoCard(photo, {
        kind: 'browse',
        onOpen: () => openPreview(photo, {
          kind: 'dir', rel: B.rel, title: B.title,
          back: { view: 'browse', history: B.history.map((h) => ({ ...h })) },
        }),
      }));
    });
    prefetchNextScreen(shown);
  }

  function browseBack() {
    const B = S.browse;
    if (!B) { showCards(); return; }
    const history = B.history.slice(0, -1);
    if (!history.length) showCards();
    else openBrowse(history);
  }

  // --------------------------------------------------------------- 未分类网格
  let unclassifiedToken = 0;

  async function openUnclassified() {
    const token = ++unclassifiedToken;
    clearSelection();
    S.unclassified = { items: [], total: 0, allTotal: 0, hasMore: true, loading: false, seq: 0 };
    showView('unclassified');
    $('#unclassified-grid').innerHTML = '';
    $('#unclassified-empty').classList.add('hidden');
    await loadUnclassified(true, token);
  }

  async function loadUnclassified(reset, token = unclassifiedToken) {
    const U = S.unclassified;
    if (!U) return;
    if (!reset && (U.loading || !U.hasMore)) return;
    if (reset) clearSelection();
    const seq = (U.seq = (U.seq || 0) + 1);
    const media = S.mediaFilter;
    U.loading = true;
    try {
      const data = await GET('/api/unclassified', {
        offset: reset ? 0 : U.items.length, limit: 200, media,
      });
      if (token !== unclassifiedToken || seq !== U.seq) return;
      if (reset) U.items = [];
      const known = new Set(U.items.map((p) => p.id));
      (data.photos || []).forEach((p) => { if (!known.has(p.id)) U.items.push(p); });
      U.total = Number(data.total) || U.items.length;
      U.allTotal = Number(data.all_total ?? data.total) || U.total;
      U.hasMore = !!data.has_more;
      renderUnclassified();
    } catch (e) {
      if (token !== unclassifiedToken || seq !== U.seq) return;
      toast(e.message, 'error');
      if (reset) await showCards();
    } finally {
      if (seq === U.seq) U.loading = false;
    }
  }

  function renderUnclassified() {
    const U = S.unclassified;
    if (!U) return;
    const filterActive = S.mediaFilter !== 'all';
    $('#unclassified-sub').textContent = filterActive
      ? `${mediaLabel(S.mediaFilter)}：${U.total} 个（全部 ${U.allTotal} 个）· 左键拉框可多选，顶部「分类」批量归类`
      : `${U.total} 个没有放进任何分类的照片/视频 · 左键拉框可多选，顶部「分类」批量归类`;
    const host = $('#unclassified-grid');
    host.innerHTML = '';
    const shownU = U.items.filter((photo) => photoMatchesFilter(photo));
    shownU.forEach((photo) => {
      host.appendChild(makePhotoCard(photo, {
        kind: 'unclassified',
        onOpen: () => openPreview(photo, {
          kind: 'unclassified', title: '未分类', back: { view: 'unclassified' },
        }),
      }));
    });
    prefetchNextScreen(shownU);
    const emptyEl = $('#unclassified-empty');
    emptyEl.classList.toggle('hidden', U.items.length > 0);
    if (!U.items.length) {
      const titleEl = $('#unclassified-empty-title') || $('#unclassified-empty h3');
      const textEl = $('#unclassified-empty-text') || $('#unclassified-empty p');
      if (filterActive && U.total === 0) {
        if (titleEl) titleEl.textContent = `当前筛选「${mediaLabel(S.mediaFilter)}」下没有未分类内容`;
        if (textEl) textEl.textContent = `切回「全部」或换成其它筛选查看；也可以从顶栏「投喂图库」继续加文件。`;
      } else {
        if (titleEl) titleEl.textContent = '没有未分类照片/视频了';
        if (textEl) textEl.textContent = '新照片/视频直接丢进图库（别放进分类子目录），点右上角「重新扫描」就能扫出来。';
      }
    }
    $('#unclassified-more').classList.toggle('hidden', !U.hasMore);
    updateSelectionButtons();
  }

  // --------------------------------------------------------------- 收藏夹网格
  let favoritesToken = 0;

  async function openFavorites() {
    const token = ++favoritesToken;
    clearSelection();
    S.favorites = { items: [], total: 0, allTotal: 0, hasMore: true, loading: false, seq: 0 };
    showView('favorites');
    $('#favorites-grid').innerHTML = '';
    $('#favorites-empty').classList.add('hidden');
    await loadFavorites(true, token);
  }

  async function loadFavorites(reset, token = favoritesToken) {
    const F = S.favorites;
    if (!F) return;
    if (!reset && (F.loading || !F.hasMore)) return;
    if (reset) clearSelection();
    const seq = (F.seq = (F.seq || 0) + 1);
    const media = S.mediaFilter;
    F.loading = true;
    try {
      const data = await GET('/api/favorites', {
        offset: reset ? 0 : F.items.length, limit: 200, media,
      });
      if (token !== favoritesToken || seq !== F.seq) return;
      if (reset) F.items = [];
      const known = new Set(F.items.map((p) => p.id));
      (data.photos || []).forEach((p) => { if (!known.has(p.id)) F.items.push(p); });
      F.total = Number(data.total) || F.items.length;
      F.allTotal = Number(data.all_total ?? data.total) || F.total;
      F.hasMore = !!data.has_more;
      renderFavorites();
    } catch (e) {
      if (token !== favoritesToken || seq !== F.seq) return;
      toast(e.message, 'error');
      if (reset) await showCards();
    } finally {
      if (seq === F.seq) F.loading = false;
    }
  }

  function renderFavorites() {
    const F = S.favorites;
    if (!F) return;
    const filterActive = S.mediaFilter !== 'all';
    $('#favorites-sub').textContent = filterActive
      ? `${mediaLabel(S.mediaFilter)}：${F.total} 个（全部 ${F.allTotal} 个）· 收藏是复制进来的，原文件仍在原分类`
      : `${F.total} 个收藏 · 收藏是复制进来的，原照片/视频仍在原分类 · 左键拉框可多选`;
    const host = $('#favorites-grid');
    host.innerHTML = '';
    const shownF = F.items.filter((photo) => photoMatchesFilter(photo));
    shownF.forEach((photo) => {
      host.appendChild(makePhotoCard(photo, {
        kind: 'favorites',
        onOpen: () => openPreview(photo, {
          kind: 'favorites', title: '收藏夹', back: { view: 'favorites' },
        }),
      }));
    });
    prefetchNextScreen(shownF);
    const emptyEl = $('#favorites-empty');
    emptyEl.classList.toggle('hidden', F.items.length > 0);
    if (!F.items.length) {
      const titleEl = $('#favorites-empty-title') || $('#favorites-empty h3');
      const textEl = $('#favorites-empty-text') || $('#favorites-empty p');
      if (filterActive && F.total === 0) {
        if (titleEl) titleEl.textContent = `当前筛选「${mediaLabel(S.mediaFilter)}」下收藏夹没有内容`;
        if (textEl) textEl.textContent = '切回「全部」或换成其它筛选查看；在其它视图选中文件按 F 可复制收藏。';
      } else {
        if (titleEl) titleEl.textContent = '收藏夹还是空的';
        if (textEl) textEl.textContent = '在任意视图选中照片/视频点「收藏」，或在大图分拣页按 F；收藏是复制一份，原文件不会动。';
      }
    }
    $('#favorites-more').classList.toggle('hidden', !F.hasMore);
    updateSelectionButtons();
  }

  // --------------------------------------------------------------- 时间分类
  let timelineToken = 0;

  async function openTimeline() {
    const token = ++timelineToken;
    clearSelection();
    S.timeline = {
      items: [], total: 0, allTotal: 0, hasMore: true, loading: false, seq: 0,
      dayTotals: new Map(), labels: new Map(),
    };
    showView('timeline');
    $('#timeline').innerHTML = '';
    $('#timeline-empty').classList.add('hidden');
    await loadTimeline(true, token);
  }

  async function loadTimeline(reset, token = timelineToken) {
    const T = S.timeline;
    if (!T) return;
    if (!reset && (T.loading || !T.hasMore)) return;
    if (reset) clearSelection();
    const seq = (T.seq = (T.seq || 0) + 1);
    const media = S.mediaFilter;
    T.loading = true;
    try {
      const data = await GET('/api/timeline', {
        offset: reset ? 0 : T.items.length, limit: 200, media,
      });
      if (token !== timelineToken || seq !== T.seq) return;
      if (reset) { T.items = []; T.dayTotals = new Map(); T.labels = new Map(); }
      (data.groups || []).forEach((g) => {
        T.dayTotals.set(g.date, g.day_total);
        T.labels.set(g.date, g.label);
        (g.photos || []).forEach((p) => T.items.push(p));
      });
      T.total = Number(data.total) || T.items.length;
      T.allTotal = Number(data.all_total ?? data.total) || T.total;
      T.hasMore = !!data.has_more;
      renderTimelineAll();
    } catch (e) {
      if (token !== timelineToken || seq !== T.seq) return;
      toast(e.message, 'error');
    } finally {
      if (seq === T.seq) T.loading = false;
    }
  }

  function renderTimelineAll() {
    const T = S.timeline;
    if (!T) return;
    const host = $('#timeline');
    host.innerHTML = '';
    let section = null;
    let currentDate = null;
    T.items.filter((photo) => photoMatchesFilter(photo)).forEach((photo) => {
      const date = photo.date || '';
      if (date !== currentDate) {
        currentDate = date;
        section = document.createElement('section');
        section.className = 'day-group';
        section.dataset.date = date;
        const total = T.dayTotals.has(date) ? T.dayTotals.get(date) : 0;
        const label = T.labels.get(date) || date;
        const head = document.createElement('div');
        head.className = 'day-head';
        head.innerHTML = `<h3>${esc(label)}</h3><span class="day-count">${total} 张</span>`;
        const grid = document.createElement('div');
        grid.className = 'photo-grid';
        section.appendChild(head);
        section.appendChild(grid);
        host.appendChild(section);
      }
      const grid = section.querySelector('.photo-grid');
      grid.appendChild(makePhotoCard(photo, {
        kind: 'timeline',
        onOpen: () => openPreview(photo, {
          kind: 'timeline', title: '时间分类', back: { view: 'timeline' },
        }),
      }));
    });
    prefetchNextScreen(T.items.filter((photo) => photoMatchesFilter(photo)));
    $('#timeline-count').textContent = S.mediaFilter === 'all'
      ? `共 ${T.total} 个`
      : `${mediaLabel(S.mediaFilter)} ${T.total} 个`;
    $('#timeline-empty').classList.toggle('hidden', T.items.length > 0);
    if (!T.items.length) {
      const titleEl = $('#timeline-empty-title') || $('#timeline-empty h3');
      const textEl = $('#timeline-empty-text') || $('#timeline-empty p');
      if (S.mediaFilter !== 'all') {
        if (titleEl) titleEl.textContent = `当前筛选「${mediaLabel(S.mediaFilter)}」下图库里没有内容`;
        if (textEl) {
          textEl.textContent =
            `图库里共有 ${T.allTotal} 个文件；切回「全部」或换成其它筛选查看。`;
        }
      } else {
        if (titleEl) titleEl.textContent = '这个图库里还没有照片或视频';
        if (textEl) {
          textEl.textContent =
            '支持图片 .jpg / .jpeg / .png / .webp / .gif / .bmp；视频 .mp4 / .mov / .mkv / .avi / .webm / .m4v。';
        }
      }
    }
    $('#timeline-more').classList.toggle('hidden', !T.hasMore);
  }

  // --------------------------------------------------------------- 照片卡片 / 多选
  function makePhotoCard(photo, opts) {
    const key = PHOTO_KEY(photo.id);
    const card = document.createElement('div');
    card.className = 'photo-card' + (S.multi ? ' is-selectable' : '')
      + (S.selection.has(key) ? ' is-selected' : '');
    card.dataset.id = photo.id;
    card.dataset.rel = photo.rel;
    card.dataset.name = photo.name;
    card.dataset.media = isVideo(photo) ? 'video' : 'image';
    card.tabIndex = 0;
    card.setAttribute('role', 'button');
    card.title = `${photo.name}\n${photo.rel}${isVideo(photo) ? '\n视频' : ''}`;

    const img = document.createElement('img');
    img.loading = 'lazy';
    img.alt = photo.name;
    img.draggable = false;                     // 拖动图片交给「框选」，不让浏览器原生拖图
    img.src = thumbUrl(photo, 256);          // 256px/q62 ≈ 原来 320px/q82 的 40% 体积，手机 3 列网格够用
    img.addEventListener('error', () => {
      img.style.display = 'none';
      if (!card.querySelector('.thumb-fallback')) {
        const tag = document.createElement('span');
        tag.className = 'thumb-fallback';
        tag.textContent = '预览失败';
        card.appendChild(tag);
      }
    });
    card.appendChild(img);

    if (isVideo(photo)) {
      const badge = document.createElement('span');
      badge.className = 'video-badge';
      badge.title = '视频';
      badge.innerHTML = '<span aria-hidden="true">▶</span>视频';
      card.appendChild(badge);
    }

    const pick = document.createElement('span');
    pick.className = 'pick';
    pick.textContent = S.selection.has(key) ? '✓' : '';
    card.appendChild(pick);

    const overlay = document.createElement('div');
    overlay.className = 'card-overlay';
    const name = document.createElement('span');
    name.className = 'fname';
    name.textContent = photo.name;
    overlay.appendChild(name);
    card.appendChild(overlay);

    card.addEventListener('click', (e) => {
      if (e.shiftKey) { shiftSelect(photo, card); return; }
      if (S.multi) { toggleSelect(key, card); return; }
      if (e.ctrlKey || e.metaKey) {
        enterMultiUI();
        toggleSelect(key, card);
        return;
      }
      opts.onOpen();
    });
    card.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      e.preventDefault();
      if (S.multi) toggleSelect(key, card);
      else opts.onOpen();
    });
    card.addEventListener('contextmenu', (e) => {
      e.preventDefault();
      openPhotoMenu(photo, e.clientX, e.clientY);
    });
    return card;
  }

  const PHOTO_KEY = (id) => `photo:${id}`;
  const CAT_KEY = (hotkey) => `cat:${hotkey}`;
  const DIR_KEY = (rel) => `dir:${rel}`;
  const selectedOf = (prefix) => Array.from(S.selection)
    .filter((key) => key.startsWith(prefix))
    .map((key) => key.slice(prefix.length));

  function syncMultiButton() {
    const btn = $('#btn-multiselect');
    if (!btn) return;
    btn.classList.toggle('is-active', S.multi);
    btn.setAttribute('aria-pressed', S.multi ? 'true' : 'false');
    btn.textContent = S.multi ? '多选中' : '多选';
  }

  function enterMultiUI() {
    if (!S.multi) {
      S.multi = true;
      syncMultiButton();
    }
    $$('.photo-card').forEach((card) => card.classList.add('is-selectable'));
  }

  function cardSelectionKey(card) {
    if (card.classList.contains('photo-card')) return PHOTO_KEY(card.dataset.id || '');
    if (card.dataset.dir) return DIR_KEY(card.dataset.dir);
    return '';
  }

  function paintCardSelection(card, key) {
    const on = S.selection.has(key);
    card.classList.toggle('is-selected', on);
    const pick = card.querySelector('.pick');
    if (pick) pick.textContent = on ? '✓' : '';
  }

  function paintCardByKey(card) {
    const key = cardSelectionKey(card);
    if (key) paintCardSelection(card, key);
  }

  function toggleSelect(key, card) {
    if (S.selection.has(key)) S.selection.delete(key);
    else S.selection.add(key);
    S.anchorKey = key;
    paintCardSelection(card, key);
    updateSelectionButtons();
  }

  function shiftSelect(photo, card) {
    // 同一视图里跨日期分组也能连续选：时间线按 DOM 顺序一把抓
    const container = card.closest('#timeline, #browse-photos, #unclassified-grid')
      || card.closest('.photo-grid') || card.parentElement;
    if (!container) return;
    const cards = Array.from(container.querySelectorAll('.photo-card'));
    const clicked = cards.indexOf(card);
    if (clicked < 0) return;
    enterMultiUI();
    let anchor = cards.findIndex((c) => PHOTO_KEY(c.dataset.id) === S.anchorKey);
    if (anchor < 0) anchor = clicked;
    const [a, b] = anchor <= clicked ? [anchor, clicked] : [clicked, anchor];
    for (let i = a; i <= b; i += 1) {
      const key = PHOTO_KEY(cards[i].dataset.id);
      S.selection.add(key);
      paintCardSelection(cards[i], key);
    }
    S.anchorKey = PHOTO_KEY(photo.id);
    updateSelectionButtons();
  }

  function applyMarqueeSelection(keys, container) {
    S.selection = new Set(keys);
    if (container) {
      container.querySelectorAll('.photo-card, .cat-card[data-dir]').forEach((card) => {
        paintCardByKey(card);
      });
    }
    updateSelectionButtons();
  }

  function updateSelectionButtons() {
    const btnDel = $('#btn-delete-selected');
    const btnClassify = $('#btn-classify-selected');
    const btnFav = $('#btn-favorite-selected');
    const photos = selectedOf('photo:').length;
    const dirs = selectedOf('dir:').length;
    const total = photos + dirs;
    if (btnDel) {
      btnDel.disabled = total === 0;
      btnDel.textContent = total ? `删除（${total}）` : '删除';
    }
    if (btnClassify) {
      btnClassify.disabled = total === 0;
      btnClassify.textContent = total ? `分类（${total}）` : '分类';
    }
    if (btnFav) {
      btnFav.disabled = total === 0 || S.view === 'favorites';
      btnFav.textContent = total ? `复制到收藏夹（${total}）` : '复制到收藏夹';
    }
  }

  function clearSelection() {
    S.selection.clear();
    S.anchorKey = '';
    $$('.photo-card, .cat-card[data-dir]').forEach((card) => paintCardByKey(card));
    updateSelectionButtons();
  }

  function selectAllVisible() {
    const photos = photosForView().filter((p) => photoMatchesFilter(p));
    if (!photos.length) {
      toast(S.mediaFilter === 'all'
        ? '当前视图没有可选的照片/视频'
        : `当前筛选「${mediaLabel(S.mediaFilter)}」下没有可选内容`, '');
      return;
    }
    S.multi = true;
    syncMultiButton();
    S.selection = new Set(photos.map((p) => PHOTO_KEY(p.id)));
    S.anchorKey = '';
    $$('.photo-card').forEach((card) => card.classList.add('is-selectable'));
    $$('.photo-card, .cat-card[data-dir]').forEach((card) => paintCardByKey(card));
    updateSelectionButtons();
    toast(`已选中当前已加载的 ${photos.length} 个文件`, 'ok');
  }

  function setMulti(on, opts = {}) {
    S.multi = !!on;
    S.selection.clear();
    S.anchorKey = '';
    syncMultiButton();
    updateSelectionButtons();
    if (opts.silent) return;
    if (S.view === 'cards') renderCards();
    else if (S.view === 'browse') renderBrowse();
    else if (S.view === 'timeline') renderTimelineAll();
    else if (S.view === 'unclassified') renderUnclassified();
    else if (S.view === 'favorites') renderFavorites();
  }

  async function deleteSelected() {
    if (!S.selection.size) { toast('还没有勾选照片或图库', 'error'); return; }
    const ids = selectedOf('photo:');
    const dirs = selectedOf('dir:').sort((a, b) => b.split('/').length - a.split('/').length);
    const parts = [];
    if (ids.length) parts.push(`${ids.length} 张照片（移入内置回收站）`);
    if (dirs.length) parts.push(`${dirs.length} 个图库/子图库（空目录直接移除，有照片会再问你怎么移）`);
    const ok = await confirmDialog(
      '批量删除',
      `将删除 ${parts.join(' 和 ')}。\n照片与目录里的照片都只会移动、不覆盖、不直接物理删除，随时能在回收站还原。`,
      '继续');
    if (!ok) return;
    try {
      if (ids.length) {
        const data = await POST('/api/trash', { ids });
        const done = (data.trashed || []).length;
        const bad = (data.errors || []).length;
        toast(`已移入回收站 ${done} 张${bad ? `，${bad} 张失败` : ''}（可在回收站还原）`, 'ok');
      }
      for (const rel of dirs) {
        await deleteDirectoryInteractive(rel, { refresh: false });
      }
      setMulti(false, { silent: true });
      await refreshState();
      await refreshCurrentView();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  // --------------------------------------------------------------- 批量归类 / 收藏
  let classifyState = null;

  function modeContextForSource(source) {
    if (!source) {
      return { modes: ['move'], default: 'move', label: '移动到图库' };
    }
    if (source.kind === 'timeline') {
      return { modes: ['copy'], default: 'copy',
               label: '时间库：只复制到图库，原照片和所在分类都不动' };
    }
    if (source.kind === 'unclassified') {
      return { modes: ['move'], default: 'move',
               label: '未分类：移动到图库，分完不再留在未分类' };
    }
    if (source.kind === 'favorites') {
      return { modes: ['move', 'copy'], default: 'move',
               label: '收藏夹：可以移动出去，也可以复制一份到其他图库' };
    }
    return { modes: ['move', 'copy'], default: 'move',
             label: '分类图库：自己选「移动到图库」还是「复制到图库」' };
  }

  function classifyContext() {
    if (S.view === 'timeline') return modeContextForSource({ kind: 'timeline' });
    if (S.view === 'unclassified') return modeContextForSource({ kind: 'unclassified' });
    if (S.view === 'favorites') return modeContextForSource({ kind: 'favorites' });
    if (S.view === 'browse') return modeContextForSource({ kind: 'category' });
    if (S.view === 'sort') return modeContextForSource(S.sort && S.sort.source);
    return modeContextForSource(null);
  }

  function modeLabel(mode) {
    return mode === 'copy' ? '复制到图库（原图保留）' : '移动到图库';
  }

  let targetsPromise = null;
  async function getTargets(force = false) {
    if (!force && S.targetsCache && Date.now() - S.targetsCacheAt < 15000) {
      return S.targetsCache;
    }
    if (!targetsPromise) {
      targetsPromise = GET('/api/targets').then((data) => {
        S.targetsCache = data.targets || [];
        S.targetsCacheAt = Date.now();
        return S.targetsCache;
      }).finally(() => { targetsPromise = null; });
    }
    return targetsPromise;
  }

  function renderClassifyPicker() {
    const st = classifyState;
    if (!st) return;
    $('#classify-text').textContent =
      `已勾选 ${st.count} ${st.isDir ? '个图库/子图库' : '张照片'} · ${st.label}`;
    $('#classify-error').textContent = '';
    const sw = $('#classify-mode-switch');
    sw.innerHTML = '';
    st.modes.forEach((mode) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.dataset.mode = mode;
      btn.className = 'mode-btn' + (st.mode === mode ? ' is-active' : '');
      btn.textContent = modeLabel(mode);
      btn.addEventListener('click', () => {
        st.mode = mode;
        S.classifyMode = mode;
        renderClassifyPicker();
      });
      sw.appendChild(btn);
    });
    const host = $('#classify-grid');
    host.innerHTML = '';
    st.targets.forEach((t) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'classify-choice';
      btn.dataset.target = t.path;
      btn.dataset.hotkey = t.hotkey || '';
      const pad = t.depth > 1 ? '　'.repeat(Math.min(t.depth - 1, 4)) : '';
      // 弹窗里纯粹鼠标点选目标：不再显示快捷键角标，也不监听快捷键。
      btn.innerHTML = `<span class="slot-label">${esc(pad + t.name)}` +
        (t.depth > 1 ? `<i class="slot-path">${esc(t.path)}</i>` : '') + '</span>';
      btn.title = t.path;
      btn.addEventListener('click', () => closeClassify({ target: t.path, mode: st.mode }));
      host.appendChild(btn);
    });
    if (!st.targets.length) {
      const p = document.createElement('p');
      p.className = 'muted';
      p.textContent = '还没有分类：先点「添加分类」，或进入分类视图添加子图库。';
      host.appendChild(p);
    }
  }

  function openClassifyPicker(targets, count, ctx, isDir = false) {
    const modes = (ctx && ctx.modes) || ['move'];
    const mode = (ctx && modes.includes(ctx.default)) ? ctx.default : modes[0];
    classifyState = {
      resolve: null, targets, count, modes, mode, isDir,
      label: (ctx && ctx.label) || '',
    };
    renderClassifyPicker();
    $('#classify-modal').classList.remove('hidden');
    return new Promise((resolve) => { classifyState.resolve = resolve; });
  }

  function closeClassify(result) {
    $('#classify-modal').classList.add('hidden');
    if (classifyState && classifyState.resolve) {
      classifyState.resolve(result || null);
    }
    classifyState = null;
  }

  async function classifySelected() {
    const ids = selectedOf('photo:');
    const dirs = selectedOf('dir:');
    if (!ids.length && !dirs.length) { toast('先勾选要归类的照片或图库', 'error'); return; }
    if (ids.length && dirs.length) {
      toast('照片和图库不能一起批量分类，请分开选择', 'error');
      return;
    }
    let targets = [];
    try {
      targets = await getTargets();
    } catch (e) {
      toast(e.message, 'error');
      return;
    }
    if (dirs.length) {
      const filtered = targets.filter((t) => !dirs.some(
        (d) => t.path === d || t.path.startsWith(d + '/')));
      if (!filtered.length) {
        toast('没有可用的目标图库（不能移动/复制到自身或其子目录）', 'error');
        return;
      }
      const ctx = { modes: ['move', 'copy'], default: 'move',
                    label: '图库/子图库：选择移动到另一个图库，或复制一份' };
      const choice = await openClassifyPicker(filtered, dirs.length, ctx, true);
      if (!choice) return;
      const target = filtered.find((t) => t.path === choice.target);
      const label = target ? (target.name || target.path) : (choice.target || '');
      try {
        const data = await POST('/api/dir/classify', {
          rels: dirs, target: choice.target, mode: choice.mode,
        });
        const done = (data.results || []).length;
        const bad = (data.errors || []).length;
        const verb = choice.mode === 'copy' ? '复制' : '移动';
        toast(`已把 ${done} 个图库/子图库${verb}到「${label}」` +
          (choice.mode === 'copy' ? '（原目录保留）' : '') +
          (bad ? `，${bad} 个失败` : '') + '（Backspace 一次撤整批）', 'ok');
        clearSelection();
        S.targetsCache = null;
        await refreshState();
        await refreshCurrentView();
      } catch (e) {
        toast(e.message, 'error');
      }
      return;
    }
    if (!targets.length) { toast('还没有分类，先点「添加分类」', 'error'); return; }
    const ctx = classifyContext();
    // 分类图库/收藏夹必须让用户显式选「移动」还是「复制」。
    const choice = await openClassifyPicker(targets, ids.length, ctx);
    if (!choice) return;
    const targetPath = choice.target || '';
    const target = targets.find((t) => t.path === targetPath);
    const label = target ? (target.name || target.path) : targetPath;
    try {
      const payload = { ids, mode: choice.mode, target: targetPath };
      const data = await POST('/api/classify/batch', payload);
      const done = (data.moved || []).length;
      const bad = (data.errors || []).length;
      const verb = choice.mode === 'copy' ? '复制' : '移动';
      toast(`已把 ${done} 张照片${verb}到「${label}」` +
        (choice.mode === 'copy' ? '（原照片保留）' : '') +
        (bad ? `，${bad} 张失败` : '') + '（Backspace 可整批撤回）', 'ok');
      S.selection.clear();
      S.anchorKey = '';
      S.targetsCache = null;
      updateSelectionButtons();
      await refreshState();
      await refreshCurrentView();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function favoriteSelected() {
    const ids = selectedOf('photo:');
    const dirs = selectedOf('dir:');
    if (!ids.length && !dirs.length) { toast('先勾选要收藏的照片或图库', 'error'); return; }
    if (ids.length && dirs.length) {
      toast('照片和图库不能一起收藏，请分开选择', 'error');
      return;
    }
    if (ids.length && S.view === 'favorites') {
      toast('这些照片已经在收藏夹里了', '');
      return;
    }
    try {
      if (dirs.length) {
        const data = await POST('/api/dir/favorite', { rels: dirs });
        const done = (data.copied || []).length;
        const bad = (data.errors || []).length;
        const files = (data.copied || []).reduce((n, c) => n + (Number(c.files) || 0), 0);
        toast(`已复制 ${done} 个图库/子图库（${files} 个文件）到「收藏夹」，原目录保留` +
          (bad ? `，${bad} 个失败` : '') + '（Backspace 可撤回）', 'ok');
      } else {
        const data = await POST('/api/favorite', { ids });
        const done = (data.copied || []).length;
        const bad = (data.errors || []).length;
        toast(`已复制 ${done} 张到「收藏夹」（原照片保留）${bad ? `，${bad} 张跳过/失败` : ''}`, 'ok');
      }
      clearSelection();
      await refreshState();
      await refreshCurrentView();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function favoriteCurrent() {
    const R = S.sort;
    if (!R) return;
    if (R.busy) { toast('上一步还在处理，稍等一下再按', ''); return; }
    const photo = R.items[R.cursor];
    if (!photo) { toast('没有可收藏的照片', 'error'); return; }
    if (R.source && R.source.kind === 'favorites') {
      toast('这张照片已经在收藏夹里了', '');
      return;
    }
    R.busy = true;
    let released = false;
    try {
      released = await releaseSortVideo();
      const data = await POST('/api/favorite', { ids: [photo.id] });
      const done = (data.copied || []).length;
      const bad = (data.errors || []).length;
      toast(`已复制 ${done} 个到「收藏夹」（原文件保留）${bad ? `，${bad} 个跳过/失败` : ''}`, 'ok');
      await refreshState();
    } catch (e) {
      toast(e.message, 'error');
    } finally {
      if (released && S.sort === R) renderSort();
      R.busy = false;
    }
  }

  // --------------------------------------------------------------- 左键拉框多选（Marquee）
  const marquee = {
    pending: false, active: false, startX: 0, startY: 0, lastX: 0, lastY: 0,
    base: null, container: null, raf: 0, suppressUntil: 0,
  };

  function marqueeContainerFor(target) {
    if (!(target instanceof Element)) return null;
    if (target.closest('button, a, input, textarea, select, .modal, .ctx-menu, .trash-row')) {
      return null;
    }
    return target.closest('#timeline, #browse-photos, #unclassified-grid, #favorites-grid, #card-grid, #browse-dirs');
  }

  function marqueeRect() {
    const x1 = Math.min(marquee.startX, marquee.lastX);
    const y1 = Math.min(marquee.startY, marquee.lastY);
    const x2 = Math.max(marquee.startX, marquee.lastX);
    const y2 = Math.max(marquee.startY, marquee.lastY);
    return { left: x1, top: y1, right: x2, bottom: y2, width: x2 - x1, height: y2 - y1 };
  }

  function paintMarquee() {
    marquee.raf = 0;
    if (!marquee.active) return;
    const rect = marqueeRect();
    const box = $('#marquee-box');
    box.style.left = `${rect.left}px`;
    box.style.top = `${rect.top}px`;
    box.style.width = `${rect.width}px`;
    box.style.height = `${rect.height}px`;
    const keys = new Set(marquee.base || []);
    if (marquee.container) {
      marquee.container.querySelectorAll('.photo-card, .cat-card[data-dir]').forEach((card) => {
        const r = card.getBoundingClientRect();
        if (r.left < rect.right && r.right > rect.left
            && r.top < rect.bottom && r.bottom > rect.top) {
          const key = cardSelectionKey(card);
          if (key) keys.add(key);
        }
      });
    }
    applyMarqueeSelection(keys, marquee.container);
  }

  function cancelMarquee() {
    if (!marquee.pending && !marquee.active) return;
    marquee.pending = false;
    marquee.active = false;
    marquee.container = null;
    marquee.base = null;
    if (marquee.raf) { cancelAnimationFrame(marquee.raf); marquee.raf = 0; }
    $('#marquee-box').classList.add('hidden');
    document.body.classList.remove('marquee-active');
    updateSelectionButtons();
  }

  function installMarquee() {
    document.addEventListener('mousedown', (e) => {
      if (e.button !== 0) return;
      if (!$('#modal').classList.contains('hidden')
          || !$('#choice-modal').classList.contains('hidden')
          || !$('#prompt-modal').classList.contains('hidden')
          || !$('#classify-modal').classList.contains('hidden')
          || !$('#hotkey-modal').classList.contains('hidden')
          || !$('#feed-modal').classList.contains('hidden')
          || !$('#preview-modal').classList.contains('hidden')) {
        return;
      }
      const container = marqueeContainerFor(e.target);
      if (!container) return;
      marquee.pending = true;
      marquee.active = false;
      marquee.container = container;
      marquee.startX = e.clientX;
      marquee.startY = e.clientY;
      marquee.lastX = e.clientX;
      marquee.lastY = e.clientY;
      marquee.base = (e.ctrlKey || e.metaKey || e.shiftKey)
        ? new Set(S.selection) : new Set();
    });

    document.addEventListener('mousemove', (e) => {
      if (!marquee.pending) return;
      marquee.lastX = e.clientX;
      marquee.lastY = e.clientY;
      if (!marquee.active) {
        if (Math.abs(e.clientX - marquee.startX) < 5
            && Math.abs(e.clientY - marquee.startY) < 5) {
          return;
        }
        marquee.active = true;
        document.body.classList.add('marquee-active');
        $('#marquee-box').classList.remove('hidden');
      }
      if (!marquee.raf) marquee.raf = requestAnimationFrame(paintMarquee);
    });

    document.addEventListener('mouseup', () => {
      if (!marquee.pending) return;
      if (marquee.active) {
        paintMarquee();                       // 用最后位置定稿
        marquee.suppressUntil = performance.now() + 450;
        setTimeout(() => { marquee.suppressUntil = 0; }, 500);
      }
      marquee.pending = false;
      marquee.active = false;
      marquee.container = null;
      marquee.base = null;
      if (marquee.raf) { cancelAnimationFrame(marquee.raf); marquee.raf = 0; }
      $('#marquee-box').classList.add('hidden');
      document.body.classList.remove('marquee-active');
      updateSelectionButtons();
    });

    document.addEventListener('mouseleave', () => { if (marquee.pending) cancelMarquee(); });
    window.addEventListener('blur', () => { if (marquee.pending) cancelMarquee(); });

    // 拖拽结束后的那一次 click 不能当成「点开照片」或「点空白清空」；
    // 只拦落在照片网格内的那一次 click，顶部「分类/删除/收藏」松手后立刻可用。
    document.addEventListener('click', (e) => {
      if (performance.now() >= marquee.suppressUntil) return;
      const inGrid = e.target instanceof Element
        && e.target.closest('#view-timeline, #view-unclassified, #view-favorites, #view-browse, #view-cards');
      if (inGrid) {
        e.preventDefault();
        e.stopPropagation();
        e.stopImmediatePropagation();
      }
      marquee.suppressUntil = 0;
    }, true);

    // 未开多选时：点击照片浏览区空白处 = 替换本次选中（清空）
    document.addEventListener('click', (e) => {
      if (S.multi || !S.selection.size) return;
      if (!(e.target instanceof Element)) return;
      if (e.target.closest('button, a, input, textarea, select, .photo-card, .modal, .ctx-menu, .trash-row')) {
        return;
      }
      if (!e.target.closest('#view-timeline, #view-unclassified, #view-favorites, #view-browse, #view-cards')) {
        return;
      }
      clearSelection();
    });

    document.addEventListener('selectstart', (e) => {
      if (marquee.active) e.preventDefault();
    });
  }

  // --------------------------------------------------------------- 看原图（大图预览弹窗）
  function previewItemsFor(source) {
    if (!source) return [];
    let items = [];
    if (source.kind === 'timeline') items = (S.timeline && S.timeline.items) || [];
    else if (source.kind === 'unclassified') items = (S.unclassified && S.unclassified.items) || [];
    else if (source.kind === 'favorites') items = (S.favorites && S.favorites.items) || [];
    else if (source.kind === 'dir') items = (S.browse && S.browse.items) || [];
    return items.filter((p) => photoMatchesFilter(p));
  }

  async function previewEnsureMore(source) {
    try {
      if (source.kind === 'timeline' && S.timeline && S.timeline.hasMore) await loadTimeline(false);
      else if (source.kind === 'unclassified' && S.unclassified && S.unclassified.hasMore) {
        await loadUnclassified(false);
      } else if (source.kind === 'favorites' && S.favorites && S.favorites.hasMore) {
        await loadFavorites(false);
      } else if (source.kind === 'dir' && S.browse && S.browse.hasMore) {
        await loadBrowse(false);
      }
    } catch (e) {
      toast(e.message, 'error');
    }
    const P = S.preview;
    if (P) P.items = previewItemsFor(source);
  }

  function openPreview(photo, source) {
    clearSelection();
    const src = { ...(source || {}), media: (source && source.media) || S.mediaFilter };
    const items = previewItemsFor(src);
    let idx = items.findIndex((p) => p.id === photo.id);
    if (idx < 0) {
      items.unshift(photo);
      idx = 0;
    }
    S.preview = {
      source: src, items, cursor: idx, videoId: '', stepSeq: 0, stepLoadingMore: false,
    };
    $('#preview-modal').classList.remove('hidden');
    renderPreview();
  }

  function closePreview() {
    const vid = $('#preview-video');
    blurIfActive(vid);
    releaseMediaEl(vid);
    vid.classList.add('hidden');
    $('#preview-modal').classList.add('hidden');
    const img = $('#preview-img');
    if (img) {
      img.removeAttribute('src');
      img.alt = '';
      img.classList.remove('hidden');
    }
    S.preview = null;
  }

  function renderPreview() {
    const P = S.preview;
    if (!P) return;
    const photo = P.items[P.cursor];
    if (!photo) { closePreview(); return; }
    const total = P.items.length;
    const video = isVideo(photo);
    $('#preview-title').textContent = photo.name;
    $('#preview-meta').textContent =
      `看${video ? '视频' : '原图'} · 第 ${P.cursor + 1} / ${total} 个 · ${photo.rel}`;
    const img = $('#preview-img');
    const vid = $('#preview-video');
    if (video) {
      img.classList.add('hidden');
      img.removeAttribute('src');
      img.alt = '';
      vid.classList.remove('hidden');
      if (P.videoId !== photo.id) {
        releaseMediaEl(vid);
        vid.src = fileUrl(photo);
        vid.dataset.id = photo.id;
        vid.poster = thumbUrl(photo, 640);
        P.videoId = photo.id;
        try { vid.load(); } catch (_) { /* 忽略 */ }
      }
    } else {
      blurIfActive(vid);
      if (P.videoId || vid.getAttribute('src')) {
        releaseMediaEl(vid);
        P.videoId = '';
      }
      vid.classList.add('hidden');
      img.classList.remove('hidden');
      if (img.getAttribute('src') !== fileUrl(photo)) img.src = fileUrl(photo);
      img.alt = photo.name;
    }
    const ctx = modeContextForSource(P.source);
    $('#preview-mode').textContent = ctx.label;
    $('#preview-prev').disabled = P.cursor <= 0;
    const more = !!(previewStateHasMore(P.source));
    $('#preview-next').disabled = P.cursor >= total - 1 && !more;
    const fav = $('#preview-favorite');
    const inFav = P.source && P.source.kind === 'favorites';
    fav.disabled = inFav;
    fav.title = inFav ? '这张已经收藏过了' : '复制一份到收藏夹，原文件保留';
  }

  function previewStateHasMore(source) {
    if (source.kind === 'timeline') return !!(S.timeline && S.timeline.hasMore);
    if (source.kind === 'unclassified') return !!(S.unclassified && S.unclassified.hasMore);
    if (source.kind === 'favorites') return !!(S.favorites && S.favorites.hasMore);
    if (source.kind === 'dir') return !!(S.browse && S.browse.hasMore);
    return false;
  }

  async function previewStep(delta) {
    const P = S.preview;
    if (!P) return;
    let target = P.cursor + delta;
    if (delta > 0 && target >= P.items.length) {
      if (!previewStateHasMore(P.source)) {
        target = P.items.length - 1;
        if (target === P.cursor) return;   // 边界早退：不递增 stepSeq，不打断在途渲染
      } else {
        // 末项还有下一页：先加载再定位；只有确定真的移动后才递增 stepSeq
        if (P.stepLoadingMore) return;
        P.stepLoadingMore = true;
        try {
          await previewEnsureMore(P.source);
        } finally {
          P.stepLoadingMore = false;
        }
        if (S.preview !== P) return;
        target = Math.min(P.cursor + delta, P.items.length - 1);
        if (target === P.cursor) return;
      }
    }
    target = Math.max(0, Math.min(target, P.items.length - 1));
    if (target === P.cursor) return;       // 边界早退：不递增 stepSeq
    const seq = (P.stepSeq = (P.stepSeq || 0) + 1);
    const oldItem = P.items[P.cursor];
    P.cursor = target;                  // 先同步推进目标索引：连点/连按不丢步
    if (oldItem && isVideo(oldItem)) {
      await releasePreviewVideo();      // 旧视频仍完整 pause/移除 src/load 再切
      if (S.preview !== P || P.stepSeq !== seq) return; // 更晚的点击已接管渲染
    }
    if (S.preview !== P) return;
    renderPreview();
  }

  async function previewNextId() {
    const P = S.preview;
    if (!P) return '';
    if (P.cursor >= P.items.length - 1) await previewEnsureMore(P.source);
    const next = P.items[P.cursor + 1];
    return next ? next.id : '';
  }

  async function refreshPreviewAfter(opts = {}) {
    const P = S.preview;
    if (!P) return;
    await refreshState();
    await refreshCurrentView();
    if (!S.preview) return;
    const items = previewItemsFor(P.source);
    P.items = items;
    let idx = -1;
    if (opts.focusId) idx = items.findIndex((p) => p.id === opts.focusId);
    if (idx < 0 && opts.focusRel) idx = items.findIndex((p) => p.rel === opts.focusRel);
    if (idx < 0) {
      closePreview();
      return;
    }
    P.stepSeq = (P.stepSeq || 0) + 1;
    P.cursor = idx;
    renderPreview();
  }

  async function previewClassify() {
    const P = S.preview;
    if (!P) return;
    const photo = P.items[P.cursor];
    if (!photo) return;
    let targets = [];
    try {
      targets = await getTargets();
    } catch (e) {
      toast(e.message, 'error');
      return;
    }
    if (!targets.length) { toast('还没有分类，先添加分类或子图库', 'error'); return; }
    const ctx = modeContextForSource(P.source);
    const choice = await openClassifyPicker(targets, 1, ctx);
    if (!choice) return;
    const target = targets.find((t) => t.path === choice.target);
    const label = target ? (target.name || target.path) : (choice.target || choice.hotkey);
    const nextId = await previewNextId();
    await releasePreviewVideo();
    try {
      const data = await POST('/api/classify', {
        id: photo.id, target: choice.target, mode: choice.mode,
      });
      const moved = data.moved || {};
      const verb = choice.mode === 'copy' ? '复制' : '移动';
      toast(`已${verb}到「${moved.category || label}」` +
        (moved.renamed ? `（同名，改名为 ${moved.dest_name}）` : '') +
        (choice.mode === 'copy' ? '（原照片保留）' : ''), 'ok');
      if (choice.mode === 'move') {
        // 移走当前照片：有下一张就自动切过去，没有则关闭弹窗
        await refreshPreviewAfter({ focusId: nextId });
      } else {
        await refreshPreviewAfter({ focusId: photo.id });
      }
    } catch (e) {
      toast(e.message, 'error');
      if (S.preview) renderPreview();
    }
  }

  async function previewFavorite() {
    const P = S.preview;
    if (!P) return;
    const photo = P.items[P.cursor];
    if (!photo) return;
    if (P.source && P.source.kind === 'favorites') {
      toast('这份已经在收藏夹里了', '');
      return;
    }
    await releasePreviewVideo();
    try {
      const data = await POST('/api/favorite', { ids: [photo.id] });
      const done = (data.copied || []).length;
      const bad = (data.errors || []).length;
      toast(`已复制 ${done} 个到「收藏夹」（原文件保留）${bad ? `，${bad} 个跳过/失败` : ''}`, 'ok');
      await refreshPreviewAfter({ focusId: photo.id });
    } catch (e) {
      toast(e.message, 'error');
      if (S.preview) renderPreview();
    }
  }

  async function previewDelete() {
    const P = S.preview;
    if (!P) return;
    const photo = P.items[P.cursor];
    if (!photo) return;
    const ok = await confirmDialog(
      '删除照片/视频',
      `「${photo.name}」会移入内置回收站（不是直接物理删除），随时可以 Backspace 撤回。`,
      '移入回收站');
    if (!ok) return;
    const nextId = await previewNextId();
    await releasePreviewVideo();
    try {
      const data = await POST('/api/trash', { ids: [photo.id] });
      const bad = (data.errors || []).length;
      toast(`已移入内置回收站${bad ? '（部分失败）' : ''}，按 Backspace 可撤回`, 'ok');
      await refreshPreviewAfter({ focusId: nextId });
    } catch (e) {
      toast(e.message, 'error');
      if (S.preview) renderPreview();
    }
  }

  async function previewUndo() {
    const P = S.preview;
    if (!P) return;
    await releasePreviewVideo();
    try {
      const data = await POST('/api/undo');
      toast(data.detail || '已撤回', 'ok');
      S.targetsCache = null;
      const focusRel = data.focus_rel
        || (data.result && data.result.restored_rel)
        || (data.restored && data.restored[0] && data.restored[0].restored_rel)
        || '';
      const currentId = P.items[P.cursor] ? P.items[P.cursor].id : '';
      await refreshState();
      await refreshCurrentView();
      if (!S.preview) return;
      const items = previewItemsFor(P.source);
      P.items = items;
      let idx = focusRel ? items.findIndex((p) => p.rel === focusRel) : -1;
      if (idx < 0 && currentId) idx = items.findIndex((p) => p.id === currentId);
      if (idx < 0 && items.length) idx = Math.min(P.cursor, items.length - 1);
      if (idx < 0) { closePreview(); return; }
      P.stepSeq = (P.stepSeq || 0) + 1;
      P.cursor = idx;
      renderPreview();
    } catch (e) {
      toast(e.message, 'error');
      if (S.preview) renderPreview();
    }
  }

  async function previewOpenSort() {
    const P = S.preview;
    if (!P) return;
    const photo = P.items[P.cursor];
    if (!photo) return;
    const source = { ...P.source, media: P.source.media || S.mediaFilter };
    await releasePreviewVideo();
    closePreview();
    openSort(source, photo.id);
  }

  // --------------------------------------------------------------- 照片右键级联菜单
  let photoMenu = null;          // { kind:'photo'|'dir', photos:[…] | dirs:[{rel,name}], source, ctx, mode, token }
  let photoSubmenus = [];
  let photoMenuToken = 0;
  let photoMenuBackAt = 0;       // 刚点过「← 返回」的静默期：鼠标还压在上一级那一行上时不立刻重新展开
  let photoMenuOpenedAt = 0;     // 刚弹出的静默期：卡片预览落定引起的滚动不能把菜单自己关掉

  function photoSourceForView() {
    if (S.view === 'timeline') return { kind: 'timeline', title: '时间分类' };
    if (S.view === 'unclassified') return { kind: 'unclassified', title: '未分类' };
    if (S.view === 'favorites') return { kind: 'favorites', title: '收藏夹' };
    if (S.view === 'browse') {
      return { kind: 'dir', rel: S.browse ? S.browse.rel : '', title: S.browse ? S.browse.title : '' };
    }
    return { kind: 'dir' };
  }

  // 右键「作用于选中项」：只有当前视图里的照片/图库卡片才能进批量集合，
  // 照片和文件夹绝不混批（右键照片只取照片，右键文件夹只取文件夹）。
  function photosForView() {
    if (S.view === 'timeline') return (S.timeline && S.timeline.items) || [];
    if (S.view === 'unclassified') return (S.unclassified && S.unclassified.items) || [];
    if (S.view === 'favorites') return (S.favorites && S.favorites.items) || [];
    if (S.view === 'browse') return (S.browse && S.browse.items) || [];
    return [];
  }

  function dirCardsForView() {
    const host = S.view === 'cards' ? $('#card-grid')
      : (S.view === 'browse' ? $('#browse-dirs') : null);
    if (!host) return [];
    return $$('.cat-card[data-dir]', host).map((card) => {
      const title = card.querySelector('h3');
      return {
        rel: card.dataset.dir,
        name: card.dataset.title || (title ? title.textContent : card.dataset.dir),
      };
    });
  }

  function selectedPhotosOfView() {
    const byId = new Map(photosForView().map((p) => [p.id, p]));
    return selectedOf('photo:').map((id) => byId.get(id)).filter(Boolean);
  }

  function selectedDirsOfView() {
    const byRel = new Map(dirCardsForView().map((d) => [d.rel, d]));
    return selectedOf('dir:').map(
      (rel) => byRel.get(rel) || { rel, name: String(rel).split('/').pop() });
  }

  // 右键落在未选中项上：按桌面习惯只选中这一项（替换旧选中）。
  function selectOnly(key) {
    clearSelection();
    S.selection.add(key);
    S.anchorKey = key;
    $$('.photo-card, .cat-card[data-dir]').forEach((card) => paintCardByKey(card));
    updateSelectionButtons();
  }

  function placePhotoMenu(menu, x, y) {
    menu.classList.remove('hidden');
    menu.style.left = '0px';
    menu.style.top = '0px';
    const rect = menu.getBoundingClientRect();
    menu.style.left = `${Math.max(8, Math.min(x, window.innerWidth - rect.width - 8))}px`;
    menu.style.top = `${Math.max(8, Math.min(y, window.innerHeight - rect.height - 8))}px`;
  }

  function placePhotoSubmenu(menu, anchor) {
    document.body.appendChild(menu);
    const rect = menu.getBoundingClientRect();
    let left = anchor.right + 2;
    if (left + rect.width > window.innerWidth - 8) {
      left = Math.max(8, anchor.left - rect.width - 2);
    }
    let top = anchor.top;
    if (top + rect.height > window.innerHeight - 8) {
      top = Math.max(8, window.innerHeight - rect.height - 8);
    }
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;
  }

  function closePhotoMenu() {
    photoMenuToken += 1;
    photoMenu = null;
    const root = $('#photo-ctx-menu');
    if (root) root.classList.add('hidden');
    photoSubmenus.forEach((el) => el.remove());
    photoSubmenus = [];
  }

  function showItemMenu(state, x, y) {
    photoMenu = state;
    const menu = $('#photo-ctx-menu');
    const count = state.kind === 'photo' ? state.photos.length : state.dirs.length;
    const multi = count > 1;
    const classify = menu.querySelector('button[data-action="classify"]');
    const fav = menu.querySelector('button[data-action="favorite"]');
    const rename = menu.querySelector('button[data-action="rename"]');
    const del = menu.querySelector('button[data-action="delete"]');
    const classifyText = classify.querySelector('span');
    if (classifyText) classifyText.textContent = multi ? `分类（已选 ${count} 项）` : '分类';
    if (state.kind === 'photo') {
      fav.textContent = multi
        ? `收藏（复制 ${count} 张到收藏夹）` : '收藏（复制移入收藏夹）';
      del.textContent = multi
        ? `删除（${count} 项，移入回收站）` : '删除（移入回收站）';
      const inFav = state.source.kind === 'favorites';
      fav.disabled = inFav;
      fav.title = inFav ? '这些照片已经在收藏夹里了' : '复制一份到收藏夹，原照片保留';
    } else {
      fav.textContent = multi
        ? `收藏（复制 ${count} 个图库到收藏夹）` : '收藏（复制到收藏夹）';
      del.textContent = multi
        ? `删除（${count} 个图库，安全删除）` : '删除图库/子图库（安全删除）';
      fav.disabled = false;
      fav.title = '复制整个目录到收藏夹，原目录保留';
    }
    // 多选时批量重命名没有意义：只保留 分类▸/收藏/删除，单选才给重命名。
    rename.classList.toggle('hidden', multi);
    placePhotoMenu(menu, x, y);
    photoMenuOpenedAt = Date.now();
    const first = Array.from(menu.querySelectorAll('button'))
      .find((btn) => !btn.classList.contains('hidden') && !btn.disabled);
    if (first) first.focus();
  }

  function openPhotoMenu(photo, x, y) {
    closePhotoMenu();
    closeCardMenu();
    closeSubMenu();
    const source = photoSourceForView();
    const ctx = modeContextForSource(source);
    const key = PHOTO_KEY(photo.id);
    let photos = [];
    if (S.selection.has(key) && !selectedOf('dir:').length) {
      photos = selectedPhotosOfView();
    }
    if (!photos.length) {
      selectOnly(key);                       // 右键未选中项：替换旧选中，只操作这一项
      photos = [photo];
    }
    showItemMenu({
      kind: 'photo', photos, source, ctx,
      mode: ctx.modes.includes(ctx.default) ? ctx.default : ctx.modes[0],
      token: ++photoMenuToken,
    }, x, y);
  }

  function openDirMenu(rel, name, x, y) {
    closePhotoMenu();
    closeCardMenu();
    closeSubMenu();
    const source = { kind: 'dir', rel };
    const ctx = modeContextForSource(source);
    const key = DIR_KEY(rel);
    let dirs = [];
    if (S.selection.has(key) && !selectedOf('photo:').length) {
      dirs = selectedDirsOfView();
    }
    if (!dirs.length) {
      selectOnly(key);                       // 右键未选中项：替换旧选中，只操作这一项
      dirs = [{ rel, name }];
    }
    showItemMenu({
      kind: 'dir', dirs, source, ctx,
      mode: ctx.modes.includes(ctx.default) ? ctx.default : ctx.modes[0],
      token: ++photoMenuToken,
    }, x, y);
  }

  function trimPhotoSubmenus(level) {
    // level = 当前行的层级（根菜单里的分类目标行是 2）；删掉它的子级及更深的浮层
    while (photoSubmenus.length > Math.max(0, level - 1)) {
      photoSubmenus.pop().remove();
    }
  }

  // 每一级子菜单顶部的「← 返回」：只收起当前这一级，退回到上一级菜单（不关整个右键菜单）。
  function makeCtxBackButton(level, onBack) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ctx-back';
    btn.dataset.action = 'back';
    btn.dataset.backLevel = String(level);
    btn.textContent = '← 返回';
    btn.title = level > 1 ? '收起这一级，回到上一级菜单' : '收起这一级，回到右键菜单';
    btn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      onBack();
    });
    return btn;
  }

  function photoMenuBackFrom(menu, anchorRow) {
    // 用浮层栈里的真实位置算深度：`trimPhotoSubmenus(N)` 会保留 N-1 层，
    // 想「只收起当前这一级」就传 (index + 1)。dataset.menuLevel 只作调试标签，
    // 它从三级开始会跟着行的 level 漂移，不能拿来算深度。
    const idx = photoSubmenus.indexOf(menu);
    const depth = idx >= 0 ? idx + 1 : Math.max(1, Number(menu && menu.dataset.menuLevel) || 1);
    photoMenuBackAt = Date.now() + 300;   // 300ms 静默期：鼠标扫过上一级锚点行不会立刻又展开
    trimPhotoSubmenus(depth);         // 只收起这一级和更深的浮层，上一级保持打开
    const back = anchorRow && anchorRow.isConnected ? anchorRow : null;
    if (back) {
      back.focus();                   // 焦点稳稳停在上一级的那一行上
      return;
    }
    const root = $('#photo-ctx-menu');
    if (root && !root.classList.contains('hidden')) {
      const first = root.querySelector('button[data-action="classify"]');
      if (first) first.focus();
    }
  }

  function buildTargetTree(targets) {
    const root = { children: new Map() };
    (targets || []).forEach((t) => {
      const parts = String(t.path || '').split('/').filter(Boolean);
      if (!parts.length) return;
      let node = root;
      let prefix = '';
      parts.forEach((part, i) => {
        prefix = prefix ? `${prefix}/${part}` : part;
        if (!node.children.has(part)) {
          node.children.set(part, { name: part, target: null, children: new Map() });
        }
        node = node.children.get(part);
        if (i === parts.length - 1) node.target = t;
      });
    });
    return root;
  }

  async function openClassifyMenu(anchorRow) {
    const state = photoMenu;
    if (!state) return;
    const token = state.token;
    trimPhotoSubmenus(1);
    const menu = document.createElement('div');
    menu.className = 'ctx-menu ctx-submenu';
    menu.dataset.menuLevel = '1';
    const loading = document.createElement('div');
    loading.className = 'ctx-loading';
    loading.textContent = '正在加载图库…';
    menu.appendChild(loading);
    placePhotoSubmenu(menu, anchorRow.getBoundingClientRect());
    photoSubmenus.push(menu);

    let targets = [];
    try {
      targets = await getTargets();
    } catch (e) {
      loading.textContent = e.message || '图库加载失败';
      return;
    }
    if (!photoMenu || photoMenu.token !== token || !menu.isConnected) return;
    if (state.kind === 'dir') {
      // 批量移动/复制目录：目标不能是任何一个已选目录自身或其子目录（防自嵌套）。
      const chosen = state.dirs.map((d) => d.rel);
      targets = targets.filter((t) => !chosen.some(
        (rel) => t.path === rel || String(t.path || '').startsWith(rel + '/')));
    }
    menu.innerHTML = '';
    menu.appendChild(makeCtxBackButton(1, () => photoMenuBackFrom(menu, anchorRow)));
    if (state.ctx.modes.length > 1) {
      const bar = document.createElement('div');
      bar.className = 'ctx-mode';
      state.ctx.modes.forEach((mode) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.dataset.mode = mode;
        btn.className = state.mode === mode ? 'is-active' : '';
        btn.textContent = mode === 'copy' ? '复制到' : '移动到';
        btn.addEventListener('click', (ev) => {
          ev.stopPropagation();
          if (!photoMenu) return;
          photoMenu.mode = mode;
          openClassifyMenu(anchorRow);
        });
        bar.appendChild(btn);
      });
      menu.appendChild(bar);
    } else {
      const label = document.createElement('span');
      label.className = 'ctx-mode-label';
      label.textContent = state.ctx.default === 'copy'
        ? '复制到（时间库只复制）' : '移动到（未分类只移动）';
      menu.appendChild(label);
    }
    const tree = buildTargetTree(targets);
    appendPhotoTargetRows(menu, tree, 2, anchorRow);
    // 加了「← 返回」和目标行后菜单才定型：按真实高度再摆一次，别让最底部越出窗口
    placePhotoSubmenu(menu, anchorRow.getBoundingClientRect());
  }

  function appendPhotoTargetRows(host, node, level, parentRow) {
    node.children.forEach((child) => {
      const hasChildren = child.children.size > 0;
      const row = document.createElement('button');
      row.type = 'button';
      row.className = 'ctx-target';
      row.dataset.target = child.target ? child.target.path : '';
      row.dataset.level = String(level);
      row.title = child.target ? child.target.path : child.name;
      const name = document.createElement('span');
      name.className = 'ctx-target-name';
      name.textContent = child.name;
      row.appendChild(name);
      if (hasChildren) {
        const arrow = document.createElement('span');
        arrow.className = 'ctx-arrow';
        arrow.textContent = '▸';
        row.appendChild(arrow);
      }
      row.addEventListener('mouseenter', () => {
        if (!photoMenu) return;
        if (Date.now() < photoMenuBackAt) return;   // 刚点过「← 返回」：别立刻又展开这一级
        trimPhotoSubmenus(level);
        if (hasChildren) openNestedPhotoMenu(row, child, level + 1);
      });
      row.addEventListener('click', (e) => {
        e.stopPropagation();
        if (!child.target || !photoMenu) return;
        classifyFromPhotoMenu(child.target.path);
      });
      host.appendChild(row);
    });
  }

  function openNestedPhotoMenu(anchorRow, node, level) {
    if (!photoMenu || !node.children.size) return;
    const menu = document.createElement('div');
    menu.className = 'ctx-menu ctx-submenu';
    menu.dataset.menuLevel = String(level);
    menu.appendChild(makeCtxBackButton(level, () => photoMenuBackFrom(menu, anchorRow)));
    appendPhotoTargetRows(menu, node, level, anchorRow);
    placePhotoSubmenu(menu, anchorRow.getBoundingClientRect());
    photoSubmenus.push(menu);
  }

  async function classifyFromPhotoMenu(targetPath) {
    const state = photoMenu;
    if (!state) return;
    const mode = state.mode;
    closePhotoMenu();
    try {
      if (state.kind === 'dir') {
        // 先移更深的目录再移父目录：同时选中父/子目录时也能整批成功。
        const rels = state.dirs.map((d) => d.rel)
          .sort((a, b) => b.split('/').length - a.split('/').length);
        const data = await POST('/api/dir/classify', { rels, target: targetPath, mode });
        const done = (data.results || []).length;
        const bad = (data.errors || []).length;
        const verb = mode === 'copy' ? '复制' : '移动';
        toast(`已把 ${done} 个图库/子图库${verb}到「${targetPath}」` +
          (mode === 'copy' ? '（原目录保留）' : '') +
          (bad ? `，${bad} 个失败` : '') + '（Backspace 一次撤整批）', 'ok');
        clearSelection();
        S.targetsCache = null;
        await refreshState();
        await refreshCurrentView();
        return;
      }
      const ids = state.photos.map((p) => p.id);
      const data = await POST('/api/classify/batch', { ids, mode, target: targetPath });
      const done = (data.moved || []).length;
      const bad = (data.errors || []).length;
      const renamed = (data.moved || []).filter((m) => m.renamed).length;
      const verb = mode === 'copy' ? '复制' : '移动';
      const cat = data.category || {};
      const label = cat.name || cat.folder || targetPath;
      toast(`已把 ${done} 张照片${verb}到「${label}」` +
        (renamed ? `（${renamed} 张同名，已自动加序号）` : '') +
        (mode === 'copy' ? '（原照片保留）' : '') +
        (bad ? `，${bad} 张失败` : '') + '（Backspace 可整批撤回）', 'ok');
      clearSelection();
      S.targetsCache = null;
      await refreshState();
      await refreshCurrentView();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function favoriteFromPhotoMenu() {
    const state = photoMenu;
    if (!state) return;
    const source = state.source;
    closePhotoMenu();
    try {
      if (state.kind === 'dir') {
        const rels = state.dirs.map((d) => d.rel);
        const data = await POST('/api/dir/favorite', { rels });
        const done = (data.copied || []).length;
        const files = (data.copied || []).reduce((n, c) => n + (Number(c.files) || 0), 0);
        const bad = (data.errors || []).length;
        toast(`已复制 ${done} 个图库/子图库（${files} 个文件）到「收藏夹」，原目录保留` +
          (bad ? `，${bad} 个失败` : '') + '（Backspace 一次撤整批）', 'ok');
      } else {
        if (source.kind === 'favorites') {
          toast('这些照片已经在收藏夹里了', '');
          return;
        }
        const ids = state.photos.map((p) => p.id);
        const data = await POST('/api/favorite', { ids });
        const done = (data.copied || []).length;
        const bad = (data.errors || []).length;
        toast(`已复制 ${done} 张到「收藏夹」（原照片保留）` +
          (bad ? `，${bad} 张跳过/失败` : ''), 'ok');
      }
      clearSelection();
      await refreshState();
      await refreshCurrentView();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function deleteFromPhotoMenu() {
    const state = photoMenu;
    if (!state) return;
    if (state.kind === 'dir') {
      const dirs = state.dirs.slice()
        .sort((a, b) => b.rel.split('/').length - a.rel.split('/').length);
      closePhotoMenu();
      if (dirs.length === 1) {
        await deleteDirectoryInteractive(dirs[0].rel);
        clearSelection();                    // 目录没了，别留失效选中把顶部按钮点亮
        return;
      }
      const okAll = await confirmDialog(
        '批量删除图库/子图库',
        `将安全删除 ${dirs.length} 个图库/子图库：${dirs.map((d) => d.name).join('、')}。\n` +
        '空目录直接移除；非空目录会再逐个问「移回未分类」还是「移入回收站」，绝不直接物理删除。',
        '继续');
      if (!okAll) return;
      for (const d of dirs) {
        await deleteDirectoryInteractive(d.rel, { refresh: false });
      }
      clearSelection();
      await refreshState();
      await refreshCurrentView();
      return;
    }
    const photos = state.photos.slice();
    closePhotoMenu();
    const label = photos.length > 1
      ? `${photos.length} 张照片` : `「${photos[0].name}」`;
    const ok = await confirmDialog(
      '删除照片',
      `${label}会移入内置回收站（不是直接物理删除），随时可以 Backspace 撤回。`,
      '移入回收站');
    if (!ok) return;
    try {
      const data = await POST('/api/trash', { ids: photos.map((p) => p.id) });
      const bad = (data.errors || []).length;
      toast(`已移入内置回收站${bad ? `（${bad} 张失败）` : ''}，按 Backspace 可撤回`, 'ok');
      clearSelection();
      await refreshState();
      await refreshCurrentView();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  function renameFromPhotoMenu() {
    const state = photoMenu;
    if (!state) return;
    closePhotoMenu();
    if (state.kind === 'dir') {
      if (state.dirs.length === 1) renameDirectory(state.dirs[0].rel, state.dirs[0].name);
    } else if (state.photos.length === 1) {
      renamePhoto(state.photos[0]);
    }
  }

  async function renameDirectory(rel, currentName) {
    try {
      await promptDialog({
        title: '重命名图库/子图库',
        label: '新名字（目录改名；同名文件夹绝不合并）',
        value: currentName || '',
        okLabel: '重命名',
        onSubmit: async (name) => {
          const data = await POST('/api/dir/rename', { rel, name });
          applyState(data.state);
          S.targetsCache = null;
          toast(`已重命名为「${name}」`, 'ok');
          await refreshCurrentView();
          return data;
        },
      });
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function deleteDirectoryInteractive(rel, opts = {}) {
    try {
      let data = null;
      try {
        data = await POST('/api/dir/delete', { rel });
      } catch (e) {
        if (e.status !== 409 || !e.data || e.data.count === undefined) throw e;
        const d = e.data;
        const bits = [`${Number(d.count) || 0} 张照片`];
        if (Number(d.dirs)) bits.push(`${d.dirs} 个子文件夹`);
        const mode = await choiceDialog({
          title: '删除图库/子图库',
          text: `这个目录里还有 ${bits.join('、')}。\n请选择怎么处理（都不会直接物理删除）：\n` +
            '· 移回未分类 = 平铺进 `未分类` 文件夹，同名自动加序号\n' +
            '· 移入回收站 = 进内置回收站，随时能还原',
          aLabel: '移回未分类',
          bLabel: '移入回收站',
        });
        if (!mode) return false;
        data = await POST('/api/dir/delete', { rel, mode });
      }
      const moved = Number((data.deleted && data.deleted.moved || []).length)
        || Number(data.moved_count) || 0;
      const trashed = Number(data.trashed_count) || 0;
      const extra = moved ? `，${moved} 个文件已移回未分类`
        : (trashed ? `，${trashed} 个文件已移入回收站` : '');
      toast(`已删除图库/子图库${extra}`, 'ok');
      applyState(data.state);
      S.targetsCache = null;
      if (opts.refresh !== false) await refreshCurrentView();
      return true;
    } catch (e) {
      toast(e.message, 'error');
      return false;
    }
  }

  // --------------------------------------------------------------- 大图分拣页
  let sortToken = 0;

  async function openSort(source, focusId) {
    const token = ++sortToken;
    const sortSource = {
      ...(source || {}),
      media: (source && source.media) || S.mediaFilter || 'all',
    };
    const ctx = modeContextForSource(sortSource);
    releaseMediaEl($('#sort-video'));
    S.sort = {
      source: sortSource, items: [], total: 0, hasMore: true, loading: false,
      cursor: 0, busy: false, filmCount: -1, imgKey: '', videoId: '',
      mode: ctx.default,
    };
    setMulti(false, { silent: true });
    showView('sort');
    renderHotkeys();
    renderSortMode();
    await loadSort(true, false, token);
    if (token !== sortToken) return;
    if (focusId) {
      let idx = S.sort.items.findIndex((p) => p.id === focusId);
      let guard = 0;
      while (idx < 0 && S.sort.hasMore && guard < 5) {
        await loadSort(false, false, token);
        if (token !== sortToken) return;
        idx = S.sort.items.findIndex((p) => p.id === focusId);
        guard += 1;
      }
      if (idx >= 0) S.sort.cursor = idx;
    }
    renderSort();
  }

  async function loadSort(reset, render = true, token = sortToken) {
    const R = S.sort;
    if (!R || R.loading) return;
    if (!reset && !R.hasMore) return;
    R.loading = true;
    try {
      const data = await fetchSortPage(R.source, reset ? 0 : R.items.length, 300);
      if (token !== sortToken) return;
      if (reset) { R.items = []; R.cursor = 0; R.filmCount = -1; }
      const known = new Set(R.items.map((p) => p.id));
      (data.photos || []).forEach((p) => { if (!known.has(p.id)) R.items.push(p); });
      R.total = Number(data.total) || R.items.length;
      R.hasMore = !!data.has_more;
      if (R.cursor >= R.items.length) R.cursor = Math.max(0, R.items.length - 1);
      if (render) renderSort();
    } catch (e) {
      if (token !== sortToken) return;
      toast(e.message, 'error');
    } finally {
      R.loading = false;
    }
  }

  async function fetchSortPage(source, offset, limit) {
    const media = source.media || 'all';
    if (source.kind === 'unclassified') {
      const d = await GET('/api/unclassified', { offset, limit, media });
      return { photos: d.photos || [], total: d.total, has_more: d.has_more };
    }
    if (source.kind === 'favorites') {
      const d = await GET('/api/favorites', { offset, limit, media });
      return { photos: d.photos || [], total: d.total, has_more: d.has_more };
    }
    if (source.kind === 'category') {
      const d = await GET('/api/category', { hotkey: source.hotkey, offset, limit, media });
      const photos = [];
      (d.groups || []).forEach((g) => (g.photos || []).forEach((p) => photos.push(p)));
      return { photos, total: d.total, has_more: d.has_more };
    }
    if (source.kind === 'dir') {
      const d = await GET('/api/browse', { dir: source.rel, offset, limit, media });
      return { photos: d.photos || [], total: d.total, has_more: d.has_more };
    }
    if (source.kind === 'timeline') {
      const d = await GET('/api/timeline', { offset, limit, media });
      const photos = [];
      (d.groups || []).forEach((g) => (g.photos || []).forEach((p) => photos.push(p)));
      return { photos, total: d.total, has_more: d.has_more };
    }
    throw new Error('未知的分拣来源');
  }

  function renderHotkeys() {
    const host = $('#hotkey-slots');
    if (!host) return;
    const cats = hotkeySlots();
    host.innerHTML = '';
    cats.forEach((c) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'slot';
      btn.dataset.hotkey = c.hotkey;
      btn.dataset.slotId = c.id || '';
      const label = c.is_top === false ? `${c.name}` : c.name;
      btn.innerHTML = `<span class="slot-key">${esc(c.hotkey)}</span>
        <span class="slot-label">${esc(label)}</span>`;
      btn.title = `按 ${c.hotkey} 归到「${c.folder}」`;
      btn.addEventListener('click', () => classifyCurrent(c.hotkey));
      host.appendChild(btn);
    });
    const hint = $('#sort-hint-keys');
    if (hint) {
      hint.textContent = cats.length
        ? `${cats.map((c) => c.hotkey).join(' / ')} 归类`
        : '还没有绑定快捷键（设置里点一行图库直接按键）';
    }
  }

  function renderSortMode() {
    const R = S.sort;
    if (!R) return;
    const ctx = modeContextForSource(R.source);
    if (!ctx.modes.includes(R.mode)) R.mode = ctx.default;
    $('#sort-mode-label').textContent = ctx.label;
    const chip = $('#sort-media-chip');
    if (chip) {
      const media = (R.source && R.source.media) || 'all';
      chip.classList.toggle('hidden', media === 'all');
      chip.textContent = media === 'video' ? '仅视频分拣'
        : (media === 'image' ? '仅图片分拣' : '');
    }
    const sw = $('#sort-mode-switch');
    sw.innerHTML = '';
    if (ctx.modes.length > 1) {
      sw.classList.remove('hidden');
      ctx.modes.forEach((mode) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.dataset.mode = mode;
        btn.className = 'mode-btn' + (R.mode === mode ? ' is-active' : '');
        btn.textContent = modeLabel(mode);
        btn.addEventListener('click', () => {
          R.mode = mode;
          renderSortMode();
        });
        sw.appendChild(btn);
      });
    } else {
      sw.classList.add('hidden');
    }
    const fav = $('#btn-sort-favorite');
    if (fav) fav.disabled = !!(R.source && R.source.kind === 'favorites');
  }

  function renderSort() {
    const R = S.sort;
    if (!R) return;
    const cur = R.items[R.cursor];
    const img = $('#sort-img');
    const vid = $('#sort-video');
    if (!cur) {
      blurIfActive(vid);
      releaseMediaEl(vid);
      vid.classList.add('hidden');
      vid.dataset.id = '';
      R.videoId = '';
      img.classList.add('hidden');
      img.removeAttribute('src');
      img.alt = '';
      img.dataset.id = '';
      R.imgKey = '';
      $('#sort-empty').classList.remove('hidden');
      $('#sort-meta').classList.add('hidden');
      const media = (R.source && R.source.media) || 'all';
      if (media !== 'all') {
        $('#sort-empty-title').textContent =
          `当前筛选「${mediaLabel(media)}」下没有可分类的内容`;
        $('#sort-empty-text').textContent =
          '点左上角「← 返回」切换筛选或换一个文件夹；不会影响图库里的其它文件。';
      } else {
        const copy = SORT_EMPTY[R.source.kind] || SORT_EMPTY.dir;
        $('#sort-empty-title').textContent = copy[0];
        $('#sort-empty-text').textContent = copy[1];
      }
    } else if (isVideo(cur)) {
      img.classList.add('hidden');
      img.removeAttribute('src');
      img.alt = '';
      img.dataset.id = '';
      img.dataset.media = 'video';
      R.imgKey = '';
      vid.classList.remove('hidden');
      vid.dataset.media = 'video';
      if (R.videoId !== cur.id) {
        releaseMediaEl(vid);
        vid.src = fileUrl(cur);
        vid.dataset.id = cur.id;
        vid.poster = thumbUrl(cur, 640);
        R.videoId = cur.id;
        try { vid.load(); } catch (_) { /* 忽略 */ }
      }
      $('#sort-empty').classList.add('hidden');
      $('#sort-meta').classList.remove('hidden');
      $('#sort-name').textContent = cur.name;
      $('#sort-counter').textContent = `${R.cursor + 1} / ${R.total || R.items.length}`;
    } else {
      blurIfActive(vid);
      if (R.videoId || vid.getAttribute('src')) {
        releaseMediaEl(vid);
        R.videoId = '';
      }
      vid.classList.add('hidden');
      vid.dataset.id = '';
      img.classList.remove('hidden');
      img.dataset.media = 'image';
      if (R.imgKey !== cur.id) {
        img.src = fileUrl(cur);
        img.dataset.id = cur.id;
        R.imgKey = cur.id;
      }
      img.alt = cur.name;
      $('#sort-empty').classList.add('hidden');
      $('#sort-meta').classList.remove('hidden');
      $('#sort-name').textContent = cur.name;
      $('#sort-counter').textContent = `${R.cursor + 1} / ${R.total || R.items.length}`;
    }
    renderFilmstrip(false);
  }

  function renderFilmstrip(force) {
    const R = S.sort;
    const strip = $('#filmstrip');
    if (!R || !strip) return;
    if (force || R.filmCount !== R.items.length) {
      strip.innerHTML = '';
      if (!R.items.length) {
        const empty = document.createElement('div');
        empty.className = 'filmstrip-empty';
        empty.textContent = '没有可预览的照片';
        strip.appendChild(empty);
      }
      R.items.forEach((photo, i) => {
        const item = document.createElement('button');
        item.type = 'button';
        item.className = 'film-item' + (i === R.cursor ? ' is-current' : '');
        item.dataset.index = String(i);
        item.title = photo.name;
        const im = document.createElement('img');
        im.loading = 'lazy';
        im.alt = photo.name;
        im.src = thumbUrl(photo, 160);
        im.addEventListener('error', () => { im.remove(); });
        item.appendChild(im);
        item.dataset.media = isVideo(photo) ? 'video' : 'image';
        if (isVideo(photo)) {
          const badge = document.createElement('span');
          badge.className = 'video-badge';
          badge.textContent = '▶';
          badge.title = '视频';
          item.appendChild(badge);
        }
        item.addEventListener('click', () => {
          R.cursor = i;
          renderSort();
        });
        strip.appendChild(item);
      });
      R.filmCount = R.items.length;
    }
    $$('.film-item', strip).forEach((el) => {
      el.classList.toggle('is-current', Number(el.dataset.index) === R.cursor);
    });
    scrollFilmToCurrent();
  }

  function scrollFilmToCurrent() {
    const strip = $('#filmstrip');
    if (!strip) return;
    const cur = strip.querySelector('.film-item.is-current');
    if (!cur) { strip.scrollLeft = 0; return; }
    const stripRect = strip.getBoundingClientRect();
    const curRect = cur.getBoundingClientRect();
    const delta = (curRect.left - stripRect.left) + strip.scrollLeft;
    const target = delta - (strip.clientWidth - cur.offsetWidth) / 2;
    strip.scrollLeft = Math.max(0, target);
  }

  function hotkeyInfo(hotkey) {
    const low = String(hotkey || '').toLowerCase();
    return hotkeySlots().find((c) => String(c.hotkey || '').toLowerCase() === low) || null;
  }

  async function classifyCurrent(hotkey) {
    const R = S.sort;
    if (!R) return;
    if (R.busy) { toast('上一步还在处理，稍等一下再按', ''); return; }
    const cat = hotkeyInfo(hotkey);
    if (!cat) {
      toast(`快捷键 ${hotkey} 还没有绑定分类/子图库（点「快捷键 / 图库设置」）`, 'error');
      return;
    }
    const photo = R.items[R.cursor];
    if (!photo) { toast('没有可归类的照片', 'error'); return; }
    const mode = R.mode || modeContextForSource(R.source).default;
    R.busy = true;
    let released = false;
    try {
      released = await releaseSortVideo();
      const data = await POST('/api/classify', {
        id: photo.id, hotkey: String(hotkey), mode,
      });
      const moved = data.moved || {};
      const verb = mode === 'copy' ? '复制' : '归类';
      toast(`已${verb}到「${moved.category || cat.name}」` +
        (moved.renamed ? `（同名，改名为 ${moved.dest_name}）` : '') +
        (mode === 'copy' ? '（原照片保留）' : ''), 'ok');
      if (mode === 'move') {
        R.total = Math.max(0, R.total - 1);
        R.items.splice(R.cursor, 1);
        R.filmCount = -1;
        if (R.cursor >= R.items.length) R.cursor = Math.max(0, R.items.length - 1);
        renderSort();
        await maybeLoadMoreSort();
      } else if (released) {
        renderSort();
      }
      await refreshState();
    } catch (e) {
      toast(e.message, 'error');
      if (released && S.sort === R) renderSort();
    } finally {
      R.busy = false;
    }
  }

  // 手机分拣页底部「分类」按钮选择目标后的归类（复用现有分拣流程与 releaseSortVideo）
  async function sortClassifyTarget(targetPath, mode) {
    const R = S.sort;
    if (!R) return false;
    if (R.busy) { toast('上一步还在处理，稍等一下再按', ''); return false; }
    const photo = R.items[R.cursor];
    if (!photo) { toast('没有可归类的照片', 'error'); return false; }
    if (!targetPath) { toast('请选择分类图库', 'error'); return false; }
    const chosen = mode || R.mode || modeContextForSource(R.source).default;
    let label = targetPath;
    try {
      const targets = await getTargets();
      const target = targets.find((t) => t.path === targetPath);
      if (target) label = target.name || target.path;
    } catch (_) { /* 标签只是展示，接口仍按 path 归类 */ }
    R.busy = true;
    let released = false;
    try {
      released = await releaseSortVideo();
      const data = await POST('/api/classify', {
        id: photo.id, target: targetPath, mode: chosen,
      });
      const moved = data.moved || {};
      const verb = chosen === 'copy' ? '复制' : '归类';
      toast(`已${verb}到「${moved.category || label}」` +
        (moved.renamed ? `（同名，改名为 ${moved.dest_name}）` : '') +
        (chosen === 'copy' ? '（原照片保留）' : ''), 'ok');
      if (chosen === 'move') {
        R.total = Math.max(0, R.total - 1);
        R.items.splice(R.cursor, 1);
        R.filmCount = -1;
        if (R.cursor >= R.items.length) R.cursor = Math.max(0, R.items.length - 1);
        renderSort();
        await maybeLoadMoreSort();
      } else if (released) {
        renderSort();
      }
      await refreshState();
      return true;
    } catch (e) {
      toast(e.message, 'error');
      if (released && S.sort === R) renderSort();
      return false;
    } finally {
      R.busy = false;
    }
  }

  async function trashCurrent() {
    const R = S.sort;
    if (!R) return;
    if (R.busy) { toast('上一步还在处理，稍等一下再按', ''); return; }
    const photo = R.items[R.cursor];
    if (!photo) { toast('没有可删除的照片/视频', 'error'); return; }
    R.busy = true;
    let released = false;
    try {
      released = await releaseSortVideo();
      const data = await POST('/api/trash', { ids: [photo.id] });
      const bad = (data.errors || []).length;
      toast(`已移入内置回收站${bad ? '（部分失败）' : ''}，按 Backspace 可撤回`, 'ok');
      R.total = Math.max(0, R.total - 1);
      R.items.splice(R.cursor, 1);
      R.filmCount = -1;
      if (R.cursor >= R.items.length) R.cursor = Math.max(0, R.items.length - 1);
      renderSort();
      await maybeLoadMoreSort();
      await refreshState();
    } catch (e) {
      toast(e.message, 'error');
      if (released && S.sort === R) renderSort();
    } finally {
      R.busy = false;
    }
  }

  async function undoLast() {
    const inSort = S.view === 'sort';
    const R = S.sort;
    if (inSort && (!R || R.busy)) {
      if (R && R.busy) toast('上一次撤回还在处理，稍等一下再按', '');
      return;
    }
    if (inSort && R) R.busy = true;
    let released = false;
    try {
      if (inSort) released = await releaseSortVideo();
      const data = await POST('/api/undo');
      toast(data.detail || '已撤回', 'ok');
      S.targetsCache = null;                  // 撤回会改目录/分类，目标列表缓存必须作废
      await refreshState();
      if (inSort && R) {
        const focusRel = data.focus_rel || (data.undone === 'move'
          ? (data.result && data.result.restored_rel)
          : ((data.restored && data.restored[0] && data.restored[0].restored_rel) || ''));
        await loadSort(true, false);
        if (focusRel) {
          const idx = R.items.findIndex((p) => p.rel === focusRel);
          if (idx >= 0) R.cursor = idx;
        }
        renderSort();
      } else {
        S.selection.clear();
        S.anchorKey = '';
        updateSelectionButtons();
        await refreshCurrentView();
      }
    } catch (e) {
      toast(e.message, 'error');
      if (inSort && released && S.sort === R) renderSort();
    } finally {
      if (inSort && R) R.busy = false;
    }
  }

  async function maybeLoadMoreSort() {
    const R = S.sort;
    if (!R || R.loading || !R.hasMore) return;
    if (R.items.length && R.cursor + 8 < R.items.length) return;
    await loadSort(false);
    if (R.cursor >= R.items.length) R.cursor = Math.max(0, R.items.length - 1);
  }

  async function moveSort(delta) {
    const R = S.sort;
    if (!R || !R.items.length) return;
    let target = R.cursor + delta;
    if (target < 0) target = 0;
    if (target >= R.items.length) {
      target = R.items.length - 1;
      if (target === R.cursor) {
        // 边界早退：不递增 stepSeq；仅向前且还有下一页时才加载更多
        if (delta > 0 && R.hasMore) {
          const seq = (R.stepSeq = (R.stepSeq || 0) + 1);
          const from = R.cursor;
          await maybeLoadMoreSort();
          if (S.sort !== R || R.stepSeq !== seq) return;
          const loadedTarget = Math.min(from + delta, R.items.length - 1);
          if (loadedTarget === R.cursor) return;
          R.cursor = loadedTarget;
          renderSort();
        }
        return;
      }
    }
    R.cursor = target;
    renderSort();
    if (delta > 0 && R.cursor >= R.items.length - 2 && R.hasMore) {
      const seq = (R.stepSeq = (R.stepSeq || 0) + 1);
      await maybeLoadMoreSort();
      if (S.sort !== R || R.stepSeq !== seq) return;
      if (R.cursor >= R.items.length) {
        R.cursor = Math.max(0, R.items.length - 1);
        renderSort();
      }
    }
  }

  function sortBack() {
    releaseMediaEl($('#sort-video'));
    const R = S.sort;
    const back = R && R.source && R.source.back;
    if (!back || back.view === 'cards') { showCards(); return; }
    if (back.view === 'browse') { openBrowse(back.history || []); return; }
    if (back.view === 'timeline') { openTimeline(); return; }
    if (back.view === 'unclassified') { openUnclassified(); return; }
    if (back.view === 'favorites') { openFavorites(); return; }
    showCards();
  }

  // --------------------------------------------------------------- 回收站
  async function openTrash() {
    clearSelection();
    S.trash = {
      items: [], total: 0, expired: 0, retention: 14, dir: '',
      hasMore: false, loading: false, selected: new Set(),
    };
    showView('trash');
    $('#trash-list').innerHTML = '';
    $('#trash-empty-state').classList.add('hidden');
    await loadTrash(true);
  }

  async function loadTrash(reset) {
    const T = S.trash;
    if (!T || T.loading) return;
    if (!reset && !T.hasMore) return;
    T.loading = true;
    try {
      const data = await GET('/api/trash', { offset: reset ? 0 : T.items.length, limit: 100 });
      if (reset) { T.items = []; T.selected.clear(); }
      const known = new Set(T.items.map((it) => it.id));
      (data.items || []).forEach((it) => { if (!known.has(it.id)) T.items.push(it); });
      T.total = Number(data.total) || 0;
      T.expired = Number(data.expired) || 0;
      T.retention = Number(data.retention_days) || 0;
      T.dir = data.dir || '';
      T.hasMore = !!data.has_more;
      renderTrash();
    } catch (e) {
      toast(e.message, 'error');
    } finally {
      T.loading = false;
    }
  }

  function syncRetentionControls(days) {
    const n = Number(days);
    const sel = $('#trash-retention');
    const preset = [0, 7, 14, 30].includes(n) ? String(n) : 'custom';
    sel.value = preset;
    $('#retention-custom').value = String(n);
    $('#retention-custom-wrap').classList.toggle('hidden', preset !== 'custom');
  }

  function renderTrash() {
    const T = S.trash;
    if (!T) return;
    syncRetentionControls(T.retention);

    const banner = $('#trash-banner');
    banner.innerHTML = '';
    if (T.expired > 0) {
      banner.classList.remove('hidden');
      const text = document.createElement('span');
      text.textContent = T.retention === 0
        ? `回收站里有 ${T.expired} 张照片已超过保留期（当前设置为永不自动清理）`
        : `回收站里有 ${T.expired} 张照片已到期（保留 ${T.retention} 天），确认后才会删除`;
      const btn = document.createElement('button');
      btn.className = 'btn danger small';
      btn.id = 'banner-cleanup';
      btn.type = 'button';
      btn.textContent = `立即清理到期（${T.expired} 张）`;
      btn.addEventListener('click', cleanupExpired);
      banner.appendChild(text);
      banner.appendChild(btn);
    } else {
      banner.classList.add('hidden');
    }

    $('#trash-meta').textContent =
      `共 ${T.total} 张 · 已到期 ${T.expired} 张 · ${T.retention === 0 ? '永不自动清理' : `保留 ${T.retention} 天`} · ${T.dir}`;

    const list = $('#trash-list');
    list.innerHTML = '';
    T.items.forEach((it) => list.appendChild(makeTrashRow(it)));
    $('#trash-empty-state').classList.toggle('hidden', T.items.length > 0);
    $('#trash-more').classList.toggle('hidden', !T.hasMore);
    updateTrashRestoreButton();
  }

  function makeTrashRow(it) {
    const row = document.createElement('div');
    row.className = 'trash-row';
    row.dataset.id = it.id;

    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.dataset.id = it.id;
    cb.checked = S.trash.selected.has(it.id);
    cb.addEventListener('change', () => {
      if (cb.checked) S.trash.selected.add(it.id);
      else S.trash.selected.delete(it.id);
      updateTrashRestoreButton();
    });
    row.appendChild(cb);

    const thumb = document.createElement('div');
    thumb.className = 'trash-thumb';
    const img = document.createElement('img');
    img.loading = 'lazy';
    img.alt = it.name;
    img.src = `/api/trash/thumb?id=${encodeURIComponent(it.id)}&w=160`;
    img.addEventListener('error', () => img.remove());
    thumb.appendChild(img);
    if (it.media_type === 'video' || isVideo({ name: it.name })) {
      const badge = document.createElement('span');
      badge.className = 'video-badge';
      badge.textContent = '▶';
      badge.title = '视频';
      thumb.appendChild(badge);
    }
    row.appendChild(thumb);

    const info = document.createElement('div');
    info.className = 'trash-info';
    const name = document.createElement('div');
    name.className = 'trash-name';
    name.textContent = it.name;
    const origin = document.createElement('div');
    origin.className = 'trash-origin';
    origin.textContent = it.orphan
      ? '原名未知（索引缺失），可还原到图库根目录'
      : '原位置：' + (it.original_rel || '');
    origin.title = it.original_path || '';
    info.appendChild(name);
    info.appendChild(origin);
    row.appendChild(info);

    const when = document.createElement('div');
    when.className = 'trash-when';
    const days = Number(it.age_days) === 0 ? '今天' : `${it.age_days} 天前`;
    when.innerHTML = `${esc(it.deleted_label)}<br><span class="muted">${esc(days)} · ${esc(fmtSize(it.size))}</span>`;
    row.appendChild(when);

    const chip = document.createElement('span');
    const left = it.expires_at ? Math.ceil((it.expires_at - Date.now() / 1000) / 86400) : null;
    if (!it.expires_at) { chip.className = 'chip keep'; chip.textContent = '永久保留'; }
    else if (it.expired) { chip.className = 'chip expired'; chip.textContent = '已到期'; }
    else if (left <= 3) { chip.className = 'chip soon'; chip.textContent = `${left} 天后到期`; }
    else { chip.className = 'chip keep'; chip.textContent = `${it.expires_label} 到期`; }
    row.appendChild(chip);

    const btn = document.createElement('button');
    btn.className = 'btn ghost small';
    btn.type = 'button';
    btn.textContent = '还原';
    btn.addEventListener('click', () => restoreItems([it.id]));
    row.appendChild(btn);
    return row;
  }

  function updateTrashRestoreButton() {
    const btn = $('#trash-restore');
    if (!btn || !S.trash) return;
    btn.disabled = S.trash.selected.size === 0;
    btn.textContent = S.trash.selected.size ? `还原选中（${S.trash.selected.size}）` : '还原选中';
  }

  async function restoreItems(ids) {
    if (!ids.length) { toast('先勾选要还原的照片', 'error'); return; }
    try {
      const data = await POST('/api/trash/restore', { ids });
      const bad = (data.errors || []).length;
      toast(`已还原 ${(data.restored || []).length} 张${bad ? `，${bad} 张失败` : ''}`, 'ok');
      await refreshState();
      await loadTrash(true);
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function cleanupExpired() {
    const n = S.trash ? S.trash.expired : 0;
    if (n <= 0) { toast('没有已到期的照片', ''); return; }
    const ok = await confirmDialog(
      '清理到期照片',
      `将永久删除回收站里已到期的 ${n} 张照片（不能撤回）。\n原图库与未到期照片不受影响。确定清理？`,
      `清理 ${n} 张`);
    if (!ok) return;
    try {
      const data = await POST('/api/trash/cleanup', { confirm: true });
      const removed = (data.cleanup && data.cleanup.removed ? data.cleanup.removed.length : 0);
      toast(removed ? `已清理 ${removed} 张到期照片` : '没有到期的照片', removed ? 'ok' : '');
      await refreshState();
      await loadTrash(true);
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function emptyTrash() {
    const ok = await confirmDialog(
      '清空回收站',
      '回收站里的照片会被永久删除（不能撤回）。\n图库原图不受影响。确定清空？',
      '永久删除');
    if (!ok) return;
    try {
      const data = await POST('/api/trash/empty', { confirm: true });
      toast(`已清空 ${data.removed} 张${(data.errors || []).length ? '（部分删除失败）' : ''}`, 'ok');
      await refreshState();
      await loadTrash(true);
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function applyRetention(rawDays) {
    // 先 trim 再按非负整数解析：空串/空格/小数/负数/科学计数法一律拒绝，
    // 避免 Number('') === 0 把“留空”误存成“永不清理”。
    const raw = String(rawDays === null || rawDays === undefined ? '' : rawDays).trim();
    if (!/^\d+$/.test(raw)) {
      toast('保留天数必须是非负整数（0~3650；留空无效，0 = 永不清理）', 'error');
      return;
    }
    const days = Number(raw);
    if (!Number.isSafeInteger(days) || days < 0 || days > 3650) {
      toast('保留天数必须在 0~3650 之间（0 = 永不清理）', 'error');
      return;
    }
    try {
      const old = Number(S.state && S.state.settings ? S.state.settings.retention_days : -1);
      let cleanup = false;
      if (days !== old) {
        const preview = await POST('/api/settings/preview', { retention_days: days });
        if (preview.expired > 0) {
          cleanup = await confirmDialog(
            '保留天数变更',
            `按 ${preview.retention_days} 天保留计算，当前有 ${preview.expired} 张照片会到期。\n` +
            '是否立即清理这些到期照片？\n' +
            '取消 = 只保存天数，照片留在回收站，稍后可在回收站手动清理。',
            '立即清理');
        }
      }
      const data = await POST('/api/settings', { retention_days: days, cleanup });
      applyState(data.state);
      const removed = data.cleanup && data.cleanup.removed ? data.cleanup.removed.length : 0;
      toast(`自动清理已设为 ${days === 0 ? '永不' : days + ' 天'}${removed ? `，已清理 ${removed} 张` : ''}`, 'ok');
      await loadTrash(true);
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  // --------------------------------------------------------------- 添加 / 重命名
  function findSlot(key) {
    const cats = (S.state && S.state.counts && S.state.counts.categories) || [];
    return cats.find((c) => String(c.id || '') === String(key)) || hotkeyInfo(key);
  }

  async function addCategory() {
    try {
      await promptDialog({
        title: '添加分类',
        label: '分类名（同时作为图库下的文件夹名；数量不限）',
        value: '',
        okLabel: '添加',
        onSubmit: async (name) => {
          const data = await POST('/api/category/add', { name });
          applyState(data.state);
          S.targetsCache = null;
          toast(`已添加分类「${data.category.name}」，快捷键 ${data.category.hotkey}`, 'ok');
          if (S.view === 'cards') renderCards();
          await refreshHotkeyEditor();
          return data;
        },
      });
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function renameCategory(cat) {
    try {
      await promptDialog({
        title: `重命名分类（快捷键 ${cat.hotkey}）`,
        label: '新分类名（文件夹名跟着改；已有同名文件夹会被拒绝）',
        value: cat.name,
        okLabel: '重命名',
        onSubmit: async (name) => {
          const data = await POST('/api/category/rename', { slot: cat.id || cat.hotkey, name });
          applyState(data.state);
          S.targetsCache = null;
          toast(`已重命名为「${data.category.name}」`, 'ok');
          await showCards();
          return data;
        },
      });
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function deleteCategoryByHotkey(hotkey, opts = {}) {
    const cat = findSlot(hotkey);
    if (!cat || !cat.name) { toast('这个槽位还没有分类', 'error'); return false; }
    try {
      let data = null;
      try {
        data = await POST('/api/category/delete', { slot: cat.id || String(hotkey) });
      } catch (e) {
        if (e.status !== 409 || !e.data || e.data.count === undefined) throw e;
        const d = e.data;
        const bits = [`${Number(d.count) || 0} 张照片`];
        if (Number(d.dirs)) bits.push(`${d.dirs} 个子文件夹`);
        if (Number(d.files)) bits.push(`${d.files} 个其它文件`);
        const mode = await choiceDialog({
          title: `删除分类「${cat.name}」`,
          text: `这个分类里还有 ${bits.join('、')}。\n请选择怎么处理（都不会直接物理删除）：\n` +
            '· 移回未分类 = 平铺进 `未分类` 文件夹，同名自动加序号，绝不覆盖\n' +
            '· 移入回收站 = 进内置回收站，随时能还原',
          aLabel: '移回未分类',
          bLabel: '移入回收站',
        });
        if (!mode) return false;
        data = await POST('/api/category/delete', { slot: cat.id || String(hotkey), mode });
      }
      const moved = Number(data.moved_count) || 0;
      const trashed = Number(data.trashed_count) || 0;
      const extra = moved ? `，${moved} 张已移回未分类`
        : (trashed ? `，${trashed} 张已移入回收站` : '');
      toast(`已删除分类「${cat.name}」${extra}`, 'ok');
      applyState(data.state);
      S.targetsCache = null;
      const R = S.sort;
      if (S.view === 'sort' && R && R.source.kind === 'category'
          && String(R.source.hotkey) === String(cat.hotkey)) {
        await showCards();                       // 正在分拣的分类没了，别停在空分拣页
      } else if (opts.refresh === false) {
        // 批量删除的调用方会在最后统一刷新，避免同一视图并发发两次列表请求
      } else if (S.view === 'cards') {
        renderCards();
      } else {
        await refreshCurrentView();
      }
      if (!$('#hotkey-modal').classList.contains('hidden')) {
        await refreshHotkeyEditor();
      }
      return true;
    } catch (e) {
      toast(e.message, 'error');
      return false;
    }
  }

  async function renamePhoto(photo) {
    try {
      await promptDialog({
        title: '重命名照片',
        label: '新文件名（扩展名保持不变；同名不会覆盖）',
        value: photo.name,
        okLabel: '重命名',
        onSubmit: async (name) => {
          const data = await POST('/api/photo/rename', { id: photo.id, name });
          toast(`已重命名为 ${data.renamed.name}`, 'ok');
          applyState(data.state);
          const R = S.sort;
          if (S.view === 'sort' && R && R.items[R.cursor] && R.items[R.cursor].id === photo.id && data.photo) {
            R.items[R.cursor] = { ...R.items[R.cursor], ...data.photo };
            R.imgKey = '';
            R.filmCount = -1;
            renderSort();
          } else {
            await refreshCurrentView();
          }
          return data;
        },
      });
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  // 分页视图刷新：重拉 offset=0 到原来已加载的条数，不重置回第一页 200 条导致预览 focusId 丢失。
  async function restoreLoadedWindow(view, want) {
    const target = Number(want) || 0;
    if (target <= 200) return;
    for (let guard = 0; guard < 60; guard += 1) {
      if (S.view !== view) return;
      let st = null;
      if (view === 'browse') st = S.browse;
      else if (view === 'timeline') st = S.timeline;
      else if (view === 'unclassified') st = S.unclassified;
      else if (view === 'favorites') st = S.favorites;
      if (!st || st.items.length >= target || !st.hasMore) return;
      const before = st.items.length;
      if (view === 'browse') await loadBrowse(false);
      else if (view === 'timeline') await loadTimeline(false);
      else if (view === 'unclassified') await loadUnclassified(false);
      else if (view === 'favorites') await loadFavorites(false);
      if (!st || st.items.length <= before) return;
    }
  }

  async function refreshCurrentView() {
    if (S.view === 'cards') renderCards();
    else if (S.view === 'browse') {
      const want = (S.browse && S.browse.items.length) || 0;
      await loadBrowse(true);
      await restoreLoadedWindow('browse', want);
    } else if (S.view === 'timeline') {
      const want = (S.timeline && S.timeline.items.length) || 0;
      await openTimeline();
      await restoreLoadedWindow('timeline', want);
    } else if (S.view === 'unclassified') {
      const want = (S.unclassified && S.unclassified.items.length) || 0;
      await openUnclassified();
      await restoreLoadedWindow('unclassified', want);
    } else if (S.view === 'favorites') {
      const want = (S.favorites && S.favorites.items.length) || 0;
      await loadFavorites(true);
      await restoreLoadedWindow('favorites', want);
    } else if (S.view === 'trash') await loadTrash(true);
    else if (S.view === 'sort') { await loadSort(true); renderSort(); }
  }

  // --------------------------------------------------------------- 图库路径 / 快捷键绑定弹窗
  // 图库（分类/子图库）与快捷键解耦——设置里只按层级列出图库，
  // 点一行选中后直接按键就绑定；Delete/Backspace 或行上的「删除快捷键」只解绑，
  // 绝不删除文件夹、绝不移动照片。
  // 分级折叠树：每次打开设置默认只露出「一级分类」，子图库折叠在父级下面，
  // 点行首 ▸/▾ 只逐级展开/收起；点行其它地方才是「选中 → 直接按键绑定」。
  // Delete/Backspace 或行上的「删除快捷键」只解绑，绝不删除文件夹、绝不移动照片。
  let hkTree = null;                    // { children: [node…] }；node = {path,name,hotkey,slotId,enabled,depth,children}
  let hkLoadSeq = 0;                    // 加载序号：并发刷新时旧响应作废
  let hkExpanded = new Set();           // 已展开节点的 path
  let hkSelectedPath = '';              // 当前选中的节点 path
  let hkSelected = null;                // 当前选中的行元素
  const HK_HINT_IDLE = '点一行图库（分类 / 子图库）选中它，然后直接按下键盘快捷键就能绑定；点行首 ▸ 逐级展开子图库，Esc 取消选择。';
  const HK_HINT_PICK = '已选中「%s」：直接按下键盘快捷键即可绑定（Esc 取消，Delete / Backspace 清除快捷键）。';
  const HK_MODIFIER_ONLY = new Set(['Shift', 'Control', 'Alt', 'Meta', 'CapsLock']);

  function setHotkeyHint(text) {
    const hint = $('#hotkey-hint');
    if (hint) hint.textContent = text;
  }

  function hkAllNodes() {
    const out = [];
    const walk = (node) => node.children.forEach((c) => { out.push(c); walk(c); });
    if (hkTree) walk(hkTree);
    return out;
  }

  function findHotkeyNode(path) {
    const low = String(path || '').toLowerCase();
    if (!low) return null;
    return hkAllNodes().find((n) => n.path.toLowerCase() === low) || null;
  }

  function hkRowFor(path) {
    return $$('#hotkey-rows .hk-row').find((r) => r.dataset.folder === path) || null;
  }

  function hkDescendantStats(node) {
    let count = 0;
    let bound = 0;
    const walk = (n) => n.children.forEach((c) => {
      count += 1;
      if (String(c.hotkey || '').trim()) bound += 1;
      walk(c);
    });
    walk(node);
    return { count, bound };
  }

  // 行内小字：路径提示 + 「共 N 个子图库 · 已绑 M 键」（顶层也能一眼看出下面有多少东西）
  function hkNodeSubtitle(node) {
    const bits = [];
    const stats = hkDescendantStats(node);
    if ((Number(node.depth) || 1) > 1) bits.push(node.path.split('/').join(' / '));
    if (stats.count) {
      bits.push(`共 ${stats.count} 个子图库`);
      if (stats.bound) bits.push(`已绑 ${stats.bound} 键`);
    }
    if (node.enabled === false) bits.push('已停用 · 点「启用」恢复');
    return bits.join(' · ') || node.path;
  }

  function selectHotkeyPath(path) {
    hkSelectedPath = path || '';
    $$('#hotkey-rows .hk-row').forEach(
      (r) => r.classList.toggle('is-selected', r.dataset.folder === hkSelectedPath));
    const node = hkSelectedPath ? findHotkeyNode(hkSelectedPath) : null;
    hkSelected = hkSelectedPath ? hkRowFor(hkSelectedPath) : null;
    setHotkeyHint(node
      ? HK_HINT_PICK.replace('%s', node.name || hkSelectedPath)
      : HK_HINT_IDLE);
    if (hkSelected) hkSelected.focus({ preventScroll: true });
  }

  function selectHotkeyRow(row) {
    if (!row) { selectHotkeyPath(''); return; }
    if (row.dataset.folder === hkSelectedPath) return;
    selectHotkeyPath(row.dataset.folder);
  }

  // 显式「导入上次分类配置」：新图库默认空分类，不隐式继承；只有用户点按钮才导入。
  function syncImportLastButton() {
    const btn = $('#btn-import-last-categories');
    if (!btn) return;
    const st = S.state || {};
    const hasLib = !!st.root;
    const currentCount = ((st.counts && st.counts.categories) || []).length;
    const lastCount = Number(st.last_categories_count || 0);
    const can = hasLib && currentCount === 0 && lastCount > 0;
    btn.disabled = !can;
    const tip = $('#hotkey-import-tip');
    if (tip) {
      if (!hasLib) tip.textContent = '先打开一个图库';
      else if (currentCount > 0) tip.textContent = '当前图库已有分类，不能覆盖';
      else if (lastCount <= 0) tip.textContent = '还没有保存过上一次分类配置';
      else tip.textContent = `可导入上一次保存的 ${lastCount} 个分类`;
    }
  }

  async function importLastCategories() {
    const btn = $('#btn-import-last-categories');
    const err = $('#hotkey-error');
    if (err) err.textContent = '';
    if (btn) btn.disabled = true;
    try {
      const data = await POST('/api/categories/import-last', {});
      S.targetsCache = null;
      applyState(data.state);
      hkExpanded.clear();
      hkSelectedPath = '';
      hkSelected = null;
      await refreshHotkeyEditor();
      renderHotkeys();
      if (S.view === 'cards') renderCards();
      toast(`已导入上次分类配置：${(data.categories || []).length} 个分类`, 'ok');
    } catch (e) {
      if (err) err.textContent = e.message;
      syncImportLastButton();
    }
  }

  async function openHotkeyModal() {
    if (!S.state) { toast('还没有连接本地服务', 'error'); return; }
    $('#hotkey-lib-path').textContent = S.state.root || '未选择';
    $('#hotkey-error').textContent = '';
    $('#hotkey-save').disabled = true;
    hkTree = null;                      // 加载完成前保存按钮禁用，绝不把空树写回吞掉全部图库
    hkExpanded.clear();                 // 每次打开设置：默认只显示一级分类，子图库全部折叠
    hkSelectedPath = '';
    hkSelected = null;
    setHotkeyHint(HK_HINT_IDLE);
    syncImportLastButton();
    $('#hotkey-modal').classList.remove('hidden');
    await refreshHotkeyEditor();
  }

  function closeHotkeyModal() {
    hkSelectedPath = '';
    hkSelected = null;
    $('#hotkey-modal').classList.add('hidden');
  }

  // 当前图库的全部图库：磁盘上真实存在的来自 /api/targets；
  // 配置里有、磁盘上暂时没建的槽位也补进来（否则连解绑都没地方解）。
  function buildHotkeyRows(targets) {
    const rows = [];
    const seen = new Set();
    ((S.state && S.state.counts && S.state.counts.categories) || []).forEach((c) => {
      const path = String(c.folder || '').trim();
      if (!path || seen.has(path.toLowerCase())) return;
      seen.add(path.toLowerCase());
      rows.push({
        path,
        name: c.name || path,
        depth: path.split('/').filter(Boolean).length,
        hotkey: String(c.hotkey || ''),
        slotId: c.id || '',
        enabled: c.enabled !== false,
      });
    });
    (targets || []).forEach((t) => {
      const path = String((t && t.path) || '').trim();
      if (!path || seen.has(path.toLowerCase())) return;
      seen.add(path.toLowerCase());
      rows.push({
        path,
        name: String(t.name || path),
        depth: Number(t.depth) || path.split('/').filter(Boolean).length,
        hotkey: String(t.hotkey || ''),
        slotId: t.slot_id || '',
        enabled: true,
      });
    });
    return rows;
  }

  // 平铺行 → 分级树：按文件夹路径逐段拆开（分类 → 子图库 → 孙图库…），同层按名称（拼音）排。
  function buildHotkeyTree(rows) {
    const root = { children: [] };
    const byPath = new Map();
    (rows || []).forEach((r) => {
      const parts = String(r.path || '').split('/').filter(Boolean);
      let parent = root;
      let prefix = '';
      parts.forEach((part, i) => {
        prefix = prefix ? `${prefix}/${part}` : part;
        const key = prefix.toLowerCase();
        let node = byPath.get(key);
        if (!node) {
          node = {
            path: prefix, name: part, hotkey: '', slotId: '', enabled: true,
            depth: i + 1, children: [],
          };
          byPath.set(key, node);
          parent.children.push(node);
        }
        if (i === parts.length - 1) {
          node.name = r.name || part;
          node.hotkey = String(r.hotkey || '');
          node.slotId = r.slotId || '';
          node.enabled = r.enabled !== false;
        }
        parent = node;
      });
    });
    const sortRec = (n) => {
      n.children.sort(
        (a, b) => String(a.name).localeCompare(String(b.name), 'zh-Hans-CN', { numeric: true }));
      n.children.forEach(sortRec);
    };
    sortRec(root);
    return root;
  }

  // 原配置里的分类顺序（folder → 下标）：保存时按它落盘，保住主画布卡片顺序。
  function configOrderIndex() {
    const map = new Map();
    ((S.state && S.state.counts && S.state.counts.categories) || []).forEach((c, i) => {
      if (c.folder) map.set(String(c.folder).toLowerCase(), i);
    });
    return map;
  }

  async function refreshHotkeyEditor() {
    if ($('#hotkey-modal').classList.contains('hidden')) return;
    const seq = ++hkLoadSeq;
    const btn = $('#hotkey-save');
    if (btn) btn.disabled = true;
    hkTree = null;                      // 加载完成前 hkTree 保持 null：保存按钮禁用 + 保存逻辑拒绝提交
    const hasLib = !!(S.state && S.state.root);
    let targets = [];
    // 还没打开图库（空状态点「手动输入路径」）时别去请求 /api/targets：那会 409 在控制台留红字，
    // 这里直接渲染空状态，路径输入框照样能用。
    if (hasLib) {
      try { targets = await getTargets(true); } catch (_) { targets = []; }
    }
    if (seq !== hkLoadSeq || $('#hotkey-modal').classList.contains('hidden')) return;
    hkTree = buildHotkeyTree(hasLib ? buildHotkeyRows(targets) : []);
    // 保留仍然存在的展开节点；选中的节点没了就清掉
    const alive = new Set(hkAllNodes().map((n) => n.path));
    for (const p of Array.from(hkExpanded)) if (!alive.has(p)) hkExpanded.delete(p);
    if (hkSelectedPath && !alive.has(hkSelectedPath)) hkSelectedPath = '';
    renderHotkeyTree();
    syncImportLastButton();
    if (btn) btn.disabled = false;      // 加载完成（哪怕是 0 个分类的空树）才允许保存
  }

  function renderHotkeyTree() {
    const host = $('#hotkey-rows');
    if (!host) return;
    host.innerHTML = '';
    const walk = (node) => {
      node.children.forEach((child) => {
        host.appendChild(makeHotkeyRow(child));
        if (child.children.length && hkExpanded.has(child.path)) walk(child);
      });
    };
    if (hkTree) walk(hkTree);
    if (!hkAllNodes().length) {
      const p = document.createElement('p');
      p.className = 'muted';
      p.textContent = (S.state && S.state.root)
        ? '这个图库里还没有分类：先回主画布点「＋ 添加分类」，或在文件夹里「添加子图库」。'
        : '还没有打开图库：先在上面粘贴图库路径并点「打开」，打开后再回来给图库绑快捷键。';
      host.appendChild(p);
    }
    hkSelected = null;
    if (hkSelectedPath) {
      const row = hkRowFor(hkSelectedPath);
      if (row) {
        row.classList.add('is-selected');
        hkSelected = row;
      } else {
        // 选中的那一行被折叠/删掉了：顺手清掉选中提示，别让按键绑到看不见的图库
        hkSelectedPath = '';
        setHotkeyHint(HK_HINT_IDLE);
      }
    }
  }

  // 点 ▸/▾：只展开/收起这一支（连它的下层一起收），绝不改选中以外的任何东西。
  function toggleHotkeyNode(path) {
    const node = findHotkeyNode(path);
    if (!node) return;
    const under = (p, parent) => String(p).toLowerCase()
      .startsWith(String(parent).toLowerCase() + '/');
    if (hkExpanded.has(node.path)) {
      hkExpanded.delete(node.path);
      for (const p of Array.from(hkExpanded)) {
        if (under(p, node.path)) hkExpanded.delete(p);   // 下属分支的展开状态一起收起
      }
      if (hkSelectedPath && under(hkSelectedPath, node.path)) {
        hkSelectedPath = '';
        setHotkeyHint(HK_HINT_IDLE);
      }
    } else {
      hkExpanded.add(node.path);
    }
    renderHotkeyTree();
    const row = hkRowFor(node.path);
    const toggle = row ? row.querySelector('.hk-toggle[data-action="toggle"]') : null;
    if (toggle) toggle.focus({ preventScroll: true });
  }

  function syncHotkeyBadge(row) {
    const badge = row.querySelector('.hk-badge');
    const hk = String(row.dataset.hotkey || '');
    if (badge) badge.textContent = hk || '未绑定';
    row.classList.toggle('is-bound', !!hk);
  }

  function ensureUnbindButton(row, node) {
    if (row.querySelector('.hk-unbind')) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn ghost small hk-unbind';
    btn.textContent = '删除快捷键';
    btn.title = '只解除这个图库的快捷键绑定，绝不删除文件夹或照片';
    btn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      clearHotkey(node);
    });
    row.appendChild(btn);
  }

  // 旧版留下的 enabled:false（已停用）分类：给一个明确的「启用」恢复入口（绑快捷键也会自动启用）。
  function ensureEnableButton(row, node) {
    if (row.querySelector('.hk-enable-btn')) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn primary small hk-enable-btn';
    btn.textContent = '启用';
    btn.title = '这个分类在旧版里被停用了：点「启用」或直接给它绑个快捷键即可恢复显示（点「保存」生效）';
    btn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      enableHotkeyNode(node);
    });
    row.appendChild(btn);
  }

  function enableHotkeyNode(node) {
    if (!node) return false;
    if (node.enabled !== false) return false;
    node.enabled = true;
    $('#hotkey-error').textContent = '';
    renderHotkeyTree();
    const row = hkRowFor(node.path);
    if (row) row.focus({ preventScroll: true });
    toast(`已重新启用「${node.name}」，点「保存」生效`, 'ok');
    return true;
  }

  function makeHotkeyRow(node) {
    const row = document.createElement('div');
    row.className = 'hk-row' + (node.enabled === false ? ' is-off' : '');
    row.tabIndex = 0;
    row.setAttribute('role', 'button');
    row.dataset.folder = node.path;
    row.dataset.name = node.name;
    row.dataset.slotId = node.slotId || '';
    row.dataset.hotkey = node.hotkey || '';
    row.dataset.enabled = node.enabled === false ? '0' : '1';
    row.dataset.depth = String(node.depth || 1);
    row.style.marginLeft = `${Math.max(0, (Number(node.depth) || 1) - 1) * 22}px`;
    row.title = node.path;

    if (node.children.length) {
      const expanded = hkExpanded.has(node.path);
      const toggle = document.createElement('button');
      toggle.type = 'button';
      toggle.className = 'hk-toggle';
      toggle.dataset.action = 'toggle';
      toggle.dataset.path = node.path;
      toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
      toggle.textContent = expanded ? '▾' : '▸';
      toggle.title = expanded ? '收起子图库' : '展开子图库';
      toggle.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();        // 点折叠只负责展开/收起：不选中、不改快捷键
        toggleHotkeyNode(node.path);
      });
      row.appendChild(toggle);
    } else {
      const gap = document.createElement('span');
      gap.className = 'hk-toggle is-empty';
      gap.setAttribute('aria-hidden', 'true');
      row.appendChild(gap);
    }

    const lib = document.createElement('div');
    lib.className = 'hk-lib';
    const name = document.createElement('span');
    name.className = 'hk-name';
    name.textContent = node.name;
    const sub = document.createElement('span');
    sub.className = 'hk-path';
    sub.textContent = hkNodeSubtitle(node);
    lib.appendChild(name);
    lib.appendChild(sub);
    row.appendChild(lib);

    const badge = document.createElement('span');
    badge.className = 'hk-badge';
    row.appendChild(badge);
    syncHotkeyBadge(row);
    if (node.enabled === false) ensureEnableButton(row, node);
    if (row.dataset.hotkey) ensureUnbindButton(row, node);

    row.addEventListener('click', (e) => {
      if (e.target.closest('.hk-unbind') || e.target.closest('.hk-toggle')) return;
      selectHotkeyRow(row);
    });
    row.addEventListener('focus', () => {
      if (hkSelectedPath !== node.path) selectHotkeyPath(node.path);
    });
    return row;
  }

  // 把快捷键绑到选中的那个图库：只改本地状态（保留展开/选中），点「保存」才落盘。
  function bindHotkey(node, hotkey) {
    if (!node) return false;
    const low = String(hotkey).toLowerCase();
    const dup = hkAllNodes().find(
      (n) => n !== node && String(n.hotkey || '').toLowerCase() === low);
    if (dup) {
      $('#hotkey-error').textContent =
        `快捷键 ${hotkey} 已经被「${dup.name}」占用，换一个`;
      return false;
    }
    node.hotkey = hotkey;
    node.enabled = true;                  // 绑了快捷键就是要用它：顺手把历史停用状态打开
    $('#hotkey-error').textContent = '';
    renderHotkeyTree();
    const row = hkRowFor(node.path);
    if (row) row.focus({ preventScroll: true });
    toast(`已把快捷键 ${hotkey} 绑给「${node.name}」，点「保存」生效`, 'ok');
    return true;
  }

  // 只清除快捷键绑定：不碰 /api/category/delete、不碰 /api/slot/remove、不碰磁盘。
  function clearHotkey(node) {
    if (!node) return false;
    const old = String(node.hotkey || '');
    if (!old) {
      $('#hotkey-error').textContent = '这一行还没有绑定快捷键';
      return false;
    }
    node.hotkey = '';
    $('#hotkey-error').textContent = '';
    renderHotkeyTree();
    const row = hkRowFor(node.path);
    if (row) row.focus({ preventScroll: true });
    toast(`已清除「${node.name}」的快捷键 ${old}（只解绑，文件夹和照片不动；点「保存」生效）`, 'ok');
    return true;
  }

  // 读整棵树（不只是当前展开可见的行），折叠起来的分类/子图库保存时一个都不能漏。
  function readHotkeyEditor() {
    return hkAllNodes().map((n) => ({
      id: n.slotId || '',
      hotkey: String(n.hotkey || '').trim(),
      name: n.name || '',
      folder: n.path || '',
      enabled: n.enabled !== false,
    }));
  }

  async function saveHotkeySettings() {
    const btn = $('#hotkey-save');
    if (hkTree === null) {
      // 图库列表还没加载完：绝不提交空树（否则会把配置里的分类/子图库全吞掉）
      $('#hotkey-error').textContent = '设置还没加载完成，请稍候再保存';
      btn.disabled = true;
      return;
    }
    btn.disabled = true;
    $('#hotkey-error').textContent = '';
    try {
      const rows = readHotkeyEditor();
      const seen = new Map();
      rows.forEach((r) => {
        if (!r.hotkey) return;
        const low = r.hotkey.toLowerCase();
        if (seen.has(low)) throw new Error(`快捷键 ${r.hotkey} 重复：${seen.get(low)} 和 ${r.name}`);
        seen.set(low, r.name);
      });
      // 只持久化：已绑快捷键的、原本就有槽位的、以及全部顶级分类（顶级分类本身就是槽位，
      // 少了它等于删分类）。没绑快捷键又没槽位的子图库不动配置，磁盘上照旧存在。
      const payload = rows.filter((r) => r.hotkey || r.id
        || r.folder.split('/').filter(Boolean).length === 1);
      const order = configOrderIndex();
      const rank = (f) => (order.has(String(f).toLowerCase()) ? order.get(String(f).toLowerCase()) : 1e6);
      payload.sort((a, b) => rank(a.folder) - rank(b.folder));   // 保住主画布卡片顺序
      const data = await POST('/api/categories', { categories: payload });
      applyState(data.state);
      S.targetsCache = null;
      renderHotkeys();
      if (S.view === 'cards') renderCards();
      closeHotkeyModal();
      const bound = payload.filter((r) => r.hotkey).length;
      toast(`已保存快捷键：${bound} 个图库已绑定，${payload.length - bound} 个未绑定（文件夹一个没动）`, 'ok');
    } catch (e) {
      $('#hotkey-error').textContent = e.message;
    } finally {
      btn.disabled = false;
    }
  }

  // --------------------------------------------------------------- 图库
  // 「开始分类」= 把当前所在文件夹（或未分类/收藏夹）变成单张快捷分拣页；
  // 在主画布/时间分类/空状态默认从「未分类」开始。快捷键条只在这时出现。
  async function startClassify() {
    if (!S.state || !S.state.root) await pickLibrary();
    if (!S.state || !S.state.root) return;
    if (S.view === 'sort' && S.sort) {
      // 已经在大图分拣页里：保持当前分拣来源不变，绝不静默切成「未分类」。
      const title = (S.sort.source && S.sort.source.title) || '当前视图';
      toast(`正在分类「${title}」：快捷键直接归类，Esc 返回上一层`, '');
      return;
    }
    const B = S.browse;
    if (S.view === 'browse' && B) {
      await openSort({
        kind: 'dir', rel: B.rel, title: B.title,
        back: { view: 'browse', history: B.history.map((h) => ({ ...h })) },
      });
      return;
    }
    if (S.view === 'unclassified') {
      await openSort({
        kind: 'unclassified', title: '未分类', back: { view: 'unclassified' },
      });
      return;
    }
    if (S.view === 'favorites') {
      await openSort({
        kind: 'favorites', title: '收藏夹', back: { view: 'favorites' },
      });
      return;
    }
    const back = S.view === 'timeline' ? { view: 'timeline' } : { view: 'cards' };
    await openSort({ kind: 'unclassified', title: '未分类', back });
  }

  async function openLibrary(path) {
    const text = String(path || '').trim();
    if (!text) { toast('先填写图库路径', 'error'); return; }
    try {
      const data = await POST('/api/library', { path: text });
      S.mediaFilter = 'all';
      syncMediaFilterControls();
      applyState(data.state);
      toast(`已打开图库：${data.root}（${data.total} 个媒体）`, 'ok');
      if (data.expired > 0) {
        toast(`回收站有 ${data.expired} 张已到期，去回收站确认后才会清理`, '');
      }
      // 设置弹窗开着时换库：里面的槽位还是旧库的，立刻按新库重画，
      // 免得点「保存」把上个图库的分类写进新图库。
      if (!$('#hotkey-modal').classList.contains('hidden')) {
        await openHotkeyModal();
      }
      await showCards();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function pickLibrary() {
    try {
      const data = await POST('/api/library/pick');
      if (data.path) await openLibrary(data.path);
      else toast('没有选择文件夹', '');
    } catch (e) {
      $('#library-path').focus();
      toast(e.message + '（可直接粘贴路径）', 'error');
    }
  }

  // 「图片路径」已从顶栏搬进「设置」弹窗：空状态的「手动输入路径」先开设置再聚焦。
  async function focusLibraryPath() {
    if ($('#hotkey-modal').classList.contains('hidden')) {
      try { await openHotkeyModal(); } catch (_) { /* 服务没连上也直接聚焦，至少能粘贴路径 */ }
    }
    const input = $('#library-path');
    if (!input.offsetParent) return;        // 设置弹窗没打开（服务未连上）时不假装聚焦
    input.focus();
    try { input.select(); } catch (_) { /* 不支持选区也不影响手输 */ }
  }

  async function refreshLibrary() {
    const btn = $('#btn-refresh');
    btn.disabled = true;
    try {
      const data = await POST('/api/refresh');
      applyState(data.state);
      toast(`已重新扫描：${data.total} 张照片`, 'ok');
      if (S.view === 'cards') renderCards();
      else if (S.view === 'timeline') await openTimeline();
      else if (S.view === 'unclassified') await openUnclassified();
      else if (S.view === 'favorites') await loadFavorites(true);
      else if (S.view === 'browse') await loadBrowse(true);
      else if (S.view === 'sort') { await loadSort(true); renderSort(); }
      else if (S.view === 'trash') await loadTrash(true);
      else await showCards();
    } catch (e) {
      toast(e.message, 'error');
    } finally {
      btn.disabled = false;
    }
  }

  // --------------------------------------------------------------- 投喂图库
  const FEED_EXTS = new Set([
    '.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp',
    '.mp4', '.mov', '.mkv', '.avi', '.webm', '.m4v',
  ]);
  const isImageFile = (name) => {
    const m = /(\.[^.\\/]+)$/.exec(String(name || '').toLowerCase());
    return !!m && FEED_EXTS.has(m[1]);
  };
  const isMediaFile = isImageFile;

  function openFeedModal() {
    if (!S.state || !S.state.root) {
      toast('先打开一个图库，再投喂照片/视频', 'error');
      return false;
    }
    $('#feed-result').classList.add('hidden');
    $('#feed-result').innerHTML = '';
    $('#feed-progress').classList.add('hidden');
    $('#feed-modal').classList.remove('hidden');
    return true;
  }
  function closeFeedModal() {
    $('#feed-modal').classList.add('hidden');
  }

  function showFeedProgress(done, total, name) {
    const box = $('#feed-progress');
    box.classList.remove('hidden');
    const pct = total ? Math.round((done / total) * 100) : 0;
    $('#feed-bar-fill').style.width = `${pct}%`;
    $('#feed-status').textContent = total
      ? `正在投喂 ${done} / ${total}：${name || ''}`
      : '准备中…';
  }

  function showFeedResult(archived, skipped, extra = '') {
    const box = $('#feed-result');
    box.classList.remove('hidden');
    const lines = [`<b>成功存档 ${archived} 张</b>（照片/视频），跳过 ${skipped.length} 个`];
    if (extra) lines.push(esc(extra));
    if (skipped.length) {
      lines.push('<span class="muted">跳过明细（前 5 条）：</span>');
      skipped.slice(0, 5).forEach((s) => {
        lines.push(`<span class="feed-skip">${esc(s.path || s.name || '')}：${esc(s.reason || s)}</span>`);
      });
    }
    box.innerHTML = lines.join('<br>');
    $('#feed-progress').classList.add('hidden');
  }

  async function uploadOneFeedFile(file, relPath) {
    const qs = new URLSearchParams({
      name: file.name,
      rel: relPath || '',
      mtime: String(file.lastModified || Date.now()),
      refresh: '0',
    });
    const res = await fetch(`/api/feed/upload?${qs.toString()}`, {
      method: 'POST',
      headers: { 'X-PhotoSorter': '1' },
      body: file,
      cache: 'no-store',
    });
    let data = null;
    try { data = await res.json(); } catch (_) { /* 非 JSON */ }
    if (!res.ok || (data && data.ok === false)) {
      throw new Error((data && data.error) || `上传失败（HTTP ${res.status}）`);
    }
    return data || {};
  }

  async function uploadFeedFiles(files) {
    const box = $('#feed-result');
    box.classList.add('hidden');
    const keep = $('#feed-keep-structure').checked;
    const list = Array.from(files || []);
    const images = [];
    const skipped = [];
    list.forEach((f) => {
      if (isMediaFile(f.name)) images.push(f);
      else skipped.push({ name: f.name, reason: '不是受支持的图片或视频' });
    });
    if (!images.length) {
      showFeedResult(0, skipped, '没有可投喂的照片/视频');
      return;
    }
    let archived = 0;
    let done = 0;
    for (const file of images) {
      done += 1;
      showFeedProgress(done, images.length, file.name);
      let rel = '';
      if (keep) {
        rel = file._rel || file.webkitRelativePath || '';
        const parts = String(rel).split('/');
        parts.pop();
        rel = parts.join('/');
      }
      try {
        await uploadOneFeedFile(file, rel);
        archived += 1;
      } catch (e) {
        skipped.push({ name: file.name, reason: e.message || String(e) });
      }
    }
    try {
      const refreshed = await POST('/api/refresh');
      applyState(refreshed.state);
      if (S.view === 'cards') renderCards();
      else if (S.view === 'unclassified') await openUnclassified();
      else if (S.view === 'timeline') await openTimeline();
      else if (S.view === 'browse') await loadBrowse(true);
    } catch (e) {
      skipped.push({ name: '重新扫描', reason: e.message });
    }
    showFeedResult(archived, skipped, `已复制进「${UNCLASSIFIED}」文件夹`);
    toast(`投喂完成：成功 ${archived} 张，跳过 ${skipped.length} 个`, archived ? 'ok' : 'error');
  }

  async function feedByPath() {
    const input = $('#feed-path-input');
    const path = String(input.value || '').trim();
    if (!path) { toast('先填写本机文件夹路径', 'error'); return; }
    $('#feed-result').classList.add('hidden');
    $('#feed-progress').classList.remove('hidden');
    $('#feed-bar-fill').style.width = '35%';
    $('#feed-status').textContent = '服务器正在按原格式复制…';
    try {
      const data = await POST('/api/feed', {
        paths: [path], keep_structure: $('#feed-keep-structure').checked,
      });
      applyState(data.state);
      S.targetsCache = null;
      showFeedResult(Number(data.archived_count) || 0, data.skipped || [],
                     `已复制进「${UNCLASSIFIED}」文件夹 · 当前图库 ${data.total} 张`);
      toast(`投喂完成：成功 ${data.archived_count} 张，跳过 ${data.skipped_count} 个`,
            data.archived_count ? 'ok' : 'error');
      if (S.view === 'cards') renderCards();
      else if (S.view === 'unclassified') await openUnclassified();
      input.value = '';
    } catch (e) {
      $('#feed-progress').classList.add('hidden');
      toast(e.message, 'error');
    }
  }

  function readEntryAll(reader) {
    return new Promise((resolve, reject) => {
      const out = [];
      const step = () => reader.readEntries((entries) => {
        if (!entries.length) { resolve(out); return; }
        out.push(...entries);
        step();
      }, reject);
      step();
    });
  }

  async function collectEntry(entry, relPath, out) {
    if (!entry) return;
    if (entry.isFile) {
      const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
      file._rel = relPath;
      out.push(file);
      return;
    }
    if (entry.isDirectory) {
      const entries = await readEntryAll(entry.createReader());
      const base = relPath ? `${relPath}/${entry.name}` : entry.name;
      for (const child of entries) await collectEntry(child, base, out);
    }
  }

  async function filesFromDataTransfer(dt) {
    const out = [];
    const items = dt && dt.items ? Array.from(dt.items) : [];
    const entries = [];
    items.forEach((item) => {
      if (item.kind !== 'file') return;
      const entry = item.webkitGetAsEntry ? item.webkitGetAsEntry() : null;
      if (entry) entries.push(entry);
    });
    if (entries.length) {
      for (const entry of entries) await collectEntry(entry, '', out);
      return out;
    }
    return Array.from(dt && dt.files ? dt.files : []);
  }
  let heartbeatTimer = null;
  let mobileBridgeTimer = null;

  async function heartbeat() {
    if (window.__psLoggedOut) return;
    if (isMobileBridgeContext()) {
      // 手机桥接模式的连通状态由 P2PClient 维护（直连 / IPv6 / P2P / 重试 / 配对码失效），不再误报「本地服务」。
      // 连接就绪时顺手探一次轻量 /api/health：断网（例如手机离开 Wi-Fi 切 5G）会让直连请求触发
      // P2PClient.reconnect() —— 自动重新选路 LAN → IPv6 → P2P，无需重开 App。
      try {
        const client = window.P2PClient && window.P2PClient.current;
        const info = mobileBridgeStatus();
        // 只对直连做 2.5s 探活（局域网地址断了会挂住请求）；P2P 走同一条有序 DataChannel，
        // 图库大流量时探活会被排在后头 ≥2.5s 误判掉线并触发无谓重连（表现为一直「网络切换」），
        // 所以 P2P 的断线改由 RTC 连接状态 / DataChannel close 自己检测与自动重连。
        if (client && (info.state === 'direct' || info.state === 'native')
            && !client._reconnecting) {
          // 2.5s 短超时：手机离开 Wi-Fi 后连旧局域网 IP 的 TCP 会静默挂很久，超时即判定通道已断并触发重新选路；
          // native 模式同样走本地回环代理 /api/health 探活：代理 502/503/504 或请求失败都会自动重走 3 级选路。
          const ctrl = new AbortController();
          const timer = setTimeout(() => { try { ctrl.abort(); } catch (_) {} }, 2500);
          try {
            const res = await client.request('/api/health', { method: 'GET', timeoutMs: 4000, signal: ctrl.signal });
            if (!res || !(res.status >= 200 && res.status < 300)) throw new Error('health');
          } catch (err) {
            try { if (client && !client._reconnecting && !window.__psLoggedOut) client.reconnect(); } catch (_) {}
          } finally {
            clearTimeout(timer);
          }
        }
      } catch (_) { /* 连接状态/自动重连结果由 P2PClient 反映到状态条 */ }
      setHeartbeat('ok', '');
      return;
    }
    if (!S.state) return;
    try {
      await POST('/api/page/ping');
      setHeartbeat('ok', isMobileUiContext() ? directLinkLabel() : '本地服务已连接');
    } catch (e) {
      if (e && e.status === 401) setHeartbeat('bad', '需要连接密码解锁');
      else setHeartbeat('bad', isMobileUiContext() ? '连不上电脑，正在重试…' : '服务无响应，正在重试…');
    }
  }

  // --------------------------------------------------------------- 事件绑定
  function bind() {
    $('#btn-open-library').addEventListener('click', () => openLibrary($('#library-path').value));
    $('#btn-pick-library').addEventListener('click', pickLibrary);
    $('#library-path').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); openLibrary($('#library-path').value); }
    });
    $('#hero-pick').addEventListener('click', pickLibrary);
    $('#hero-manual').addEventListener('click', focusLibraryPath);
    $('#hero-feed').addEventListener('click', openFeedModal);

    $('#btn-add-category').addEventListener('click', addCategory);
    $('#btn-feed').addEventListener('click', openFeedModal);
    $('#btn-start-classify').addEventListener('click', startClassify);
    $('#hero-start-classify').addEventListener('click', startClassify);
    $('#btn-multiselect').addEventListener('click', () => setMulti(!S.multi));
    $('#btn-select-all').addEventListener('click', selectAllVisible);
    $$('.media-filter-btn').forEach((btn) => {
      btn.addEventListener('click', () => setMediaFilter(btn.dataset.media));
    });
    $('#btn-delete-selected').addEventListener('click', deleteSelected);
    $('#btn-classify-selected').addEventListener('click', () => classifySelected());
    $('#btn-favorite-selected').addEventListener('click', favoriteSelected);
    $('#btn-settings').addEventListener('click', openHotkeyModal);

    $('#btn-refresh').addEventListener('click', refreshLibrary);

    $('#browse-back').addEventListener('click', browseBack);
    $('#browse-more').querySelector('button').addEventListener('click', () => loadBrowse(false));
    $('#btn-add-subalbum').addEventListener('click', () => {
      if (S.browse) addSubalbumAt(S.browse.rel);
    });
    $('#btn-browse-sort').addEventListener('click', startClassify);

    $('#timeline-back').addEventListener('click', showCards);
    $('#timeline-more').querySelector('button').addEventListener('click', () => loadTimeline(false));

    $('#unclassified-back').addEventListener('click', showCards);
    $('#unclassified-more').querySelector('button').addEventListener('click', () => loadUnclassified(false));
    $('#btn-unclassified-sort').addEventListener('click', startClassify);

    $('#favorites-back').addEventListener('click', showCards);
    $('#favorites-more').querySelector('button').addEventListener('click', () => loadFavorites(false));
    $('#btn-favorites-sort').addEventListener('click', startClassify);

    $('#sort-back').addEventListener('click', sortBack);
    $('#btn-hotkey-settings').addEventListener('click', openHotkeyModal);
    $('#btn-sort-favorite').addEventListener('click', favoriteCurrent);
    $('#sort-img').addEventListener('contextmenu', (e) => {
      e.preventDefault();
      const R = S.sort;
      const cur = R && R.items[R.cursor];
      if (cur) renamePhoto(cur);
    });

    $('#trash-back').addEventListener('click', showCards);
    $('#trash-retention').addEventListener('change', (e) => {
      if (e.target.value === 'custom') {
        $('#retention-custom-wrap').classList.remove('hidden');
        $('#retention-custom').focus();
        return;
      }
      $('#retention-custom-wrap').classList.add('hidden');
      applyRetention(Number(e.target.value));
    });
    $('#retention-apply').addEventListener('click', () => applyRetention($('#retention-custom').value));
    $('#trash-restore').addEventListener('click', () => restoreItems(Array.from(S.trash ? S.trash.selected : [])));
    $('#trash-empty-btn').addEventListener('click', emptyTrash);
    $('#trash-more').querySelector('button').addEventListener('click', () => loadTrash(false));

    $('#choice-cancel').addEventListener('click', () => closeChoice(null));
    $('#choice-a').addEventListener('click', () => closeChoice('unclassified'));
    $('#choice-b').addEventListener('click', () => closeChoice('trash'));
    $$('[data-choice-cancel="1"]').forEach((el) => bindBackdropDismiss(el, () => closeChoice(null)));

    $('#classify-cancel').addEventListener('click', () => closeClassify(null));
    $$('[data-classify-cancel="1"]').forEach((el) => bindBackdropDismiss(el, () => closeClassify(null)));
    installMarquee();

    $('#ctx-menu').addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-action]');
      if (!btn) return;
      const cat = ctxCat;
      const action = btn.dataset.action;
      closeCardMenu();
      if (!cat) return;
      if (action === 'rename') renameCategory(cat);
      else if (action === 'delete') deleteCategoryByHotkey(cat.id || cat.hotkey);
    });
    $('#sub-ctx-menu').addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-action]');
      if (!btn) return;
      const dir = ctxSub;
      const action = btn.dataset.action;
      closeSubMenu();
      if (!dir) return;
      if (action === 'rename') renameSubalbum(dir);
      else if (action === 'delete') deleteSubalbum(dir);
    });
    const photoMenuEl = $('#photo-ctx-menu');
    const classifyItem = photoMenuEl.querySelector('button[data-action="classify"]');
    classifyItem.addEventListener('mouseenter', () => {
      if (Date.now() < photoMenuBackAt) return;   // 刚点过「← 返回」不立刻再展开
      openClassifyMenu(classifyItem);
    });
    classifyItem.addEventListener('click', (e) => {
      e.stopPropagation();
      photoMenuBackAt = 0;
      openClassifyMenu(classifyItem);
    });
    // 根菜单最底部的「← 返回」= 关闭整个右键菜单（每一级都有返回入口）
    photoMenuEl.querySelector('button[data-action="back"]').addEventListener('click', (e) => {
      e.stopPropagation();
      closePhotoMenu();
    });
    ['favorite', 'rename', 'delete'].forEach((action) => {
      const btn = photoMenuEl.querySelector(`button[data-action="${action}"]`);
      btn.addEventListener('mouseenter', () => trimPhotoSubmenus(1));
    });
    photoMenuEl.querySelector('button[data-action="favorite"]')
      .addEventListener('click', favoriteFromPhotoMenu);
    photoMenuEl.querySelector('button[data-action="rename"]')
      .addEventListener('click', renameFromPhotoMenu);
    photoMenuEl.querySelector('button[data-action="delete"]')
      .addEventListener('click', deleteFromPhotoMenu);
    document.addEventListener('click', (e) => {
      if (e.button !== 0) return;
      if (!(e.target instanceof Element)) return;
      if (e.target.closest('#photo-ctx-menu, .ctx-submenu')) return;
      closePhotoMenu();
    });
    document.addEventListener('scroll', (e) => {
      if (e.target instanceof Element && e.target.closest('.ctx-submenu')) return;
      closeCardMenu();
      closeSubMenu();
      // 刚弹出的一小段时间里，卡片预览/图片加载落定引起的自动滚动不能把菜单自己关掉；
      // 真实的用户滚动（500ms 之后）照旧关闭。
      if (Date.now() - photoMenuOpenedAt < 500) return;
      closePhotoMenu();
    }, true);
    window.addEventListener('resize', () => { closeCardMenu(); closeSubMenu(); closePhotoMenu(); });
    document.addEventListener('click', (e) => {
      if (!(e.target instanceof Element) || !e.target.closest('#ctx-menu')) closeCardMenu();
      if (!(e.target instanceof Element) || !e.target.closest('#sub-ctx-menu')) closeSubMenu();
    });

    // 看原图弹窗
    $('#preview-close').addEventListener('click', closePreview);
    $$('[data-preview-cancel="1"]').forEach((el) => bindBackdropDismiss(el, closePreview));
    $('#preview-prev').addEventListener('click', () => previewStep(-1));
    $('#preview-next').addEventListener('click', () => previewStep(1));
    $('#preview-classify').addEventListener('click', previewClassify);
    $('#preview-favorite').addEventListener('click', previewFavorite);
    $('#preview-delete').addEventListener('click', previewDelete);
    $('#preview-sort').addEventListener('click', previewOpenSort);

    // 投喂图库弹窗
    $('#feed-close').addEventListener('click', closeFeedModal);
    $$('[data-feed-cancel="1"]').forEach((el) => bindBackdropDismiss(el, closeFeedModal));
    $('#btn-feed-files').addEventListener('click', () => $('#feed-file-input').click());
    $('#btn-feed-folder').addEventListener('click', () => $('#feed-dir-input').click());
    $('#feed-file-input').addEventListener('change', async (e) => {
      await uploadFeedFiles(e.target.files);
      e.target.value = '';
    });
    $('#feed-dir-input').addEventListener('change', async (e) => {
      await uploadFeedFiles(e.target.files);
      e.target.value = '';
    });
    $('#btn-feed-path').addEventListener('click', feedByPath);
    $('#feed-path-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); feedByPath(); }
    });
    const drop = $('#feed-drop');
    ['dragenter', 'dragover'].forEach((name) => drop.addEventListener(name, (e) => {
      e.preventDefault();
      e.stopPropagation();
      drop.classList.add('is-over');
    }));
    ['dragleave', 'dragend'].forEach((name) => drop.addEventListener(name, (e) => {
      if (name === 'dragleave' && drop.contains(e.relatedTarget)) return;
      drop.classList.remove('is-over');
    }));
    drop.addEventListener('drop', async (e) => {
      e.preventDefault();
      e.stopPropagation();
      drop.classList.remove('is-over');
      const files = await filesFromDataTransfer(e.dataTransfer);
      await uploadFeedFiles(files);
    });
    // 直接拖到页面空白处也接住（自动打开投喂弹窗）
    const feedBtn = $('#btn-feed');
    if (feedBtn) {
      ['dragenter', 'dragover'].forEach((name) => feedBtn.addEventListener(name, (e) => {
        if (!(e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files'))) return;
        e.preventDefault();
        feedBtn.classList.add('is-over');
      }));
      ['dragleave', 'dragend', 'drop'].forEach((name) => feedBtn.addEventListener(name, () => {
        feedBtn.classList.remove('is-over');
      }));
    }
    document.addEventListener('dragover', (e) => {
      if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files')) {
        e.preventDefault();
      }
    });
    document.addEventListener('drop', async (e) => {
      if (!(e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files'))) return;
      e.preventDefault();
      if (e.target instanceof Element && e.target.closest('#feed-modal')) return;
      if (!openFeedModal()) return;
      const files = await filesFromDataTransfer(e.dataTransfer);
      await uploadFeedFiles(files);
    });

    // 遮罩误关防护：记录真实 mousedown 落点，click 时两者都必须落在遮罩本身才关闭。
    document.addEventListener('mousedown', (e) => { modalDownTarget = e.target; }, true);
    document.addEventListener('mouseup', () => {
      setTimeout(() => { modalDownTarget = null; }, 0);
    }, true);

    $('#modal-cancel').addEventListener('click', () => closeConfirm(false));
    $('#modal-ok').addEventListener('click', () => closeConfirm(true));
    $$('[data-cancel="1"]').forEach((el) => bindBackdropDismiss(el, () => closeConfirm(false)));

    $('#prompt-cancel').addEventListener('click', cancelPrompt);
    $('#prompt-ok').addEventListener('click', submitPrompt);
    $$('[data-prompt-cancel="1"]').forEach((el) => bindBackdropDismiss(el, cancelPrompt));
    $('#prompt-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); submitPrompt(); }
      if (e.key === 'Escape') { e.preventDefault(); cancelPrompt(); }
    });

    $('#hotkey-cancel').addEventListener('click', closeHotkeyModal);
    $('#hotkey-save').addEventListener('click', saveHotkeySettings);
    $('#btn-import-last-categories').addEventListener('click', importLastCategories);
    $('#hotkey-pick-library').addEventListener('click', async () => {
      closeHotkeyModal();
      await pickLibrary();
      openHotkeyModal();
    });
    $$('[data-hotkey-cancel="1"]').forEach((el) => bindBackdropDismiss(el, closeHotkeyModal));

    document.addEventListener('keydown', onKeydown);

    document.addEventListener('visibilitychange', () => { if (!document.hidden) heartbeat(); });
    window.addEventListener('focus', heartbeat);
    window.addEventListener('pageshow', heartbeat);
    if (heartbeatTimer === null) heartbeatTimer = setInterval(heartbeat, 5000);
    refreshMobilePairInfo();
    setInterval(refreshMobilePairInfo, 4000);
  }

  // --------------------------------------------------------------- 顶栏「手机连接」
  // 显示本机配对码（机器码）与连接密码：手机端「照片筛选器」入口页输入这两个值即可连上这台电脑。
  // 只在桌面端本地页面显示；手机端 / P2P 客户端本身不显示；非 bridge 模式（接口 404）自动隐藏。
  async function refreshMobilePairInfo() {
    const box = $('#mobile-pair');
    if (!box) return;
    try {
      if (window.P2PClient && window.P2PClient.current) { box.classList.add('hidden'); return; }
      const res = await fetch('/api/p2p/status', { cache: 'no-store' });
      if (!res.ok) { box.classList.add('hidden'); return; }
      const data = await res.json();
      if (!data || data.enabled === false || !data.code || !data.pin) { box.classList.add('hidden'); return; }
      const codeEl = $('#mp-code');
      const pinEl = $('#mp-pin');
      const stEl = $('#mp-state');
      if (codeEl.textContent !== String(data.code)) codeEl.textContent = String(data.code);
      if (pinEl.textContent !== String(data.pin)) pinEl.textContent = String(data.pin);
      const online = Number(data.authed_sessions || 0) > 0;
      stEl.textContent = online ? '手机已连接' : (data.registered ? '等待手机连接' : '正在注册…');
      stEl.classList.toggle('is-on', online);
      box.classList.remove('hidden');
      if (!box.dataset.bound) {
        box.dataset.bound = '1';
        $('#mp-copy-code').addEventListener('click', () => copyMobilePairField('code'));
        $('#mp-copy-pin').addEventListener('click', () => copyMobilePairField('pin'));
      }
    } catch (_) {
      try { box.classList.add('hidden'); } catch (_) {}
    }
  }

  function copyMobilePairField(which) {
    try {
      const el = $(which === 'pin' ? '#mp-pin' : '#mp-code');
      const text = String((el && el.textContent) || '').trim();
      if (!text || text === '—') return;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).catch(() => {});
      } else {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand('copy'); } catch (_) {}
        ta.remove();
      }
      toast((which === 'pin' ? '密码' : '配对码') + '已复制：' + text, 'ok');
    } catch (_) {}
  }

  function onKeydown(e) {
    if (!S.state) return;
    const tag = (e.target && e.target.tagName) || '';
    const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(tag)
      || (e.target && e.target.isContentEditable);
    if (typing) {
      // 焦点在「图片路径」输入框里按 Esc 也要能关掉设置弹窗（不然只能点取消）
      if (e.key === 'Escape' && !$('#hotkey-modal').classList.contains('hidden')) {
        e.preventDefault();
        if (hkSelectedPath) selectHotkeyPath('');
        closeHotkeyModal();
      }
      return;
    }
    if (!$('#ctx-menu').classList.contains('hidden')) {
      if (e.key === 'Escape') { e.preventDefault(); closeCardMenu(); }
      return;
    }
    if (!$('#sub-ctx-menu').classList.contains('hidden')) {
      if (e.key === 'Escape') { e.preventDefault(); closeSubMenu(); }
      return;
    }
    if (!$('#photo-ctx-menu').classList.contains('hidden')) {
      if (e.key === 'Escape') { e.preventDefault(); closePhotoMenu(); }
      return;
    }
    if (!$('#choice-modal').classList.contains('hidden')) {
      if (e.key === 'Escape') { e.preventDefault(); closeChoice(null); }
      return;
    }
    if (!$('#classify-modal').classList.contains('hidden')) {
      // 归类弹窗里纯粹鼠标点目标：不再监听分类快捷键。
      if (e.key === 'Escape') { e.preventDefault(); closeClassify(null); }
      return;
    }
    if (!$('#hotkey-modal').classList.contains('hidden')) {
      // 设置里：选中一行图库后，直接按键盘就把快捷键绑给它；Delete / Backspace 只解绑。
      if (e.key === 'Escape') {
        e.preventDefault();
        if (hkSelectedPath) { selectHotkeyPath(''); return; }   // 先取消选中，再按一次才关弹窗
        closeHotkeyModal();
        return;
      }
      if (!hkSelectedPath) return;
      if (e.key === 'Delete' || e.key === 'Backspace') {
        e.preventDefault();
        clearHotkey(findHotkeyNode(hkSelectedPath));
        return;
      }
      if (HK_MODIFIER_ONLY.has(e.key) || e.key === 'Tab' || e.key === 'Enter') return;
      e.preventDefault();
      const result = hotkeyFromEvent(e);
      if (result.reserved) {
        $('#hotkey-error').textContent =
          `「${result.reserved}」是分拣页系统保留键（翻页/删除/撤回/返回），请换一个或加 Ctrl/Alt/Shift`;
        return;
      }
      if (!result.hotkey) {
        $('#hotkey-error').textContent = `这个键不支持绑定：${result.invalid || '未知键'}`;
        return;
      }
      bindHotkey(findHotkeyNode(hkSelectedPath), result.hotkey);
      return;
    }
    if (!$('#feed-modal').classList.contains('hidden')) {
      if (e.key === 'Escape') { e.preventDefault(); closeFeedModal(); }
      return;
    }
    if (!$('#prompt-modal').classList.contains('hidden')) return;
    if (!$('#modal').classList.contains('hidden')) {
      if (e.key === 'Escape') { e.preventDefault(); closeConfirm(false); }
      return;
    }
    if (!$('#preview-modal').classList.contains('hidden')) {
      if (e.key === 'Escape') { e.preventDefault(); closePreview(); return; }
      if (e.key === 'Backspace') { e.preventDefault(); previewUndo(); return; }
      if (e.key === 'Delete') { e.preventDefault(); previewDelete(); return; }
      const pv = $('#preview-video');
      const videoFocused = !!(pv && document.activeElement === pv
        && !pv.classList.contains('hidden') && pv.offsetParent !== null);
      if (videoFocused && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')
          && !e.ctrlKey && !e.altKey && !e.metaKey) {
        return;                            // 交还系统 <video> 拖进度条，不拦翻页
      }
      if (e.key === 'ArrowLeft' || e.key === 'a' || e.key === 'A') {
        e.preventDefault(); previewStep(-1); return;
      }
      if (e.key === 'ArrowRight' || e.key === 'd' || e.key === 'D') {
        e.preventDefault(); previewStep(1); return;
      }
      return;
    }

    if (S.view === 'sort') {
      const sv = $('#sort-video');
      const videoFocused = !!(sv && document.activeElement === sv
        && !sv.classList.contains('hidden') && sv.offsetParent !== null);
      if (videoFocused && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')
          && !e.ctrlKey && !e.altKey && !e.metaKey) {
        return;                            // 交还系统 <video> 拖进度条，不拦翻页
      }
      const slot = matchHotkey(e);
      if (slot) { e.preventDefault(); classifyCurrent(slot.hotkey); return; }
      if (e.key === 'Delete') { e.preventDefault(); trashCurrent(); return; }
      if (e.key === 'Backspace') { e.preventDefault(); undoLast(); return; }
      if (e.key === 'f' || e.key === 'F') { e.preventDefault(); favoriteCurrent(); return; }
      if (e.key === 'Escape') { e.preventDefault(); sortBack(); return; }
      if (e.key === 'a' || e.key === 'A' || e.key === 'ArrowLeft') { e.preventDefault(); moveSort(-1); return; }
      if (e.key === 'd' || e.key === 'D' || e.key === 'ArrowRight') { e.preventDefault(); moveSort(1); return; }
      return;
    }

    if (S.view === 'timeline' || S.view === 'browse' || S.view === 'unclassified'
        || S.view === 'favorites' || S.view === 'cards') {
      // 浏览视图/主画布不再截胡分类快捷键（快捷键只属于「开始分类」的单张分拣页）；
      // 只保留 Backspace 撤回，方便右键批量操作（含图库卡片）后立刻撤整批。
      if (e.key === 'Backspace') { e.preventDefault(); undoLast(); return; }
    }

    if (e.key === 'Escape') {
      if (S.view === 'browse') browseBack();
      else if (S.view === 'timeline' || S.view === 'trash'
               || S.view === 'unclassified' || S.view === 'favorites') showCards();
    }
  }

  // --------------------------------------------------------------- 启动
  async function boot() {
    bind();
    try {
      window.addEventListener('ps-connection-state', () => {
        if (!isMobileBridgeContext()) return;
        setHeartbeat('ok', '');
        syncMobileBridgeState();
      });
      window.addEventListener('ps-connection-logout', () => {
        window.__psHeartbeatStopped = true;
        try { if (heartbeatTimer) clearInterval(heartbeatTimer); } catch (_) {}
        try { if (mobileBridgeTimer) clearInterval(mobileBridgeTimer); } catch (_) {}
        heartbeatTimer = null;
        mobileBridgeTimer = null;
      });
      if (isMobileBridgeContext() && mobileBridgeTimer === null) {
        mobileBridgeTimer = setInterval(() => { try { heartbeat(); } catch (_) {} }, 5000);
      }
    } catch (_) {}
    try {
      applyState(await GET('/api/state'));
    } catch (e) {
      if (isMobileBridgeContext()) {
        setHeartbeat('bad', '');
      } else if (e && e.status === 401) {
        setHeartbeat('bad', '需要连接密码解锁');
      } else {
        setHeartbeat('bad', isMobileUiContext() ? '连不上电脑，正在重试…' : '连不上本地服务');
        toast(e.message, 'error');
      }
    }
    if (S.state && S.state.root) await showCards();
    else showEmpty();
    heartbeat();
  }

  window.photoSorter = {
    get state() { return S.state; },
    get view() { return S.view; },
    get sort() { return S.sort; },
    get browse() { return S.browse; },
    get timeline() { return S.timeline; },
    get unclassified() { return S.unclassified; },
    get favorites() { return S.favorites; },
    get preview() { return S.preview; },
    get trash() { return S.trash; },
    get multi() { return S.multi; },
    get mediaFilter() { return S.mediaFilter; },
    get selection() { return Array.from(S.selection); },
    setMediaFilter,
    openLibrary,
    openUnclassified,
    openFeed: openFeedModal,
    feedFiles: uploadFeedFiles,
    targets: getTargets,
    classify: classifyCurrent,
    classifySelected,
    refresh: refreshState,
    // mobile.js 底部触控栏 / 滑动手势复用的现有入口
    previewStep,
    previewClassify,
    previewFavorite,
    previewDelete,
    previewUndo,
    previewClose: closePreview,
    moveSort,
    favoriteCurrent,
    trashCurrent,
    undoLast,
    sortClassifyTarget,
    sortBack,
  };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
