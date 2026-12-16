/* =============================================================================
 * 照片筛选器 · 手机端触控 UI + PIN 解锁 + 手机连接入口 + 轻量配对引导页
 *
 * 职责：
 *   1. 自动检测窄屏 / ?mobile=1，给 html/body 加 mobile-ui（桌面宽屏不启用）；
 *   2. 拦截 401：弹出 6 位 PIN 解锁弹层，登录成功记住 Token（Cookie + localStorage）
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

  // Item 105 追加：首帧前/早期同步主题（三态）与动效偏好（connect.html 不加载 app.js；index 由内联脚本 + PSMotion 处理）
  try {
    if (window.PSMotion && typeof window.PSMotion.applyTheme === 'function') {
      window.PSMotion.applyTheme();
    } else {
      let mode = 'auto';
      try { mode = localStorage.getItem('ps_theme_mode') || 'auto'; } catch (_) {}
      if (mode !== 'light' && mode !== 'dark') mode = 'auto';
      let dark = false;
      try { dark = !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches); } catch (_) {}
      const deTheme = document.documentElement;
      if (deTheme) deTheme.setAttribute('data-theme', (mode === 'dark' || (mode === 'auto' && dark)) ? 'dark' : 'light');
      try {
        const mq = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)');
        if (mq && mq.addEventListener) {
          mq.addEventListener('change', (ev) => {
            let cur = 'auto';
            try { cur = localStorage.getItem('ps_theme_mode') || 'auto'; } catch (_) {}
            if (cur === 'auto' && deTheme) deTheme.setAttribute('data-theme', ev.matches ? 'dark' : 'light');
          });
        }
      } catch (_) {}
    }
  } catch (_) {}
  try {
    if (window.PSMotion && typeof window.PSMotion.applyPreference === 'function') {
      window.PSMotion.applyPreference();
    } else {
      let raw = null;
      try { raw = localStorage.getItem('ps_reduce_motion'); } catch (_) {}
      let sys = false;
      try { sys = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches); } catch (_) {}
      const reduce = raw === '1' || (raw !== '0' && sys);
      const de = document.documentElement;
      if (de) {
        de.classList.toggle('ps-reduce-motion', reduce);
        if (reduce) de.setAttribute('data-reduce-motion', '1');
        else de.removeAttribute('data-reduce-motion');
        de.classList.toggle('ps-force-motion', raw === '0');
      }
    }
  } catch (_) {}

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
      // 手机端可写白名单上下文（?mobile=1 / APK appassets / mobile-ui）：APK 固定带 ?readonly=1 只是传输边界，
      // 后端与 p2p_client 白名单（classify/trash/undo/categories add/quick-buttons）已允许写，UI 不能再当只读。
      if (window.P2PClient && typeof window.P2PClient.isMobileWhitelistContext === 'function'
          && window.P2PClient.isMobileWhitelistContext()) return false;
      if (document.documentElement.classList.contains('ps-readonly')) return true;
      if (window.P2PClient && typeof window.P2PClient.isReadonly === 'function'
          && window.P2PClient.isReadonly()) return true;
    } catch (_) {}
    return false;
  };

  // Item 113：手机连旧版电脑端（allowed_writes 缺 /api/classify 或 /api/favorite）的提示与 403 中文映射
  const LEGACY_HOST_MSG = '当前连接的电脑端版本较旧（暂不支持分类/收藏），请重新扫码连接新版电脑端或升级电脑端';
  let hostLegacyDetected = false;
  let hostCapabilityCheckedAt = 0;
  let hostCapabilityCheckedKey = '';
  let hostCapabilityBusy = false;

  function mapMobileApiErrorText(rawError, status, serverMessage) {
    const raw = String(rawError == null ? '' : rawError).trim();
    const msg = String(serverMessage == null ? '' : serverMessage).trim();
    const low = (raw + ' ' + msg).toLowerCase();
    if (Number(status) === 403 && (raw === 'readonly_mode' || low.includes('readonly_mode')
        || msg.includes('跨站请求被拒绝') || low.includes('origin='))) {
      return LEGACY_HOST_MSG;
    }
    return msg || raw || ('请求失败（HTTP ' + (Number(status) || 0) + '）');
  }

  function ensureLegacyBanner() {
    if (!document.body) return null;
    let el = document.getElementById('mobile-legacy-banner');
    if (!el) {
      el = document.createElement('div');
      el.id = 'mobile-legacy-banner';
      el.className = 'mobile-legacy-banner hidden';
      el.setAttribute('role', 'alert');
      el.innerHTML = '<span class="legacy-ico" aria-hidden="true">!</span>'
        + '<span class="legacy-text">' + esc(LEGACY_HOST_MSG) + '</span>'
        + '<button type="button" class="legacy-close" aria-label="关闭旧版提示" title="关闭">×</button>';
      document.body.appendChild(el);
      const btn = el.querySelector('.legacy-close');
      if (btn) btn.addEventListener('click', () => el.classList.add('hidden'));
    }
    return el;
  }

  function showLegacyHostBanner(withToast) {
    const was = hostLegacyDetected;
    hostLegacyDetected = true;
    const el = ensureLegacyBanner();
    if (el) el.classList.remove('hidden');
    try { updateConnectionUI(); } catch (_) {}
    if (withToast && !was) mobileToast(LEGACY_HOST_MSG, 'error');
    return was;
  }

  function clearLegacyHostBanner() {
    hostLegacyDetected = false;
    const el = document.getElementById('mobile-legacy-banner');
    if (el) el.classList.add('hidden');
  }

  function normalizeAllowedWrites(raw) {
    if (!Array.isArray(raw)) return null;
    return raw.map((x) => String(x == null ? '' : x).trim().replace(/\s+/g, ' '))
      .filter(Boolean);
  }

  function allowedWritesInclude(writes, path) {
    const target = String(path || '').toUpperCase();
    return (writes || []).some((entry) => {
      const parts = String(entry || '').split(' ');
      return parts.length >= 2 && parts[0].toUpperCase() === 'POST'
        && parts[1].split('?')[0].toUpperCase() === target;
    });
  }

  function mobileToast(text, kind = '') {
    try {
      const host = document.getElementById('toast-wrap') || document.body;
      if (!host) return;
      // 单槽：新提示直接替换旧提示，避免连续操作时叠成一大块遮挡底部控件
      host.querySelectorAll('.toast').forEach((old) => old.remove());
      const el = document.createElement('div');
      el.className = 'toast' + (kind ? ' ' + kind : '');
      el.textContent = String(text || '');
      host.appendChild(el);
      try {
        if (window.PSMotion && typeof window.PSMotion.positionToast === 'function') {
          window.PSMotion.positionToast(el);
        }
      } catch (_) {}
      setTimeout(() => {
        el.style.opacity = '0';
        el.style.transition = 'opacity 160ms cubic-bezier(0.16, 1, 0.3, 1), transform 160ms cubic-bezier(0.16, 1, 0.3, 1)';
        el.style.transform = 'translateY(6px)';
      }, 1750);
      setTimeout(() => el.remove(), 1750 + 160 + 40);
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

  function syncSortViewClass() {
    if (isConnectPage || !document.body) return;
    const ps = window.photoSorter;
    const view = (ps && ps.view) || '';
    const subview = ['browse', 'timeline', 'unclassified', 'favorites', 'trash', 'sort', 'vlibrary'].includes(view);
    document.body.classList.toggle('is-sort-view', !!(mobileOn && view === 'sort'));
    document.body.classList.toggle('is-subview', !!(mobileOn && subview));
    if (typeof syncMobileBackPill === 'function') syncMobileBackPill();
  }

  function applyMobileMode() {
    if (isConnectPage) return;
    mobileOn = forceMobile || isNarrow();
    document.documentElement.classList.toggle('mobile-ui', mobileOn);
    if (document.body) document.body.classList.toggle('mobile-ui', mobileOn);
    syncSortViewClass();
    updateActionBar();
    renderQuickButtons();
    syncPreviewTrack();
    syncSortTrack();
    try { syncMobilePreviewCloseId(); } catch (_) {}
    try { installStageSwipeUp(); } catch (_) {}
    try { ensureMobileMainTabs(); ensurePhonePanel(); ensureCloudGuide(); } catch (_) {}
    try { updateCloudTabState(); } catch (_) {}
    if (mobileOn && mobileTab === 'phone') { try { phoneRefreshView(false); } catch (_) {} }
    if (typeof updateConnectionUI === 'function') updateConnectionUI();
    try { checkHostCapabilities(); } catch (_) {}
  }

  // ===========================================================================
  // Item 105：手机端分类全链路 + 5 按钮绑定 + idx±2 预渲染轨道
  // 所有请求沿用 p2p_client.js / mobile.js 现有 token header 机制（window.fetch 已包 Authorization）。
  // ===========================================================================
  const mediaFileUrl = (photo) => `/api/file?id=${encodeURIComponent(photo.id)}`;
  const isVideoPhoto = (photo) => !!photo && (photo.media_type === 'video'
    || /\.(mp4|mov|mkv|avi|webm|m4v)$/i.test(String(photo.name || photo.rel || '')));

  // Item 114：找网格/胶片条里已加载好的缩略图（blob: 或已 complete 的 URL），给预渲染 slide 当首帧占位
  function findLoadedThumbUrl(photo) {
    if (!photo || !photo.id) return '';
    let id = String(photo.id);
    try {
      const selectors = [
        `.photo-card[data-id="${CSS.escape(id)}"] img`,
        `#filmstrip .film-item[data-id="${CSS.escape(id)}"] img`,
      ];
      for (const sel of selectors) {
        const img = document.querySelector(sel);
        if (!img) continue;
        const src = String(img.currentSrc || img.getAttribute('src') || img.src || '');
        if (!src) continue;
        if (src.startsWith('blob:') || src.startsWith('data:')) return src;
        if (img.complete && img.naturalWidth > 0) return src;
      }
    } catch (_) {}
    return '';
  }

  async function apiJson(method, path, body) {
    const headers = { 'Cache-Control': 'no-store' };
    if (method !== 'GET') headers['X-PhotoSorter'] = '1';
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const res = await window.fetch(path, {
      method,
      headers,
      cache: 'no-store',
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (!res.ok || (data && data.ok === false)) {
      const rawError = String((data && data.error) || '');
      const mapped = mapMobileApiErrorText(rawError, res.status, (data && data.message) || '');
      const err = new Error(mapped || `请求失败（HTTP ${res.status}）`);
      err.status = res.status;
      err.data = data || {};
      err.rawError = rawError;
      if (mapped === LEGACY_HOST_MSG) showLegacyHostBanner(true);
      throw err;
    }
    return data || {};
  }

  // Item 113：手机连接就绪后读 /api/p2p/status 的 allowed_writes；缺 /api/classify 或 /api/favorite
  // 说明连到了旧版电脑端 → 中文横幅 + toast 提示重新扫码/升级，不再只弹英文 readonly_mode。
  async function checkHostCapabilities(opts) {
    if (isConnectPage) return null;
    const P = window.P2PClient;
    const inst = P && P.current;
    if (!inst) return null;
    let info = null;
    try { info = P.connectionInfo ? P.connectionInfo() : null; } catch (_) { info = null; }
    const ready = !!(info && (info.state === 'direct' || info.state === 'native' || info.state === 'p2p'));
    if (!ready) return null;
    const key = [String(inst.mode || ''),
      String(inst.directUrl || inst.nativeProxyBase || inst.bridgeUrl || '')].join('|');
    const now = Date.now();
    if (hostCapabilityBusy) return null;
    if (!(opts && opts.force) && key === hostCapabilityCheckedKey
        && now - hostCapabilityCheckedAt < 4000) return null;
    hostCapabilityBusy = true;
    try {
      let res = null;
      try {
        res = await inst.rawRequest('/api/p2p/status', { method: 'GET', timeoutMs: 8000 });
      } catch (_) { res = null; }
      if (!res) return null;
      hostCapabilityCheckedKey = key;
      hostCapabilityCheckedAt = Date.now();
      if (res.status === 403) {
        let data = null;
        try { data = await res.clone().json(); } catch (_) { data = null; }
        if (String((data && data.error) || '') === 'readonly_mode') {
          showLegacyHostBanner(true);
          return { legacy: true, allowed_writes: [] };
        }
        return null;
      }
      if (!res.ok) return null;
      let data = null;
      try { data = await res.json(); } catch (_) { return null; }
      const writes = normalizeAllowedWrites(data && data.allowed_writes);
      if (!writes) return null;
      const legacy = !allowedWritesInclude(writes, '/api/classify')
        || !allowedWritesInclude(writes, '/api/favorite');
      if (legacy) {
        showLegacyHostBanner(true);
        return { legacy: true, allowed_writes: writes };
      }
      if (hostLegacyDetected) clearLegacyHostBanner();
      return { legacy: false, allowed_writes: writes };
    } finally {
      hostCapabilityBusy = false;
    }
  }

  // --------------------------------------------------------------- 5 个可自定义快捷分类按钮
  const QUICK_KEYS = ['1', '2', '3', '4', '5'];
  const FAV_BINDING_MOBILE_KEY = 'ps_fav_binding_mobile';
  let quickButtons = QUICK_KEYS.map((key) => ({ key, target: '' }));
  let quickTargets = [];
  let quickEditing = false;

  // Item 112：__action:favorite 已纳入后端动作白名单正式持久化；本地旧键只做旧数据一次性迁移
  function readFavQuickBindings() {
    try {
      const raw = JSON.parse(localStorage.getItem(FAV_BINDING_MOBILE_KEY) || '{}');
      return raw && typeof raw === 'object' ? raw : {};
    } catch (_) { return {}; }
  }
  function writeFavQuickBindings(map) {
    try {
      if (map && Object.keys(map).length) localStorage.setItem(FAV_BINDING_MOBILE_KEY, JSON.stringify(map));
      else localStorage.removeItem(FAV_BINDING_MOBILE_KEY);
    } catch (_) {}
  }
  function applyFavQuickBindings() {
    // 后端已回显 __action:favorite 时以服务端配置为准，并清掉旧版本地兼容键
    if (quickButtons.some((b) => String(b.target || '') === '__action:favorite')) {
      writeFavQuickBindings({});
      return;
    }
    const map = readFavQuickBindings();
    if (!map || !Object.keys(map).length) return;
    quickButtons = quickButtons.map((b) => {
      if (map[String(b.key)] === '__action:favorite') {
        return { key: b.key, target: '__action:favorite' };
      }
      return b;
    });
  }

  function extractRawQuickButtons(st) {
    if (!st || typeof st !== 'object') return undefined;
    if (st.mobile_quick_buttons !== undefined) return st.mobile_quick_buttons;
    if (st.mobileQuickButtons !== undefined) return st.mobileQuickButtons;
    if (st.settings && st.settings.mobile_quick_buttons !== undefined) {
      return st.settings.mobile_quick_buttons;
    }
    return undefined;
  }

  function quickTargetString(v) {
    if (!v) return '';
    if (typeof v === 'string') return v.trim();
    if (typeof v === 'object') {
      return String(v.target || v.folder || v.path || v.id || v.value || '').trim();
    }
    return '';
  }

  // Item 115：恢复「跳过」(__action:skip) 动作；四个系统动作目标（未分类/收藏夹/回收站/跳过）均为合法绑定
  function normalizeQuickTarget(v) {
    return quickTargetString(v);
  }

  // 兼容后端返回数组 [{key,target}] 或对象 map {key: target} 两种结构
  function normalizeQuickButtons(raw) {
    if (raw && !Array.isArray(raw) && typeof raw === 'object') {
      if (Array.isArray(raw.buttons)) raw = raw.buttons;
      else if (raw.buttons && typeof raw.buttons === 'object') raw = raw.buttons;
      else if (Array.isArray(raw.items)) raw = raw.items;
      else if (raw.map && typeof raw.map === 'object') raw = raw.map;
    }
    const rawList = [];
    if (Array.isArray(raw)) {
      raw.forEach((it, i) => {
        if (typeof it === 'string') {
          rawList.push({ key: QUICK_KEYS[i] || String(i + 1), target: normalizeQuickTarget(it) });
        } else if (it && typeof it === 'object') {
          const rawKey = it.key != null ? it.key
            : (it.button != null ? it.button : (it.slot != null ? it.slot : (QUICK_KEYS[i] || String(i + 1))));
          const target = it.target !== undefined ? it.target
            : (it.folder !== undefined ? it.folder
              : (it.path !== undefined ? it.path : (it.category !== undefined ? it.category : it.value)));
          rawList.push({ key: String(rawKey).trim().slice(0, 1), target: normalizeQuickTarget(target) });
        }
      });
    } else if (raw && typeof raw === 'object') {
      Object.keys(raw).forEach((k) => {
        rawList.push({ key: String(k).trim().slice(0, 1), target: normalizeQuickTarget(raw[k]) });
      });
    }
    const out = [];
    const used = new Set();
    rawList.forEach((item) => {
      if (out.length >= 5) return;
      const key = String(item.key || '').slice(0, 1);
      if (!key || used.has(key.toLowerCase())) return;
      used.add(key.toLowerCase());
      out.push({ key, target: String(item.target || '') });
    });
    for (const k of QUICK_KEYS) {
      if (out.length >= 5) break;
      if (used.has(k.toLowerCase())) continue;
      used.add(k.toLowerCase());
      out.push({ key: k, target: '' });
    }
    let extra = 6;
    while (out.length < 5) {
      out.push({ key: String(extra), target: '' });
      extra += 1;
    }
    return out.slice(0, 5);
  }

  function onState(st) {
    const raw = extractRawQuickButtons(st);
    if (raw !== undefined) quickButtons = normalizeQuickButtons(raw);
    applyFavQuickBindings();
    renderQuickButtons();
    if (st && st.root) {
      const pathEl = document.getElementById('mobile-settings-lib-path');
      if (pathEl) pathEl.textContent = st.root;
    }
    if (typeof updateConnectionUI === 'function') updateConnectionUI();
  }

  async function bootstrapQuickButtons() {
    try {
      const ps = window.photoSorter;
      let raw = ps && ps.state ? extractRawQuickButtons(ps.state) : undefined;
      if (raw === undefined) {
        const data = await apiJson('GET', '/api/state');
        raw = extractRawQuickButtons(data);
      }
      if (raw !== undefined) quickButtons = normalizeQuickButtons(raw);
    } catch (_) { /* 离线或后端旧版未提供该字段：保持默认 5 个未绑定按钮 */ }
    applyFavQuickBindings();
    renderQuickButtons();
  }

  async function refreshQuickTargets(force = false) {
    try {
      const ps = window.photoSorter;
      if (!ps || typeof ps.targets !== 'function') return quickTargets;
      if (!ps.state || !ps.state.root) return quickTargets;
      const list = await ps.targets(!!force);
      if (Array.isArray(list)) quickTargets = list;
    } catch (_) { /* 目标列表不可用时退回路径末段显示 */ }
    renderQuickButtons();
    return quickTargets;
  }

  function quickTargetName(target) {
    const t = String(target || '');
    if (!t) return '未绑定';
    if (t === '__action:skip') return '跳过';
    if (t === '__action:trash') return '回收站';
    if (t === '__action:favorite') return '收藏夹';
    if (t === '__action:unclassified') return '未分类';
    const hit = quickTargets.find((x) => String(x.path) === t);
    if (hit) return hit.name || String(hit.path || t).split('/').filter(Boolean).pop();
    const ps = window.photoSorter;
    const cats = (ps && ps.state && ps.state.counts && ps.state.counts.categories) || [];
    const c = cats.find((x) => String(x.folder) === t);
    if (c && c.name) return c.name;
    return t.split('/').filter(Boolean).pop() || t;
  }

  function renderQuickButtons() {
    const host = document.getElementById('mobile-quick-buttons');
    if (!host) return;
    const ps = window.photoSorter;
    const locked = document.body.classList.contains('pin-locked');
    const visible = !!(mobileOn && ps && ps.view === 'sort' && !previewVisible() && !locked);
    host.classList.toggle('hidden', !visible);
    if (!visible) return;
    host.innerHTML = '';
    const head = document.createElement('div');
    head.className = 'quick-head';
    const title = document.createElement('span');
    title.className = 'quick-title';
    title.textContent = quickEditing ? '点按钮选择绑定目标 · 点「完成」退出' : '快捷分类 · 长按按钮可改绑定';
    const editBtn = document.createElement('button');
    editBtn.type = 'button';
    editBtn.id = 'quick-edit-btn';
    editBtn.className = 'quick-edit-btn' + (quickEditing ? ' is-editing' : '');
    editBtn.textContent = quickEditing ? '完成' : '编辑';
    editBtn.title = '编辑 5 个快捷分类按钮的绑定目标';
    editBtn.addEventListener('click', () => {
      quickEditing = !quickEditing;
      renderQuickButtons();
      if (quickEditing) mobileToast('点任意快捷按钮选择要绑定的图库或动作', '');
    });
    head.appendChild(title);
    head.appendChild(editBtn);
    // Item 111：开始分类夹层一直可见的「自定义图库」入口（0 绑定空态也显示），打开 5 按钮绑定 sheet
    const customBtn = document.createElement('button');
    customBtn.type = 'button';
    customBtn.id = 'quick-custom-lib-btn';
    customBtn.className = 'quick-edit-btn quick-custom-lib-btn';
    customBtn.textContent = '自定义图库';
    customBtn.title = '自定义 5 个快捷按钮的绑定目标';
    customBtn.addEventListener('click', () => openQuickBindSheet(0));
    head.appendChild(customBtn);
    host.appendChild(head);

    const row = document.createElement('div');
    row.className = 'quick-row';
    quickButtons.forEach((slot, index) => {
      const target = normalizeQuickTarget(slot.target);
      const isTrash = target === '__action:trash';
      const isFavorite = target === '__action:favorite';
      const isSkip = target === '__action:skip';
      const isUnclassified = target === '__action:unclassified';
      const isAction = isTrash || isFavorite || isSkip || isUnclassified;
      const isClassify = !!target && !isAction;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'quick-btn'
        + (target ? '' : ' is-unbound')
        + (isTrash ? ' is-trash' : '')
        + (isFavorite ? ' is-favorite' : '')
        + (isSkip ? ' is-skip' : '')
        + (isUnclassified ? ' is-unclassified' : '')
        + (isClassify ? ' is-classify' : '')
        + (quickEditing ? ' is-editing' : '');
      btn.dataset.index = String(index);
      btn.dataset.key = slot.key;
      btn.dataset.target = target;
      btn.title = `${slot.key} · ${target ? quickTargetName(target) : '未绑定（点按绑定）'}`;
      const keyEl = document.createElement('span');
      keyEl.className = 'quick-key';
      keyEl.textContent = slot.key;
      const nameEl = document.createElement('span');
      nameEl.className = 'quick-name';
      nameEl.textContent = target ? quickTargetName(target) : '未绑定';
      btn.appendChild(keyEl);
      btn.appendChild(nameEl);

      let pressTimer = 0;
      let longPressed = false;
      const cancelPress = () => {
        if (pressTimer) { clearTimeout(pressTimer); pressTimer = 0; }
      };
      btn.addEventListener('pointerdown', (e) => {
        if (e.pointerType === 'mouse' && e.button !== 0) return;
        longPressed = false;
        cancelPress();
        pressTimer = setTimeout(() => {
          pressTimer = 0;
          longPressed = true;
          openQuickBindSheet(index);
        }, 560);
      });
      btn.addEventListener('pointerup', cancelPress);
      btn.addEventListener('pointerleave', cancelPress);
      btn.addEventListener('pointercancel', cancelPress);
      btn.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        cancelPress();
        openQuickBindSheet(index);
      });
      btn.addEventListener('click', (e) => {
        if (longPressed) { longPressed = false; e.preventDefault(); return; }
        if (quickEditing) { openQuickBindSheet(index); return; }
        executeQuickButton(index, btn);
      });
      row.appendChild(btn);
    });
    host.appendChild(row);
  }

  async function executeQuickButton(index, sourceEl) {
    const slot = quickButtons[index];
    if (!slot) return;
    if (!slot.target) { openQuickBindSheet(index); return; }
    const ps = window.photoSorter;
    if (!ps || ps.view !== 'sort') return;
    const flyTarget = sourceEl ? { el: sourceEl } : null;
    try {
      if (typeof ps.sortQuickAction === 'function') await ps.sortQuickAction(slot.target, flyTarget);
      else await ps.sortClassifyTarget(slot.target, (ps.sort && ps.sort.mode) || 'move', flyTarget);
    } finally {
      renderQuickButtons();
      updateActionBar();
      setTimeout(updateActionBar, 120);
    }
  }

  async function saveQuickButtons() {
    // Item 113+114：__action:trash / __action:favorite 直接提交后端持久化并回显（旧 __action:skip 已移除）
    const buttons = quickButtons.map((b) => ({
      key: String(b.key || '').slice(0, 1) || '1',
      target: String(b.target || ''),
    }));
    const res = await apiJson('POST', '/api/mobile/quick-buttons', { buttons });
    writeFavQuickBindings({});
    return res;
  }

  // --------------------------------------------------------------- 底部 sheet 公共
  // 打开新 sheet 前立即清场用 closeAllMobileSheets()；用户关闭/点遮罩走 dismissMobileSheets()（160ms 收起动画）
  function closeAllMobileSheets() {
    $$('.mobile-sheet-overlay').forEach((el) => el.remove());
  }
  function animateCloseSheet(el) {
    if (!el || !el.isConnected) return;
    const reduced = (() => { try { return !!(window.PSMotion && PSMotion.isReduced && PSMotion.isReduced()); } catch (_) { return false; } })();
    if (reduced) { el.remove(); return; }
    if (el.classList.contains('is-closing')) return;
    el.classList.add('is-closing');
    let release = null;
    try { if (window.PSMotion && PSMotion.holdAnimating) release = PSMotion.holdAnimating(200); } catch (_) {}
    setTimeout(() => { try { el.remove(); } catch (_) {} if (release) release(); }, 170);
  }
  function dismissMobileSheets() {
    $$('.mobile-sheet-overlay').forEach((el) => {
      if (el.classList.contains('is-closing')) { el.remove(); return; }
      animateCloseSheet(el);
    });
  }

  function makeSheetOption(opt, selected, onPick) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ms-option ms-target' + (selected === opt.target ? ' is-active' : '');
    btn.dataset.kind = opt.kind || 'library';
    btn.dataset.target = opt.target;
    btn.setAttribute('aria-pressed', selected === opt.target ? 'true' : 'false');
    btn.innerHTML = `<span class="ms-ico" aria-hidden="true">${esc(opt.ico || '▦')}</span> `
      + `<span class="ms-text">${esc(opt.name || opt.target)}`
      + (opt.sub ? `<small>${esc(opt.sub)}</small>` : '')
      + `</span><span class="ms-check" aria-hidden="true">✓</span>`;
    btn.addEventListener('click', () => onPick(opt));
    return btn;
  }

  // ===========================================================================
  // Item 108：手机端多级图库选择器（分类选择 / 快捷按钮绑定共用）
  // - 列表只显示当前层级直接子项；有子级 → 点击进入下一级（不选中）；子级为空 → 整行即选中
  // - 顶部面包屑 + 「← 返回上一级」；每一级都有「选这里（当前级）」允许选中当前浏览层
  // - 分类选择器：顶部「移动到 / 复制到」segmented（受来源库规则约束，禁止的模式 disabled），
  //   底部固定「取消 / 确认（移动到 X / 复制到 X）」；叶子行单击直接确认（保留旧单点流畅手感）
  // ===========================================================================
  function normalizeTargetPath(raw) {
    return String(raw == null ? '' : raw).trim().replace(/^\/+|\/+$/g, '');
  }
  function targetRowsToTree(rows) {
    const root = { path: '', name: '全部分类', children: [], hotkey: '' };
    const byPath = { '': root };
    (rows || []).forEach((row) => {
      if (!row) return;
      const path = normalizeTargetPath(row.path || row.folder || '');
      if (!path || path.startsWith('__action:')) return;
      // 三大系统库/跳过已作为置顶项单独展示，不再进入自建图库层级树
      if (row.pinned || row.system || path === '未分类' || path === '收藏夹') return;
      const segs = path.split('/').filter(Boolean);
      if (!segs.length) return;
      let node = root;
      let acc = '';
      for (let i = 0; i < segs.length; i += 1) {
        const seg = segs[i];
        acc = acc ? `${acc}/${seg}` : seg;
        let child = node.children.find((c) => c.path === acc);
        if (!child) {
          child = { path: acc, name: seg, children: [], hotkey: '' };
          node.children.push(child);
          byPath[acc] = child;
        }
        if (i === segs.length - 1) {
          if (row.name) child.name = String(row.name);
          if (row.hotkey) child.hotkey = String(row.hotkey);
        }
        node = child;
      }
    });
    root.byPath = byPath;
    return root;
  }
  function treeNode(tree, path) {
    const p = normalizeTargetPath(path);
    if (!tree) return null;
    if (!p) return tree;
    return (tree.byPath && tree.byPath[p]) || null;
  }
  function treeDisplayName(tree, path) {
    const p = normalizeTargetPath(path);
    const node = treeNode(tree, p);
    if (node && node.name) return node.name;
    return p.split('/').filter(Boolean).pop() || p || '当前级';
  }
  function renderTreeCrumbs(host, tree, currentPath, onNavigate) {
    if (!host) return;
    host.innerHTML = '';
    const p = normalizeTargetPath(currentPath);
    const segs = p ? p.split('/').filter(Boolean) : [];
    const items = [{ label: '全部分类', path: '' }];
    let acc = '';
    segs.forEach((seg) => {
      acc = acc ? `${acc}/${seg}` : seg;
      items.push({ label: treeDisplayName(tree, acc), path: acc });
    });
    items.forEach((item, idx) => {
      if (idx > 0) {
        const sep = document.createElement('span');
        sep.className = 'ml-crumb-sep';
        sep.setAttribute('aria-hidden', 'true');
        sep.textContent = '›';
        host.appendChild(sep);
      }
      const isLast = idx === items.length - 1;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'ml-crumb' + (isLast ? ' is-current' : '');
      btn.dataset.crumbPath = item.path;
      btn.textContent = item.label;
      btn.disabled = isLast;
      if (!isLast) btn.addEventListener('click', () => onNavigate(item.path));
      host.appendChild(btn);
    });
  }

  // --------------------------------------------------------------- 快捷按钮绑定（多级目标选择）
  async function openQuickBindSheet(index) {
    closeAllMobileSheets();
    const slot = quickButtons[index];
    if (!slot) return;
    let selected = String(slot.target || '');
    let currentPath = '';
    let tree = targetRowsToTree([]);
    const overlay = document.createElement('div');
    overlay.id = 'mobile-quick-sheet';
    overlay.className = 'mobile-sheet-overlay';
    overlay.innerHTML = `
      <div class="mobile-sheet ml-sheet" role="dialog" aria-modal="true" aria-label="绑定快捷按钮">
        <div class="ml-head">
          <div class="sheet-handle"></div>
          <h3>绑定按钮「${esc(slot.key)}」<span class="mqs-head-tip">· 5 个自定义图库</span></h3>
          <div class="mqs-slot-tabs" id="mqs-slot-tabs" role="tablist" aria-label="5 个快捷按钮"></div>
          <p class="sheet-sub">选一个图库（有子图库的行点进去，单层下钻，顶部可返回上一级），或选置顶系统动作：未分类 / 收藏夹 / 回收站 / 跳过。</p>
        </div>
        <div class="ml-body">
          <div id="mqs-pinned">
            <div class="ms-section-title">系统动作（固定置顶）</div>
            <div class="ms-targets" id="mqs-actions"></div>
          </div>
          <div class="ms-section-title" id="mqs-targets-title">我的图库</div>
          <div class="ml-nav">
            <button type="button" class="ml-up" id="mqs-up">← 返回上一级</button>
            <button type="button" class="ml-pick-current" id="mqs-pick-current">选这里（当前级）</button>
          </div>
          <nav class="ml-crumbs" id="mqs-crumbs" aria-label="图库层级"></nav>
          <div class="ms-targets" id="mqs-targets"><div class="ms-empty">正在读取图库…</div></div>
          <button type="button" class="ms-add-category" id="mqs-add-category">＋ 新建分类</button>
          <p class="ms-error" id="mqs-error"></p>
        </div>
        <div class="ml-footer">
          <button type="button" class="btn ghost" id="mqs-cancel">取消</button>
          <button type="button" class="ms-submit" id="mqs-save">保存</button>
        </div>
      </div>`;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) dismissMobileSheets(); });
    const tabsHost = $('#mqs-slot-tabs', overlay);
    if (tabsHost) {
      quickButtons.forEach((b, i) => {
        const tab = document.createElement('button');
        tab.type = 'button';
        tab.className = 'mqs-slot-tab' + (i === index ? ' is-active' : '');
        tab.dataset.index = String(i);
        tab.setAttribute('role', 'tab');
        tab.setAttribute('aria-selected', i === index ? 'true' : 'false');
        tab.innerHTML = `<b>${esc(b.key)}</b><span>${esc(b.target ? quickTargetName(b.target) : '未绑定')}</span>`;
        tab.addEventListener('click', () => {
          if (i === index) return;
          openQuickBindSheet(i);
        });
        tabsHost.appendChild(tab);
      });
      const activeTab = tabsHost.querySelector('.is-active');
      if (activeTab && typeof activeTab.scrollIntoView === 'function') {
        try { activeTab.scrollIntoView({ block: 'nearest', inline: 'nearest' }); } catch (_) {}
      }
    }
    const actionHost = $('#mqs-actions', overlay);
    const targetHost = $('#mqs-targets', overlay);
    const crumbsHost = $('#mqs-crumbs', overlay);
    const upBtn = $('#mqs-up', overlay);
    const pickCurBtn = $('#mqs-pick-current', overlay);
    const saveBtn = $('#mqs-save', overlay);
    const renderActions = () => {
      actionHost.innerHTML = '';
      [
        { target: '__action:unclassified', name: '未分类', sub: '移回「未分类」文件夹（可撤回）并前进下一张', kind: 'unclassified', ico: '📥' },
        { target: '__action:favorite', name: '收藏夹', sub: '复制进收藏夹（原照片保留）并前进下一张', kind: 'favorite', ico: '⭐' },
        { target: '__action:trash', name: '回收站', sub: '移入内置回收站，可撤回', kind: 'trash', ico: '🗑' },
        { target: '__action:skip', name: '跳过', sub: '不移动文件，直接看下一张并记住分类断点', kind: 'skip', ico: '⏭' },
      ].forEach((opt) => {
        actionHost.appendChild(makeSheetOption(opt, selected, (pick) => {
          selected = String(pick.target || '');
          renderAll();
        }));
      });
    };
    const renderTargets = () => {
      targetHost.innerHTML = '';
      const node = treeNode(tree, currentPath) || tree;
      const children = (node && node.children) || [];
      if (!children.length) {
        targetHost.innerHTML = `<div class="ms-empty">这一层还没有子图库：可以点上面「选这里（${esc(treeDisplayName(tree, currentPath) || '当前级')}）」选中当前层，或点下面「新建分类」。</div>`;
        return;
      }
      children.forEach((child) => {
        const hasKids = !!(child.children && child.children.length);
        const isSel = selected === child.path;
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'ms-option ms-target ml-row' + (isSel ? ' is-active' : '') + (hasKids ? ' has-children' : ' is-leaf');
        row.dataset.kind = 'library';
        row.dataset.target = child.path;
        row.dataset.hasChildren = hasKids ? '1' : '0';
        row.setAttribute('aria-pressed', isSel ? 'true' : 'false');
        row.innerHTML = `<span class="ms-ico" aria-hidden="true">${hasKids ? '🗂' : '▦'}</span>`
          + `<span class="ms-text">${esc(child.name || child.path)}`
          + `<small>${hasKids ? `${child.children.length} 个子图库 · 点进下一级` : esc(child.path || '')}</small>`
          + '</span>'
          + (hasKids ? '<span class="ms-chevron" aria-hidden="true">›</span>' : '<span class="ms-check" aria-hidden="true">✓</span>');
        row.addEventListener('click', () => {
          if (hasKids) { currentPath = child.path; renderAll(); return; }
          selected = child.path;
          renderAll();
        });
        targetHost.appendChild(row);
      });
    };
    const renderAll = () => {
      renderActions();
      const p = normalizeTargetPath(currentPath);
      const pinnedBox = $('#mqs-pinned', overlay);
      if (pinnedBox) pinnedBox.classList.toggle('hidden', !!p);
      const targetsTitle = $('#mqs-targets-title', overlay);
      if (targetsTitle) targetsTitle.textContent = p ? `当前层级：${treeDisplayName(tree, p)}` : '我的图库';
      renderTreeCrumbs(crumbsHost, tree, p, (to) => { currentPath = normalizeTargetPath(to); renderAll(); });
      upBtn.disabled = !p;
      upBtn.classList.toggle('hidden', !p);
      pickCurBtn.disabled = !p;
      pickCurBtn.textContent = p ? `选这里（${treeDisplayName(tree, p)}）` : '选这里（当前级）';
      saveBtn.textContent = selected ? `保存（${quickTargetName(selected)}）` : '保存';
      renderTargets();
    };
    renderAll();
    Promise.resolve(refreshQuickTargets(true))
      .then((list) => {
        if (!overlay.isConnected) return;
        tree = targetRowsToTree(list || []);
        renderAll();
      })
      .catch(() => { if (overlay.isConnected) renderAll(); });
    $('#mqs-cancel', overlay).addEventListener('click', dismissMobileSheets);
    upBtn.addEventListener('click', () => {
      const p = normalizeTargetPath(currentPath);
      if (!p) return;
      const segs = p.split('/').filter(Boolean);
      segs.pop();
      currentPath = segs.join('/');
      renderAll();
    });
    pickCurBtn.addEventListener('click', () => {
      const p = normalizeTargetPath(currentPath);
      if (!p) return;
      selected = p;
      renderAll();
    });
    $('#mqs-add-category', overlay).addEventListener('click', () => {
      const p = normalizeTargetPath(currentPath);
      openAddCategorySheet({ parent: p || '', afterCreate: () => openQuickBindSheet(index) });
    });
    $('#mqs-save', overlay).addEventListener('click', async () => {
      if (saveBtn.disabled) return;
      saveBtn.disabled = true;
      const errEl = $('#mqs-error', overlay);
      if (errEl) errEl.textContent = '';
      const prev = quickButtons[index].target;
      quickButtons[index] = { key: quickButtons[index].key, target: selected };
      try {
        await saveQuickButtons();
        closeAllMobileSheets();
        renderQuickButtons();
        mobileToast(`按钮「${quickButtons[index].key}」已绑定：${quickTargetName(selected)}`, 'ok');
      } catch (e) {
        quickButtons[index].target = prev;
        if (errEl) errEl.textContent = (e && e.message) || String(e);
        saveBtn.disabled = false;
      }
    });
  }

  // --------------------------------------------------------------- 手机端「添加图库 / 添加子图库」iOS 分组表单
  async function submitAddCategory(name, parent) {
    const p = normalizeTargetPath(parent);
    if (p) {
      try {
        return await apiJson('POST', '/api/categories/add', { name, parent: p });
      } catch (e) {
        if (![404, 405, 501].includes(Number(e && e.status))) throw e;
        return apiJson('POST', '/api/subalbum/add', { parent: p, name });
      }
    }
    // 一级图库：body 只带 name（无 parent 字段）
    try {
      return await apiJson('POST', '/api/categories/add', { name });
    } catch (e) {
      if (![404, 405, 501].includes(Number(e && e.status))) throw e;
      return apiJson('POST', '/api/category/add', { name });
    }
  }

  async function openAddCategorySheet(opts = {}) {
    closeAllMobileSheets();
    const defaultParent = normalizeTargetPath(opts.parent || '');
    const lockParent = opts.lockParent === true;
    let targets = [];
    try {
      const ps = window.photoSorter;
      if (ps && ps.state && ps.state.root && typeof ps.targets === 'function') {
        targets = (await ps.targets(true)) || [];
      }
    } catch (_) { targets = []; }
    const tree = targetRowsToTree(targets);
    const existingPaths = new Set();
    (targets || []).forEach((t) => {
      const p = normalizeTargetPath(t && (t.path || t.folder));
      if (p) existingPaths.add(p.toLowerCase());
    });
    const flatParents = [];
    const walk = (node, depth) => {
      (node.children || []).forEach((child) => {
        flatParents.push({ path: child.path, label: `${'　'.repeat(depth)}${child.name || child.path}` });
        walk(child, depth + 1);
      });
    };
    walk(tree, 0);
    const parentOptions = flatParents.map((item) => `<option value="${esc(item.path)}">${esc(item.label)}</option>`).join('');
    const isSub = !!defaultParent;
    const parentSelectOptions = lockParent
      ? `<option value="${esc(defaultParent)}">${esc(defaultParent || '无（一级图库）')}</option>`
      : `<option value="">无（一级图库）</option>${parentOptions}`;
    const overlay = document.createElement('div');
    overlay.id = 'mobile-add-category-sheet';
    overlay.className = 'mobile-sheet-overlay';
    overlay.innerHTML = `
      <div class="mobile-sheet ml-sheet add-lib-sheet" role="dialog" aria-modal="true" aria-label="${isSub ? '添加子图库' : '创建图库'}">
        <div class="ml-head">
          <div class="sheet-handle"></div>
          <h3 id="mac-title">${isSub ? '添加子图库' : '创建图库'}</h3>
          <p class="sheet-sub">${lockParent
            ? (isSub ? `直接添加到当前图库「${esc(defaultParent)}」下（父路径已锁定）` : '在主画布根视图创建一级图库（父路径已锁定：无）')
            : '填写名称并选择父图库：选「无（一级图库）」创建一级图库，或选一个已有图库作为父级添加子图库。'}</p>
        </div>
        <div class="ml-body">
          <div class="settings-group">
            <div class="settings-group-title">图库名称</div>
            <div class="settings-group-card">
              <label class="settings-row add-lib-row">
                <span class="settings-row-main">
                  <input id="mac-name" type="text" spellcheck="false" autocomplete="off" maxlength="60" placeholder="例如：旅行 / 2026 春节">
                </span>
              </label>
            </div>
          </div>
          <div class="settings-group">
            <div class="settings-group-title">${lockParent ? '所属父图库（已锁定）' : '父图库'}</div>
            <div class="settings-group-card">
              <label class="settings-row add-lib-row">
                <span class="settings-row-main">
                  <select id="mac-parent"${lockParent ? ' disabled' : ''}>
                    ${parentSelectOptions}
                  </select>
                </span>
              </label>
            </div>
          </div>
          <p class="ms-error" id="mac-error"></p>
        </div>
        <div class="ml-footer">
          <button type="button" class="btn ghost" id="mac-cancel">取消</button>
          <button type="button" class="ms-submit" id="mac-submit">${isSub ? '添加子图库' : '创建图库'}</button>
        </div>
      </div>`;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) dismissMobileSheets(); });
    $('#mac-cancel', overlay).addEventListener('click', dismissMobileSheets);
    const input = $('#mac-name', overlay);
    const parentSel = $('#mac-parent', overlay);
    const titleEl = $('#mac-title', overlay);
    const submitBtn = $('#mac-submit', overlay);
    const errEl = $('#mac-error', overlay);
    const clearFieldError = () => {
      if (errEl) errEl.textContent = '';
      if (input) {
        input.classList.remove('is-invalid');
        input.removeAttribute('aria-invalid');
      }
    };
    const markNameError = (msg) => {
      if (errEl) errEl.textContent = msg;
      if (input) {
        input.classList.add('is-invalid');
        input.setAttribute('aria-invalid', 'true');
      }
    };
    const getParentValue = () => normalizeTargetPath(
      lockParent ? defaultParent : ((parentSel && parentSel.value) || ''));
    const syncParentUi = () => {
      const p = getParentValue();
      if (titleEl) titleEl.textContent = p ? '添加子图库' : '创建图库';
      if (submitBtn) submitBtn.textContent = p ? '添加子图库' : '创建图库';
    };
    // 默认预填父级（仅非锁定模式可选父级；锁定模式 select 只有当前路径一个禁用项）
    if (defaultParent && parentSel && !lockParent) {
      const hasOpt = Array.from(parentSel.options).some((o) => o.value === defaultParent);
      if (hasOpt) parentSel.value = defaultParent;
      else {
        const opt = document.createElement('option');
        opt.value = defaultParent;
        opt.textContent = defaultParent;
        parentSel.appendChild(opt);
        parentSel.value = defaultParent;
      }
    }
    syncParentUi();
    if (parentSel && !lockParent) {
      parentSel.addEventListener('change', () => { syncParentUi(); clearFieldError(); });
    }
    input.addEventListener('input', clearFieldError);
    setTimeout(() => { try { input.focus(); } catch (_) {} }, 30);
    let busy = false;
    const submit = async () => {
      if (busy) return;
      if (!errEl) return;
      const name = String(input.value || '').trim();
      const parent = getParentValue();
      if (!name) {
        markNameError('请填写图库名称');
        try { input.focus(); } catch (_) {}
        return;
      }
      if (/[\\/:*?"<>|]/.test(name)) {
        markNameError('图库名称不能包含 \\ / : * ? " < > | 等字符');
        return;
      }
      const candidate = (parent ? `${parent}/${name}` : name).toLowerCase();
      if (existingPaths.has(candidate)) {
        markNameError(`已存在同名图库「${parent ? `${parent}/${name}` : name}」，请换一个名称`);
        return;
      }
      busy = true;
      submitBtn.disabled = true;
      clearFieldError();
      try {
        await submitAddCategory(name, parent);
        const ps = window.photoSorter;
        if (ps && typeof ps.refresh === 'function') { try { await ps.refresh(); } catch (_) {} }
        if (ps && typeof ps.refreshView === 'function') { try { await ps.refreshView(); } catch (_) {} }
        try { await refreshQuickTargets(true); } catch (_) {}
        input.value = '';
        clearFieldError();
        closeAllMobileSheets();
        mobileToast(`已${parent ? '添加子图库' : '创建图库'}「${name}」`, 'ok');
        if (typeof opts.afterCreate === 'function') {
          setTimeout(() => { try { opts.afterCreate(); } catch (_) {} }, 80);
        }
      } catch (e) {
        markNameError((e && e.message) || String(e));
        busy = false;
        submitBtn.disabled = false;
      }
    };
    submitBtn.addEventListener('click', submit);
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); submit(); }
    });
  }

  // --------------------------------------------------------------- 分类选择底部 sheet（单张预览 / 多选 / 分拣）
  // 来源库规则复用电脑端 app.js 的 modeContextForSource：手机端不自己发明第二套判定。
  function classifyModesForSource(source) {
    const src = source || null;
    const kind = src && src.kind ? String(src.kind) : '';
    const ps = window.photoSorter;
    if (ps && typeof ps.modeContext === 'function') {
      try {
        const ctx = ps.modeContext(src || { kind: 'unclassified' });
        if (ctx && Array.isArray(ctx.modes) && ctx.modes.length) {
          return {
            kind: kind || (ctx.modes.length === 1 && ctx.modes[0] === 'move' ? 'unclassified' : ''),
            modes: ctx.modes.slice(),
            mode: ctx.modes.includes(ctx.default) ? ctx.default : ctx.modes[0],
            label: ctx.label || '',
          };
        }
      } catch (_) { /* 回退到下方同规则映射 */ }
    }
    if (kind === 'timeline') return { kind, modes: ['copy'], mode: 'copy', label: '时间库：仅复制到图库（原照片和所在分类都不动）' };
    if (kind === 'unclassified') return { kind, modes: ['move'], mode: 'move', label: '未分类：移动到图库（移出未分类，原处不留）' };
    if (kind === 'favorites') return { kind, modes: ['move', 'copy'], mode: 'move', label: '收藏夹：可移动到其它图库，或复制一份（原照片保留）' };
    if (kind === 'dir' || kind === 'category' || kind === 'vlib') {
      return { kind, modes: ['move', 'copy'], mode: 'move', label: '图库：可移动或复制到其它图库' };
    }
    return { kind, modes: ['move'], mode: 'move', label: '移动到图库' };
  }

  function classifyModesForView() {
    const ps = window.photoSorter;
    const view = ps && ps.view;
    if (view === 'timeline') return classifyModesForSource({ kind: 'timeline' });
    if (view === 'unclassified') return classifyModesForSource({ kind: 'unclassified' });
    if (view === 'favorites') return classifyModesForSource({ kind: 'favorites' });
    if (view === 'browse') return classifyModesForSource({ kind: 'dir' });
    if (view === 'vlibrary') {
      const V = ps && ps.vlib;
      // 虚拟图库「时间」维度 = 原时间分类：仅复制不移动
      if (V && V.facet === 'time') return classifyModesForSource({ kind: 'timeline' });
      return classifyModesForSource({ kind: 'vlib' });
    }
    return classifyModesForSource({ kind: 'unclassified' });
  }

  function classifyModeNote(kind, modes) {
    if (modes.length > 1) return '默认移动到图库；也可切换「复制到」（原照片保留）';
    if (kind === 'timeline') return '时间库仅支持复制';
    if (kind === 'favorites') return '收藏夹：可移动到其它图库，或复制一份（原照片保留）';
    if (kind === 'unclassified') return '未分类：只能移动到图库（分类后从「未分类」移出）';
    return modes[0] === 'copy' ? '当前来源库仅支持复制' : '当前来源库仅支持移动';
  }

  function openTargetSheet(opts = {}) {
    closeAllMobileSheets();
    const overlay = document.createElement('div');
    overlay.id = 'mobile-classify-sheet';
    overlay.className = 'mobile-sheet-overlay';
    const modes = (Array.isArray(opts.modes) && opts.modes.length ? opts.modes.slice() : ['move'])
      .filter((m) => m === 'move' || m === 'copy');
    if (!modes.length) modes.push('move');
    let mode = modes.includes(opts.mode) ? opts.mode : modes[0];
    const kind = String(opts.kind || (opts.source && opts.source.kind) || '');
    const modeLabels = { move: '移动到', copy: '复制到' };
    overlay.innerHTML = `
      <div class="mobile-sheet ml-sheet" role="dialog" aria-modal="true" aria-label="${esc(opts.title || '选择分类图库')}">
        <div class="ml-head">
          <div class="sheet-handle"></div>
          <h3>${esc(opts.title || '选择分类图库')}</h3>
          <p class="sheet-sub${opts.subtitle ? '' : ' hidden'}" id="ms-subtitle">${esc(opts.subtitle || '')}</p>
          <p class="sheet-sub">点左侧图库直接归类；点右侧 › 进入下一级子图库。</p>
          <div class="ms-modes ml-modes" id="ms-modes" role="group" aria-label="分类模式"></div>
          <p class="ml-mode-note" id="ms-mode-note"></p>
        </div>
        <div class="ml-body">
          <div id="ms-pinned">
            <div class="ms-section-title" id="ms-pinned-title">系统图库（置顶）</div>
            <div class="ms-targets ms-pinned-targets" id="ms-pinned-targets"></div>
          </div>
          <div class="ms-section-title" id="ms-libs-title">我的图库</div>
          <div class="ml-nav hidden" id="ms-nav">
            <button type="button" class="ml-up hidden" id="ms-up">← 返回上一级</button>
            <button type="button" class="ml-pick-current hidden" id="ms-pick-current">选这里（当前级）</button>
          </div>
          <nav class="ml-crumbs hidden" id="ms-crumbs" aria-label="图库层级"></nav>
          <div class="ms-targets" id="ms-targets"><div class="ms-empty">正在读取分类…</div></div>
          <button type="button" class="ms-add-category" id="ms-add-category">＋ 创建图库</button>
          <p class="ms-error" id="ms-error"></p>
        </div>
        <div class="ml-footer">
          <button type="button" class="btn ghost" id="ms-cancel">取消</button>
        </div>
      </div>`;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) dismissMobileSheets(); });
    $('#ms-cancel', overlay).addEventListener('click', dismissMobileSheets);
    const modeHost = $('#ms-modes', overlay);
    const noteEl = $('#ms-mode-note', overlay);
    const targetHost = $('#ms-targets', overlay);
    const pinnedHost = $('#ms-pinned-targets', overlay);
    const upBtn = $('#ms-up', overlay);
    const pickCurBtn = $('#ms-pick-current', overlay);
    const crumbsHost = $('#ms-crumbs', overlay);
    const errEl = $('#ms-error', overlay);
    const PINNED_DEFAULT = [
      { path: '未分类', name: '未分类', kind: 'unclassified', ico: '📥', sub: '移回「未分类」文件夹（可撤回）' },
      { path: '收藏夹', name: '收藏夹', kind: 'favorites', ico: '⭐', sub: '真实「收藏夹」图库，可移动/复制' },
      { path: '__action:trash', name: '回收站', kind: 'trash', ico: '🗑', sub: '移入内置回收站（可撤回）' },
      { path: '__action:skip', name: '跳过', kind: 'skip', ico: '⏭', sub: '不移动文件，看下一张并记断点' },
    ];
    let pinnedTargets = PINNED_DEFAULT.slice();
    let targetMeta = {};
    let selectedPath = '';
    let tree = targetRowsToTree([]);
    let currentPath = '';
    let busy = false;

    const renderModes = () => {
      modeHost.innerHTML = '';
      ['move', 'copy'].forEach((m) => {
        const allowed = modes.includes(m);
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.dataset.mode = m;
        btn.className = (mode === m ? 'is-active' : '') + (allowed ? '' : ' is-disabled');
        btn.disabled = !allowed;
        btn.setAttribute('aria-pressed', mode === m ? 'true' : 'false');
        btn.textContent = modeLabels[m] + (allowed ? '' : '（不可用）');
        btn.addEventListener('click', () => {
          if (!allowed || mode === m) return;
          mode = m;
          renderAll();
        });
        modeHost.appendChild(btn);
      });
      if (noteEl) noteEl.textContent = classifyModeNote(kind, modes);
    };

    const confirmPick = async (path, triggerEl) => {
      const p = normalizeTargetPath(path);
      if (!p || busy) return;
      busy = true;
      if (errEl) errEl.textContent = '';
      const node = treeNode(tree, p);
      const meta = targetMeta[p] || {};
      const t = {
        path: p, name: meta.name || treeDisplayName(tree, p), folder: p,
        hotkey: meta.hotkey || ((node && node.hotkey) || ''),
        kind: meta.kind || '', system: !!(meta.system || meta.pinned),
      };
      let flyRect = null;
      try {
        if (triggerEl && window.PSMotion && typeof window.PSMotion.readRect === 'function') {
          flyRect = window.PSMotion.readRect(triggerEl);
        } else if (triggerEl) {
          const r = triggerEl.getBoundingClientRect();
          flyRect = r && r.width > 0 ? { left: r.left, top: r.top, width: r.width, height: r.height } : null;
        }
      } catch (_) { flyRect = null; }
      const flyTarget = triggerEl ? { el: triggerEl, rect: flyRect } : null;
      try {
        if (typeof opts.onPick === 'function') await opts.onPick(p, mode, t, flyTarget);
        closeAllMobileSheets();
        setTimeout(updateActionBar, 80);
        setTimeout(updateGridToolbar, 80);
      } catch (e) {
        if (errEl) errEl.textContent = (e && e.message) || String(e);
        busy = false;
      }
    };

    const renderPinned = () => {
      if (!pinnedHost) return;
      pinnedHost.innerHTML = '';
      pinnedTargets.forEach((t) => {
        const isSel = selectedPath === t.path;
        const kindKey = String(t.kind || 'unclassified');
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'ms-option ms-target ml-row ms-pinned-row is-system'
          + (isSel ? ' is-active' : '');
        row.dataset.kind = kindKey;
        row.dataset.target = t.path;
        row.dataset.system = '1';
        row.dataset.pinned = '1';
        row.setAttribute('aria-pressed', isSel ? 'true' : 'false');
        row.innerHTML = `<span class="ms-ico" aria-hidden="true">${t.ico || '▦'}</span>`
          + `<span class="ms-text"><b>${esc(t.name || t.path)}</b>`
          + `<small>${esc(t.sub || t.path)}</small></span>`
          + '<span class="ms-check" aria-hidden="true">✓</span>';
        row.addEventListener('click', () => {
          if (busy) return;
          selectedPath = t.path;
          confirmPick(t.path, row);
        });
        pinnedHost.appendChild(row);
      });
    };

    const renderTargets = () => {
      targetHost.innerHTML = '';
      const node = treeNode(tree, currentPath) || (currentPath ? null : tree);
      const children = (node && node.children) || [];
      if (!children.length) {
        targetHost.innerHTML = currentPath
          ? '<div class="ms-empty">这一层没有子图库了：可点上面「← 返回上一级」，或「选这里（当前级）」选中当前图库。</div>'
          : '<div class="ms-empty">还没有自建图库：点下面「＋ 创建图库」新建，或直接选上面的系统图库。</div>';
        return;
      }
      // Item 116 补充：单层左右拆分下钻——左区点击直接归类到该级，右侧 › 原地替换为下一级列表
      children.forEach((child) => {
        const path = normalizeTargetPath(child.path || child.name || '');
        if (!path) return;
        const name = child.name || path;
        const hasKids = !!(child.children && child.children.length);
        const wrap = document.createElement('div');
        wrap.className = 'ml-split-row ms-split-row';
        wrap.dataset.path = path;
        const pick = document.createElement('button');
        pick.type = 'button';
        pick.className = 'ms-option ms-target ml-row ms-pick'
          + (hasKids ? ' has-children' : ' is-leaf')
          + (selectedPath === path ? ' is-active' : '');
        pick.dataset.kind = 'library';
        pick.dataset.target = path;
        pick.dataset.hasChildren = hasKids ? '1' : '0';
        pick.setAttribute('aria-label', `归类到 ${path}`);
        pick.innerHTML = `<span class="ms-ico" aria-hidden="true">${hasKids ? '🗂' : '▦'}</span>`
          + `<span class="ms-text">${esc(name)}<small>${esc(path)}</small></span>`
          + '<span class="ms-direct-hint" aria-hidden="true">存入</span>';
        pick.addEventListener('click', (e) => {
          e.stopPropagation();
          if (busy) return;
          selectedPath = path;
          confirmPick(path, pick);
        });
        wrap.appendChild(pick);
        if (hasKids) {
          const drill = document.createElement('button');
          drill.type = 'button';
          drill.className = 'ms-drill ml-drill ms-target-drill';
          drill.dataset.action = 'drill';
          drill.dataset.drill = path;
          drill.dataset.target = path;
          drill.setAttribute('aria-label', `进入「${name}」的下一级子图库`);
          drill.title = '进入下一级';
          drill.textContent = '›';
          drill.addEventListener('click', (e) => {
            e.stopPropagation();
            if (busy) return;
            currentPath = path;
            selectedPath = '';
            renderAll();
          });
          wrap.appendChild(drill);
        }
        targetHost.appendChild(wrap);
      });
    };

    const renderAll = () => {
      renderModes();
      const p = normalizeTargetPath(currentPath);
      const pinnedBox = $('#ms-pinned', overlay);
      const pinnedTitle = $('#ms-pinned-title', overlay);
      const libsTitle = $('#ms-libs-title', overlay);
      const navBox = $('#ms-nav', overlay);
      if (pinnedBox) pinnedBox.classList.toggle('hidden', !!p);
      if (pinnedTitle) pinnedTitle.classList.toggle('hidden', !!p);
      if (libsTitle) libsTitle.classList.toggle('hidden', !!p);
      if (navBox) navBox.classList.toggle('hidden', !p);
      // Item 115：单级下钻只保留「← 返回上一级」/「选这里」，旧多级面包屑彻底隐藏
      if (crumbsHost) {
        crumbsHost.classList.add('hidden');
        crumbsHost.innerHTML = '';
      }
      if (upBtn) {
        upBtn.disabled = !p;
        upBtn.classList.toggle('hidden', !p);
      }
      if (pickCurBtn) {
        pickCurBtn.disabled = !p;
        pickCurBtn.classList.toggle('hidden', !p);
        pickCurBtn.textContent = p ? `选这里（${p}）` : '选这里（当前级）';
      }
      const addBtn = $('#ms-add-category', overlay);
      if (addBtn) addBtn.textContent = p ? `＋ 在「${p}」下创建子图库` : '＋ 创建图库';
      renderPinned();
      renderTargets();
    };
    renderAll();
    Promise.resolve(opts.loadTargets ? opts.loadTargets() : (window.photoSorter.targets(true)))
      .then((targets) => {
        if (!overlay.isConnected) return;
        const list = Array.isArray(targets) ? targets : [];
        targetMeta = {};
        list.forEach((t) => { if (t && t.path) targetMeta[normalizeTargetPath(t.path)] = t; });
        // 置顶系统库按固定顺序合并后端数据（旧后端缺项时用默认四项补齐）
        pinnedTargets = PINNED_DEFAULT.map((base) => {
          const hit = list.find((x) => x && (
            String(x.kind || '') === base.kind
            || normalizeTargetPath(x.path || '') === normalizeTargetPath(base.path)));
          const item = { ...base, ...(hit || {}) };
          item.path = base.path;
          item.kind = base.kind;
          item.name = (hit && hit.name && (base.kind === 'unclassified' || base.kind === 'favorites'))
            ? hit.name : base.name;
          item.sub = base.sub;
          item.ico = base.ico;
          item.system = true;
          item.pinned = true;
          targetMeta[base.path] = item;
          return item;
        });
        tree = targetRowsToTree(list);
        renderAll();
      })
      .catch((err) => {
        if (overlay.isConnected) {
          targetHost.innerHTML = `<div class="ms-empty">读取分类失败：${esc(err && err.message ? err.message : err)}</div>`;
        }
      });

    upBtn.addEventListener('click', () => {
      const p = normalizeTargetPath(currentPath);
      if (!p) return;
      const segs = p.split('/').filter(Boolean);
      segs.pop();
      currentPath = segs.join('/');
      selectedPath = '';
      renderAll();
    });
    if (pickCurBtn) {
      pickCurBtn.addEventListener('click', () => {
        const p = normalizeTargetPath(currentPath);
        if (!p || busy) return;
        selectedPath = p;
        renderAll();
        confirmPick(p, pickCurBtn);
      });
    }
    $('#ms-add-category', overlay).addEventListener('click', () => {
      const p = normalizeTargetPath(currentPath);
      openAddCategorySheet({ parent: p || '', afterCreate: () => openTargetSheet(opts) });
    });
  }

  function openPreviewClassifySheet() {
    const ps = window.photoSorter;
    const P = ps && ps.preview;
    if (!P) return;
    const ctx = classifyModesForSource(P.source || {});
    openTargetSheet({
      title: '归类到',
      subtitle: '分类当前照片 · 成功后自动到下一张，可撤回',
      modes: ctx.modes,
      mode: ctx.mode,
      kind: ctx.kind,
      source: P.source,
      favoriteIds: [P.items[P.cursor] && P.items[P.cursor].id].filter(Boolean),
      onPick: async (target, mode, t, flyTarget) => {
        if (typeof ps.previewClassifyTarget === 'function') {
          await ps.previewClassifyTarget(target, mode, flyTarget);
        } else {
          await ps.previewClassify();
        }
      },
    });
  }

  function openGridClassifySheet() {
    const ids = selectedPhotoIds();
    if (!ids.length) { mobileToast('请先勾选要分类的照片/视频', 'error'); return; }
    const ps = window.photoSorter;
    const ctx = classifyModesForView();
    openTargetSheet({
      title: `批量归类（共 ${ids.length} 张）`,
      subtitle: `已勾选 ${ids.length} 张 · 批量分类一次撤回整批`,
      modes: ctx.modes,
      mode: ctx.mode,
      kind: ctx.kind,
      favoriteIds: ids,
      onPick: async (target, mode, t, flyTarget) => {
        const barBtn = document.querySelector('#ps-grid-classify');
        const targetEl = (barBtn && (!window.PSMotion || window.PSMotion.elementVisible(barBtn)))
          ? { el: barBtn } : flyTarget;
        if (ps && typeof ps.classifyIds === 'function') await ps.classifyIds(ids, target, mode, targetEl);
      },
    });
  }

  // --------------------------------------------------------------- idx±4 预渲染轨道（真实 <img> 常驻 DOM，最多 9 槽）
  const PRERENDER_RADIUS = 4;
  function createPrerenderTrack(stage, opts) {
    if (!stage) return null;
    let trackEl = stage.querySelector(':scope > .prerender-track');
    if (!trackEl) {
      trackEl = document.createElement('div');
      trackEl.className = 'prerender-track';
      trackEl.setAttribute('aria-hidden', 'true');
      stage.appendChild(trackEl);
    }
    const slides = new Map(); // photo.id -> { el, img, _pos }
    let dragPx = 0;
    let dragging = false;
    let pointerId = null;
    let startX = 0;
    let startY = 0;
    let axis = '';
    let moved = false;
    let settleTimer = 0;
    let lastIdx = null;

    function items() { try { return opts.getItems() || []; } catch (_) { return []; } }
    function currentIndex() { const n = Number(opts.getIndex()); return Number.isFinite(n) ? n : 0; }
    function isVisible() { try { return !!opts.isVisible(); } catch (_) { return false; } }

    function applyTransforms() {
      const idx = currentIndex();
      // 静止态只显示当前图（居中、两侧留白对称）；相邻图仅在拖动或回弹过渡期间露出
      const interactive = dragging || trackEl.classList.contains('settling');
      slides.forEach((slide) => {
        if (slide._pos === undefined) return;
        const offset = slide._pos - idx;
        const isCurrent = offset === 0;
        const showNeighbor = Math.abs(offset) === 1 && interactive;
        slide.el.style.transform = `translate3d(calc(${offset * 100}% + ${dragPx}px), 0, 0)`;
        slide.el.style.visibility = (isCurrent || showNeighbor) ? 'visible' : 'hidden';
        slide.el.style.opacity = (isCurrent || showNeighbor) ? '1' : '0';
        slide.el.style.zIndex = String(isCurrent ? 3 : (showNeighbor ? 2 : 1));
        slide.el.dataset.offset = String(offset);
      });
    }

    function noteIndex(idx) {
      if (lastIdx !== null && lastIdx !== idx && !dragging) {
        trackEl.classList.add('settling');
        if (settleTimer) clearTimeout(settleTimer);
        settleTimer = setTimeout(() => {
          settleTimer = 0;
          trackEl.classList.remove('settling');
          applyTransforms();
        }, 200);
      }
      lastIdx = idx;
    }

    function ensureSlide(photo) {
      const existing = slides.get(photo.id);
      if (existing) return existing;
      const el = document.createElement('div');
      el.className = 'prerender-slide';
      el.dataset.id = String(photo.id);
      const img = document.createElement('img');
      img.alt = photo.name || '';
      img.draggable = false;
      img.loading = 'eager';
      img.decoding = 'async';      // 不阻塞首帧：后台异步解码预热
      // Item 114：首帧直接复用网格/胶片条里已加载好的缩略图 blob 占位，等原图加载完再淡入，
      // 避免手机 P2P 链路下打开大图/开始分类先空白一帧。
      const placeholder = mobileOn ? findLoadedThumbUrl(photo) : '';
      if (placeholder) {
        el.style.setProperty('--ps-slide-placeholder', 'url("' + placeholder.replace(/"/g, '%22') + '")');
        img.classList.add('has-placeholder');
      }
      const markLoaded = () => {
        if (img.naturalWidth > 0) el.classList.add('is-loaded');
      };
      img.addEventListener('load', markLoaded);
      img.src = opts.fileUrl(photo);
      img.addEventListener('error', () => { el.classList.add('is-error'); });
      el.appendChild(img);
      trackEl.appendChild(el);
      const slide = { el, img, _pos: undefined };
      slides.set(photo.id, slide);
      if (img.complete && img.naturalWidth > 0) markLoaded();
      if (typeof img.decode === 'function') {
        try { const p = img.decode(); if (p && p.catch) p.catch(() => {}); } catch (_) {}
      }
      return slide;
    }

    function prune(windowIds) {
      slides.forEach((slide, id) => {
        if (!windowIds.has(id)) {
          slide.el.remove();
          slides.delete(id);
        }
      });
    }

    function hide() {
      stage.classList.remove('has-track');
      if (settleTimer) { clearTimeout(settleTimer); settleTimer = 0; }
      lastIdx = null;
      trackEl.classList.remove('is-video', 'dragging', 'settling');
      slides.forEach((slide) => {
        slide.el.style.visibility = 'hidden';
        slide.el.style.opacity = '0';
      });
      return false;
    }

    function sync() {
      if (!mobileOn || isConnectPage) return hide();
      const list = items();
      const idx = currentIndex();
      const cur = list[idx];
      if (!isVisible() || !cur) return hide();
      stage.classList.add('has-track');
      trackEl.classList.remove('hidden');
      const curIsVideo = opts.isVideo(cur);
      trackEl.classList.toggle('is-video', curIsVideo);
      const windowIds = new Set();
      const posMap = new Map();
      // idx-4 .. idx+4（最多 9 个槽位）：都是已带真实 src 的 eager 预解码 img，静止态只有索引 0 可见
      for (let d = -PRERENDER_RADIUS; d <= PRERENDER_RADIUS; d += 1) {
        const p = list[idx + d];
        if (!p || opts.isVideo(p)) continue;
        windowIds.add(p.id);
        posMap.set(p.id, idx + d);
      }
      windowIds.forEach((id) => {
        const pos = posMap.get(id);
        const p = list[pos];
        if (!p) return;
        const slide = ensureSlide(p);
        slide._pos = pos;
      });
      prune(windowIds);
      noteIndex(idx);
      applyTransforms();
      return true;
    }

    function boundary(dir) {
      const list = items();
      const idx = currentIndex();
      return idx + dir < 0 || (idx + dir >= list.length && dir > 0 && !opts.maybeMore());
    }

    function currentIsVideo() {
      const list = items();
      const cur = list[currentIndex()];
      return !cur || !!opts.isVideo(cur);
    }

    function onDown(e) {
      if (!mobileOn || !isVisible()) return;
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      if (currentIsVideo()) return;
      const target = e.target instanceof Element ? e.target : null;
      if (target && target.closest('button, video, input, textarea, select')) return;
      pointerId = e.pointerId;
      startX = e.clientX;
      startY = e.clientY;
      dragPx = 0;
      if (settleTimer) { clearTimeout(settleTimer); settleTimer = 0; }
      trackEl.classList.remove('settling');
      dragging = true;
      axis = '';
      moved = false;
      try { trackEl.setPointerCapture(e.pointerId); } catch (_) {}
    }

    function onMove(e) {
      if (!dragging || e.pointerId !== pointerId) return;
      const dx = e.clientX - startX;
      const dy = e.clientY - startY;
      if (!axis) {
        if (Math.abs(dx) < 6 && Math.abs(dy) < 6) return;
        axis = Math.abs(dx) > Math.abs(dy) * 1.15 ? 'x' : 'y';
        if (axis === 'y') { dragging = false; pointerId = null; dragPx = 0; return; }
        trackEl.classList.add('dragging');
        try { trackEl.setPointerCapture(e.pointerId); } catch (_) {}
      }
      if (axis === 'x') {
        if (e.cancelable) e.preventDefault();
        moved = true;
        const dir = dx < 0 ? 1 : -1;
        const edge = boundary(dir);
        dragPx = edge ? dx * 0.32 : dx;
        applyTransforms();
      }
    }

    function finish(e, cancelled) {
      if (!dragging || (e && e.pointerId !== pointerId)) return;
      const wasX = axis === 'x';
      const dx = dragPx;
      dragging = false;
      pointerId = null;
      axis = '';
      if (!wasX) { dragPx = 0; applyTransforms(); return; }
      const width = trackEl.clientWidth || stage.clientWidth || 320;
      const threshold = Math.min(88, Math.max(48, width * 0.22));
      const dir = dx < 0 ? 1 : -1;
      const canFlip = !cancelled && moved && Math.abs(dx) >= threshold && !boundary(dir);
      trackEl.classList.remove('dragging');
      dragPx = 0;
      if (moved) {
        setTimeout(() => { moved = false; }, 60);
      }
      if (canFlip) {
        let p;
        try { p = opts.navigate(dir); } catch (_) { p = null; }
        Promise.resolve(p).then(() => setTimeout(sync, 30), () => { sync(); });
      } else {
        requestAnimationFrame(() => applyTransforms());
      }
    }

    function onClickCapture(e) {
      if (!moved) return;
      moved = false;
      e.preventDefault();
      e.stopPropagation();
    }

    trackEl.addEventListener('pointerdown', onDown);
    trackEl.addEventListener('pointermove', onMove);
    trackEl.addEventListener('pointerup', (e) => finish(e, false));
    trackEl.addEventListener('pointercancel', (e) => finish(e, true));
    trackEl.addEventListener('click', onClickCapture, true);
    trackEl.addEventListener('dragstart', (e) => e.preventDefault());
    return { sync, hide, trackEl, slides };
  }

  let previewTrack = null;
  let sortTrack = null;

  function ensureTracks() {
    if (!previewTrack) {
      const stage = $('#preview-modal .preview-stage');
      if (stage) {
        previewTrack = createPrerenderTrack(stage, {
          getItems: () => { const ps = window.photoSorter; const P = ps && ps.preview; return (P && P.items) || []; },
          getIndex: () => { const ps = window.photoSorter; const P = ps && ps.preview; return P ? P.cursor : 0; },
          isVisible: () => mobileOn && previewVisible(),
          isVideo: isVideoPhoto,
          fileUrl: mediaFileUrl,
          maybeMore: () => true,
          navigate: (delta) => {
            const ps = window.photoSorter;
            return ps && typeof ps.previewStep === 'function' ? ps.previewStep(delta) : null;
          },
        });
      }
    }
    if (!sortTrack) {
      const stage = $('#sort-stage');
      if (stage) {
        sortTrack = createPrerenderTrack(stage, {
          getItems: () => { const ps = window.photoSorter; const R = ps && ps.sort; return (R && R.items) || []; },
          getIndex: () => { const ps = window.photoSorter; const R = ps && ps.sort; return R ? R.cursor : 0; },
          isVisible: () => {
            const ps = window.photoSorter;
            const view = $('#view-sort');
            return !!(mobileOn && ps && ps.view === 'sort' && view
              && !view.classList.contains('hidden') && !previewVisible());
          },
          isVideo: isVideoPhoto,
          fileUrl: mediaFileUrl,
          maybeMore: () => { const ps = window.photoSorter; const R = ps && ps.sort; return !!(R && R.hasMore); },
          navigate: (delta) => {
            const ps = window.photoSorter;
            return ps && typeof ps.moveSort === 'function' ? ps.moveSort(delta) : null;
          },
        });
      }
    }
  }

  function syncPreviewTrack() {
    ensureTracks();
    renderQuickButtons();
    if (!previewTrack) return false;
    if (!mobileOn || !previewVisible()) return previewTrack.hide();
    return previewTrack.sync();
  }

  function syncSortTrack() {
    ensureTracks();
    if (!sortTrack) return false;
    const ps = window.photoSorter;
    if (!mobileOn || !ps || ps.view !== 'sort' || previewVisible()) return sortTrack.hide();
    return sortTrack.sync();
  }

  function onViewChange(name) {
    const ps = window.photoSorter;
    const view = name || (ps && ps.view);
    if (document.body) {
      const subview = ['browse', 'timeline', 'unclassified', 'favorites', 'trash', 'sort', 'vlibrary'].includes(view);
      document.body.classList.toggle('is-sort-view', !!(mobileOn && view === 'sort'));
      document.body.classList.toggle('is-subview', !!(mobileOn && subview));
    }
    ensureTracks();
    renderQuickButtons();
    syncPreviewTrack();
    syncSortTrack();
    if (typeof syncMobileBackPill === 'function') syncMobileBackPill();
    if (typeof updateGridToolbar === 'function') updateGridToolbar();
    if (typeof updateConnectionUI === 'function') updateConnectionUI();
    if (typeof syncMobileSortModeToggle === 'function') syncMobileSortModeToggle();
  }

  // --------------------------------------------------------------- PIN 解锁弹层
  let pinOverlayEl = null;
  let pinBusy = false;

  function ensurePinOverlay() {
    if (pinOverlayEl) return pinOverlayEl;
    const el = document.createElement('div');
    el.id = 'mobile-pin-overlay';
    el.className = 'mobile-pin-overlay hidden';
    el.innerHTML = `
      <div class="mobile-pin-card" role="dialog" aria-modal="true" aria-labelledby="mobile-pin-title">
        <h3 id="mobile-pin-title">输入 6 位配对码</h3>
        <p>这台电脑开启了局域网保护。请输入桌面顶栏「手机连接」里显示的 6 位 PIN。</p>
        <input id="mobile-pin-input" type="text" inputmode="numeric" pattern="[0-9]*"
               maxlength="6" autocomplete="one-time-code" placeholder="••••••" aria-label="6 位 PIN">
        <p class="mobile-pin-error" id="mobile-pin-error"></p>
        <button class="btn primary" id="mobile-pin-submit" type="button">解锁</button>
      </div>`;
    document.body.appendChild(el);
    pinOverlayEl = el;
    const input = $('#mobile-pin-input', el);
    const submit = $('#mobile-pin-submit', el);
    input.addEventListener('input', () => {
      input.value = input.value.replace(/\D/g, '').slice(0, 6);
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
    const pin = String(input.value || '').replace(/\D/g, '').slice(0, 6);
    if (pin.length !== 6) {
      errorEl.textContent = '请输入 6 位数字 PIN';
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
    { action: 'classify', icon: '▦', label: '分类' },
    { action: 'download', icon: '⬇', label: '下载' },
    { action: 'favorite', icon: '★', label: '收藏' },
    { action: 'rename', icon: '✎', label: '重命名' },
    { action: 'info', icon: 'ⓘ', label: '信息' },
    { action: 'delete', icon: '✕', label: '删除' },
    { action: 'undo', icon: '↶', label: '撤回' },
    { action: 'close', icon: '✕', label: '关闭' },
  ];
  const ACTIONS_READONLY = [
    { action: 'download', icon: '⬇', label: '下载' },
    { action: 'info', icon: 'ⓘ', label: '信息' },
    { action: 'delete', icon: '🗑', label: '删除' },
    { action: 'close', icon: '✕', label: '关闭' },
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
    syncMobilePreviewCloseId();
    return bar;
  }

  // 手机端顶部只留文件信息（不放 下载/撤回/关闭）：把桌面顶部按钮暂存到 DOM 外，
  // 把 #preview-close 让位给底部拇指栏「关闭」，既满足顶部无重复按钮，也保持既有
  // #preview-close 选择器（测试/安卓返回）指向可见的底部关闭按钮。
  let previewHeadStash = [];
  let mobileBootReady = false;
  function syncMobilePreviewCloseId() {
    // 必须等 app.js boot 绑完 #preview-close / #preview-sort 后再收走顶部按钮，避免 boot 取不到节点
    if (!mobileBootReady || !window.photoSorter) return;
    const headActions = document.querySelector('#preview-modal .preview-head-actions');
    if (headActions) {
      if (mobileOn) {
        if (!headActions.dataset.psStashed) {
          headActions.dataset.psStashed = '1';
          previewHeadStash = Array.from(headActions.children);
          previewHeadStash.forEach((el) => {
            if (el.id === 'preview-close') el.id = 'preview-close-desktop';
            el.remove();
          });
        }
      } else if (headActions.dataset.psStashed) {
        delete headActions.dataset.psStashed;
        previewHeadStash.forEach((el) => {
          if (el.id === 'preview-close-desktop') el.id = 'preview-close';
          headActions.appendChild(el);
        });
        previewHeadStash = [];
      }
    }
    const barClose = actionBarEl ? actionBarEl.querySelector('button[data-action="close"]') : document.querySelector('#mobile-action-bar button[data-action="close"]');
    if (mobileOn) {
      if (barClose && barClose.id !== 'preview-close') barClose.id = 'preview-close';
    } else if (barClose && barClose.id === 'preview-close') {
      barClose.removeAttribute('id');
    }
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
    if (ps.vlib && ps.vlib.photos) addItems(ps.vlib.photos);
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
    if (mobileOn) {
      // 手机端顶部仅保留极简信息（文件名 + 第 n / N 张 · 来源）：下载/撤回/关闭全部在底部拇指栏
      previewDownloadBound = true;
      return;
    }
    const actions = $('.preview-head-actions');
    if (!actions) return;
    previewDownloadBound = true;
    const closeBtn = $('#preview-close', actions);
    // 预览页撤回按钮（手机端可见；操作后 toast 轻提示）
    if (!document.getElementById('preview-undo-mobile')) {
      const undoBtn = document.createElement('button');
      undoBtn.type = 'button';
      undoBtn.id = 'preview-undo-mobile';
      undoBtn.className = 'btn ghost small mobile-only';
      undoBtn.textContent = '↶ 撤回';
      undoBtn.title = '撤回上一步操作（POST /api/undo）';
      if (closeBtn) actions.insertBefore(undoBtn, closeBtn);
      else actions.appendChild(undoBtn);
      undoBtn.addEventListener('click', async () => {
        const ps = window.photoSorter;
        if (ps && typeof ps.previewUndo === 'function') await ps.previewUndo();
      });
    }
    if (!isReadonlyMode()) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'preview-download-mobile';
    btn.className = 'btn ghost small';
    btn.textContent = '⬇ 下载';
    btn.title = '下载当前原图/视频';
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
      <button type="button" id="ps-grid-select-all" class="ps-gt-btn hidden">全选</button>
      <span id="ps-grid-count" class="ps-gt-count">已选 0</span>
      <button type="button" id="ps-grid-classify" class="ps-gt-btn primary" disabled>分类</button>
      <button type="button" id="ps-grid-download" class="ps-gt-btn" disabled>⬇ 下载</button>
      <button type="button" id="ps-grid-delete" class="ps-gt-btn danger" disabled>🗑 删除</button>`;
    document.body.appendChild(bar);
    gridToolbarEl = bar;
    const selectBtn = $('#ps-grid-select', bar);
    const selectAllBtn = $('#ps-grid-select-all', bar);
    const classifyBtn = $('#ps-grid-classify', bar);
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
    selectAllBtn.addEventListener('click', () => {
      const hiddenAll = document.getElementById('btn-select-all');
      if (hiddenAll) hiddenAll.click();
      updateGridToolbar();
    });
    classifyBtn.addEventListener('click', () => {
      if (classifyBtn.disabled) return;
      openGridClassifySheet();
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
    if (!mobileOn) {
      if (gridToolbarEl) gridToolbarEl.classList.add('hidden');
      return;
    }
    const bar = ensureGridToolbar();
    if (!bar) return;
    const ps = window.photoSorter;
    if (!ps || !ps.state || !ps.state.root) { bar.classList.add('hidden'); return; }
    // 虚拟图库进入具体 facet 的照片网格 / 时间维度的时间线网格时显示选择工具栏（facet 卡片列表不是网格）
    const vlib = ps.vlib || {};
    const vlibPhotoGrid = ps.view === 'vlibrary' && !!vlib.value;
    const vlibTimeGrid = ps.view === 'vlibrary' && vlib.facet === 'time';
    const gridView = ['timeline', 'unclassified', 'favorites', 'browse'].includes(ps.view) || vlibPhotoGrid || vlibTimeGrid;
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
    const selectAllBtn = $('#ps-grid-select-all', bar);
    if (selectAllBtn) {
      selectAllBtn.classList.toggle('hidden', !ps.multi);
      selectAllBtn.disabled = !ps.multi;
    }
    const classifyBtn = $('#ps-grid-classify', bar);
    if (classifyBtn) {
      classifyBtn.disabled = !ps.multi || !ids.length;
      classifyBtn.textContent = ids.length ? `分类（${ids.length}）` : '分类';
    }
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
      setBarDisabled('classify', !has);
      setBarDisabled('favorite', !has || !!(P.source && P.source.kind === 'favorites'));
      setBarDisabled('download', !has);
      setBarDisabled('delete', !has);
      setBarDisabled('undo', false);
      setBarDisabled('close', false);
    } else {
      const R = ps ? ps.sort : null;
      const has = !!(R && R.items && R.items.length);
      setBarDisabled('classify', !has);
      setBarDisabled('download', !has);
      setBarDisabled('favorite', !has || !!(R.source && R.source.kind === 'favorites'));
      setBarDisabled('delete', !has);
      setBarDisabled('undo', false);
      setBarDisabled('close', false);
    }
  }

  function closeMobileSheet() {
    closeAllMobileSheets();
  }

  // 手机端开始分类精简顶栏：当前流模式切换按钮（仅普通分类可切换 移动/复制；其余单模式只读展示）
  function ensureMobileSortModeToggle() {
    if (isConnectPage || !document.body) return null;
    const top = document.querySelector('.sort-top');
    if (!top) return null;
    let btn = document.getElementById('mobile-sort-mode-btn');
    if (btn) return btn;
    btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'mobile-sort-mode-btn';
    btn.className = 'btn ghost small hidden';
    btn.setAttribute('aria-label', '切换分类模式');
    btn.addEventListener('click', () => {
      if (btn.disabled) return;
      const ps = window.photoSorter;
      const R = ps && ps.sort;
      if (!ps || !R) return;
      const ctx = classifyModesForSource(R.source || {});
      const other = R.mode === 'copy' ? 'move' : 'copy';
      if (!ctx.modes.includes(other)) return;
      if (typeof ps.setSortMode === 'function') ps.setSortMode(other);
      syncMobileSortModeToggle();
    });
    const anchor = top.querySelector('#btn-hotkey-settings') || top.querySelector('.sort-settings-btn');
    if (anchor && anchor.parentNode === top) top.insertBefore(btn, anchor);
    else top.appendChild(btn);
    return btn;
  }
  function syncMobileSortModeToggle() {
    if (!mobileOn) return;
    const btn = ensureMobileSortModeToggle();
    if (!btn) return;
    const ps = window.photoSorter;
    const R = ps && ps.sort;
    if (!ps || ps.view !== 'sort' || !R) { btn.classList.add('hidden'); return; }
    const ctx = classifyModesForSource(R.source || {});
    btn.classList.remove('hidden');
    if (ctx.modes.length > 1) {
      btn.disabled = false;
      btn.textContent = (R.mode === 'copy' ? '复制到 ⇄' : '移动到 ⇄');
      btn.title = '点按切换：移动到 / 复制到';
    } else {
      btn.disabled = true;
      btn.textContent = ctx.modes[0] === 'copy' ? '仅复制' : '仅移动';
      btn.title = ctx.label || '';
    }
  }
  function onSortModeChange() {
    syncMobileSortModeToggle();
  }

  function openMobileSortClassify() {
    const ps = window.photoSorter;
    if (!ps || !ps.sort) return;
    const ctx = classifyModesForSource(ps.sort.source || {});
    const mode = ctx.modes.includes(ps.sort.mode) ? ps.sort.mode : ctx.mode;
    openTargetSheet({
      title: '归类到',
      subtitle: '分类当前照片 · 按所选模式归类；成功后自动切下一张，可撤回',
      modes: ctx.modes,
      mode,
      kind: ctx.kind,
      source: ps.sort.source,
      favoriteIds: [ps.sort.items[ps.sort.cursor] && ps.sort.items[ps.sort.cursor].id].filter(Boolean),
      onPick: async (target, pickedMode, t, flyTarget) => {
        if (typeof ps.sortClassifyTarget === 'function') {
          await ps.sortClassifyTarget(target, pickedMode, flyTarget);
          setTimeout(updateActionBar, 60);
        }
      },
    });
  }

  // 手机端「＋ 添加图库 / ＋ 添加子图库」入口：图库内父路径 = 当前打开的完整路径（含多级，如 yeha/捆绑）
  function currentBrowseParentPath() {
    const ps = window.photoSorter;
    const B = ps && ps.browse;
    return normalizeTargetPath((B && B.rel) || '');
  }

  async function downloadCurrentSort() {
    const ps = window.photoSorter;
    const R = ps && ps.sort;
    const photo = R && R.items ? R.items[R.cursor] : null;
    if (!photo) { mobileToast('没有可下载的照片或视频', 'error'); return null; }
    return downloadPhotoItem(photo);
  }

  async function onActionBarClick(e) {
    const btn = e.target instanceof Element ? e.target.closest('button[data-action]') : null;
    if (!btn || btn.disabled) return;
    const ps = window.photoSorter;
    if (!ps) return;
    const action = btn.dataset.action;
    try {
      if (previewVisible()) {
        if (action === 'download') await downloadCurrentPreview();
        else if (action === 'classify') openPreviewClassifySheet();
        else if (action === 'favorite') await ps.previewFavorite();
        else if (action === 'rename') {
          const photo = currentPreviewPhoto();
          if (photo && typeof ps.renamePhoto === 'function') await ps.renamePhoto(photo);
        } else if (action === 'info') {
          const photo = currentPreviewPhoto();
          if (photo && typeof ps.showPhotoInfo === 'function') await ps.showPhotoInfo(photo);
        }
        else if (action === 'delete') await ps.previewDelete({ el: btn });
        else if (action === 'undo') await ps.previewUndo();
        else if (action === 'close') {
          if (typeof ps.previewClose === 'function') ps.previewClose();
          else {
            const top = document.querySelector('#preview-close-desktop, .preview-head-actions #preview-close');
            if (top) top.click();
          }
        }
      } else if (ps.view === 'sort') {
        if (action === 'classify') openMobileSortClassify();
        else if (action === 'download') await downloadCurrentSort();
        else if (action === 'favorite') await ps.favoriteCurrent();
        else if (action === 'rename') {
          const R = ps.sort;
          const photo = R && R.items ? R.items[R.cursor] : null;
          if (photo && typeof ps.renamePhoto === 'function') await ps.renamePhoto(photo);
        } else if (action === 'info') {
          const R = ps.sort;
          const photo = R && R.items ? R.items[R.cursor] : null;
          if (photo && typeof ps.showPhotoInfo === 'function') await ps.showPhotoInfo(photo);
        }
        else if (action === 'delete') await ps.trashCurrent({ el: btn });
        else if (action === 'undo') await ps.undoLast();
        else if (action === 'close') {
          if (typeof ps.sortBack === 'function') await ps.sortBack();
        }
      }
    } finally {
      setTimeout(updateActionBar, 80);
      setTimeout(updateGridToolbar, 80);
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

  // --------------------------------------------------------------- 大图舞台「上滑收藏」手势
  const swipeFavoriteMarked = new Set();
  function isPhotoFavoritedNow(photo, source) {
    if (!photo) return false;
    if (source && source.kind === 'favorites') return true;
    if (photo.favorited === true || photo.is_favorite === true) return true;
    return swipeFavoriteMarked.has(String(photo.id));
  }

  async function toggleFavoriteBySwipe() {
    const ps = window.photoSorter;
    if (!ps || !mobileOn) return;
    const inPreview = previewVisible();
    const source = inPreview ? (ps.preview && ps.preview.source) : (ps.sort && ps.sort.source);
    const photo = inPreview
      ? currentPreviewPhoto()
      : (ps.sort && ps.sort.items ? ps.sort.items[ps.sort.cursor] : null);
    if (!photo || !photo.id) return;
    const key = String(photo.id);
    const inFavorites = !!(source && source.kind === 'favorites');
    const wasFav = isPhotoFavoritedNow(photo, source);
    if (!wasFav) {
      try {
        const res = await apiJson('POST', '/api/favorite', { ids: [photo.id] });
        swipeFavoriteMarked.add(key);
        const alreadyOnly = !!(res && Array.isArray(res.already) && res.already.length
          && !(Array.isArray(res.copied) && res.copied.length));
        mobileToast(alreadyOnly ? '已在收藏夹中' : '已收藏', 'ok');
        try { if (typeof ps.refresh === 'function') ps.refresh(); } catch (_) {}
      } catch (e) {
        mobileToast('收藏失败：' + ((e && e.message) || e), 'error');
      }
      return;
    }
    if (inFavorites) {
      // Item 113：收藏夹里再上滑 = 把这份副本移入回收站（可撤回），不再请求不存在的取消收藏接口假装成功
      try {
        await apiJson('POST', '/api/trash', { ids: [photo.id] });
        swipeFavoriteMarked.delete(key);
        mobileToast('已移出收藏夹（移入回收站，可撤回）', 'ok');
        try { if (typeof ps.refresh === 'function') ps.refresh(); } catch (_) {}
        if (inPreview && typeof ps.previewStep === 'function') {
          try { await ps.previewStep(1); } catch (_) {}
        }
      } catch (e) {
        mobileToast('取消收藏失败：' + ((e && e.message) || e), 'error');
      }
    } else {
      // 非收藏夹内已收藏：只提示已在收藏夹中并保持标记，不重复 POST /api/favorite 生成 (2).jpg 副本
      swipeFavoriteMarked.add(key);
      mobileToast('已在收藏夹中（取消收藏请到收藏夹里删除副本）', 'ok');
    }
    setTimeout(() => { try { updateActionBar(); } catch (_) {} }, 80);
  }

  // 监听 pointer/touch 上滑：deltaY <= -50px 且 |dy| > |dx|*1.4 且 |dx| < 40 才触发；
  // 横向拖动仍由预渲染轨道的左右滑处理，纵向滑动不触发翻页。
  function installVerticalSwipe(el, onUp) {
    if (!el || el.dataset.psSwipeUpBound) return;
    el.dataset.psSwipeUpBound = '1';
    let startX = 0;
    let startY = 0;
    let tracking = false;
    let lastTrigger = 0;
    const start = (x, y, target) => {
      if (!mobileOn) return;
      if (target && target.closest && target.closest('button, video, input, textarea, select, a')) {
        tracking = false;
        return;
      }
      startX = x;
      startY = y;
      tracking = true;
    };
    const end = (x, y) => {
      if (!tracking) return;
      tracking = false;
      const dx = x - startX;
      const dy = y - startY;
      if (dy > -50) return;                     // 必须是明显上滑
      if (Math.abs(dy) <= Math.abs(dx) * 1.4) return; // 垂直位移明显大于水平
      if (Math.abs(dx) >= 40) return;           // 横向偏移必须小，避免和左右翻页冲突
      const now = Date.now();
      if (now - lastTrigger < 350) return;
      lastTrigger = now;
      try { onUp(); } catch (_) {}
    };
    el.addEventListener('pointerdown', (e) => {
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      start(e.clientX, e.clientY, e.target);
    }, { passive: true });
    el.addEventListener('touchstart', (e) => {
      if (!e.touches || e.touches.length !== 1) return;
      const t = e.touches[0];
      start(t.clientX, t.clientY, e.target);
    }, { passive: true });
    window.addEventListener('pointerup', (e) => { end(e.clientX, e.clientY); }, { passive: true });
    window.addEventListener('touchend', (e) => {
      const t = (e.changedTouches && e.changedTouches[0]) || null;
      if (t) end(t.clientX, t.clientY);
    }, { passive: true });
    window.addEventListener('pointercancel', () => { tracking = false; }, { passive: true });
    window.addEventListener('touchcancel', () => { tracking = false; }, { passive: true });
  }

  function installStageSwipeUp() {
    const pvStage = document.querySelector('#preview-modal .preview-stage');
    if (pvStage) installVerticalSwipe(pvStage, () => { toggleFavoriteBySwipe(); });
    const sortStage = document.getElementById('sort-stage');
    if (sortStage) installVerticalSwipe(sortStage, () => { toggleFavoriteBySwipe(); });
  }

  // --------------------------------------------------------------- Item 108/112 追加：长配对码 / PIN 默认掩码
  // 掩码状态只存在内存（不写 localStorage/sessionStorage）；关闭弹窗或重新打开恢复默认隐藏。
  const CONNECT_SECRET_MASK = '••••••';
  const CONNECT_SECRET_CHUNK_MASK = '•••••-•••••-•••••-•••••';
  const CONNECT_SECRETS = new WeakMap();

  function pairCodeNormalize(raw) {
    const PC = window.PSPairCode;
    if (PC && typeof PC.normalize === 'function') return PC.normalize(raw);
    return String(raw == null ? '' : raw).trim().toUpperCase().replace(/[\s\-_]+/g, '');
  }
  function pairCodeFormat(raw) {
    const PC = window.PSPairCode;
    if (PC && typeof PC.format === 'function') return PC.format(raw);
    const code = pairCodeNormalize(raw);
    return code.length === 20 ? code.replace(/(.{5})(?=.)/g, '$1-') : code;
  }
  function pairCodeMask(raw) {
    const PC = window.PSPairCode;
    if (PC && typeof PC.mask === 'function') return PC.mask(raw);
    return pairCodeNormalize(raw).length === 20 ? CONNECT_SECRET_CHUNK_MASK : CONNECT_SECRET_MASK;
  }

  function maskPairCodeUrl(url) {
    return String(url || '')
      .replace(/([?&]code=)([^&#]*)/i, (m, prefix, value) => (
        prefix + (String(value || '').length > 12 ? CONNECT_SECRET_CHUNK_MASK : CONNECT_SECRET_MASK)))
      .replace(/([?#&]pin=)(\d{6})/i, '$1••••••');
  }

  function copyConnectText(text, okMsg) {
    const value = String(text == null ? '' : text);
    if (!value) return;
    const fallback = () => {
      try {
        const ta = document.createElement('textarea');
        ta.value = value;
        ta.setAttribute('readonly', '');
        ta.style.position = 'fixed';
        ta.style.left = '-9999px';
        ta.style.top = '0';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        let ok = false;
        try { ok = document.execCommand('copy'); } catch (_) { ok = false; }
        ta.remove();
        return ok;
      } catch (_) { return false; }
    };
    const done = (ok) => mobileToast(ok ? (okMsg || '已复制') : '复制失败，请手动复制', ok ? 'ok' : 'error');
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        Promise.resolve(navigator.clipboard.writeText(value))
          .then(() => done(true))
          .catch(() => done(fallback()));
        return;
      }
    } catch (_) { /* 非安全上下文走 fallback */ }
    done(fallback());
  }

  function secretEyeButton(key, kind) {
    const isPin = kind === 'pin';
    const label = isPin ? '显示密码' : '显示配对码';
    return `<button type="button" class="secret-toggle mc-secret-toggle" id="mc-toggle-${esc(key)}"`
      + ` data-secret-toggle="${esc(key)}" data-secret-kind="${isPin ? 'pin' : 'code'}"`
      + ` aria-label="${label}" aria-pressed="false" title="${label}">`
      + '<span class="secret-toggle-ico" aria-hidden="true">👁</span>'
      + '<span class="secret-toggle-text">显示</span></button>';
  }

  function setSecretToggleButton(btn, revealed, kind) {
    if (!btn) return;
    const isPin = kind === 'pin';
    const label = (revealed ? '隐藏' : '显示') + (isPin ? '密码' : '配对码');
    btn.setAttribute('aria-label', label);
    btn.setAttribute('title', label);
    btn.setAttribute('aria-pressed', revealed ? 'true' : 'false');
    const txt = btn.querySelector('.secret-toggle-text');
    if (txt) txt.textContent = revealed ? '隐藏' : '显示';
  }

  function connectSecretStore(modal) {
    let store = CONNECT_SECRETS.get(modal);
    if (!store) { store = new Map(); CONNECT_SECRETS.set(modal, store); }
    return store;
  }

  function clearConnectSecrets(modal) {
    if (!modal) return;
    const store = connectSecretStore(modal);
    const body = $('#mobile-connect-body', modal);
    if (body) {
      body.querySelectorAll('[data-secret-display]').forEach((el) => {
        const kind = el.getAttribute('data-secret-display') || 'pin';
        const mask = el.getAttribute('data-secret-mask')
          || (kind === 'code' ? CONNECT_SECRET_CHUNK_MASK : CONNECT_SECRET_MASK);
        el.textContent = mask;
      });
      body.querySelectorAll('[data-secret-toggle]').forEach((btn) => {
        setSecretToggleButton(btn, false, btn.getAttribute('data-secret-kind') || 'code');
      });
      body.querySelectorAll('[data-mc-url-display]').forEach((el) => {
        const key = el.getAttribute('data-mc-url-display') || '';
        const st = store.get(key) || null;
        el.textContent = (st && st.url) ? maskPairCodeUrl(st.url) : (el.getAttribute('data-masked-url') || '—');
      });
    }
    store.clear();
  }

  function toggleConnectSecret(modal, btn) {
    const key = btn.getAttribute('data-secret-toggle') || '';
    const store = connectSecretStore(modal);
    const st = store.get(key);
    if (!st) return;
    st.revealed = !st.revealed;
    setSecretToggleButton(btn, st.revealed, st.kind || 'code');
    const body = $('#mobile-connect-body', modal);
    if (!body) return;
    const isCode = st.kind === 'code';
    const shown = isCode ? pairCodeFormat(st.value) : st.value;
    const hidden = isCode ? pairCodeMask(st.value) : CONNECT_SECRET_MASK;
    body.querySelectorAll(`[data-secret-key="${key}"]`).forEach((el) => {
      el.textContent = st.revealed ? shown : hidden;
    });
    if (key === 'pin' || key === 'p2p-pin') {
      const el = body.querySelector(key === 'pin' ? '#mc-pin' : '#mc-p2p-pin');
      if (el) el.textContent = st.revealed ? st.value : CONNECT_SECRET_MASK;
    } else if (key === 'pair-code') {
      const el = body.querySelector('#mc-pair-code');
      if (el) el.textContent = st.revealed ? shown : hidden;
    } else if (key === 'p2p-code') {
      const el = body.querySelector('#mc-p2p-code');
      if (el) el.textContent = st.revealed ? shown : hidden;
    } else if (key === 'last-code') {
      const el = body.querySelector('#mc-last-code');
      if (el) el.textContent = st.revealed ? shown : hidden;
    }
    if (st.url) {
      body.querySelectorAll(`[data-mc-url-display="${key}"]`).forEach((el) => {
        el.textContent = st.revealed ? st.url : maskPairCodeUrl(st.url);
      });
    }
  }

  // --------------------------------------------------------------- 桌面「手机连接」入口
  let connectModalEl = null;

  // Item 116 P3-1：修改 PIN 只允许本机桌面回环访问；手机/窄屏/非回环上下文一律隐藏入口
  function isLocalPinEditContext() {
    try {
      if (document.body && document.body.classList.contains('mobile-ui')) return false;
      if (window.matchMedia && window.matchMedia('(max-width: 767px)').matches) return false;
      const host = String(location.hostname || '').toLowerCase();
      return host === '127.0.0.1' || host === 'localhost'
        || host === '::1' || host === '[::1]';
    } catch (_) { return false; }
  }

  function ensureConnectModal() {
    if (connectModalEl) return connectModalEl;
    const modal = document.createElement('div');
    modal.id = 'mobile-connect-modal';
    modal.className = 'modal hidden';
    modal.innerHTML = `
      <div class="modal-backdrop" data-mobile-connect-cancel="1"></div>
      <div class="modal-card wide" role="dialog" aria-modal="true" aria-labelledby="mobile-connect-title">
        <h3 id="mobile-connect-title">📱 手机连接</h3>
        <!-- Item 108/112：弹层内容最顶部「下载手机版」卡片（局域网扫码直传 / 电脑先下载），先于配对码与连接状态 -->
        <div id="mobile-connect-apk-card" class="apk-card-host"></div>
        <div id="mobile-connect-body" class="mobile-connect-body"><p class="muted">正在读取连接信息…</p></div>
        <div class="modal-actions">
          <button class="btn primary small" id="mobile-qr-download" type="button" title="本地生成二维码，手机扫码前往官方 Release 下载最新安卓安装包">📱 下载手机版 / 扫码安装</button>
          <button class="btn ghost small" id="mobile-connect-open-page" type="button">打开配对引导页</button>
          <button class="btn primary small hidden" id="mobile-bridge-register" type="button">生成配对码并登记到桥接</button>
          <div class="spacer"></div>
          <button class="btn ghost" id="mobile-connect-close" type="button">关闭</button>
        </div>
      </div>`;
    document.body.appendChild(modal);
    connectModalEl = modal;
    $('#mobile-connect-close', modal).addEventListener('click', () => closeConnectModal(modal));
    $$('[data-mobile-connect-cancel="1"]', modal).forEach((el) => {
      el.addEventListener('click', () => closeConnectModal(modal));
    });
    $('#mobile-connect-open-page', modal).addEventListener('click', () => {
      window.open('/connect', '_blank', 'noopener');
    });
    const qrDownloadBtn = $('#mobile-qr-download', modal);
    if (qrDownloadBtn) {
      qrDownloadBtn.addEventListener('click', () => {
        try {
          if (window.photoSorter && typeof window.photoSorter.openQr === 'function') {
            window.photoSorter.openQr('release');
            return;
          }
        } catch (_) {}
        window.open('https://github.com/kesvin1/photo-sorter/releases/latest', '_blank', 'noopener');
      });
    }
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
        closeConnectModal(modal);
      }
    }, true);
    return modal;
  }

  function closeConnectModal(modal) {
    const m = modal || connectModalEl;
    if (!m) return;
    clearConnectSecrets(m);
    m.classList.add('hidden');
  }

  function buildPairingPayload(info, code) {
    const normalized = pairCodeNormalize(code);
    if (!normalized) return '';
    const p2p = (info && info.p2p) || null;
    const bridge = (info && info.bridge) || {};
    const bridgeUrl = String((p2p && p2p.bridge_url) || bridge.url || '').trim().replace(/\/+$/, '');
    const addrs = Array.isArray(info && info.address_urls) ? info.address_urls : [];
    let lanUrl = '';
    if (addrs.length && addrs[0]) lanUrl = String(addrs[0]).trim();
    if (!lanUrl && info && Array.isArray(info.addresses) && info.addresses[0] && info.addresses[0].url) {
      lanUrl = String(info.addresses[0].url).trim();
    }
    const params = new URLSearchParams();
    params.set('code', normalized);
    if (bridgeUrl) params.set('bridge', bridgeUrl);
    const pin = String((info && info.pin) || '').replace(/\D/g, '').slice(0, 6);
    const hash = /^\d{6}$/.test(pin) ? ('#pin=' + pin) : '';
    if (lanUrl) {
      const base = lanUrl.replace(/\/+$/, '');
      if (/^https?:\/\//i.test(base)) return base + '/connect?' + params.toString() + hash;
    }
    if (bridgeUrl) return bridgeUrl + '/connect?' + params.toString() + hash;
    return 'photosorter://pair?' + params.toString() + hash;
  }

  function renderConnectInfo(modal, info) {
    const body = $('#mobile-connect-body', modal);
    clearConnectSecrets(modal);
    const enabled = !!(info && info.enabled);
    const bridge = (info && info.bridge) || {};
    const p2p = (info && info.p2p) || null;
    const bridgeUrl = String((p2p && p2p.bridge_url) || bridge.url || '').trim().replace(/\/+$/, '');
    const pairCode = pairCodeNormalize((p2p && p2p.code) || (info && info.pair_code)
      || (bridge.last && bridge.last.code) || '');
    const pin = String((info && info.pin) || (p2p && p2p.pin) || '');
    const qrPayload = pairCode ? buildPairingPayload(info, pairCode) : '';
    const secretRegs = [];
    const regSecret = (key, value, kind, url) => {
      const v = String(value == null ? '' : value);
      if (v) secretRegs.push({ key, value: v, kind: kind || 'code', url: url || '' });
    };
    const stepCard = (n, title, stateText, bodyHtml) => `
      <section class="mc-step" data-mc-step="${n}" data-mc-step-title="${esc(title)}">
        <div class="mc-step-head">
          <span class="mc-step-no" aria-hidden="true">${n}</span>
          <div class="mc-step-head-main">
            <h4 class="mc-step-h">第 ${n} 步 · ${esc(title)}</h4>
            <span class="mc-step-state">${esc(stateText)}</span>
          </div>
          <button type="button" class="mc-step-skip" data-mc-step-skip="${n}" aria-pressed="false" title="跳过这一步（不影响已配好的连接）">跳过此步 ›</button>
        </div>
        <div class="mc-step-body">${bodyHtml}</div>
      </section>`;

    const reach = bridge.reachable === true ? `在线（活跃房间 ${esc(bridge.active_rooms ?? 0)}）`
      : (bridge.reachable === false ? '离线/不可达' : '状态未知');
    const p2pOn = !!(p2p && p2p.enabled);
    const p2pReach = p2pOn
      ? (p2p.reachable === true ? '在线' : (p2p.reachable === false ? '离线/不可达' : '状态未知'))
      : '未启用';
    const sessions = Number(p2p && p2p.sessions) || 0;
    const authed = Number(p2p && p2p.authed_sessions) || 0;

    // ---- 当前连接状态 + 长配对码 / PIN / 大二维码（全部收口到「📱 手机连接」）
    let html = `
      <section class="mc-now" id="mc-now" aria-label="当前连接状态与配对码">
        <div class="mc-now-head">
          <h4 class="mc-now-title">当前连接状态与配对码</h4>
          <span class="mc-status ${enabled ? 'mc-on' : 'mc-off'}">${enabled ? '局域网模式已开启' : '局域网模式未开启'}</span>
        </div>
        <p class="mc-now-line">P2P 宿主：${esc(p2pReach)} · 只读会话 <b id="mc-now-sessions">${sessions}</b> · 已鉴权 ${authed} · 信标：<code>${esc(bridgeUrl || '未配置')}</code></p>
        <div class="mc-pair-card" id="mc-pair-card">
          <div class="mc-pair-head">
            <span class="mc-pair-title">配对码 · 二维码密钥（高熵长密钥${pairCode ? ` · ${pairCode.length} 位` : ''}）</span>
            <span class="mc-pair-tag">默认掩码</span>
          </div>
          <div class="mc-secret-row mc-pair-code-row">
            <span class="mc-secret-label">配对码</span>
            <b class="mc-long-code" id="mc-pair-code" data-secret-display="code" data-secret-key="pair-code" data-secret-mask="${esc(pairCodeMask(pairCode))}">${pairCode ? esc(pairCodeMask(pairCode)) : '—'}</b>
            ${pairCode ? secretEyeButton('pair-code', 'code') + '<button type="button" class="mc-url-open" id="mc-copy-code" data-mc-copy="pair-code">复制</button>' : ''}
          </div>
          <div class="mc-pin-row">
            <span class="mc-pin-label">6 位 PIN</span>
            <b class="mc-pin" id="mc-pin" data-secret-display="pin" data-secret-key="pin" data-secret-mask="${CONNECT_SECRET_MASK}">${pin ? CONNECT_SECRET_MASK : '—'}</b>
            ${pin ? secretEyeButton('pin', 'pin') + '<button type="button" class="mc-url-open" id="mc-copy-pin" data-mc-copy="pin">复制</button>' : ''}
          </div>
          <div class="mc-pin-actions">
            <button type="button" class="mc-pin-btn primary" id="mc-set-pin" aria-expanded="false">修改 / 设置 PIN</button>
            <button type="button" class="mc-pin-btn" id="mc-random-pin">随机换一个</button>
          </div>
          <div class="mc-pin-editor hidden" id="mc-pin-editor">
            <label class="mc-pin-editor-label" for="mc-pin-input">输入新的 6 位数字 PIN</label>
            <div class="mc-pin-editor-row">
              <input type="text" class="mc-pin-input" id="mc-pin-input" inputmode="numeric" pattern="[0-9]*" maxlength="6" autocomplete="off" spellcheck="false" placeholder="6 位数字，如 123456">
              <button type="button" class="mc-pin-btn primary" id="mc-pin-save">保存 PIN</button>
              <button type="button" class="mc-pin-btn" id="mc-pin-cancel">取消</button>
            </div>
            <p class="mc-pin-error" id="mc-pin-error" role="alert"></p>
          </div>
          <p class="mc-pair-note">长配对码（二维码密钥）用于信令换地址与配对；6 位 PIN 用于局域网/直连快速解锁，可自行修改/设置。默认掩码，点小眼睛显示，可一键复制。</p>
          ${pairCode ? `
          <div class="mc-pair-qr-wrap">
            <div class="mc-pair-qr-box"><canvas id="mc-pair-qr" class="mc-pair-qr" width="320" height="320" role="img" aria-label="配对二维码"></canvas></div>
            <div class="mc-pair-qr-side">
              <p class="muted">手机扫码自动识别 code / bridge / lan 并配对（PIN 只在 #fragment 片段里，不随 HTTP 请求上送）</p>
              <span class="mc-url-text" id="mc-pair-qr-url" data-mc-url-display="pair-code">${esc(maskPairCodeUrl(qrPayload))}</span>
              <div class="mc-pair-qr-actions">
                <button type="button" class="mc-url-open" id="mc-copy-qr-link" data-mc-copy="pair-url">复制链接</button>
              </div>
            </div>
          </div>` : ''}
        </div>
      </section>`;

    // ---- 第 1 步：局域网直连（最优先，同 Wi-Fi）
    let step1 = '';
    if (enabled) {
      step1 += `<div class="mc-step-line"><span class="mc-status mc-on">局域网模式已开启</span>`
        + `<span class="mc-step-meta">端口 ${esc(info.port || '')}</span></div>`;
      step1 += '<div class="mc-subsection"><h5 class="mc-subhead">直连地址（同一 Wi-Fi 下优先局域网 IPv4）</h5>';
      const addrs = info.addresses || [];
      if (addrs.length) {
        step1 += '<ul class="mc-addr-list">' + addrs.map((a) => (
          `<li><span class="mc-kind">${a.kind === 'lan_ipv4' ? '局域网 IPv4' : (a.kind === 'public_ipv4' ? '全局 IPv4' : '全局 IPv6')}</span>`
          + `<a href="${esc(withMobileParam(a.url))}" target="_blank" rel="noopener">${esc(a.url)}</a></li>`
        )).join('') + '</ul>';
      } else {
        step1 += '<p class="muted">没有探测到可用的局域网 IPv4 或全局 IPv6（请检查网络连接）。</p>';
      }
      step1 += '</div><p class="muted">6 位 PIN 见上方「当前连接状态与配对码」。</p>';
    } else {
      step1 += `<div class="mc-step-line"><span class="mc-status mc-off">局域网模式未开启</span></div>
        <p>默认仍只监听 127.0.0.1，本机桌面免密码。要启用手机访问：用 <code>--lan</code> 启动
        <code>server.py</code> / <code>client_app.py</code>，或设置环境变量
        <code>PHOTO_SORTER_LAN=1</code> 后重启。</p>`;
    }

    // ---- 第 2 步：全局 IPv6 + 默认公开免费信标服务器（可自填）
    const hasGlobalV6 = !!(info && (info.has_global_ipv6 === true
      || (p2p && p2p.has_global_ipv6 === true)
      || (Array.isArray(info.addresses) && info.addresses.some((a) => a && a.kind === 'global_ipv6'))));
    let step2 = '';
    if (hasGlobalV6) {
      step2 += '<div class="mc-ipv6-status" id="mc-ipv6-status" data-has-ipv6="1" role="status">'
        + '<span class="mc-ipv6-ico" aria-hidden="true">✅</span>'
        + '<span class="mc-ipv6-text">已检测到公网 IPv6，外网可优先走 IPv6 直连</span></div>';
    } else {
      step2 += '<div class="mc-ipv6-status is-warn" id="mc-ipv6-status" data-has-ipv6="0" role="alert">'
        + '<span class="mc-ipv6-ico" aria-hidden="true">⚠️</span>'
        + '<span class="mc-ipv6-text">未检测到公网 IPv6，建议登录路由器后台开启 IPv6（一般位于「路由设置 → IPv6」打开自动获取/Native），暂不开启也可点跳过走后续通道。</span></div>';
    }
    step2 += '<p class="mc-step-tip">默认使用网上公开免费的信标服务器，也可自己填写自定义地址。</p>';
    step2 += '<div class="mc-subsection"><h5 class="mc-subhead">信标 / 信令服务器（只换地址与信令，不中转照片/视频）</h5>';
    if (bridge.configured) {
      step2 += `<p>当前信标服务器：<code>${esc(bridge.url || bridgeUrl || '')}</code> · ${reach}</p>`;
    } else if (bridgeUrl) {
      step2 += `<p>当前信标服务器：<code>${esc(bridgeUrl)}</code> · ${esc(p2pReach)}</p>`;
    } else {
      step2 += '<p class="muted">未配置信标服务器（可选：设置环境变量 '
        + '<code>PHOTO_SORTER_BRIDGE_URL=http://信标地址:8799</code> 后重启，或直接在下方填写）。</p>';
    }
    if (bridge.last) {
      const last = bridge.last;
      step2 += `<p class="muted">最近登记：${last.expired ? '已过期' : '有效'} · ${(last.candidates || []).length} 个候选地址${p2p && p2p.expires_in != null ? ` · 当前房间剩余 ${esc(p2p.expires_in)} 秒` : ''}</p>`;
    } else if (bridge.configured) {
      step2 += '<p class="muted">还没有登记配对码；点下方按钮连接搭桥服务器或生成并登记。</p>';
    }
    step2 += '</div>';
    step2 += '<div class="mc-subsection"><h5 class="mc-subhead">WebRTC P2P 只读宿主 / 收发信令</h5>';
    if (p2pOn) {
      step2 += `<p>桥接：<code>${esc(p2p.bridge_url || bridgeUrl || '')}</code> · ${esc(p2pReach)}</p>`;
      step2 += `<p>后台宿主页：${p2p.host_page_ready ? '就绪' : (p2p.host_page_alive ? '启动中' : '未运行')}`
        + ` · P2P 只读会话数：<b id="mc-p2p-sessions">${sessions}</b>`
        + ` · 已鉴权 ${authed}</p>`;
      if (p2p.last_error) step2 += `<p class="form-error">${esc(p2p.last_error)}</p>`;
    } else {
      step2 += '<p class="muted">未开启 WebRTC P2P 只读宿主。可在下方填写信标/信令服务器地址后点「连接搭桥服务器」'
        + '（或启动时加 <code>--bridge-url</code>）。</p>';
    }
    step2 += `<label for="mobile-p2p-bridge-url">信标 / 信令服务器地址（默认公共免费 ntfy 信标，可自填）</label>
      <input id="mobile-p2p-bridge-url" type="url" spellcheck="false" autocomplete="off"
             placeholder="https://ntfy.sh/photosorter-v1" value="${esc(bridgeUrl || getEffectiveBridgeDefault())}">
      <div class="mc-step-actions">
        <button class="btn ghost small" id="mobile-p2p-start" type="button">${p2pOn ? '刷新状态' : '连接搭桥服务器'}</button>
        ${p2pOn ? '<button class="btn ghost small" id="mobile-p2p-reset-code" type="button">重置配对码</button>' : ''}
      </div>`;
    step2 += '</div>';

    // ---- 第 3 步：全局 IPv4
    const publicV4 = [];
    (info.addresses || []).forEach((a) => {
      if (!a) return;
      const kind = String(a.kind || '');
      if ((kind === 'public_ipv4' || kind === 'global_ipv4') && a.url) publicV4.push(a);
    });
    if (info.public_ipv4) publicV4.push({ kind: 'public_ipv4', url: String(info.public_ipv4) });
    let step3 = '<p class="mc-step-tip muted">全局 IPv4 需要在路由器把外网端口映射到这台电脑（例如 8795 → 局域网 IPv4），多数家用宽带没有公网 IPv4，可直接跳过。</p>';
    if (publicV4.length) {
      step3 += '<ul class="mc-addr-list">' + publicV4.map((a) => (
        `<li><span class="mc-kind">全局 IPv4</span><span>${esc(a.url)}</span></li>`
      )).join('') + '</ul>';
    } else {
      step3 += '<p class="muted">当前未检测到可用的全局 IPv4 地址；可直接跳过，不影响第 1 步局域网与第 2 步 IPv6 / 信令。</p>';
    }

    // ---- 第 4 步：锥形端口固定
    const udp = (p2p && p2p.udp_tunnel) || {};
    const udpOn = !!udp.enabled;
    const udpPorts = udp.ports && typeof udp.ports === 'object'
      ? Object.entries(udp.ports).map(([k, v]) => `${esc(k)}: ${esc(v)}`).join(' · ') : '';
    let step4 = '<p class="mc-step-tip muted">锥形 NAT（全锥 / 限制锥）下自动固定并预测 UDP 端口，提升 IPv4 / IPv6 打洞成功率；无需手动填写，可跳过。</p>';
    step4 += `<p class="muted">UDP 原生隧道：${udpOn ? `已启用${udp.port ? `（端口 ${esc(udp.port)}）` : ''}` : '未启用'}`
      + (udpPorts ? ` · 端口：${udpPorts}` : '')
      + (udp.pubkey_fingerprint ? ` · 指纹：<code>${esc(String(udp.pubkey_fingerprint).slice(0, 24))}</code>` : '') + '</p>';

    // ---- 第 5 步：对称型端口保底
    const relayConfigured = !!(bridge.configured || p2pOn);
    let step5 = '<p class="mc-step-tip muted">对称型 NAT / 打洞失败时，自动改用信令服务器签发的 TURN 中继兜底（只转发加密 WebRTC 包，不保存照片/视频）；无需单独配置，可直接跳过。</p>';
    step5 += `<p>信令 / 中继兜底服务器：<code>${esc(bridgeUrl || '未配置')}</code> · ${relayConfigured ? reach : '未配置'}</p>`;

    const step1State = enabled ? '已开启' : '未开启（可跳过）';
    const step2State = p2pOn || bridge.configured ? '已配置' : '未配置（可跳过）';
    const step3State = publicV4.length ? '已检测到公网 IPv4' : '未检测（可跳过）';
    const step4State = udpOn ? '已启用' : '未启用（可跳过）';
    const step5State = relayConfigured ? '兜底已就绪' : '待配置（可跳过）';

    html += '<div class="mc-wizard-notice" role="note">5 步配对向导：每多配置一层，就多一层外网直连保险；任意一步均可跳过，不影响前面已配好的连接方式。</div>';
    html += '<div class="mc-wizard" id="mc-wizard">'
      + stepCard(1, '局域网直连', step1State, step1)
      + stepCard(2, '全局 IPv6 + 默认公开免费信标服务器（可自填）', step2State, step2)
      + stepCard(3, '全局 IPv4', step3State, step3)
      + stepCard(4, '锥形端口固定', step4State, step4)
      + stepCard(5, '对称型端口保底', step5State, step5)
      + '</div>';

    // ---- 连接操作 + 细节（统一从设置移入「📱 手机连接」）
    html += `
      <section class="mc-conn-actions" id="mc-conn-actions" aria-label="连接操作">
        <div class="mc-conn-actions-title">连接操作</div>
        <div class="mc-conn-action-grid">
          <button type="button" class="btn ghost small" id="mc-scan-btn" data-conn-scan="1" title="扫描电脑端二维码或切换配对电脑">📷 扫码切换电脑</button>
          <button type="button" class="btn ghost small" id="mc-open-qr-btn" data-open-qr="release" title="下载手机版 / 扫码安装">📱 下载手机版 / 扫码安装</button>
          <button type="button" class="btn danger small" id="mc-disconnect-btn" data-conn-disconnect="1" title="断开当前连接并清除本次配对凭据">退出连接</button>
        </div>
      </section>
      <details class="mc-details" id="mc-details">
        <summary>细节（连接状态与信令 / 宿主页 / 会话 / 观测地址）</summary>
        <div class="mc-details-body">
          <p>连接状态：${enabled ? '局域网直连已开启' : '局域网模式未开启'} · 端口：${esc(info.port || '—')} · P2P 宿主：${esc(p2pReach)}</p>
          <p>信标 / 信令服务器：<code>${esc(bridgeUrl || '未配置')}</code> · ${bridge.configured ? reach : '未配置'}</p>
          <p>后台宿主页：${p2pOn ? (p2p.host_page_ready ? '就绪' : (p2p.host_page_alive ? '启动中' : '未运行')) : '未运行'} · P2P 只读会话数：${sessions} · 已鉴权 ${authed}</p>
          ${bridge.last ? `<p>最近登记：${bridge.last.expired ? '已过期' : '有效'} · ${(bridge.last.candidates || []).length} 个候选地址</p>` : ''}
          ${(p2p && p2p.last_error) ? `<p class="form-error">${esc(p2p.last_error)}</p>` : ''}
          <p class="muted">配对码持久化在电脑本地身份文件，重启不变；重置配对码后旧码立即失效并需重新配对。</p>
        </div>
      </details>`;

    body.innerHTML = html;

    // 记录真实值到内存 Map（不写 storage）；点击小眼睛后才写入 textContent，关闭/重开清掉
    if (pin) regSecret('pin', pin, 'pin');
    if (pairCode) regSecret('pair-code', pairCode, 'code', qrPayload);
    if (bridge.last && bridge.last.code) {
      const lastCode = pairCodeNormalize(bridge.last.code);
      if (lastCode && lastCode !== pairCode) regSecret('last-code', lastCode, 'code', '');
    }
    const secretStore = connectSecretStore(modal);
    secretStore.clear();
    secretRegs.forEach((r) => {
      secretStore.set(r.key, { value: r.value, kind: r.kind, url: r.url, revealed: false });
    });
    if (pairCode) {
      const canvas = $('#mc-pair-qr', modal);
      if (canvas) {
        try {
          if (window.PSQr && typeof window.PSQr.drawCanvas === 'function') {
            window.PSQr.drawCanvas(canvas, qrPayload, 320);
          }
          canvas.__psPayload = qrPayload;
        } catch (_) { /* 内容过长等极端情况不影响其他 UI */ }
      }
    }
    // 每一步都有「跳过此步 ›」：仅标记跳过（不隐藏配置/不修改已配好的连接）
    body.querySelectorAll('[data-mc-step-skip]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const step = btn.closest('.mc-step');
        if (!step) return;
        const nextSkipped = step.dataset.skipped !== '1';
        step.dataset.skipped = nextSkipped ? '1' : '0';
        step.classList.toggle('is-skipped', nextSkipped);
        btn.setAttribute('aria-pressed', nextSkipped ? 'true' : 'false');
        const stateEl = step.querySelector('.mc-step-state');
        if (stateEl) {
          if (!stateEl.dataset.originalState) stateEl.dataset.originalState = stateEl.textContent;
          stateEl.textContent = nextSkipped ? '已跳过' : stateEl.dataset.originalState;
        }
        if (nextSkipped) {
          const nextStep = step.nextElementSibling;
          if (nextStep && nextStep.classList && nextStep.classList.contains('mc-step')) {
            try { nextStep.scrollIntoView({ block: 'nearest' }); } catch (_) {}
          }
        }
      });
    });
    body.querySelectorAll('[data-secret-toggle]').forEach((btn) => {
      btn.addEventListener('click', () => toggleConnectSecret(modal, btn));
    });
    body.querySelectorAll('[data-mc-copy]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const key = btn.getAttribute('data-mc-copy') || '';
        const st = secretStore.get(key === 'pair-url' ? 'pair-code' : key);
        if (!st) return;
        if (key === 'pin') copyConnectText(st.value, '已复制密码(PIN)');
        else if (key === 'pair-url') { if (st.url) copyConnectText(st.url, '已复制配对链接'); }
        else copyConnectText(pairCodeFormat(st.value), '已复制配对码');
      });
    });
    // Item 116：PIN 区「修改 / 设置 PIN」+「随机换一个」（仅本机回环同源后端接口，落盘并立即生效）
    const pinSetBtn = $('#mc-set-pin', modal);
    const pinRandomBtn = $('#mc-random-pin', modal);
    const pinEditor = $('#mc-pin-editor', modal);
    const pinInput = $('#mc-pin-input', modal);
    const pinError = $('#mc-pin-error', modal);
    const pinSaveBtn = $('#mc-pin-save', modal);
    const pinCancelBtn = $('#mc-pin-cancel', modal);
    const pinLocalEditable = isLocalPinEditContext();
    if (!pinLocalEditable) {
      [pinSetBtn, pinRandomBtn, pinEditor].forEach((el) => {
        if (!el) return;
        el.classList.add('hidden');
        el.setAttribute('aria-hidden', 'true');
      });
    }
    const postPinChange = async (payload) => {
      const res = await window.fetch('/api/lan/pin', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
        cache: 'no-store',
        body: JSON.stringify(payload || {}),
      });
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (!res.ok || !data || data.ok === false) {
        throw new Error((data && data.error) || `保存 PIN 失败（HTTP ${res.status}）`);
      }
      return data;
    };
    const broadcastPinChanged = (pinValue) => {
      const value = String(pinValue || '').trim();
      if (!value) return;
      try {
        window.dispatchEvent(new CustomEvent('ps-pin-changed', { detail: { pin: value } }));
      } catch (_) {}
    };
    const setPinError = (msg) => { if (pinError) pinError.textContent = String(msg || ''); };
    if (pinSetBtn && pinEditor) {
      pinSetBtn.addEventListener('click', () => {
        if (!pinLocalEditable) return;
        const willShow = pinEditor.classList.contains('hidden');
        pinEditor.classList.toggle('hidden', !willShow);
        pinSetBtn.setAttribute('aria-expanded', willShow ? 'true' : 'false');
        setPinError('');
        if (pinInput) {
          pinInput.value = '';
          if (willShow) setTimeout(() => { try { pinInput.focus(); } catch (_) {} }, 30);
        }
      });
    }
    if (pinInput) {
      pinInput.addEventListener('input', () => {
        pinInput.value = String(pinInput.value || '').replace(/\D/g, '').slice(0, 6);
        setPinError('');
      });
      pinInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          if (pinSaveBtn) pinSaveBtn.click();
        } else if (e.key === 'Escape') {
          e.preventDefault();
          if (pinEditor) pinEditor.classList.add('hidden');
          if (pinSetBtn) pinSetBtn.setAttribute('aria-expanded', 'false');
          setPinError('');
        }
      });
    }
    if (pinCancelBtn) {
      pinCancelBtn.addEventListener('click', () => {
        if (pinEditor) pinEditor.classList.add('hidden');
        if (pinSetBtn) pinSetBtn.setAttribute('aria-expanded', 'false');
        setPinError('');
      });
    }
    if (pinSaveBtn) {
      pinSaveBtn.addEventListener('click', async () => {
        const value = String((pinInput && pinInput.value) || '').trim();
        setPinError('');
        if (!/^\d{6}$/.test(value)) {
          setPinError('PIN 必须是 6 位数字');
          if (pinInput) { try { pinInput.focus(); } catch (_) {} }
          return;
        }
        pinSaveBtn.disabled = true;
        const prevLabel = pinSaveBtn.textContent;
        pinSaveBtn.textContent = '保存中…';
        try {
          await postPinChange({ pin: value });
          await loadConnectInfo(modal);
          broadcastPinChanged(value);
          mobileToast('PIN 已修改并保存', 'ok');
        } catch (err) {
          setPinError('保存失败：' + (err && err.message ? err.message : String(err)));
          pinSaveBtn.disabled = false;
          pinSaveBtn.textContent = prevLabel;
          if (pinInput) { try { pinInput.focus(); } catch (_) {} }
        }
      });
    }
    if (pinRandomBtn) {
      pinRandomBtn.addEventListener('click', async () => {
        if (!pinLocalEditable) return;
        if (pinRandomBtn.disabled) return;
        pinRandomBtn.disabled = true;
        const prevLabel = pinRandomBtn.textContent;
        pinRandomBtn.textContent = '正在更换…';
        setPinError('');
        try {
          const data = await postPinChange({ random: true });
          const newPin = String((data && data.pin) || '').trim();
          await loadConnectInfo(modal);
          broadcastPinChanged(newPin);
          mobileToast('已随机更换 PIN，可点小眼睛查看', 'ok');
        } catch (err) {
          setPinError('随机更换失败：' + (err && err.message ? err.message : String(err)));
          pinRandomBtn.disabled = false;
          pinRandomBtn.textContent = prevLabel;
        }
      });
    }
    const regBtn = $('#mobile-bridge-register', modal);
    if (regBtn) regBtn.classList.toggle('hidden', !(enabled && bridge.configured));
    const resetCodeBtn = $('#mobile-p2p-reset-code', modal);
    if (resetCodeBtn) {
      resetCodeBtn.addEventListener('click', async () => {
        resetCodeBtn.disabled = true;
        resetCodeBtn.textContent = '正在重置…';
        try {
          const res = await window.fetch('/api/p2p/reset-code', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
            body: '{}',
          });
          let data = null;
          try { data = await res.json(); } catch (_) { data = null; }
          if (!res.ok || !data || data.ok === false) {
            throw new Error((data && data.error) || `重置失败（HTTP ${res.status}）`);
          }
          await loadConnectInfo(modal);
        } catch (err) {
          resetCodeBtn.disabled = false;
          resetCodeBtn.textContent = '重置配对码';
          const p = document.createElement('p');
          p.className = 'form-error';
          p.textContent = '重置配对码失败：' + (err && err.message ? err.message : String(err));
          body.appendChild(p);
        }
      });
    }
    const p2pBtn = $('#mobile-p2p-start', modal);
    if (p2pBtn) {
      p2pBtn.addEventListener('click', async () => {
        if (p2p && p2p.enabled) { await loadConnectInfo(modal); return; }
        const input = $('#mobile-p2p-bridge-url', modal);
        const bridgeUrlInput = String(input ? input.value : '').trim().replace(/\/+$/, '')
          || getEffectiveBridgeDefault();
        p2pBtn.disabled = true;
        p2pBtn.textContent = '正在连接搭桥服务器…';
        try {
          const res = await window.fetch('/api/p2p/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
            body: JSON.stringify({ bridge_url: bridgeUrlInput }),
          });
          let data = null;
          try { data = await res.json(); } catch (_) { data = null; }
          if (!res.ok || (data && data.ok === false)) {
            throw new Error((data && data.error) || `连接失败（HTTP ${res.status}）`);
          }
          await loadConnectInfo(modal);
        } catch (err) {
          p2pBtn.disabled = false;
          p2pBtn.textContent = '连接搭桥服务器';
          const p = document.createElement('p');
          p.className = 'form-error';
          p.textContent = '连接搭桥服务器失败：' + (err && err.message ? err.message : String(err));
          body.appendChild(p);
        }
      });
    }
  }

  async function loadConnectInfo(modal) {
    const body = $('#mobile-connect-body', modal);
    clearConnectSecrets(modal);
    try {
      const res = await window.fetch('/api/lan/info', { cache: 'no-store' });
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (modal && modal.classList.contains('hidden')) return;
      if (!res.ok || !data || data.ok === false) {
        throw new Error((data && data.error) || `HTTP ${res.status}`);
      }
      renderConnectInfo(modal, data);
    } catch (err) {
      if (modal && modal.classList.contains('hidden')) return;
      clearConnectSecrets(modal);
      body.innerHTML = `<p class="form-error">读取连接信息失败：${esc(err && err.message ? err.message : err)}</p>`;
    }
  }

  function mountConnectApkCard(modal) {
    const host = modal ? $('#mobile-connect-apk-card', modal) : null;
    if (!host) return;
    try {
      if (window.PSApkCard && typeof window.PSApkCard.mount === 'function') {
        const mobileVariant = !!mobileOn || isNarrow();
        window.PSApkCard.mount(host, {
          variant: mobileVariant ? 'mobile' : 'desktop',
          context: 'mobile-connect-modal',
        });
      }
    } catch (_) { /* 卡片挂载失败不影响配对码/连接状态 */ }
  }

  function openConnectModal(opts = {}) {
    const modal = ensureConnectModal();
    clearConnectSecrets(modal);
    modal.classList.remove('hidden');
    mountConnectApkCard(modal);
    const wantEditPin = !!(opts && opts.editPin);
    return Promise.resolve(loadConnectInfo(modal)).then(() => {
      if (!wantEditPin || !modal || modal.classList.contains('hidden')) return;
      const editor = modal.querySelector('#mc-pin-editor');
      const setBtn = modal.querySelector('#mc-set-pin');
      if (setBtn && editor && editor.classList.contains('hidden')) {
        try { setBtn.click(); } catch (_) {}
      }
    }).catch(() => {});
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
    btn.title = '手机连接（局域网直连地址 / 6 位 PIN / 桥接配对码）';
    const settings = $('#btn-settings', pill);
    if (settings) pill.insertBefore(btn, settings);
    else pill.appendChild(btn);
    btn.addEventListener('click', () => openConnectModal());
  }

  // --------------------------------------------------------------- 手机端顶栏「⋯ 更多」收低频入口
  function openMoreSheet() {
    closeAllMobileSheets();
    const items = [
      { target: '#btn-favorite-selected', ico: '★', name: '复制到收藏夹', sub: '复制到收藏夹（原照片保留）' },
      { target: '#btn-mobile-connect', ico: '🔗', name: '手机连接', sub: '局域网直连 / 配对码 / P2P' },
      { target: '#btn-settings', ico: '⚙', name: '设置', sub: '图库路径 / 扫描 / 减少动效' },
    ];
    const overlay = document.createElement('div');
    overlay.id = 'mobile-more-sheet';
    overlay.className = 'mobile-sheet-overlay';
    overlay.innerHTML = `
      <div class="mobile-sheet" role="dialog" aria-modal="true" aria-label="更多操作">
        <div class="sheet-handle"></div>
        <h3>更多</h3>
        <p class="sheet-sub">不常用的收藏与设置入口收在这里，顶部主操作保持完整可见。</p>
        <div class="ms-targets" id="more-targets"></div>
        <button type="button" class="ms-cancel" id="more-cancel">取消</button>
      </div>`;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) dismissMobileSheets(); });
    $('#more-cancel', overlay).addEventListener('click', dismissMobileSheets);
    const host = $('#more-targets', overlay);
    items.forEach((it) => {
      const src = document.querySelector(it.target);
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'ms-option ms-target';
      btn.dataset.kind = 'more';
      btn.dataset.target = it.target;
      btn.disabled = !!(src && src.disabled);
      btn.innerHTML = `<span class="ms-ico" aria-hidden="true">${esc(it.ico)}</span>`
        + `<span class="ms-text">${esc(it.name)}<small>${esc(it.sub)}</small></span>`
        + `<span class="ms-arrow" aria-hidden="true">›</span>`;
      btn.addEventListener('click', () => {
        closeAllMobileSheets();
        if (!src) { mobileToast('当前页面没有这个入口', 'error'); return; }
        try { src.click(); } catch (_) {}
      });
      host.appendChild(btn);
    });
  }

  function ensureMobileMoreEntry() {
    if (document.getElementById('btn-mobile-more')) return;
    const pill = document.querySelector('.actions-pill');
    if (!pill) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'btn-mobile-more';
    btn.className = 'pill-btn mobile-more-btn';
    btn.textContent = '⋯';
    btn.title = '更多：复制到收藏夹 / 手机连接 / 设置';
    btn.setAttribute('aria-label', '更多操作');
    pill.appendChild(btn);
    btn.addEventListener('click', openMoreSheet);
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
        const code = pairCodeNormalize(codeInput.value || '');
        const pin = String(p2pPinInput ? p2pPinInput.value : '').replace(/\D/g, '').slice(0, 6);
        const setP2P = (text, cls) => {
          if (!p2pStatusEl) return;
          p2pStatusEl.textContent = text;
          p2pStatusEl.classList.remove('is-error', 'is-ok');
          if (cls) p2pStatusEl.classList.add(cls);
        };
        if (!window.P2PClient) { setP2P('当前页面没有加载 WebRTC 客户端脚本', 'is-error'); return; }
        if (!bridge || !code) { setP2P('请先填写桥接服务地址和配对码', 'is-error'); return; }
        if (pin.length !== 6) { setP2P('请输入 6 位数字 PIN', 'is-error'); return; }
        p2pSubmitBtn.disabled = true;
        setP2P('正在通过搭桥服务器交换 SDP/ICE，建立 WebRTC P2P 只读通道…');
        try {
          const inst = window.P2PClient.create({
            bridgeUrl: bridge, code, pin, forceP2P: true, allowDirect: false,
            readonly: true, mediaProxy: false, setCurrent: false,
          });
          const res = await inst.connect({ pin });
          if (!res || res.mode !== 'p2p') throw new Error('未能建立 P2P 通道');
          const beaconMode = !!(window.PSBeaconBridge && window.PSBeaconBridge.isBeaconUrl(bridge));
          let appStatus = 0;
          if (!beaconMode) {
            try {
              const head = await nativeFetch(`${bridge}/app`, { cache: 'no-store', credentials: 'omit' });
              appStatus = head.status;
            } catch (_) { appStatus = 0; }
          }
          if (window.P2PClient && window.P2PClient.storePin) {
            window.P2PClient.storePin(bridge, code, pin);
          }
          const localIndex = './index.html';
          if (beaconMode || appStatus === 200) {
            setP2P('已通过 WebRTC P2P 连通，正在打开图库…', 'is-ok');
            // PIN 放 URL fragment：不会随 HTTP 请求/Referer 上送服务端，落地页面读取后立即清除
            const baseUrl = beaconMode ? localIndex
              : `${bridge}/app`;
            window.location.href = `${baseUrl}?mobile=1&readonly=1&p2p=1&bridge=${encodeURIComponent(bridge)}`
              + `&code=${encodeURIComponent(code)}#pin=${encodeURIComponent(pin)}`;
            return;
          }
          setP2P('已通过 WebRTC P2P 连通（只读）。当前桥接服务未部署网页资源，请使用手机 App 或切回同一 Wi-Fi 直连。', 'is-ok');
          try { inst.close(); } catch (_) {}
        } catch (err) {
          const msg = (err && err.authFailed)
            ? (err.message || 'PIN 不正确')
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
      bridgeInput.value = saved || DEFAULT_BEACON_URL;
    }
    const queryBridge = query.get('bridge');
    if (queryBridge) bridgeInput.value = queryBridge.replace(/\/+$/, '');
    const queryCode = query.get('code');
    if (queryCode) codeInput.value = pairCodeFormat(pairCodeNormalize(queryCode));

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
      const code = pairCodeNormalize(codeInput.value || '');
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
        const res = await mobileBridgeFetch(bridge,
          `/bridge/resolve?code=${encodeURIComponent(code)}`, {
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
      showP2P('局域网 / IPv6 直连不可达：请输入电脑端显示的 6 位 PIN，通过 WebRTC P2P 只读接入。');
      busy = false;
      submitBtn.disabled = false;
    }

    submitBtn.addEventListener('click', resolveAndConnect);
    codeInput.addEventListener('input', () => {
      // 长配对码分块输入：只保留 A-Z0-9 并转大写，展示时按 5 位一组回填（不阻塞输入）
      const raw = pairCodeNormalize(codeInput.value || '');
      if (codeInput.value !== raw && codeInput.value !== pairCodeFormat(raw)) {
        codeInput.value = raw.slice(0, 32);
      }
    });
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

  // ===========================================================================
  // Item 115/116：手机端顶部双页签（📱 手机相册 | ☁️ 云端相册）+ 本地相册浏览/备份 +
  // 云端相册离线扫码引导 + 目标图库直投导入 + 扫码配对结果落地
  // ===========================================================================
  const DEFAULT_BEACON_URL = 'https://ntfy.sh/photosorter-v1';
  let mobileTab = 'phone';
  let phoneAlbums = [];
  let phoneAlbumFilter = '';
  let phoneItems = [];
  let phoneSelected = new Set();
  let phoneThumbCache = new Map();
  let phoneLoading = false;
  let phoneLoadedOnce = false;
  let pendingImportTarget = '';
  let mobileCloudGuideEl = null;

  function mobileBridgeFetch(bridge, pathWithQuery, opts) {
    if (window.PSBeaconBridge && window.PSBeaconBridge.isBeaconUrl(bridge)) {
      return window.PSBeaconBridge.fetch(bridge, pathWithQuery, opts);
    }
    return nativeFetch(String(bridge || '').replace(/\/+$/, '') + pathWithQuery, opts);
  }

  function storePairingPref(key, value) {
    const v = String(value == null ? '' : value);
    try {
      if (window.PhotoSorterAndroid && typeof window.PhotoSorterAndroid.setPref === 'function') {
        window.PhotoSorterAndroid.setPref(key, v);
      }
    } catch (_) {}
    try {
      if (v) localStorage.setItem(key, v); else localStorage.removeItem(key);
    } catch (_) {}
  }

  function parseQrScanArg(rawArg) {
    let raw = rawArg;
    const data = backupParseJson(raw);
    if (data && typeof data === 'object') {
      if (data.ok === false) return { ok: false, error: String(data.error || data.message || '扫码已取消') };
      if (typeof data.text === 'string') raw = data.text;
      else if (typeof data.raw === 'string') raw = data.raw;
      else if (typeof data.result === 'string') raw = data.result;
    }
    return { ok: true, text: String(raw == null ? '' : raw) };
  }

  function applyScannedPairing(rawArg) {
    const parsed = parseQrScanArg(rawArg);
    if (!parsed.ok) {
      if (parsed.error && !/取消|cancel/i.test(parsed.error)) mobileToast('扫码失败：' + parsed.error, 'error');
      return false;
    }
    const text = parsed.text.trim();
    if (!text) return false;
    const info = (window.PSBeaconBridge && typeof window.PSBeaconBridge.parsePairingPayload === 'function')
      ? window.PSBeaconBridge.parsePairingPayload(text)
      : { code: '', bridge: '', lan: '', pin: '' };
    let code = String(info.code || '');
    if (!code) {
      // 兜底：直接扫到类似 ABCDE-FGHIJ-... 的 20 位配对码文本
      const m = text.toUpperCase().match(/\b([A-Z0-9]{20}|[A-Z0-9]{5}(?:-[A-Z0-9]{5}){3})\b/);
      if (m) code = pairCodeNormalize(m[1]);
    }
    if (!code) {
      mobileToast('二维码里没有配对码，请扫描电脑端「手机连接」里的配对二维码', 'error');
      return false;
    }
    const bridge = String(info.bridge || '').trim() || getEffectiveBridgeDefault();
    const pin = String(info.pin || '').replace(/\D/g, '').slice(0, 6);
    storePairingPref('ps_apk_bridge_url', bridge);
    storePairingPref('ps_apk_code', code);
    storePairingPref('ps_bridge_url', bridge);
    if (pin) {
      storePairingPref('ps_p2p_pin:' + code, pin);
      try { sessionStorage.setItem('ps_p2p_pin:' + code, pin); } catch (_) {}
    }
    const qs = new URLSearchParams();
    qs.set('mobile', '1');
    qs.set('readonly', '1');
    qs.set('bridge', bridge);
    qs.set('code', code);
    const onEntry = /entry\.html$/i.test(String(location.pathname || ''));
    if (pin) {
      try { sessionStorage.removeItem('ps_apk_autoconnect_off'); } catch (_) {}
      const target = (onEntry ? 'index.html?' : location.pathname.split('/').pop() + '?') + qs.toString();
      mobileToast('已识别二维码，正在连接电脑…', 'ok');
      setTimeout(() => { window.location.href = target; }, 120);
      return true;
    }
    // 二维码没带 PIN（或其他来源只含 code/bridge）：保留配对信息并引导输入 6 位 PIN
    mobileToast('已识别配对码，请输入 6 位 PIN 完成连接', '');
    if (onEntry) {
      const bi = document.getElementById('bridge-url');
      const ci = document.getElementById('pair-code');
      const pi = document.getElementById('pin-code');
      if (bi) bi.value = bridge;
      if (ci) ci.value = code;
      if (pi) { try { pi.focus(); } catch (_) {} }
      if (typeof window.__psEntryApplyScan === 'function') window.__psEntryApplyScan(bridge, code, pin);
    } else {
      setTimeout(() => {
        window.location.href = 'entry.html?manual=1&bridge=' + encodeURIComponent(bridge)
          + '&code=' + encodeURIComponent(code);
      }, 120);
    }
    return true;
  }

  function getEffectiveBridgeDefault() {
    try {
      if (window.PSBeaconBridge && window.PSBeaconBridge.DEFAULT_URL) return window.PSBeaconBridge.DEFAULT_URL;
    } catch (_) {}
    return DEFAULT_BEACON_URL;
  }

  // --------------------------------------------------------------- 顶部双页签
  function ensureMobileMainTabs() {
    if (isConnectPage || !document.body) return null;
    let tabs = document.getElementById('mobile-main-tabs');
    if (tabs) return tabs;
    tabs = document.createElement('div');
    tabs.id = 'mobile-main-tabs';
    tabs.className = 'mobile-main-tabs hidden';
    tabs.setAttribute('role', 'tablist');
    tabs.setAttribute('aria-label', '手机端页面切换');
    tabs.innerHTML = `
      <button type="button" id="mobile-tab-phone" class="mobile-main-tab is-active" data-mobile-tab="phone" role="tab" aria-selected="true">📱 手机相册</button>
      <button type="button" id="mobile-tab-cloud" class="mobile-main-tab" data-mobile-tab="cloud" role="tab" aria-selected="false">☁️ 云端相册</button>`;
    document.body.insertBefore(tabs, document.body.firstChild);
    tabs.addEventListener('click', (e) => {
      const btn = e.target instanceof Element ? e.target.closest('[data-mobile-tab]') : null;
      if (!btn) return;
      setMobileTab(btn.dataset.mobileTab);
    });
    return tabs;
  }

  function ensurePhonePanel() {
    if (isConnectPage || !document.body) return null;
    let panel = document.getElementById('mobile-phone-panel');
    if (panel) return panel;
    panel = document.createElement('section');
    panel.id = 'mobile-phone-panel';
    panel.className = 'mobile-phone-panel hidden';
    panel.setAttribute('aria-label', '手机相册');
    panel.innerHTML = `
      <div class="phone-head">
        <div class="view-titles">
          <h2>📱 手机相册</h2>
          <p id="phone-sub">浏览手机本地照片/视频 · 选图或一键备份到电脑「未分类」</p>
        </div>
        <button type="button" class="btn ghost small" id="phone-refresh-btn">刷新</button>
      </div>
      <div class="phone-conn-banner" id="phone-conn-banner" data-tone="offline">
        <span class="conn-dot" aria-hidden="true"></span>
        <span class="phone-conn-text" id="phone-conn-text">离线 · 连上电脑后可备份到「未分类」</span>
        <button type="button" class="btn ghost small" id="phone-conn-action">连接电脑</button>
      </div>
      <div class="phone-actions">
        <button type="button" class="btn primary" id="phone-backup-all">⚡ 一键备份全部照片</button>
        <button type="button" class="btn ghost" id="phone-pick-btn">📷 选择照片备份</button>
      </div>
      <div class="phone-progress hidden" id="phone-progress">
        <div class="feed-bar"><i id="phone-bar-fill"></i></div>
        <span id="phone-status-line">准备中…</span>
      </div>
      <div class="phone-result hidden" id="phone-result"></div>
      <div class="phone-albums" id="phone-albums"></div>
      <div class="phone-grid" id="phone-grid"></div>
      <div class="phone-empty hidden" id="phone-empty"></div>
      <div class="phone-selection-bar hidden" id="phone-selection-bar">
        <span id="phone-sel-count">已选 0 张</span>
        <div class="phone-selection-actions">
          <button type="button" class="btn ghost small" id="phone-sel-all">全选当前</button>
          <button type="button" class="btn ghost small" id="phone-sel-clear">清空</button>
          <button type="button" class="btn primary small" id="phone-sel-backup">备份选中到「未分类」</button>
        </div>
      </div>
      <input type="file" id="phone-file-input" accept="image/*,video/*" multiple hidden>`;
    document.body.appendChild(panel);
    $('#phone-refresh-btn', panel).addEventListener('click', () => phoneRefreshView(true));
    $('#phone-conn-action', panel).addEventListener('click', () => {
      const st = getConnectionStatus();
      if (st.tone === 'ok') openConnSheet(); else openConnSheet();
    });
    $('#phone-backup-all', panel).addEventListener('click', () => phoneBackupAll());
    const pickBtn = $('#phone-pick-btn', panel);
    const fileInput = $('#phone-file-input', panel);
    pickBtn.addEventListener('click', () => phonePickAndBackup());
    fileInput.addEventListener('change', async (e) => {
      const files = Array.from(e.target.files || []);
      e.target.value = '';
      if (!files.length) return;
      await phoneRunBackup(files.map((f) => ({ name: f.name, size: f.size, file: f, album: '' })), '已选照片');
    });
    $('#phone-sel-all', panel).addEventListener('click', () => {
      phoneItems.forEach((it) => phoneSelected.add(it.uri || it.name));
      renderPhoneGrid();
    });
    $('#phone-sel-clear', panel).addEventListener('click', () => {
      phoneSelected.clear();
      renderPhoneGrid();
    });
    $('#phone-sel-backup', panel).addEventListener('click', () => {
      const chosen = phoneItems.filter((it) => phoneSelected.has(it.uri || it.name));
      if (!chosen.length) { mobileToast('请先点选要备份的照片', ''); return; }
      phoneRunBackup(chosen, `已选 ${chosen.length} 张`);
    });
    return panel;
  }

  function ensureCloudGuide() {
    if (isConnectPage || !document.body) return null;
    if (mobileCloudGuideEl && mobileCloudGuideEl.isConnected) return mobileCloudGuideEl;
    const el = document.createElement('section');
    el.id = 'mobile-cloud-guide';
    el.className = 'mobile-cloud-guide hidden';
    el.innerHTML = `
      <div class="cloud-guide-card">
        <div class="cloud-guide-ico" aria-hidden="true">☁️</div>
        <h2>☁️ 云端相册</h2>
        <p id="cloud-guide-text">还没连接电脑。点下面按钮扫描电脑端二维码，或用手机连接输入配对码与 6 位 PIN。</p>
        <button type="button" class="btn primary big" id="cloud-guide-scan">📷 扫码连接电脑</button>
        <button type="button" class="btn ghost big" id="cloud-guide-manual">📱 手机连接 / 输入配对码</button>
        <p class="tiny">默认内置公共免费信标 https://ntfy.sh/photosorter-v1（零配置可用，不中转照片）；可随时填写自建信标地址。</p>
      </div>`;
    document.body.appendChild(el);
    mobileCloudGuideEl = el;
    $('#cloud-guide-scan', el).addEventListener('click', () => scanSwitchComputer());
    $('#cloud-guide-manual', el).addEventListener('click', () => openConnectModal());
    return el;
  }

  function updateCloudTabState() {
    if (isConnectPage || !mobileOn || !document.body) return;
    const body = document.body;
    body.classList.toggle('mobile-tab-phone', mobileTab === 'phone');
    body.classList.toggle('mobile-tab-cloud', mobileTab === 'cloud');
    const tabs = ensureMobileMainTabs();
    if (tabs) {
      tabs.classList.remove('hidden');
      $$('[data-mobile-tab]', tabs).forEach((btn) => {
        const on = btn.dataset.mobileTab === mobileTab;
        btn.classList.toggle('is-active', on);
        btn.setAttribute('aria-selected', on ? 'true' : 'false');
      });
    }
    const panel = ensurePhonePanel();
    if (panel) panel.classList.toggle('hidden', mobileTab !== 'phone');
    const ps = window.photoSorter;
    const st = getConnectionStatus();
    const connected = !!(ps && ps.state && ps.state.root) && st.tone === 'ok' && !connManualOffline;
    const guide = ensureCloudGuide();
    const offlineCloud = mobileTab === 'cloud' && !connected;
    body.classList.toggle('mobile-cloud-offline', offlineCloud);
    if (guide) {
      guide.classList.toggle('hidden', !offlineCloud);
      const txt = $('#cloud-guide-text', guide);
      if (txt && offlineCloud) {
        txt.textContent = (ps && ps.state && ps.state.root && st.tone !== 'ok')
          ? '与电脑的连接已断开：点下面按钮扫码重连，或重新输入配对码与 6 位 PIN。'
          : '还没连接电脑。点下面按钮扫描电脑端二维码，或用手机连接输入配对码与 6 位 PIN。';
      }
    }
    phoneUpdateConnBanner();
  }

  function setMobileTab(tab, opts = {}) {
    if (isConnectPage || !mobileOn) return;
    const next = tab === 'cloud' ? 'cloud' : 'phone';
    if (!opts.force && next === mobileTab) { updateCloudTabState(); return; }
    mobileTab = next;
    if (mobileTab === 'phone') {
      closeAllMobileSheets();
      updateCloudTabState();
      phoneRefreshView(false);
    } else {
      updateCloudTabState();
    }
  }

  // --------------------------------------------------------------- 手机相册本地浏览
  function phoneUpdateConnBanner() {
    const banner = document.getElementById('phone-conn-banner');
    if (!banner) return;
    const st = getConnectionStatus();
    const online = st.tone === 'ok';
    banner.dataset.tone = online ? 'ok' : 'offline';
    const txt = document.getElementById('phone-conn-text');
    if (txt) {
      txt.textContent = online
        ? '已连接电脑 · 一键备份/选图都会上传到云端「未分类」（SHA-256 严格去重）'
        : '离线 · 连上电脑后可备份到云端「未分类」';
    }
    const btn = document.getElementById('phone-conn-action');
    if (btn) btn.textContent = online ? '连接状态' : '连接电脑';
  }

  function phoneEmpty(el, text) {
    const host = el || document.getElementById('phone-empty');
    if (!host) return;
    host.classList.remove('hidden');
    host.innerHTML = text;
  }

  function phoneSetResult(html) {
    const box = document.getElementById('phone-result');
    if (!box) return;
    box.classList.remove('hidden');
    box.innerHTML = html;
  }

  function phoneSetProgress(done, total, name) {
    const wrap = document.getElementById('phone-progress');
    if (!wrap) return;
    wrap.classList.remove('hidden');
    const pct = total ? Math.round((done / total) * 100) : 0;
    const fill = document.getElementById('phone-bar-fill');
    if (fill) fill.style.width = pct + '%';
    const line = document.getElementById('phone-status-line');
    if (line) line.textContent = total ? `正在上传 ${done}/${total}${name ? '：' + name : ''}（${pct}%）` : (name || '准备中…');
  }

  async function phoneLoadGalleryItems(filter) {
    const bridge = backupBridge();
    if (!bridge) return [];
    const albums = phoneAlbums;
    const ids = filter
      ? [filter.bucketId || filter.name].filter(Boolean)
      : albums.map((a) => a.bucketId || a.name).filter(Boolean);
    let raw = null;
    try {
      if (typeof bridge.listMediaForGallery === 'function') {
        raw = await Promise.resolve(bridge.listMediaForGallery(JSON.stringify(ids), 400));
      } else if (typeof bridge.scanAlbumItems === 'function') {
        raw = await Promise.resolve(bridge.scanAlbumItems(JSON.stringify(ids)));
      } else if (typeof bridge.listAlbumMedia === 'function' && filter) {
        raw = await Promise.resolve(bridge.listAlbumMedia(filter.name));
      }
    } catch (_) { raw = null; }
    return normalizeBackupEntries(raw);
  }

  function phoneThumbFor(uri, img) {
    if (!uri || !img) return;
    if (phoneThumbCache.has(uri)) {
      const v = phoneThumbCache.get(uri);
      if (v) img.src = v; else img.classList.add('no-thumb');
      return;
    }
    const bridge = backupBridge();
    if (bridge && typeof bridge.getThumbnailDataUrl === 'function') {
      const key = uri;
      phoneThumbCache.set(key, '');
      Promise.resolve().then(() => bridge.getThumbnailDataUrl(uri, 200)).then((raw) => {
        const val = String(raw || '');
        phoneThumbCache.set(key, val);
        if (val) {
          document.querySelectorAll('.phone-photo-card').forEach((card) => {
            if (card.dataset.uri === uri) {
              const im = card.querySelector('img');
              if (im) { im.src = val; im.classList.remove('no-thumb'); }
            }
          });
        }
      }).catch(() => {});
    }
  }

  function renderPhoneAlbums() {
    const host = document.getElementById('phone-albums');
    if (!host) return;
    host.innerHTML = '';
    if (!phoneAlbums.length) return;
    const total = phoneAlbums.reduce((n, a) => n + (Number(a.count) || 0), 0);
    const allBtn = document.createElement('button');
    allBtn.type = 'button';
    allBtn.className = 'phone-album-chip' + (!phoneAlbumFilter ? ' is-active' : '');
    allBtn.dataset.album = '';
    allBtn.innerHTML = `<b>全部照片</b><span>${total} 张</span>`;
    allBtn.addEventListener('click', () => { phoneAlbumFilter = ''; phoneReloadItems(); });
    host.appendChild(allBtn);
    phoneAlbums.forEach((album) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'phone-album-chip' + (phoneAlbumFilter && phoneAlbumFilter.name === album.name ? ' is-active' : '');
      btn.dataset.album = album.name;
      btn.innerHTML = `<b>${esc(album.name)}</b><span>${Number(album.count) || 0} 张</span>`;
      btn.addEventListener('click', () => { phoneAlbumFilter = album; phoneReloadItems(); });
      host.appendChild(btn);
    });
  }

  function renderPhoneGrid() {
    const host = document.getElementById('phone-grid');
    const empty = document.getElementById('phone-empty');
    const selBar = document.getElementById('phone-selection-bar');
    if (!host) return;
    host.innerHTML = '';
    if (empty) empty.classList.add('hidden');
    if (!phoneItems.length) {
      if (selBar) selBar.classList.add('hidden');
      return;
    }
    phoneItems.slice(0, 300).forEach((it) => {
      const key = it.uri || it.name;
      const card = document.createElement('button');
      card.type = 'button';
      card.className = 'phone-photo-card' + (phoneSelected.has(key) ? ' is-selected' : '');
      card.dataset.uri = it.uri || '';
      card.dataset.name = it.name || '';
      const img = document.createElement('img');
      img.alt = it.name || '';
      img.loading = 'lazy';
      img.className = 'no-thumb';
      card.appendChild(img);
      const badge = document.createElement('span');
      badge.className = 'phone-pick-mark';
      badge.textContent = phoneSelected.has(key) ? '✓' : '';
      card.appendChild(badge);
      const name = document.createElement('span');
      name.className = 'phone-photo-name';
      name.textContent = it.name || '';
      card.appendChild(name);
      phoneThumbFor(it.uri, img);
      card.addEventListener('click', () => {
        if (phoneSelected.has(key)) phoneSelected.delete(key); else phoneSelected.add(key);
        card.classList.toggle('is-selected', phoneSelected.has(key));
        badge.textContent = phoneSelected.has(key) ? '✓' : '';
        updatePhoneSelectionBar();
      });
      host.appendChild(card);
    });
    updatePhoneSelectionBar();
  }

  function updatePhoneSelectionBar() {
    const bar = document.getElementById('phone-selection-bar');
    const count = document.getElementById('phone-sel-count');
    if (!bar) return;
    const n = phoneSelected.size;
    bar.classList.toggle('hidden', n === 0);
    if (count) count.textContent = `已选 ${n} 张`;
  }

  async function phoneReloadItems(force = false) {
    const panel = ensurePhonePanel();
    if (!panel) return;
    if (phoneLoading && !force) return;
    phoneLoading = true;
    const empty = document.getElementById('phone-empty');
    if (empty) { empty.classList.add('hidden'); }
    try {
      phoneItems = await phoneLoadGalleryItems(phoneAlbumFilter);
      phoneSelected = new Set(Array.from(phoneSelected).filter((k) => phoneItems.some((it) => (it.uri || it.name) === k)));
      renderPhoneGrid();
      if (!phoneItems.length && empty) {
        phoneEmpty(empty, '<h3>这个相册里没有照片或视频</h3><p>换个相册，或点「选择照片备份」从系统选择器挑图。</p>');
      }
    } catch (e) {
      if (empty) phoneEmpty(empty, `<h3>读取手机相册失败</h3><p>${esc((e && e.message) || e)}</p>`);
    } finally { phoneLoading = false; }
  }

  async function phoneRefreshView(force = false) {
    if (!mobileOn || mobileTab !== 'phone') return;
    const panel = ensurePhonePanel();
    if (!panel) return;
    phoneUpdateConnBanner();
    const bridge = backupBridge();
    const empty = document.getElementById('phone-empty');
    if (!bridge || typeof bridge.listMediaAlbums !== 'function') {
      if (document.getElementById('phone-albums')) document.getElementById('phone-albums').innerHTML = '';
      if (document.getElementById('phone-grid')) document.getElementById('phone-grid').innerHTML = '';
      phoneEmpty(empty, '<h3>📱 手机相册</h3><p>当前网页环境不能直接读取手机相册；在安卓 App 内会自动展示本地相册。可点「📷 选择照片备份」选择照片/视频上传到电脑「未分类」。</p>');
      return;
    }
    if (phoneLoadedOnce && !force) { renderPhoneAlbums(); renderPhoneGrid(); return; }
    if (phoneLoading) return;
    phoneLoading = true;
    try {
      const raw = await Promise.resolve(bridge.listMediaAlbums());
      const parsed = backupParseJson(raw);
      if (parsed && parsed.ok === false) {
        phoneEmpty(empty, `<h3>需要相册读取权限</h3><p>${esc(parsed.error || parsed.message || '请授权后重试')}</p>`);
        return;
      }
      phoneAlbums = normalizeBackupAlbums(raw) || [];
      phoneLoadedOnce = true;
      renderPhoneAlbums();
      await phoneReloadItems(true);
    } catch (e) {
      phoneEmpty(empty, `<h3>读取手机相册失败</h3><p>${esc((e && e.message) || e)}</p>`);
    } finally { phoneLoading = false; }
  }

  function phonePickAndBackup() {
    const bridge = backupBridge();
    if (bridge && typeof bridge.pickMediaFiles === 'function') {
      pendingImportTarget = '';
      if (backupPickPending) { mobileToast('请先在系统选择器中选择照片或视频', ''); return; }
      backupPickPending = true;
      installBackupPickBridge();
      Promise.resolve(bridge.pickMediaFiles()).then((raw) => {
        const started = backupParseJson(raw);
        if (started && started.ok === false) {
          backupPickPending = false;
          mobileToast('打开系统选择器失败：' + (started.error || started.message || '未知错误'), 'error');
          return;
        }
        const syncEntries = normalizeBackupEntries(started);
        if (syncEntries.length) { backupPickPending = false; phoneRunBackup(syncEntries, '已选照片'); }
      }).catch((e) => {
        backupPickPending = false;
        mobileToast('打开系统选择器失败：' + ((e && e.message) || e), 'error');
      });
      return;
    }
    const input = document.getElementById('phone-file-input');
    if (input) { try { input.click(); } catch (_) {} }
  }

  async function phoneRunBackup(entries, label) {
    const list = Array.from(entries || []);
    if (!list.length) { mobileToast('没有选择要备份的照片或视频', ''); return null; }
    const box = document.getElementById('phone-result');
    if (box) box.classList.add('hidden');
    phoneSetProgress(0, list.length, '准备备份…');
    let res = null;
    try {
      res = await backupRunUpload(list);
    } catch (e) {
      const msg = (e && e.message) || String(e);
      phoneSetResult(`<b>备份失败：${esc(msg)}</b>`);
      mobileToast('备份失败：' + msg, 'error');
      return null;
    }
    const summary = res
      ? `已跳过 ${res.skipped || 0} 张重复 · 新上传 ${res.uploaded || 0} 张` + (res.failed ? ` · 失败 ${res.failed} 张` : '')
      : '备份结束';
    phoneSetResult(`<b>${esc(label || '手机相册')}：${esc(summary)}</b><br><span class="muted">已落盘到云端「未分类」（SHA-256 严格去重与元数据入账）</span>`);
    phoneSelected.clear();
    renderPhoneGrid();
    return res;
  }

  async function phoneBackupAll() {
    const bridge = backupBridge();
    if (!bridge) {
      mobileToast('当前环境不能直接读取手机相册，请用「选择照片备份」', '');
      return null;
    }
    let allItems = [];
    try {
      if (typeof bridge.listMediaForGallery === 'function') {
        const ids = (phoneAlbums || []).map((a) => a.bucketId || a.name).filter(Boolean);
        const raw = await Promise.resolve(bridge.listMediaForGallery(JSON.stringify(ids), 0));
        allItems = normalizeBackupEntries(raw);
      }
      if (!allItems.length && typeof bridge.scanAlbumItems === 'function') {
        const ids = (phoneAlbums || []).map((a) => a.bucketId || a.name).filter(Boolean);
        const raw = await Promise.resolve(bridge.scanAlbumItems(JSON.stringify(ids)));
        allItems = normalizeBackupEntries(raw);
      }
    } catch (e) {
      mobileToast('读取手机相册失败：' + ((e && e.message) || e), 'error');
      return null;
    }
    if (!allItems.length) {
      // 没有相册列表时退回到当前网格里已加载的照片
      allItems = phoneItems.slice();
    }
    if (!allItems.length) { mobileToast('手机相册里没有可备份的照片或视频', ''); return null; }
    return phoneRunBackup(allItems, `一键备份全部（${allItems.length} 张）`);
  }

  // --------------------------------------------------------------- 云端相册目标图库直投「📥 导入照片」
  async function importFilesToTarget(files, targetRel, sourceLabel) {
    const list = Array.from(files || []);
    if (!list.length) return { added: 0, dup: 0, failed: 0 };
    let added = 0; let dup = 0; let failed = 0;
    for (let i = 0; i < list.length; i += 1) {
      const f = list[i];
      phoneSetProgress(i + 1, list.length, f.name || '');
      try {
        const qs = new URLSearchParams({
          name: f.name || ('photo-' + Date.now()),
          target: targetRel,
          source: sourceLabel || ('手机导入 · ' + targetRel),
          mtime: String(f.lastModified || Date.now()),
          refresh: '0',
        });
        const res = await window.fetch('/api/feed/upload?' + qs.toString(), {
          method: 'POST',
          headers: { 'X-PhotoSorter': '1' },
          body: f,
          cache: 'no-store',
        });
        let data = null;
        try { data = await res.json(); } catch (_) { data = null; }
        if (!res.ok || (data && data.ok === false)) throw new Error((data && data.error) || ('HTTP ' + res.status));
        if (data && data.duplicate) dup += 1; else added += 1;
      } catch (e) {
        failed += 1;
      }
    }
    try {
      await apiJson('POST', '/api/refresh', {});
      const ps = window.photoSorter;
      if (ps && typeof ps.refresh === 'function') await ps.refresh();
      if (ps && typeof ps.refreshView === 'function') await ps.refreshView();
    } catch (_) {}
    const summary = `已导入「${targetRel}」：新增 ${added} 张` + (dup ? `，重复跳过 ${dup} 张` : '') + (failed ? `，失败 ${failed} 张` : '');
    phoneSetResult(`<b>${esc(summary)}</b>`);
    mobileToast(summary, failed ? 'error' : 'ok');
    return { added, dup, failed };
  }

  async function importNativeEntriesToTarget(entries, targetRel) {
    const list = Array.from(entries || []);
    if (!list.length) return;
    const bridge = backupBridge();
    let added = 0; let dup = 0; let failed = 0;
    for (let i = 0; i < list.length; i += 1) {
      const entry = list[i];
      phoneSetProgress(i + 1, list.length, entry.name || '');
      try {
        if (entry.uri && bridge && typeof bridge.uploadMediaItem === 'function') {
          const target = backupNativeUploadTarget();
          if (!target || !target.url) throw new Error('未连接电脑，无法导入');
          const base = String(target.url).replace(/\/api\/backup\/upload$/, '');
          const qs = new URLSearchParams({
            name: entry.name || ('photo-' + Date.now()),
            target: targetRel,
            source: '手机导入 · ' + targetRel,
            mtime: String(entry.mtime || Date.now()),
            refresh: '0',
          });
          const headers = Object.assign({}, target.headers || {});
          if (!headers['X-PhotoSorter']) headers['X-PhotoSorter'] = '1';
          const raw = await Promise.resolve(bridge.uploadMediaItem(entry.uri, base + '/api/feed/upload?' + qs.toString(), JSON.stringify(headers)));
          const data = backupParseJson(raw);
          const status = Number(data && (data.http_status !== undefined ? data.http_status : data.status)) || 0;
          if (!data || data.ok === false || (status && (status < 200 || status >= 300))) {
            throw new Error((data && (data.error || data.message)) || ('上传失败（HTTP ' + status + '）'));
          }
          if (data.duplicate || data.skipped) dup += 1; else added += 1;
        } else if (entry.file) {
          const r = await importFilesToTarget([entry.file], targetRel, '手机导入 · ' + targetRel);
          added += r.added; dup += r.dup; failed += r.failed;
        } else if (entry.base64) {
          const bytes = backupBase64ToBytes(entry.base64);
          const blob = new Blob([bytes], { type: entry.mime || 'application/octet-stream' });
          const file = new File([blob], entry.name || 'photo.jpg', { type: entry.mime || 'image/jpeg' });
          const r = await importFilesToTarget([file], targetRel, '手机导入 · ' + targetRel);
          added += r.added; dup += r.dup; failed += r.failed;
        }
      } catch (e) {
        failed += 1;
      }
    }
    try {
      await apiJson('POST', '/api/refresh', {});
      const ps = window.photoSorter;
      if (ps && typeof ps.refresh === 'function') await ps.refresh();
      if (ps && typeof ps.refreshView === 'function') await ps.refreshView();
    } catch (_) {}
    const summary = `已导入「${targetRel}」：新增 ${added} 张` + (dup ? `，重复跳过 ${dup} 张` : '') + (failed ? `，失败 ${failed} 张` : '');
    phoneSetResult(`<b>${esc(summary)}</b>`);
    mobileToast(summary, failed ? 'error' : 'ok');
  }

  function mobileImportPhotos(targetRel) {
    const target = String(targetRel || '未分类').trim() || '未分类';
    const bridge = backupBridge();
    if (bridge && typeof bridge.pickMediaFiles === 'function') {
      if (backupPickPending) { mobileToast('请先在系统选择器中选择照片或视频', ''); return; }
      pendingImportTarget = target;
      backupPickPending = true;
      installBackupPickBridge();
      Promise.resolve(bridge.pickMediaFiles()).then((raw) => {
        const started = backupParseJson(raw);
        if (started && started.ok === false) {
          pendingImportTarget = '';
          backupPickPending = false;
          mobileToast('打开系统选择器失败：' + (started.error || started.message || '未知错误'), 'error');
          return;
        }
        const syncEntries = normalizeBackupEntries(started);
        if (syncEntries.length) {
          pendingImportTarget = '';
          backupPickPending = false;
          importNativeEntriesToTarget(syncEntries, target);
        }
      }).catch((e) => {
        pendingImportTarget = '';
        backupPickPending = false;
        mobileToast('打开系统选择器失败：' + ((e && e.message) || e), 'error');
      });
      return;
    }
    // 浏览器兜底：动态 <input type=file multiple>
    let input = document.getElementById('mobile-cloud-import-input');
    if (!input) {
      input = document.createElement('input');
      input.type = 'file';
      input.id = 'mobile-cloud-import-input';
      input.accept = 'image/*,video/*';
      input.multiple = true;
      input.hidden = true;
      input.addEventListener('change', async (e) => {
        const files = Array.from(e.target.files || []);
        e.target.value = '';
        const t = input.dataset.target || '未分类';
        if (files.length) await importFilesToTarget(files, t, '手机导入 · ' + t);
      });
      document.body.appendChild(input);
    }
    input.dataset.target = target;
    try { input.click(); } catch (_) {}
  }

  // --------------------------------------------------------------- 扫码绑定结果回调
  window.__psQrScanned = function onPsQrScanned(rawArg) {
    return applyScannedPairing(rawArg);
  };

  // --------------------------------------------------------------- 启动
  function installAndroidBackHandler() {
    window.__psHandleAndroidBack = function handleAndroidBack() {
      const visible = (sel) => {
        const el = document.querySelector(sel);
        return !!el && !el.classList.contains('hidden') && !el.classList.contains('is-closing');
      };
      const click = (sel) => {
        const el = document.querySelector(sel);
        if (el) { try { el.click(); } catch (_) {} return true; }
        return false;
      };
      const sheetEl = document.querySelector('.mobile-sheet-overlay');
      if (sheetEl) { dismissMobileSheets(); return true; }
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
      if (visible('#hotkey-bind-modal')) return click('#hotkey-bind-cancel');
      if (visible('#mobile-classify-sheet')) { closeMobileSheet(); return true; }
      const ps = window.photoSorter;
      const view = ps && ps.view;
      if (view === 'browse') return click('#browse-back');
      if (view === 'timeline') return click('#vlib-back');
      if (view === 'unclassified') return click('#unclassified-back');
      if (view === 'favorites') return click('#favorites-back');
      if (view === 'vlibrary') return click('#vlib-back');
      if (view === 'trash') return click('#trash-back');
      if (view === 'sort') return click('#sort-back');
      return false;
    };
  }

  // ===========================================================================
  // Item 105 追加：手机极简顶栏 / 连接状态胶囊 / 连接与信令 sheet / 统一设置 sheet
  // ===========================================================================
  let connManualOffline = false;
  let backPillEl = null;

  function connModeLabel(mode, info) {
    if (mode === 'native') return '原生加密直连（AES-256-GCM 端到端）';
    if (mode === 'direct') return info && info.kind === 'ipv6' ? 'IPv6 直连' : '局域网直连';
    if (mode === 'relay') return '中转加速';
    if (mode === 'p2p') return 'P2P 安全直连';
    if (mode === 'android') return 'Android 原生隧道';
    return mode || '未连接';
  }

  function getConnectionStatus() {
    const P = window.P2PClient;
    let readonly = false;
    let inst = null;
    let st = {};
    let info = null;
    try {
      readonly = !!(P && typeof P.isReadonly === 'function' && P.isReadonly());
      inst = (P && P.current) || null;
      st = (P && typeof P.getState === 'function' && P.getState()) || {};
      info = (P && typeof P.connectionInfo === 'function' && P.connectionInfo()) || null;
    } catch (_) {}
    if (readonly || inst) {
      const mode = String((inst && inst.mode) || st.mode || (info && info.kind) || '');
      const infoState = (info && info.state) || '';
      const ok = !!(info && info.mode === 'ok');
      let short = '离线';
      let tone = 'bad';
      if (ok) {
        if (mode === 'relay') { short = '中转'; tone = 'ok'; }
        else { short = '直连'; tone = 'ok'; }
      } else if (infoState === 'auth_needed') { short = '需解锁'; tone = 'warn'; }
      else if (infoState === 'connecting') { short = '连接中'; tone = 'warn'; }
      else if (infoState === 'reconnecting' || infoState === 'retrying') { short = '重连中'; tone = 'warn'; }
      let full = (info && info.text) || (short === '离线' ? '离线' : short);
      if (ok) {
        if (mode === 'native') full = '⚡ 原生加密直连 · 浏览/下载/删除 · 分类/收藏';
        else if (mode === 'direct') full = (info && info.kind === 'ipv6') ? '📶 IPv6 直连 · 浏览/下载/删除 · 分类/收藏' : '📶 局域网直连 · 浏览/下载/删除 · 分类/收藏';
        else if (mode === 'relay') full = '中转加速 · 浏览/下载/删除 · 分类/收藏';
        else full = '🔒 P2P 安全直连 · 浏览/下载/删除 · 分类/收藏';
        if (hostLegacyDetected) full = '浏览/下载/删除 · 电脑端版本较旧（暂不支持分类/收藏）';
      }
      return {
        short, tone, full,
        rawMode: mode || '',
        kind: (info && info.kind) || '',
        mode: connModeLabel(mode, info),
        state: infoState || short,
        readonly: true,
        bridge: (inst && inst.bridgeUrl) || storageGet(BRIDGE_KEY) || '',
        code: (inst && inst.code) || query.get('code') || '',
        directUrl: (inst && inst.directUrl) || '',
        clientId: (inst && inst.clientId) || '',
      };
    }
    const ps = window.photoSorter;
    const online = !!(ps && ps.state);
    if (connManualOffline) {
      return {
        short: '离线', tone: 'bad', full: '已退出连接', mode: '离线', state: 'offline', readonly: false,
        rawMode: 'offline', kind: '',
        bridge: storageGet(BRIDGE_KEY) || '', code: query.get('code') || '', directUrl: '', clientId: '',
      };
    }
    return {
      short: online ? '直连' : '离线',
      tone: online ? 'ok' : 'bad',
      full: online ? '📶 局域网直连 · 浏览/下载/删除 · 分类/收藏' : '离线',
      mode: online ? '局域网直连（本机 / 同网）' : '未连接',
      state: online ? 'direct' : 'offline',
      rawMode: online ? 'direct' : 'offline', kind: 'lan',
      readonly: false,
      bridge: storageGet(BRIDGE_KEY) || '',
      code: query.get('code') || '',
      directUrl: online ? location.origin : '',
      clientId: '',
    };
  }

  function updateConnectionUI() {
    if (isConnectPage) return;
    const st = getConnectionStatus();
    const pill = $('#mobile-conn-pill');
    if (pill) {
      pill.dataset.tone = st.tone;
      const lbl = $('.conn-label', pill);
      if (lbl) lbl.textContent = st.short;
      pill.title = st.full;
      pill.setAttribute('aria-label', '连接状态');
    }
    $$('[data-conn-summary]').forEach((el) => {
      el.textContent = st.full;
    });
    $$('[data-conn-bridge]').forEach((el) => {
      el.textContent = st.bridge
        ? `信令服务器：${st.bridge}`
        : '未配置信令服务器（局域网直连 / 本机），点击可配置桥接地址与配对码';
    });
    const sheet = $('#mobile-conn-sheet');
    if (sheet) {
      const sum = $('.conn-summary', sheet);
      if (sum) {
        sum.dataset.tone = st.tone;
        const b = $('.conn-summary-main b', sum);
        const sp = $('.conn-summary-main span', sum);
        if (b) b.textContent = st.full;
        if (sp) sp.textContent = st.mode || st.short;
      }
    }
    try { backupUpdateHomeEntry(); } catch (_) {}
    try { if (mobileOn) updateCloudTabState(); } catch (_) {}
  }

  function ensureMobileTopbar() {
    if (isConnectPage || !document.body) return;
    const oldMore = document.getElementById('btn-mobile-more');
    if (oldMore) oldMore.remove();
    if ($('#mobile-top-actions')) return;
    const row = $('.topbar-row');
    if (!row) return;
    const wrap = document.createElement('div');
    wrap.id = 'mobile-top-actions';
    wrap.className = 'mobile-top-actions';
    wrap.innerHTML = `
      <button type="button" id="mobile-conn-pill" class="conn-status-pill" aria-label="连接状态" title="连接状态">
        <span class="conn-dot" aria-hidden="true"></span><span class="conn-label">直连</span>
      </button>
      <button type="button" id="btn-mobile-start" class="pill-btn" aria-label="开始分类">开始分类</button>
      <button type="button" id="btn-mobile-settings" class="pill-btn" data-opens-settings="1" aria-label="设置">⚙ 设置</button>`;
    row.appendChild(wrap);
    $('#mobile-conn-pill', wrap).addEventListener('click', openConnSheet);
    $('#btn-mobile-start', wrap).addEventListener('click', () => {
      // 直接调入口（不再中转点击 display:none 的桌面按钮，避免被只读点击守卫/隐藏代理拦掉）
      const ps = window.photoSorter;
      if (ps && typeof ps.startClassify === 'function') {
        Promise.resolve(ps.startClassify()).catch(() => {});
        return;
      }
      const b = $('#btn-start-classify');
      if (b) { try { b.click(); } catch (_) {} }
    });
    $('#btn-mobile-settings', wrap).addEventListener('click', openSettingsSheet);
    updateConnectionUI();
  }

  function openConnSheet() {
    closeAllMobileSheets();
    const st = getConnectionStatus();
    const bridgeText = st.bridge || '未配置（局域网直连 / 本机）';
    const connCode = pairCodeNormalize(st.code || '');
    const overlay = document.createElement('div');
    overlay.id = 'mobile-conn-sheet';
    overlay.className = 'mobile-sheet-overlay';
    overlay.innerHTML = `
      <div class="mobile-sheet conn-sheet" role="dialog" aria-modal="true" aria-label="连接状态">
        <div class="sheet-handle"></div>
        <h3>连接状态与手机连接</h3>
        <div class="conn-summary" data-tone="${esc(st.tone)}">
          <span class="conn-dot" aria-hidden="true"></span>
          <div class="conn-summary-main">
            <b>${esc(st.full)}</b>
            <span>${esc(st.mode || st.short)}</span>
          </div>
        </div>
        <div class="conn-info-card">
          <div class="conn-kv"><span>连接模式</span><b>${esc(st.mode || '未连接')}</b></div>
          <div class="conn-kv"><span>信令 / 桥接服务器</span><b>${esc(bridgeText)}</b></div>
          <div class="conn-kv conn-kv-secret">
            <span>配对码</span>
            <span class="conn-kv-right">
              <b id="conn-sheet-code" class="conn-secret-value"${connCode ? ' data-secret-display="code"' : ''}>${connCode ? esc(pairCodeMask(connCode)) : '—'}</b>
              ${connCode ? '<button type="button" class="secret-toggle conn-secret-toggle" id="conn-sheet-code-toggle" aria-label="显示配对码" aria-pressed="false" title="显示配对码"><span class="secret-toggle-ico" aria-hidden="true">👁</span><span class="secret-toggle-text">显示</span></button>' : ''}
            </span>
          </div>
          <div class="conn-kv"><span>客户端 ID</span><b>${esc(st.clientId || '—')}</b></div>
          <div class="conn-kv"><span>直连地址</span><b>${esc(st.directUrl || location.origin)}</b></div>
        </div>
        ${hostLegacyDetected ? `<p class="conn-legacy-warn" role="alert">${esc(LEGACY_HOST_MSG)}</p>` : ''}
        <p class="conn-action-hint">连接为加密直连通道：可浏览、下载原图/视频、分类（单张/批量）、收藏（复制到收藏夹）、移入回收站、撤回与快捷分类按钮绑定；清空回收站、重命名、投喂图库与设置保存仍需在电脑端操作。全部连接能力已统一收口在「📱 手机连接」：扫码切换电脑、信令服务器、下载手机版、退出连接。</p>
        <div class="conn-actions">
          <button type="button" class="conn-action-btn primary" id="conn-scan-btn" data-conn-scan="1">📷 扫码切换电脑</button>
          <button type="button" class="conn-action-btn" id="conn-config-btn" data-open-connect-modal="1">📱 手机连接 / 信令服务器（配对码 / 5 步向导）</button>
          <button type="button" class="conn-action-btn" id="conn-download-btn" data-open-qr="release">📱 下载手机版 / 扫码安装</button>
          <button type="button" class="conn-action-btn danger" id="conn-disconnect-btn" data-conn-disconnect="1">退出连接</button>
        </div>
        <button type="button" class="ms-cancel" id="conn-close">关闭</button>
      </div>`;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) dismissMobileSheets(); });
    const closeBtn = $('#conn-close', overlay);
    if (closeBtn) closeBtn.addEventListener('click', dismissMobileSheets);
    if (connCode) {
      let codeRevealed = false;
      const codeEl = $('#conn-sheet-code', overlay);
      const codeToggle = $('#conn-sheet-code-toggle', overlay);
      if (codeEl && codeToggle) {
        codeToggle.addEventListener('click', () => {
          codeRevealed = !codeRevealed;
          codeEl.textContent = codeRevealed ? pairCodeFormat(connCode) : pairCodeMask(connCode);
          setSecretToggleButton(codeToggle, codeRevealed, 'code');
        });
      }
    }
  }

  function openSettingsSheet() {
    closeAllMobileSheets();
    const overlay = document.createElement('div');
    overlay.id = 'mobile-settings-sheet';
    overlay.className = 'mobile-sheet-overlay';
    overlay.innerHTML = `
      <div class="mobile-sheet settings-sheet" role="dialog" aria-modal="true" aria-label="设置">
        <div class="sheet-handle"></div>
        <h3>⚙ 设置</h3>
        <button type="button" class="backup-entry-card" id="mobile-backup-entry" data-open-backup="1">
          <span class="backup-entry-ico" aria-hidden="true">📷</span>
          <span class="backup-entry-main">
            <b>手机相册备份</b>
            <span>局域网自动备份 · 手动选图上传</span>
          </span>
          <span class="settings-arrow" aria-hidden="true">›</span>
        </button>
        <div class="settings-groups">
          <section class="settings-group" aria-label="外观与动效">
            <div class="settings-group-title">外观与动效</div>
            <div class="settings-group-card">
              <div class="settings-row settings-row-stack">
                <div class="settings-row-main">
                  <b>主题颜色</b>
                  <span>跟随系统（默认）· 浅色 · 深色黑色界面</span>
                </div>
                <div class="ps-segmented" role="radiogroup" aria-label="主题颜色">
                  <button type="button" data-theme-mode="auto">跟随系统</button>
                  <button type="button" data-theme-mode="light">浅色</button>
                  <button type="button" data-theme-mode="dark">深色</button>
                </div>
              </div>
              <div class="settings-row settings-toggle-row">
                <div class="settings-row-main settings-toggle-text">
                  <b>减少动效</b>
                  <span>开启后减少玻璃模糊、阴影、飞入与缩放动效（低配机型更流畅）；功能完整，可随时切换。</span>
                </div>
                <label class="ps-switch" title="减少动效">
                  <input type="checkbox" id="mobile-motion-toggle" data-motion-toggle role="switch" aria-label="减少动效">
                  <span class="ps-switch-track" aria-hidden="true"><span class="ps-switch-thumb"></span></span>
                </label>
              </div>
            </div>
          </section>
          <section class="settings-group" aria-label="图库与扫描">
            <div class="settings-group-title">图库与扫描</div>
            <div class="settings-group-card settings-group-hotkey">
              <div class="lib-path-row" id="mobile-settings-lib-row">
                <b class="lib-path-text" id="mobile-settings-lib-path" title="当前图库路径">未选择</b>
                <button type="button" class="btn ghost small" id="mobile-btn-refresh" title="重新扫描当前图库">扫描</button>
              </div>
              <p class="tiny muted">图库路径由电脑端选择；手机端只浏览电脑已打开的图库（不再提供选择图库/手动输入路径）。</p>
            </div>
          </section>
          <section class="settings-group" aria-label="支持与联系作者">
            <div class="settings-group-title">支持与联系作者</div>
            <div class="settings-group-card">
              <div class="settings-row support-row" role="button" tabindex="0"
                   data-support-open="https://github.com/kesvin1/photo-sorter"
                   data-support-label="给个 Star / 项目主页">
                <span class="support-ico" aria-hidden="true">⭐</span>
                <span class="settings-row-main">
                  <b>给个 Star / 项目主页</b>
                  <span>github.com/kesvin1/photo-sorter</span>
                </span>
                <span class="support-actions">
                  <button type="button" class="support-direct-btn"
                          data-support-direct="https://github.com/kesvin1/photo-sorter"
                          title="新窗口打开 GitHub 项目主页">直达</button>
                  <button type="button" class="support-copy-btn"
                          data-support-copy="https://github.com/kesvin1/photo-sorter"
                          data-support-toast="已复制项目链接">复制</button>
                </span>
              </div>
              <div class="settings-row support-row" role="button" tabindex="0"
                   data-support-open="https://v.douyin.com/k4eGY_6oqoM/"
                   data-support-label="抖音主页">
                <span class="support-ico" aria-hidden="true">🎵</span>
                <span class="settings-row-main">
                  <b>抖音主页</b>
                  <span>求个关注、点赞和收藏</span>
                </span>
                <span class="support-actions">
                  <button type="button" class="support-direct-btn"
                          data-support-direct="https://v.douyin.com/k4eGY_6oqoM/"
                          title="新窗口打开抖音主页">直达</button>
                  <button type="button" class="support-copy-btn"
                          data-support-copy="https://v.douyin.com/k4eGY_6oqoM/"
                          data-support-toast="已复制抖音链接">复制</button>
                </span>
              </div>
              <div class="settings-row support-row" role="button" tabindex="0"
                   data-support-row-copy="3900956047"
                   data-support-label="QQ 交流">
                <span class="support-ico" aria-hidden="true">💬</span>
                <span class="settings-row-main">
                  <b>QQ 交流</b>
                  <span>有什么方案、建议或合作都可以加 QQ</span>
                </span>
                <button type="button" class="support-copy-btn"
                        data-support-copy="3900956047"
                        data-support-toast="已复制 QQ 号：3900956047">复制</button>
              </div>
              <div class="settings-row support-row" role="button" tabindex="0"
                   data-support-sponsor="1"
                   data-support-label="☕ 支持作者（随心赞赏）">
                <span class="support-ico" aria-hidden="true">☕</span>
                <span class="settings-row-main">
                  <b>支持作者（随心赞赏）</b>
                  <span>觉得好用欢迎随心支持，金额不限</span>
                </span>
                <span class="settings-arrow" aria-hidden="true">›</span>
              </div>
            </div>
          </section>
        </div>
        <button type="button" class="ms-cancel" id="settings-close">完成</button>
      </div>`;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) dismissMobileSheets(); });
    const closeBtn = $('#settings-close', overlay);
    if (closeBtn) closeBtn.addEventListener('click', dismissMobileSheets);
    const syncLib = () => {
      const ps = window.photoSorter;
      const root = (ps && ps.state && ps.state.root) || '';
      const pathEl = $('#mobile-settings-lib-path', overlay);
      if (pathEl) pathEl.textContent = root || '未选择';
    };
    syncLib();
    const pickLib = async () => {
      const ps = window.photoSorter;
      try {
        if (ps && typeof ps.pickLibrary === 'function') await ps.pickLibrary();
        else {
          const b = document.getElementById('btn-pick-library');
          if (b) b.click();
        }
        syncLib();
      } catch (e) { mobileToast((e && e.message) || '选择图库失败', 'error'); }
    };
    const refreshBtn = $('#mobile-btn-refresh', overlay);
    if (refreshBtn) {
      refreshBtn.addEventListener('click', async () => {
        const ps = window.photoSorter;
        try {
          if (ps && typeof ps.refreshLibrary === 'function') await ps.refreshLibrary();
          else {
            const b = document.getElementById('btn-refresh');
            if (b) b.click();
          }
          syncLib();
        } catch (e) { mobileToast((e && e.message) || '重新扫描失败', 'error'); }
      });
    }
    try { if (window.PSMotion && PSMotion.syncThemeControls) PSMotion.syncThemeControls(); } catch (_) {}
    try { if (window.PSMotion && PSMotion.syncMotionControls) PSMotion.syncMotionControls(); } catch (_) {}
    updateConnectionUI();
  }

  // --------------------------------------------------------------- 手机端「☕ 支持作者」底部 sheet
  function openSponsorSheet() {
    closeAllMobileSheets();
    const overlay = document.createElement('div');
    overlay.id = 'mobile-sponsor-sheet';
    overlay.className = 'mobile-sheet-overlay';
    overlay.innerHTML = `
      <div class="mobile-sheet sponsor-sheet" role="dialog" aria-modal="true" aria-labelledby="mobile-sponsor-title">
        <div class="sheet-handle"></div>
        <h3 id="mobile-sponsor-title">☕ 支持作者</h3>
        <p class="sponsor-sub">觉得好用欢迎随心支持，金额不限</p>
        <div class="sponsor-qr-wrap" id="sponsor-qr-wrap-mobile"></div>
        <button type="button" class="ms-cancel" id="sponsor-close-mobile" data-sponsor-close="1">关闭</button>
      </div>`;
    document.body.appendChild(overlay);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) dismissMobileSheets(); });
    const closeBtn = $('#sponsor-close-mobile', overlay);
    if (closeBtn) closeBtn.addEventListener('click', dismissMobileSheets);
    const host = $('#sponsor-qr-wrap-mobile', overlay);
    try {
      const ps = window.photoSorter;
      if (ps && typeof ps.sponsorQr === 'function') ps.sponsorQr(host);
    } catch (_) { /* 渲染失败不影响关闭 */ }
  }

  // ===========================================================================
  // Item 107：手机端「手机相册备份」面板（局域网自动备份 + 手动选择上传）
  // - 网络状态复用顶栏连接胶囊：lan（绿点）/ relay（橙点，含 5G/中转/P2P/原生隧道）/ offline（灰点）
  // - 自动备份触发条件：开关开启 + 局域网直连 + 已选相册 → /api/backup/check → /api/backup/upload
  // - 安卓桥接适配（window.PhotoSorterAndroid，按实际存在方法调用）：
  //     listMediaAlbums() → 相册列表（bucketId/name/count/source）；
  //     listAlbumMedia(album) / scanAlbumItems(bucketIdsJson) → 该相册媒体（uri/name/size/sha256/album/mime）；
  //     pickMediaFiles() → 打开系统选择器并在选完后回调 window.__psMediaPicked / ps-media-picked；
  //     uploadMediaItem(uri, targetUrl, headersJson) → 原生流式上传（APK 优先，走 direct Bearer 或原生代理 X-PS-Proxy-Token）。
  // - 没有原生桥方法时退回 <input type=file>（浏览器/局域网网页上传）；
  //   非安全上下文 crypto.subtle 不可用时跳过预检，由服务端计算真实 SHA-256 去重。
  // ===========================================================================
  const BACKUP_AUTO_KEY = 'ps_auto_backup';
  const BACKUP_ALBUMS_KEY = 'ps_backup_albums';
  const BACKUP_STATUS_LAN = '局域网直连 · 自动备份可用';
  const BACKUP_STATUS_PAUSED = '当前非局域网，已暂停自动备份，如需备份请手动选图上传';
  const BACKUP_BRIDGE_READ_METHODS = ['listAlbumMedia', 'listAlbumItems', 'listAlbumFiles', 'listMedia', 'listAlbumPhotos'];
  const BACKUP_BRIDGE_PICK_METHODS = ['pickMedia', 'pickImages', 'chooseMedia', 'pickFiles'];
  const BACKUP_SHA256_RE = /^[0-9a-f]{64}$/;
  let backupSheetEl = null;
  let backupTimer = 0;
  let backupAutoRunning = false;
  let backupAutoPaused = false;
  let backupLastNetworkKind = '';
  let backupAlbumCache = null;
  let backupPickPending = false;
  let backupPickHookInstalled = false;
  let backupLastPickSig = '';
  let backupLastPickAt = 0;
  let backupLastRunSummary = '';

  function backupBridge() {
    try {
      const b = window.PhotoSorterAndroid;
      return b && typeof b === 'object' ? b : null;
    } catch (_) { return null; }
  }

  function backupParseJson(raw) {
    if (typeof raw !== 'string') return raw;
    const text = raw.trim();
    if (!text) return null;
    try { return JSON.parse(text); } catch (_) { return null; }
  }

  function backupNetworkState() {
    const st = getConnectionStatus();
    const raw = String(st.rawMode || '').toLowerCase();
    const kind = String(st.kind || '').toLowerCase();
    const state = String(st.state || '').toLowerCase();
    const online = st.tone === 'ok' && ['direct', 'p2p', 'native'].includes(state);
    if (!online) {
      return { kind: 'offline', tone: 'offline', text: '离线', detail: '离线 · 连上电脑后才能备份' };
    }
    if (raw === 'direct' && kind !== 'ipv6') {
      return { kind: 'lan', tone: 'ok', text: BACKUP_STATUS_LAN, detail: '局域网直连' };
    }
    return { kind: 'relay', tone: 'warn', text: BACKUP_STATUS_PAUSED, detail: '非局域网（5G / 中转 / P2P）' };
  }

  function backupStorageGetAlbums() {
    try {
      const raw = JSON.parse(localStorage.getItem(BACKUP_ALBUMS_KEY) || '[]');
      return Array.isArray(raw) ? raw.map((x) => String(x)) : [];
    } catch (_) { return []; }
  }
  function backupStorageSetAlbums(list) {
    try { localStorage.setItem(BACKUP_ALBUMS_KEY, JSON.stringify(Array.from(new Set(list)))); } catch (_) {}
    try { backupUpdateHomeEntry(); } catch (_) {}
  }
  function backupAutoEnabled() {
    try { return localStorage.getItem(BACKUP_AUTO_KEY) === '1'; } catch (_) { return false; }
  }
  function backupSetAutoEnabled(on) {
    try { localStorage.setItem(BACKUP_AUTO_KEY, on ? '1' : '0'); } catch (_) {}
    try { backupUpdateHomeEntry(); } catch (_) {}
  }

  // Item 113+114：手机首页「📷 相册备份」入口卡片的当前状态（未开启自动备份 / 已备份 / 自动备份已开启 / 离线等）
  function backupUpdateHomeEntry() {
    const card = document.getElementById('mobile-home-backup-entry');
    if (!card) return;
    const statusEl = document.getElementById('home-backup-status');
    const net = backupNetworkState();
    const auto = backupAutoEnabled();
    const albums = backupStorageGetAlbums();
    const bridge = backupBridge();
    let text = '';
    if (net.kind === 'offline') {
      text = backupLastRunSummary ? `${backupLastRunSummary} · 离线` : '离线 · 连上电脑后可一键备份';
    } else if (auto && net.kind === 'lan') {
      if (!bridge) text = '自动备份已开启 · 仅安卓 App 内自动执行';
      else if (!albums.length) text = '自动备份已开启 · 请选择要备份的相册';
      else if (backupLastRunSummary) text = `${backupLastRunSummary} · 自动备份已开启`;
      else text = `自动备份已开启 · 已选 ${albums.length} 个相册`;
    } else if (auto) {
      text = backupLastRunSummary
        ? `${backupLastRunSummary} · 自动备份已暂停`
        : '自动备份已暂停（非局域网）· 支持手动选图上传';
    } else {
      text = backupLastRunSummary
        ? `${backupLastRunSummary} · 未开启自动备份`
        : '未开启自动备份 · 点击一键备份或选相册';
    }
    if (statusEl) statusEl.textContent = text;
    card.dataset.tone = net.kind === 'offline' ? 'offline' : (auto && net.kind === 'lan' ? 'ok' : 'idle');
    card.dataset.autoBackup = auto ? 'on' : 'off';
  }

  function normalizeBackupAlbums(raw) {
    const data = backupParseJson(raw);
    const list = Array.isArray(data) ? data : (data && Array.isArray(data.albums) ? data.albums : []);
    const out = [];
    const seen = new Set();
    list.forEach((it) => {
      if (it === null || it === undefined) return;
      let name = '';
      let count = 0;
      let bucketId = '';
      let bucketName = '';
      let source = '';
      if (typeof it === 'string') name = it;
      else if (typeof it === 'object') {
        name = String(it.name || it.album || it.bucket || it.title || '');
        count = Number(it.count ?? it.total ?? it.size ?? it.n ?? 0) || 0;
        bucketId = String(it.bucketId || it.bucket_id || it.id || '');
        bucketName = String(it.bucketName || it.bucket_name || '');
        source = String(it.source || it.album || '');
      }
      name = String(name || '').trim();
      if (!name || seen.has(name)) return;
      seen.add(name);
      out.push({ name, count, bucketId, bucketName, source });
    });
    return out;
  }

  async function backupLoadAlbums() {
    const bridge = backupBridge();
    if (!bridge || typeof bridge.listMediaAlbums !== 'function') return null;
    try {
      const raw = await Promise.resolve(bridge.listMediaAlbums());
      const list = normalizeBackupAlbums(raw);
      backupAlbumCache = list;
      return list;
    } catch (_) { return []; }
  }

  function normalizeBackupEntries(raw) {
    const data = backupParseJson(raw);
    const list = Array.isArray(data) ? data
      : (data && Array.isArray(data.items) ? data.items
        : (data && Array.isArray(data.photos) ? data.photos : []));
    return list.map((it) => {
      if (it === null || it === undefined) return null;
      if (typeof it === 'string') {
        return {
          name: it, size: 0, sha256: '', base64: '', album: '', mime: '',
          uri: '', mtime: 0, file: null,
        };
      }
      if (typeof it !== 'object') return null;
      const name = String(it.name || it.fileName || it.filename || it.displayName || '');
      if (!name) return null;
      const album = String(it.album || it.bucket || it.source || '');
      return {
        name,
        size: Number(it.size ?? it.bytes ?? 0) || 0,
        sha256: String(it.sha256 || it.hash || '').trim().toLowerCase(),
        base64: String(it.base64 || it.data || it.content || ''),
        album,
        mime: String(it.mime || it.mimeType || ''),
        // Android MediaBackupBridge 返回的 content:// URI 必须保留，原生流式上传 uploadMediaItem 直接用
        uri: String(it.uri || it.contentUri || it.content_uri || it.uriText || ''),
        mtime: Number(it.mtime ?? it.date_modified ?? 0) || 0,
        file: null,
      };
    }).filter(Boolean);
  }

  function backupShaValid(value) {
    return BACKUP_SHA256_RE.test(String(value || '').trim().toLowerCase());
  }

  // 原生上传目标：LAN 跨源直连带 Authorization Bearer；原生 UDP 本地回环代理带 X-PS-Proxy-Token。
  function backupNativeUploadTarget() {
    let inst = null;
    try {
      const P = window.P2PClient;
      inst = (P && P.current) || null;
    } catch (_) { inst = null; }
    if (inst && inst.mode === 'native' && inst.nativeProxyBase) {
      const headers = { 'X-PhotoSorter': '1' };
      if (inst.nativeProxyToken) headers['X-PS-Proxy-Token'] = String(inst.nativeProxyToken);
      return {
        mode: 'native',
        url: String(inst.nativeProxyBase).replace(/\/+$/, '') + '/api/backup/upload',
        headers,
      };
    }
    if (inst && inst.mode === 'direct' && inst.directBase) {
      const headers = { 'X-PhotoSorter': '1' };
      if (inst.directToken) headers['Authorization'] = 'Bearer ' + String(inst.directToken);
      return {
        mode: 'direct',
        url: String(inst.directBase).replace(/\/+$/, '') + '/api/backup/upload',
        headers,
      };
    }
    // 同源 HTTP(S) 页面兜底（例如带原生桥的局域网网页端）；appassets 源没有直连/代理地址时不走这条
    try {
      const proto = String(location.protocol || '').toLowerCase();
      const origin = String(location.origin || '').replace(/\/+$/, '');
      if ((proto === 'http:' || proto === 'https:') && origin
          && origin !== 'https://appassets.androidplatform.net') {
        return {
          mode: 'same-origin',
          url: origin + '/api/backup/upload',
          headers: { 'X-PhotoSorter': '1' },
        };
      }
    } catch (_) {}
    return null;
  }

  async function backupNativeUpload(entry, bridge, target) {
    const headers = Object.assign({}, target.headers || {});
    if (backupShaValid(entry.sha256)) headers['X-PS-Sha256'] = String(entry.sha256).toLowerCase();
    let raw = null;
    try {
      raw = await Promise.resolve(bridge.uploadMediaItem(
        entry.uri, target.url, JSON.stringify(headers)));
    } catch (e) {
      const err = new Error('原生上传失败：' + (e && e.message ? e.message : String(e)));
      err.status = 0;
      throw err;
    }
    const data = backupParseJson(raw);
    const status = Number(data && (data.http_status !== undefined ? data.http_status : data.status)) || 0;
    if (status === 409) {
      const sha = String((data && data.sha256) || entry.sha256 || '').trim().toLowerCase();
      if (backupShaValid(sha)) entry.sha256 = sha;
      return { ok: true, duplicate: true, skipped: true, sha256: sha, data: data || {} };
    }
    if (!data || typeof data !== 'object' || data.ok === false
        || (status && (status < 200 || status >= 300))) {
      const msg = (data && (data.error || data.message))
        || (status ? `上传失败（HTTP ${status}）` : '原生上传返回无法解析');
      const err = new Error(msg);
      err.status = status || 400;
      throw err;
    }
    const dup = !!(data.duplicate === true || data.skipped === true
      || data.status === 'skipped' || data.status === 'duplicate' || data.status === 'exists');
    const sha256 = String(data.sha256 || entry.sha256 || '').trim().toLowerCase();
    if (backupShaValid(sha256)) entry.sha256 = sha256;
    return { ok: true, duplicate: dup, skipped: dup, sha256, data };
  }

  function backupParsePickSig(raw) {
    try {
      const data = backupParseJson(raw);
      if (data && typeof data === 'object') return JSON.stringify(data);
    } catch (_) {}
    return typeof raw === 'string' ? raw : '';
  }

  function backupHandleNativePicked(raw) {
    const sig = backupParsePickSig(raw);
    const now = Date.now();
    // MediaBackupBridge 会同时调 window.__psMediaPicked 与派发 ps-media-picked 事件：
    // 同一份回调结果在 1s 内只处理一次，避免重复预检/重复上传。
    if (sig && sig === backupLastPickSig && now - backupLastPickAt < 1000) return;
    backupLastPickSig = sig;
    backupLastPickAt = now;
    backupPickPending = false;
    const data = backupParseJson(raw);
    if (!data || typeof data !== 'object') return;
    if (data.ok === false) {
      mobileToast('选择照片失败：' + (data.error || data.message || '未知错误'), 'error');
      return;
    }
    const entries = normalizeBackupEntries(data);
    if (!entries.length) return;             // 用户取消选择
    if (pendingImportTarget) {
      const target = pendingImportTarget;
      pendingImportTarget = '';
      importNativeEntriesToTarget(entries, target);
      return;
    }
    backupRunUpload(entries);
  }

  function installBackupPickBridge() {
    if (backupPickHookInstalled) return;
    backupPickHookInstalled = true;
    try {
      const prev = window.__psMediaPicked;
      window.__psMediaPicked = function onPsMediaPicked(result) {
        if (typeof prev === 'function') { try { prev(result); } catch (_) {} }
        backupHandleNativePicked(result);
      };
    } catch (_) {}
    try {
      window.addEventListener('ps-media-picked', (ev) => {
        backupHandleNativePicked(ev && ev.detail !== undefined ? ev.detail : null);
      });
    } catch (_) {}
  }

  async function backupBridgeAlbumEntries(album) {
    const bridge = backupBridge();
    if (!bridge) return [];
    for (const fn of BACKUP_BRIDGE_READ_METHODS) {
      if (typeof bridge[fn] !== 'function') continue;
      try {
        const raw = await Promise.resolve(bridge[fn](album));
        const entries = normalizeBackupEntries(raw);
        if (entries.length) return entries.map((x) => ({ ...x, album: x.album || album }));
      } catch (_) { /* 换下一个方法 */ }
    }
    return [];
  }

  async function backupBridgePickEntries() {
    const bridge = backupBridge();
    if (!bridge) return null;
    for (const fn of BACKUP_BRIDGE_PICK_METHODS) {
      if (typeof bridge[fn] !== 'function') continue;
      try {
        const raw = await Promise.resolve(bridge[fn]());
        return normalizeBackupEntries(raw);
      } catch (_) { continue; }
    }
    return null;
  }

  function backupBytesToHex(buffer) {
    const bytes = new Uint8Array(buffer);
    let out = '';
    for (let i = 0; i < bytes.length; i += 1) out += bytes[i].toString(16).padStart(2, '0');
    return out;
  }
  async function backupSha256Hex(data) {
    try {
      if (window.crypto && window.crypto.subtle && typeof window.crypto.subtle.digest === 'function') {
        const digest = await window.crypto.subtle.digest('SHA-256', data);
        return backupBytesToHex(digest);
      }
    } catch (_) { /* 非安全上下文 / 不可用：降级 name+size */ }
    return '';
  }
  function backupBase64ToBytes(b64) {
    try {
      const clean = String(b64 || '').replace(/^data:[^,]*,/, '');
      const bin = atob(clean);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
      return bytes;
    } catch (_) { return null; }
  }
  function backupBytesToBase64(bytes) {
    try {
      let bin = '';
      for (let i = 0; i < bytes.length; i += 1) bin += String.fromCharCode(bytes[i]);
      return btoa(bin);
    } catch (_) { return ''; }
  }

  async function backupPrepareEntry(entry) {
    const rawSha = String(entry.sha256 || '').trim().toLowerCase();
    const out = {
      name: String(entry.name || (entry.file && entry.file.name) || 'photo'),
      size: Number(entry.size) || 0,
      sha256: backupShaValid(rawSha) ? rawSha : '',
      album: entry.album || '',
      base64: entry.base64 || '',
      mime: entry.mime || '',
      uri: String(entry.uri || ''),
      mtime: Number(entry.mtime) || 0,
      file: entry.file || null,
      blob: null,
    };
    if (out.file) {
      out.size = out.size || Number(out.file.size) || 0;
      try {
        const buf = await out.file.arrayBuffer();
        if (!out.sha256) out.sha256 = await backupSha256Hex(buf);
      } catch (_) { /* 读不到字节就交给服务端哈希去重 */ }
    } else if (out.base64) {
      const bytes = backupBase64ToBytes(out.base64);
      if (bytes) {
        out.size = out.size || bytes.length;
        if (!out.sha256) out.sha256 = await backupSha256Hex(bytes);
        try { out.blob = new Blob([bytes], { type: entry.mime || 'application/octet-stream' }); } catch (_) {}
      }
    }
    if (!backupShaValid(out.sha256)) out.sha256 = '';
    return out;
  }

  async function backupCheck(items) {
    const res = await window.fetch('/api/backup/check', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
      cache: 'no-store',
      body: JSON.stringify({
        items: items.map((it) => ({ name: it.name, size: Number(it.size) || 0, sha256: it.sha256 || '' })),
      }),
    });
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (!res.ok || (data && data.ok === false)) {
      const err = new Error((data && data.error) || `预检失败（HTTP ${res.status}）`);
      err.status = res.status;
      throw err;
    }
    return data || {};
  }

  function backupTokenKey(v) {
    return String(v == null ? '' : v).trim().toLowerCase();
  }
  function backupExtractTokens(list) {
    const out = [];
    if (!Array.isArray(list)) return out;
    list.forEach((it) => {
      if (it === null || it === undefined) return;
      if (typeof it === 'string' || typeof it === 'number') { out.push(String(it).trim()); return; }
      if (typeof it === 'object') {
        ['sha256', 'hash', 'name', 'id', 'key', 'value'].forEach((k) => {
          if (it[k] !== undefined && it[k] !== null && String(it[k]).trim()) out.push(String(it[k]).trim());
        });
      }
    });
    return out;
  }

  // 返回每个条目是否重复（true=已存在/跳过，false=需要上传）
  function normalizeBackupCheck(data, items) {
    const n = items.length;
    const dupFlags = new Array(n).fill(false);
    const setByTokens = (tokens, flag) => {
      if (!tokens || !tokens.length) return 0;
      let matched = 0;
      const used = new Set();
      tokens.forEach((tok) => {
        const low = backupTokenKey(tok);
        if (!low) return;
        if (/^\d+$/.test(low)) {
          const idx = Number(low);
          if (idx >= 0 && idx < n && !used.has(idx)) {
            dupFlags[idx] = flag; used.add(idx); matched += 1;
            return;
          }
        }
        let hit = -1;
        for (let i = 0; i < n; i += 1) {
          if (used.has(i)) continue;
          const it = items[i];
          const keys = [backupTokenKey(it.sha256), backupTokenKey(it.name)].filter(Boolean);
          if (keys.includes(low)) { hit = i; break; }
        }
        if (hit < 0) {
          for (let i = 0; i < n; i += 1) {
            if (used.has(i)) continue;
            const nameKey = backupTokenKey(items[i].name);
            if (nameKey && (nameKey.includes(low) || low.includes(nameKey))) { hit = i; break; }
          }
        }
        if (hit >= 0) { dupFlags[hit] = flag; used.add(hit); matched += 1; }
      });
      return matched;
    };
    const itemExists = (r) => {
      if (!r || typeof r !== 'object') return false;
      return r.exists === true || r.exists === 'true' || r.duplicate === true
        || r.skip === true || r.skipped === true
        || r.status === 'exists' || r.status === 'duplicate' || r.status === 'skipped' || r.status === 'skip';
    };

    if (Array.isArray(data)) {
      if (data.some((x) => x && typeof x === 'object')) {
        const dupToks = [];
        data.forEach((r) => { if (itemExists(r)) dupToks.push(...backupExtractTokens([r])); });
        setByTokens(dupToks, true);
        return dupFlags;
      }
      // 纯 token 数组：视为已存在/已跳过集合
      setByTokens(backupExtractTokens(data), true);
      return dupFlags;
    }
    if (!data || typeof data !== 'object') return dupFlags;

    if (Array.isArray(data.results)) {
      const dupToks = [];
      data.results.forEach((r) => { if (itemExists(r)) dupToks.push(...backupExtractTokens([r])); });
      setByTokens(dupToks, true);
      return dupFlags;
    }

    const dupArrKeys = ['existing', 'duplicates', 'skip', 'skipped', 'already', 'exists'];
    const needArrKeys = ['needed', 'new', 'upload', 'to_upload', 'toUpload', 'pending'];
    let dupTokens = [];
    let needTokens = [];
    let hasList = false;
    dupArrKeys.forEach((k) => {
      if (Array.isArray(data[k])) { dupTokens = dupTokens.concat(backupExtractTokens(data[k])); hasList = true; }
    });
    needArrKeys.forEach((k) => {
      if (Array.isArray(data[k])) { needTokens = needTokens.concat(backupExtractTokens(data[k])); hasList = true; }
    });
    if (hasList) {
      if (dupTokens.length) {
        setByTokens(dupTokens, true);
        return dupFlags;
      }
      if (needTokens.length) {
        // 只有「待上传」列表：命中该列表的是待上传，其余视为重复（后端没给重复明细时保守按列表为准）
        const needSet = new Set();
        const used = new Set();
        needTokens.forEach((tok) => {
          const low = backupTokenKey(tok);
          for (let i = 0; i < n; i += 1) {
            if (used.has(i)) continue;
            const it = items[i];
            if (backupTokenKey(it.sha256) === low || backupTokenKey(it.name) === low) {
              needSet.add(i); used.add(i); break;
            }
          }
        });
        if (needSet.size) {
          for (let i = 0; i < n; i += 1) dupFlags[i] = !needSet.has(i);
          return dupFlags;
        }
      }
      return dupFlags;
    }

    // 简单数量兼容：{duplicates: n} / {skip: n} / {existing: n} → 按顺序前 n 个算重复，其余上传
    const countKey = ['duplicates', 'duplicate', 'skip', 'skipped', 'existing', 'exists']
      .find((k) => typeof data[k] === 'number');
    if (countKey) {
      const cnt = Math.max(0, Math.min(n, Math.floor(Number(data[countKey]) || 0)));
      for (let i = 0; i < cnt; i += 1) dupFlags[i] = true;
      return dupFlags;
    }
    const needCount = ['needed', 'new', 'upload'].find((k) => typeof data[k] === 'number');
    if (needCount) {
      const cnt = Math.max(0, Math.min(n, Math.floor(Number(data[needCount]) || 0)));
      for (let i = cnt; i < n; i += 1) dupFlags[i] = true;
      return dupFlags;
    }
    if (data.duplicate === true || data.exists === true) {
      dupFlags.fill(true);
      return dupFlags;
    }
    if (data.duplicate === false || data.exists === false) return dupFlags;
    return dupFlags; // 无法识别：全部按待上传处理
  }

  async function backupUploadEntry(entry, forceJson) {
    // APK 原生桥优先：content:// uri 流式上传（不在 JS 里读全量字节/base64）
    const nativeBridge = backupBridge();
    if (entry && entry.uri && nativeBridge && typeof nativeBridge.uploadMediaItem === 'function') {
      const target = backupNativeUploadTarget();
      if (target && target.url) return backupNativeUpload(entry, nativeBridge, target);
      if (!entry.file && !entry.blob && !entry.base64) {
        throw new Error('原生上传地址未就绪（请先连接电脑）');
      }
    }
    const blob = entry.file || entry.blob;
    if (!forceJson && blob) {
      const fd = new FormData();
      const filename = entry.name || 'photo';
      try { fd.append('file', blob, filename); } catch (_) { fd.append('file', blob); }
      fd.append('name', filename);
      fd.append('sha256', entry.sha256 || '');
      if (entry.album) fd.append('album', entry.album);
      const res = await window.fetch('/api/backup/upload', {
        method: 'POST',
        headers: { 'X-PhotoSorter': '1' },
        cache: 'no-store',
        body: fd,
      });
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (res.status === 409) {
        return { ok: true, duplicate: true, skipped: true, sha256: entry.sha256 || '', data: data || {} };
      }
      if (res.ok && (!data || data.ok !== false)) {
        const dup = !!(data && (data.duplicate === true || data.skipped === true
          || data.status === 'skipped' || data.status === 'duplicate' || data.status === 'exists'));
        const sha = String((data && data.sha256) || entry.sha256 || '').trim().toLowerCase();
        if (backupShaValid(sha)) entry.sha256 = sha;
        return { ok: true, duplicate: dup, skipped: dup, sha256: sha, data: data || {} };
      }
      // 兼容只接受 JSON base64 的后端：400/415/501 时自动降级重试一次
      if ([400, 415, 501].includes(res.status)) return backupUploadEntry(entry, true);
      const err = new Error((data && data.error) || `上传失败（HTTP ${res.status}）`);
      err.status = res.status;
      throw err;
    }
    let b64 = entry.base64 || '';
    if (!b64 && blob) {
      try {
        const buf = await blob.arrayBuffer();
        b64 = backupBytesToBase64(new Uint8Array(buf));
      } catch (_) { b64 = ''; }
    }
    const res = await window.fetch('/api/backup/upload', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
      cache: 'no-store',
      body: JSON.stringify({
        name: entry.name, sha256: entry.sha256 || '', album: entry.album || '', data: b64,
      }),
    });
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (res.status === 409) {
      return { ok: true, duplicate: true, skipped: true, sha256: entry.sha256 || '', data: data || {} };
    }
    if (res.ok && (!data || data.ok !== false)) {
      const dup = !!(data && (data.duplicate === true || data.skipped === true
        || data.status === 'skipped' || data.status === 'duplicate' || data.status === 'exists'));
      const sha = String((data && data.sha256) || entry.sha256 || '').trim().toLowerCase();
      if (backupShaValid(sha)) entry.sha256 = sha;
      return { ok: true, duplicate: dup, skipped: dup, sha256: sha, data: data || {} };
    }
    const err = new Error((data && data.error) || `上传失败（HTTP ${res.status}）`);
    err.status = res.status;
    throw err;
  }

  function backupSheetOpen() {
    return !!(backupSheetEl && backupSheetEl.isConnected);
  }
  function backupSetProgress(done, total, name) {
    if (!backupSheetOpen()) return;
    const wrap = $('#backup-progress');
    if (!wrap) return;
    wrap.classList.remove('hidden');
    const pct = total ? Math.round((done / total) * 100) : 0;
    const fill = $('#backup-bar-fill');
    if (fill) fill.style.width = `${pct}%`;
    const line = $('#backup-status-line');
    if (line) {
      line.textContent = total
        ? `正在上传 第 ${Math.min(done, total)} / 共 ${total} 张（${pct}%）${name ? '：' + name : ''}`
        : (name || '准备中…');
    }
  }
  function backupResetResult() {
    if (!backupSheetOpen()) return;
    const box = $('#backup-result');
    if (box) { box.classList.add('hidden'); box.innerHTML = ''; }
    const wrap = $('#backup-progress');
    if (wrap) wrap.classList.add('hidden');
    const fill = $('#backup-bar-fill');
    if (fill) fill.style.width = '0%';
    const line = $('#backup-status-line');
    if (line) line.textContent = '准备中…';
  }
  function backupShowResult(summary, detail) {
    if (!backupSheetOpen()) return;
    const box = $('#backup-result');
    if (!box) return;
    box.classList.remove('hidden');
    box.innerHTML = `<b>${esc(summary)}</b>${detail ? `<br><span class="muted">${esc(detail)}</span>` : ''}`;
    const wrap = $('#backup-progress');
    if (wrap) wrap.classList.add('hidden');
  }

  async function backupRunUpload(entries, opts = {}) {
    const list = Array.from(entries || []);
    if (!list.length) {
      mobileToast('没有选择要上传的照片或视频', '');
      return null;
    }
    const auto = !!opts.auto;
    backupResetResult();
    const prepared = [];
    for (let i = 0; i < list.length; i += 1) prepared.push(await backupPrepareEntry(list[i]));
    const total = prepared.length;
    const degraded = prepared.some((p) => !backupShaValid(p.sha256));
    const dupFlags = new Array(total).fill(false);
    // 非安全上下文（HTTP 局域网网页）crypto.subtle 不可用时没有本地 sha256：
    // 绝不把空 sha256 传给 /api/backup/check（会 400），直接跳过预检由服务端重算真实哈希去重。
    const checkIdx = [];
    prepared.forEach((p, i) => { if (backupShaValid(p.sha256)) checkIdx.push(i); });
    if (checkIdx.length) {
      backupSetProgress(0, total, '正在预检重复…');
      try {
        for (let start = 0; start < checkIdx.length; start += 5000) {
          const batchIdx = checkIdx.slice(start, start + 5000);
          const batchItems = batchIdx.map((i) => prepared[i]);
          const checkData = await backupCheck(batchItems);
          const subFlags = normalizeBackupCheck(checkData, batchItems);
          batchIdx.forEach((originalIdx, j) => { dupFlags[originalIdx] = !!subFlags[j]; });
        }
      } catch (e) {
        if (![404, 405, 501].includes(Number(e && e.status))) {
          const msg = (e && e.message) || '预检失败';
          backupShowResult('预检失败：' + msg, '');
          mobileToast('预检失败：' + msg, 'error');
          return { skipped: 0, uploaded: 0, failed: total, error: msg };
        }
      }
    }
    let skipped = dupFlags.filter(Boolean).length;
    const needIdx = prepared.map((_, i) => i).filter((i) => !dupFlags[i]);
    let uploaded = 0;
    let failed = 0;
    let pausedEarly = false;
    const failures = [];
    for (let k = 0; k < needIdx.length; k += 1) {
      if (auto && backupNetworkState().kind !== 'lan') { pausedEarly = true; break; }
      const entry = prepared[needIdx[k]];
      backupSetProgress(k + 1, needIdx.length, entry.name);
      try {
        const r = await backupUploadEntry(entry);
        if (r.duplicate) skipped += 1;
        else uploaded += 1;
      } catch (e) {
        failed += 1;
        failures.push(`${entry.name}：${(e && e.message) || e}`);
      }
    }
    const summary = `已跳过 ${skipped} 张重复 · 新上传 ${uploaded} 张`
      + (failed ? ` · 失败 ${failed} 张` : '')
      + (pausedEarly ? ' · 已切到非局域网，自动上传已暂停' : '');
    const detailBits = [];
    if (degraded) detailBits.push('浏览器不支持 SHA-256（非安全上下文），已跳过预检，由服务端计算真实 SHA-256 去重');
    if (failures.length) detailBits.push('失败明细：' + failures.slice(0, 3).join('；'));
    if (uploaded > 0) detailBits.push('已触发一次轻刷新，无需重开页面');
    backupShowResult(summary, detailBits.join(' · '));
    mobileToast(summary, failed ? 'error' : 'ok');
    if (failed > 0 && uploaded === 0 && skipped === 0) backupLastRunSummary = '';
    else if (uploaded > 0) backupLastRunSummary = failed ? `已备份 ${uploaded} 张（失败 ${failed} 张）` : `已备份 ${uploaded} 张`;
    else if (skipped > 0) backupLastRunSummary = `已备份：跳过 ${skipped} 张重复`;
    else backupLastRunSummary = '';
    backupUpdateHomeEntry();
    if (uploaded > 0) {
      try {
        if (window.photoSorter && typeof window.photoSorter.refresh === 'function') {
          await window.photoSorter.refresh();
        }
      } catch (_) { /* 轻刷新失败不影响上传结果 */ }
    }
    return { skipped, uploaded, failed, paused: pausedEarly, failures };
  }

  async function backupCollectAutoEntries() {
    const albums = backupStorageGetAlbums();
    if (!albums.length) return [];
    const bridge = backupBridge();
    if (!bridge) return [];
    const hasEnumerator = BACKUP_BRIDGE_READ_METHODS.some((fn) => typeof bridge[fn] === 'function');
    if (!hasEnumerator) return [];
    const out = [];
    for (const album of albums) {
      const entries = await backupBridgeAlbumEntries(album);
      entries.forEach((x) => out.push(x));
    }
    return out;
  }

  async function backupMaybeAutoTrigger(reason) {
    if (backupAutoRunning) return false;
    if (!backupAutoEnabled()) return false;
    if (!backupBridge()) return false;   // 网页端（非安卓 App）不触发自动备份，仅保留手动上传
    if (backupNetworkState().kind !== 'lan') { backupAutoPaused = true; return false; }
    backupAutoPaused = false;
    if (!backupStorageGetAlbums().length) return false;
    backupAutoRunning = true;
    try {
      const entries = await backupCollectAutoEntries();
      if (!entries.length) {
        backupUpdateAutoNote();
        return false;
      }
      if (backupNetworkState().kind !== 'lan') { backupAutoPaused = true; return false; }
      await backupRunUpload(entries, { auto: true });
      return true;
    } catch (e) {
      backupUpdateAutoNote();
      return false;
    } finally {
      backupAutoRunning = false;
      backupUpdateAutoNote();
      backupUpdateHomeEntry();
    }
  }

  function backupSyncAutoAvailability() {
    if (!backupSheetOpen()) return false;
    const hasBridge = !!backupBridge();
    const toggle = $('#backup-auto-toggle');
    const label = $('#backup-auto-switch');
    const note = $('#backup-web-note');
    const card = $('#backup-toggle-card');
    if (toggle) {
      toggle.disabled = !hasBridge;
      toggle.setAttribute('aria-disabled', hasBridge ? 'false' : 'true');
      if (toggle.checked !== backupAutoEnabled()) toggle.checked = backupAutoEnabled();
    }
    if (label) label.classList.toggle('is-disabled', !hasBridge);
    if (note) note.classList.toggle('hidden', hasBridge);
    if (card) card.classList.toggle('is-disabled', !hasBridge);
    return hasBridge;
  }

  function backupUpdateAutoNote() {
    if (!backupSheetOpen()) return;
    const hint = $('#backup-auto-note');
    if (!hint) return;
    if (!backupAutoEnabled()) { hint.textContent = '自动备份已关闭（默认关闭，仅在你开启并选择相册后生效）'; return; }
    const bridge = backupBridge();
    if (!bridge) { hint.textContent = '局域网自动备份仅在安卓 App 内可用'; return; }
    const net = backupNetworkState();
    if (net.kind !== 'lan') { hint.textContent = BACKUP_STATUS_PAUSED; return; }
    const albums = backupStorageGetAlbums();
    if (!albums.length) { hint.textContent = '请先勾选要备份的相册'; return; }
    if (backupAutoRunning) { hint.textContent = '正在自动检查并上传未备份照片…'; return; }
    const hasEnumerator = BACKUP_BRIDGE_READ_METHODS.some((fn) => typeof bridge[fn] === 'function');
    if (!hasEnumerator) {
      hint.textContent = '当前安卓桥接未提供相册读取接口：已记住开关与相册，自动备份将在 App 新版本生效；现在可用下方手动选择上传。';
      return;
    }
    hint.textContent = `已选 ${albums.length} 个相册，局域网直连时自动检查并上传未备份照片`;
  }

  function backupUpdateStatusUI() {
    if (!backupSheetOpen()) return;
    const net = backupNetworkState();
    const box = $('#backup-status');
    if (box) box.dataset.tone = net.tone;
    const txt = $('#backup-status-text');
    if (txt) txt.textContent = net.text;
    const was = backupLastNetworkKind;
    backupLastNetworkKind = net.kind;
    if (net.kind !== 'lan') {
      if (backupAutoEnabled() && was === 'lan' && !backupAutoPaused) {
        // 切到非局域网：立即暂停自动备份，不再自动触发；切回局域网可恢复
        backupAutoPaused = true;
        const hint = $('#backup-auto-note');
        if (hint) hint.textContent = '已暂停：当前非局域网，切回局域网直连后自动恢复。';
      }
    } else if (backupAutoEnabled() && backupAutoPaused) {
      backupAutoPaused = false;
      const hint = $('#backup-auto-note');
      if (hint) hint.textContent = '已恢复局域网直连，自动备份恢复可用。';
      backupMaybeAutoTrigger('resume');
    }
    const toggle = $('#backup-auto-toggle');
    if (toggle && toggle.checked !== backupAutoEnabled()) toggle.checked = backupAutoEnabled();
    const autoUsable = backupSyncAutoAvailability();
    const albumsBox = $('#backup-albums');
    if (albumsBox) albumsBox.classList.toggle('hidden', !(autoUsable && backupAutoEnabled()));
    backupUpdateHomeEntry();
  }

  async function backupRenderAlbums() {
    if (!backupSheetOpen()) return;
    const host = $('#backup-album-list');
    const hint = $('#backup-bridge-hint');
    if (!host) return;
    host.innerHTML = '';
    const bridge = backupBridge();
    let albums = null;
    if (bridge && typeof bridge.listMediaAlbums === 'function') albums = await backupLoadAlbums();
    if (!backupSheetOpen()) return;
    if (!albums) {
      if (hint) { hint.classList.remove('hidden'); hint.textContent = '需在安卓 App 内使用自动备份'; }
      return;
    }
    if (hint) hint.classList.add('hidden');
    if (!albums.length) {
      host.innerHTML = '<p class="backup-empty">相册列表为空：请检查相册读取权限后重试</p>';
      return;
    }
    const selected = new Set(backupStorageGetAlbums());
    albums.forEach((album) => {
      const row = document.createElement('label');
      row.className = 'backup-album-row';
      row.dataset.album = album.name;
      row.innerHTML = `<input type="checkbox" class="backup-album-check" value="${esc(album.name)}"${selected.has(album.name) ? ' checked' : ''}>`
        + '<span class="backup-album-ico" aria-hidden="true">🖼</span>'
        + `<span class="backup-album-main"><b>${esc(album.name)}</b><span>${Number(album.count) || 0} 张</span></span>`
        + `<span class="backup-album-count">${Number(album.count) || 0}</span>`;
      const cb = row.querySelector('input');
      cb.addEventListener('change', () => {
        const list = new Set(backupStorageGetAlbums());
        if (cb.checked) list.add(album.name); else list.delete(album.name);
        backupStorageSetAlbums(Array.from(list));
        backupUpdateAutoNote();
        if (cb.checked) backupMaybeAutoTrigger('album');
      });
      host.appendChild(row);
    });
  }

  function closeBackupPanel() {
    if (backupTimer) { clearInterval(backupTimer); backupTimer = 0; }
    const el = backupSheetEl;
    backupSheetEl = null;
    if (el) animateCloseSheet(el);
  }

  function openBackupPanel() {
    closeAllMobileSheets();
    backupAutoPaused = false;
    const overlay = document.createElement('div');
    overlay.id = 'mobile-backup-sheet';
    overlay.className = 'mobile-sheet-overlay';
    overlay.innerHTML = `
      <div class="mobile-sheet backup-sheet" role="dialog" aria-modal="true" aria-label="手机相册备份">
        <div class="sheet-handle"></div>
        <h3>📷 手机相册备份</h3>
        <p class="sheet-sub">只在局域网直连时自动备份；任何网络下都可以手动选图上传。</p>
        <div class="backup-status" id="backup-status" data-tone="offline">
          <span class="conn-dot" aria-hidden="true"></span>
          <span class="backup-status-text" id="backup-status-text">离线</span>
        </div>
        <div class="settings-group-card backup-toggle-card" id="backup-toggle-card">
          <div class="settings-row settings-toggle-row">
            <div class="settings-row-main settings-toggle-text">
              <b>局域网自动备份</b>
              <span>仅局域网直连时自动检查并上传未备份照片 · 默认关闭</span>
            </div>
            <label class="ps-switch" id="backup-auto-switch" title="局域网自动备份">
              <input type="checkbox" id="backup-auto-toggle" role="switch" aria-label="局域网自动备份">
              <span class="ps-switch-track" aria-hidden="true"><span class="ps-switch-thumb"></span></span>
            </label>
          </div>
        </div>
        <p class="backup-web-note hidden" id="backup-web-note">局域网自动备份仅在安卓 App 内可用</p>
        <p class="backup-note" id="backup-auto-note"></p>
        <div class="backup-albums hidden" id="backup-albums">
          <div class="backup-section-title">选择要备份的相册</div>
          <div class="backup-album-list" id="backup-album-list"></div>
          <p class="backup-hint hidden" id="backup-bridge-hint">需在安卓 App 内使用自动备份</p>
        </div>
        <button type="button" class="backup-upload-btn" id="backup-pick-btn">手动选择图片/视频上传</button>
        <input type="file" id="backup-file-input" multiple accept="image/*,video/*" hidden>
        <div class="backup-progress hidden" id="backup-progress">
          <div class="feed-bar"><i id="backup-bar-fill"></i></div>
          <span id="backup-status-line">准备中…</span>
        </div>
        <div class="backup-result hidden" id="backup-result"></div>
        <button type="button" class="ms-cancel" id="backup-close">关闭</button>
      </div>`;
    document.body.appendChild(overlay);
    backupSheetEl = overlay;
    overlay.addEventListener('click', (e) => { if (e.target === overlay) closeBackupPanel(); });
    const closeBtn = $('#backup-close', overlay);
    if (closeBtn) closeBtn.addEventListener('click', closeBackupPanel);
    const toggle = $('#backup-auto-toggle', overlay);
    toggle.checked = backupAutoEnabled();
    toggle.addEventListener('change', () => {
      if (!backupBridge()) {
        // 手机网页端（非安卓 App）：自动备份开关禁用，点击不切换、不改 ps_auto_backup
        toggle.checked = backupAutoEnabled();
        backupSyncAutoAvailability();
        return;
      }
      backupSetAutoEnabled(toggle.checked);
      backupUpdateStatusUI();
      backupUpdateAutoNote();
      if (toggle.checked) {
        backupRenderAlbums();
        backupMaybeAutoTrigger('toggle');
      }
    });
    const pickBtn = $('#backup-pick-btn', overlay);
    const fileInput = $('#backup-file-input', overlay);
    pickBtn.addEventListener('click', async () => {
      const bridge = backupBridge();
      if (bridge && typeof bridge.pickMediaFiles === 'function') {
        // APK 原生选择器：结果通过 window.__psMediaPicked / ps-media-picked 异步回调送达，
        // 这里只调原生 pickMediaFiles，绝不再触发 <input type=file>（避免弹两次系统选择器）。
        if (backupPickPending) {
          mobileToast('请先在系统选择器中选择照片或视频', '');
          return;
        }
        backupPickPending = true;
        installBackupPickBridge();
        let raw = null;
        try {
          raw = await Promise.resolve(bridge.pickMediaFiles());
        } catch (e) {
          backupPickPending = false;
          mobileToast('打开系统选择器失败：' + (e && e.message ? e.message : String(e)), 'error');
          return;
        }
        const started = backupParseJson(raw);
        if (started && started.ok === false) {
          backupPickPending = false;
          mobileToast('打开系统选择器失败：' + (started.error || started.message || '未知错误'), 'error');
          return;
        }
        // 兼容同步返回 items 的实现；MediaBackupBridge 返回 {ok:true,started:true} 时不做事，等回调
        const syncEntries = normalizeBackupEntries(started);
        if (syncEntries.length) {
          backupPickPending = false;
          backupRunUpload(syncEntries);
        }
        return;
      }
      const picked = await backupBridgePickEntries();
      if (picked && picked.length) { backupRunUpload(picked); return; }
      try { fileInput.click(); } catch (_) {}
    });
    fileInput.addEventListener('change', async (e) => {
      const files = Array.from(e.target.files || []);
      e.target.value = '';
      if (!files.length) return;
      await backupRunUpload(files.map((f) => ({ name: f.name, size: f.size, file: f, album: '' })));
    });
    backupLastNetworkKind = backupNetworkState().kind;
    backupUpdateStatusUI();
    backupUpdateAutoNote();
    if (backupSyncAutoAvailability() && backupAutoEnabled()) {
      backupRenderAlbums();
      if (backupNetworkState().kind === 'lan') backupMaybeAutoTrigger('open');
    }
    if (backupTimer) clearInterval(backupTimer);
    backupTimer = setInterval(() => {
      if (!backupSheetOpen()) { clearInterval(backupTimer); backupTimer = 0; return; }
      backupUpdateStatusUI();
      backupUpdateAutoNote();
    }, 800);
  }

  function scanSwitchComputer() {
    let handled = false;
    try {
      const P = window.P2PClient;
      const bridge = P && typeof P.androidBridge === 'function' ? P.androidBridge() : null;
      if (bridge) {
        // 原生相机扫码（ScanActivity）：结果通过 window.__psQrScanned 回调 → applyScannedPairing
        for (const fn of ['scanQrCode', 'scanPairQr', 'scanQRCode', 'startScan']) {
          if (typeof bridge[fn] === 'function') {
            try {
              const ret = bridge[fn]();
              const retObj = backupParseJson(ret);
              if (retObj && retObj.started === true) { handled = true; break; }
              const parsed = parseQrScanArg(ret);
              if (parsed.ok && parsed.text) {
                handled = true;
                applyScannedPairing(ret);
                break;
              }
              if (parsed && parsed.ok === false && parsed.error) {
                handled = true;
                if (!/取消|cancel/i.test(parsed.error)) mobileToast('扫码失败：' + parsed.error, 'error');
                break;
              }
              handled = true;
              break;
            } catch (_) { /* 换下一个方法名 */ }
          }
        }
      }
    } catch (_) {}
    try { window.dispatchEvent(new CustomEvent('ps-scan-request')); } catch (_) {}
    if (!handled) mobileToast('请在手机 App 内使用原生相机扫码；或打开「手机连接」输入配对码与 6 位 PIN', '');
  }

  function disconnectConnection() {
    let had = false;
    try {
      const P = window.P2PClient;
      const inst = P && P.current;
      if (inst) {
        had = true;
        try { inst.autoReconnect = false; } catch (_) {}
        try {
          if (inst.bridgeUrl && inst.code && P.clearStoredPin) P.clearStoredPin(inst.bridgeUrl, inst.code);
        } catch (_) {}
        try { if (typeof inst.close === 'function') inst.close(); } catch (_) {}
        try { P.current = null; } catch (_) {}
      }
    } catch (_) {}
    connManualOffline = true;
    closeAllMobileSheets();
    try { window.dispatchEvent(new CustomEvent('ps-connection-disconnect')); } catch (_) {}
    updateConnectionUI();
    mobileToast(had ? '已退出连接' : '已退出当前连接', '');
  }

  function backTargetForView(view) {
    if (view === 'browse') return '#browse-back';
    if (view === 'timeline') return '#vlib-back';
    if (view === 'unclassified') return '#unclassified-back';
    if (view === 'favorites') return '#favorites-back';
    if (view === 'vlibrary') return '#vlib-back';
    if (view === 'trash') return '#trash-back';
    if (view === 'sort') return '#sort-back';
    return '';
  }

  function currentLevelName(view) {
    if (view === 'unclassified') return '未分类';
    if (view === 'favorites') return '收藏夹';
    if (view === 'trash') return '回收站';
    if (view === 'timeline') return '虚拟图库';
    if (view === 'vlibrary') {
      const ps = window.photoSorter;
      const V = ps && ps.vlib;
      if (V && V.value) {
        const label = V.facet === 'camera' ? '相机' : (V.facet === 'location' ? '地点' : (V.facet === 'time' ? '时间' : '来源'));
        return `${label} · ${V.value}`;
      }
      return '虚拟图库';
    }
    if (view === 'browse') {
      const el = $('#browse-title');
      const t = el ? String(el.textContent || '').trim() : '';
      return t || '图库';
    }
    if (view === 'sort') {
      const el = $('#sort-title');
      const t = el ? String(el.textContent || '').trim() : '';
      return t.split('·')[0].trim() || '未分类';
    }
    return '上一级';
  }

  function ensureMobileBackPill() {
    if (backPillEl && backPillEl.isConnected) return backPillEl;
    if (!document.body) return null;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'mobile-back-pill';
    btn.className = 'mobile-back-pill hidden';
    btn.setAttribute('aria-label', '返回图库 / 返回上一级');
    btn.innerHTML = '<span class="mbp-text">← 返回</span>';
    document.body.appendChild(btn);
    btn.addEventListener('click', () => {
      const ps = window.photoSorter;
      const view = (ps && ps.view) || '';
      const sel = backTargetForView(view);
      const target = sel ? $(sel) : null;
      if (target) { try { target.click(); } catch (_) {} }
    });
    backPillEl = btn;
    return btn;
  }

  function syncMobileBackPill() {
    if (isConnectPage || !document.body) return;
    if (!mobileOn) {
      if (backPillEl) backPillEl.classList.add('hidden');
      document.documentElement.style.setProperty('--mobile-back-w', '0px');
      return;
    }
    const pill = ensureMobileBackPill();
    if (!pill) return;
    const ps = window.photoSorter;
    const view = (ps && ps.view) || '';
    const targetSel = backTargetForView(view);
    if (!targetSel || !$(targetSel)) {
      pill.classList.add('hidden');
      document.documentElement.style.setProperty('--mobile-back-w', '0px');
      return;
    }
    const level = currentLevelName(view);
    const textEl = $('.mbp-text', pill);
    if (textEl) textEl.textContent = `← 返回 · ${level}`;
    pill.setAttribute('aria-label', `返回图库 / 返回上一级：${level}`);
    pill.classList.remove('hidden');
    const viewSection = $('#view-' + view);
    const scrolled = !!(viewSection && viewSection.scrollTop > 8);
    pill.classList.toggle('is-scrolled', scrolled);
    const w = pill.offsetWidth || 148;
    document.documentElement.style.setProperty('--mobile-back-w', `${w}px`);
  }

  function installMobileSettingsDelegation() {
    if (installMobileSettingsDelegation.installed) return;
    installMobileSettingsDelegation.installed = true;
    document.addEventListener('click', (e) => {
      const target = e.target instanceof Element ? e.target : null;
      if (!target) return;
      const el = target.closest('[data-open-conn],[data-conn-scan],[data-conn-disconnect],[data-open-connect-modal],[data-open-backup],[data-click-target]');
      if (!el) return;
      if (el.hasAttribute('data-open-backup')) {
        e.preventDefault();
        openBackupPanel();
        return;
      }
      if (el.hasAttribute('data-open-conn')) {
        e.preventDefault();
        openConnSheet();
        return;
      }
      if (el.hasAttribute('data-conn-scan')) {
        e.preventDefault();
        scanSwitchComputer();
        return;
      }
      if (el.hasAttribute('data-conn-disconnect')) {
        e.preventDefault();
        disconnectConnection();
        return;
      }
      if (el.hasAttribute('data-open-connect-modal')) {
        e.preventDefault();
        closeAllMobileSheets();
        openConnectModal();
        return;
      }
      if (el.hasAttribute('data-click-target')) {
        e.preventDefault();
        const sel = el.getAttribute('data-click-target') || '';
        const targetBtn = sel ? document.querySelector(sel) : null;
        closeAllMobileSheets();
        const hk = document.getElementById('hotkey-modal');
        if (hk && !hk.classList.contains('hidden') && sel !== '#btn-settings') {
          const cancel = document.getElementById('hotkey-cancel');
          if (cancel) { try { cancel.click(); } catch (_) {} }
        }
        if (!targetBtn) return;
        if (targetBtn.disabled) { mobileToast('当前没有可操作的内容', ''); return; }
        setTimeout(() => { try { targetBtn.click(); } catch (_) {} }, 20);
      }
    }, false);
    window.addEventListener('ps-connection-state', () => {
      updateConnectionUI();
      try { checkHostCapabilities(); } catch (_) {}
    });
    window.addEventListener('ps-connection-disconnect', updateConnectionUI);
    document.addEventListener('scroll', (e) => {
      const t = e.target;
      if (!t || !t.classList || !t.classList.contains('view-scroll')) return;
      if (backPillEl) backPillEl.classList.toggle('is-scrolled', !backPillEl.classList.contains('hidden') && t.scrollTop > 8);
    }, true);
  }

  function initAppMobile() {
    // 动画期间挂 .ps-animating：sheet / PIN 弹层进入的 180ms 内临时关闭大面积 backdrop-filter，结束后恢复
    try {
      if (document.body && typeof MutationObserver !== 'undefined') {
        const mo = new MutationObserver((muts) => {
          muts.forEach((m) => {
            Array.from(m.addedNodes || []).forEach((n) => {
              if (n && n.nodeType === 1 && n.classList
                  && (n.classList.contains('mobile-sheet-overlay') || n.classList.contains('mobile-pin-overlay'))) {
                try { if (window.PSMotion && PSMotion.holdAnimating) PSMotion.holdAnimating(240); } catch (_) {}
              }
            });
          });
        });
        mo.observe(document.body, { childList: true });
      }
    } catch (_) {}
    ensureConnectEntry();
    ensureMobileTopbar();
    ensureMobileMainTabs();
    ensurePhonePanel();
    ensureCloudGuide();
    backupUpdateHomeEntry();
    ensureMobileBackPill();
    installMobileSettingsDelegation();
    ensureActionBar();
    ensurePreviewDownloadButton();
    ensurePinOverlay();
    ensureGridToolbar();
    ensureTracks();
    installAndroidBackHandler();
    installBackupPickBridge();
    // 手机端拦截顶栏「添加分类」→ 底部 sheet 表单（调 POST /api/categories/add）
    document.addEventListener('click', (e) => {
      if (!mobileOn) return;
      const target = e.target instanceof Element ? e.target.closest('#btn-add-category') : null;
      if (!target) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      openAddCategorySheet();
    }, true);
    // 手机端唯一入口：主画布「＋ 添加图库」（锁定一级）/ 图库内「＋ 添加子图库」（锁定当前路径）
    document.addEventListener('click', (e) => {
      if (!mobileOn) return;
      const t = e.target instanceof Element ? e.target : null;
      if (!t) return;
      if (t.closest('#btn-mobile-create-lib')) {
        e.preventDefault();
        e.stopImmediatePropagation();
        openAddCategorySheet({ parent: '', lockParent: true });
        return;
      }
      if (t.closest('#btn-add-subalbum')) {
        e.preventDefault();
        e.stopImmediatePropagation();
        openAddCategorySheet({ parent: currentBrowseParentPath(), lockParent: true });
        return;
      }
      if (t.closest('#btn-mobile-import')) {
        e.preventDefault();
        e.stopImmediatePropagation();
        mobileImportPhotos('未分类');
        return;
      }
      if (t.closest('#btn-browse-import')) {
        e.preventDefault();
        e.stopImmediatePropagation();
        const ps = window.photoSorter;
        const rel = normalizeTargetPath((ps && ps.browse && ps.browse.rel) || '');
        mobileImportPhotos(rel || '未分类');
      }
    }, true);
    // 大图浏览态夹层：「开始分类」进入分类态（退出后回到大图并恢复夹层） / 「自定义图库」打开 5 按钮绑定编辑 sheet
    const pvSwitchSort = document.getElementById('preview-switch-sort');
    if (pvSwitchSort) {
      pvSwitchSort.addEventListener('click', () => {
        const ps = window.photoSorter;
        if (ps && typeof ps.previewOpenSort === 'function') {
          Promise.resolve(ps.previewOpenSort()).catch(() => {});
        }
      });
    }
    const pvSwitchQuick = document.getElementById('preview-switch-quickbind');
    if (pvSwitchQuick) {
      pvSwitchQuick.addEventListener('click', () => {
        openQuickBindSheet(0);
      });
    }
    installStageSwipeUp();
    applyMobileMode();
    // Item 116：打开 App 默认直接进入「📱 手机相册」页签（顶部常驻双页签）
    mobileTab = 'phone';
    updateCloudTabState();
    const syncMobileAfterBoot = () => {
      if (document.readyState === 'loading' || !window.photoSorter) return;
      mobileBootReady = true;
      try { syncMobilePreviewCloseId(); } catch (_) {}
      try { installStageSwipeUp(); } catch (_) {}
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', syncMobileAfterBoot);
    window.addEventListener('load', syncMobileAfterBoot);
    setTimeout(syncMobileAfterBoot, 0);
    setTimeout(syncMobileAfterBoot, 250);
    window.addEventListener('resize', applyMobileMode);
    try {
      window.matchMedia('(max-width: 767px)').addEventListener('change', applyMobileMode);
    } catch (_) { /* 老浏览器忽略 */ }
    setInterval(updateActionBar, 250);
    setInterval(updateGridToolbar, 250);
    setInterval(updateConnectionUI, 1200);
    setInterval(syncMobileBackPill, 600);
    setInterval(syncMobileSortModeToggle, 400);
    ensureMobileSortModeToggle();
    updateGridToolbar();
    updateConnectionUI();
    try { checkHostCapabilities(); } catch (_) {}
    setTimeout(() => { try { checkHostCapabilities(); } catch (_) {} }, 900);
    syncMobileBackPill();
    bootstrapQuickButtons();
    refreshQuickTargets(false);
    window.PSMobile = {
      version: 3,
      isMobile: () => mobileOn,
      isReadonly: () => isReadonlyMode(),
      showPinOverlay,
      hidePinOverlay,
      openConnectModal,
      openConnSheet,
      openSettingsSheet,
      closeAllSheets: closeAllMobileSheets,
      openSponsorSheet,
      openBackupPanel,
      closeBackupPanel,
      backupNetworkState,
      backupRunUpload,
      backupMaybeAutoTrigger,
      backupUploadEntry,
      backupNativeUploadTarget,
      normalizeBackupEntries,
      normalizeBackupCheck,
      installBackupPickBridge,
      openMoreSheet: openSettingsSheet,
      getConnectionStatus,
      updateConnectionUI,
      checkHostCapabilities,
      isLegacyHost: () => hostLegacyDetected,
      mapMobileApiErrorText,
      onLegacyHostError: () => showLegacyHostBanner(true),
      disconnectConnection,
      scanSwitchComputer,
      syncMobileBackPill,
      updateActionBar,
      updateGridToolbar,
      syncPreviewTrack,
      syncSortTrack,
      onState,
      onViewChange,
      onSortModeChange,
      syncMobileSortModeToggle,
      renderQuickButtons,
      openAddCategorySheet,
      openPreviewClassifySheet,
      openGridClassifySheet,
      openMobileSortClassify,
      openQuickBindSheet,
      submitAddCategory,
      syncTracks: () => { ensureTracks(); syncPreviewTrack(); syncSortTrack(); },
      getQuickButtons: () => quickButtons.map((b) => ({ ...b })),
      downloadPhoto: downloadPhotoItem,
      downloadCurrentPreview,
      downloadSelectedPhotos,
      rankCandidates,
      candidateKind,
      // Item 115/116 新增：双页签 / 手机相册 / 扫码配对 / 目标图库直投
      setMobileTab,
      getMobileTab: () => mobileTab,
      phoneRefreshView,
      phoneReloadItems,
      phoneBackupAll,
      phoneRunBackup,
      mobileImportPhotos,
      importFilesToTarget,
      applyScannedPairing,
      updateCloudTabState,
      parsePairingPayload: (raw) => (window.PSBeaconBridge && window.PSBeaconBridge.parsePairingPayload
        ? window.PSBeaconBridge.parsePairingPayload(raw) : {}),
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
