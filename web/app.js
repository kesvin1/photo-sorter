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
    unclassified: ['没有未分类照片了', '投喂图库或把新照片/视频放进来，点「重新扫描」就能扫出来。'],
    category: ['这个分类还是空的', '回「我的图库」先进「未分类」，用「分类」把照片/视频放进来。'],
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
    facets: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5.5A1.5 1.5 0 0 1 5.5 4h5A1.5 1.5 0 0 1 12 5.5v5A1.5 1.5 0 0 1 10.5 12h-5A1.5 1.5 0 0 1 4 10.5v-5Zm8 0A1.5 1.5 0 0 1 13.5 4h5A1.5 1.5 0 0 1 20 5.5v5A1.5 1.5 0 0 1 18.5 12h-5A1.5 1.5 0 0 1 12 10.5v-5Zm-8 8A1.5 1.5 0 0 1 5.5 12h5a1.5 1.5 0 0 1 1.5 1.5v5a1.5 1.5 0 0 1-1.5 1.5h-5A1.5 1.5 0 0 1 4 18.5v-5Zm8 0a1.5 1.5 0 0 1 1.5-1.5h5a1.5 1.5 0 0 1 1.5 1.5v5a1.5 1.5 0 0 1-1.5 1.5h-5a1.5 1.5 0 0 1-1.5-1.5v-5Z"/></svg>',
    unclassified: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 6.5A1.5 1.5 0 0 1 4.5 5H9l2 2h8.5A1.5 1.5 0 0 1 21 8.5v9A1.5 1.5 0 0 1 19.5 19h-15A1.5 1.5 0 0 1 3 17.5v-11Zm5 5.2v2h7.2l-2.1 2.1 1.4 1.4 4.5-4.5-4.5-4.5-1.4 1.4 2.1 2.1H8Z"/></svg>',
    skip: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 5h2.2v14H5V5Zm4 7 8.5-6v12L9 12Zm2.2 0 4.3 2.7V9.3L11.2 12Z"/></svg>',
  };

  // Item 115：置顶动作卡片 4 张（未分类 / 收藏夹 / 回收站 / 跳过）
  const ACTION_DEFS = [
    {
      target: '__action:unclassified',
      name: '移到未分类',
      slotLabel: '未分类',
      sub: '绑定后按到该键把当前照片移回「未分类」文件夹（可撤回）并切到下一张',
      icon: 'unclassified',
      tone: 'blue',
    },
    {
      target: '__action:favorite',
      name: '⭐ 复制到收藏夹',
      slotLabel: '⭐收藏',
      sub: '绑定后按到该键把当前照片复制进收藏夹（原照片保留）并切到下一张',
      icon: 'star',
      tone: 'amber',
    },
    {
      target: '__action:trash',
      name: '删除（移入回收站）',
      slotLabel: '删除',
      sub: '绑定后按到该键立刻把当前照片移入内置回收站，可撤回',
      icon: 'trash',
      tone: 'red',
    },
    {
      target: '__action:skip',
      name: '跳过',
      slotLabel: '跳过',
      sub: '绑定后按到该键不移动文件，直接看下一张并记住分类断点',
      icon: 'skip',
      tone: 'slate',
    },
  ];

  // ===========================================================================
  // Item 105 追加：动效偏好 / 删除分类飞影层 / 缩略图源头展开 FLIP / Q 弹按压
  // 纯视觉层，不阻塞任何索引与状态推进；精简动效时全部跳过且不创建额外 DOM。
  // ===========================================================================
  const PSMotion = (() => {
    const STORAGE_KEY = 'ps_reduce_motion';
    const THEME_KEY = 'ps_theme_mode';
    const THEME_MODES = ['auto', 'light', 'dark'];
    const MAX_FLIES = 2;
    const activeFlies = new Set();
    let activeZoom = null;
    let pressEl = null;
    let pressTimer = 0;

    // ---- 三态主题：跟随系统 / 浅色 / 深色（localStorage ps_theme_mode，缺省 auto） ----
    function readThemeMode() {
      let v = '';
      try { v = localStorage.getItem(THEME_KEY) || ''; } catch (_) {}
      if (!THEME_MODES.includes(v)) {
        // Item 114：localStorage 为空时回落到原生 pref（与 MainActivity 冷启动首帧主题保持一致）
        try {
          const native = window.PhotoSorterAndroid;
          const nv = (native && typeof native.getPref === 'function')
            ? String(native.getPref(THEME_KEY) || '') : '';
          if (THEME_MODES.includes(nv)) v = nv;
        } catch (_) {}
      }
      return THEME_MODES.includes(v) ? v : 'auto';
    }
    function writeThemeMode(mode) {
      try { localStorage.setItem(THEME_KEY, mode); } catch (_) {}
    }
    function prefersDarkMedia() {
      try {
        return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
      } catch (_) { return false; }
    }
    function applyTheme() {
      const mode = readThemeMode();
      const dark = mode === 'dark' || (mode === 'auto' && prefersDarkMedia());
      const de = document.documentElement;
      if (de) de.setAttribute('data-theme', dark ? 'dark' : 'light');
      syncThemeControls();
      return dark ? 'dark' : 'light';
    }
    function setThemeMode(mode) {
      const m = THEME_MODES.includes(mode) ? mode : 'auto';
      writeThemeMode(m);
      // Item 114：同步原生主题偏好（MainActivity 冷启动首帧读 photo_sorter_prefs 的 ps_theme_mode）
      try {
        const native = window.PhotoSorterAndroid;
        if (native && typeof native.setPref === 'function') native.setPref(THEME_KEY, m);
      } catch (_) {}
      const theme = applyTheme();
      try {
        window.dispatchEvent(new CustomEvent('ps-theme-change', { detail: { mode: m, theme } }));
      } catch (_) {}
      return m;
    }
    function syncThemeControls() {
      const mode = readThemeMode();
      document.querySelectorAll('[data-theme-mode]').forEach((el) => {
        const on = String(el.dataset.themeMode || '') === mode;
        el.classList.toggle('is-active', on);
        el.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
    }
    function syncMotionControls() {
      const reduced = isReduced();
      document.querySelectorAll('[data-motion-toggle]').forEach((el) => {
        if (el.checked !== reduced) el.checked = reduced;
      });
    }
    function installThemeMotionControls() {
      if (installThemeMotionControls.installed) return;
      installThemeMotionControls.installed = true;
      document.addEventListener('click', (e) => {
        const el = e.target instanceof Element ? e.target.closest('[data-theme-mode]') : null;
        if (!el) return;
        const mode = String(el.dataset.themeMode || '');
        if (!THEME_MODES.includes(mode)) return;
        e.preventDefault();
        setThemeMode(mode);
      });
      document.addEventListener('change', (e) => {
        const el = e.target instanceof Element ? e.target.closest('[data-motion-toggle]') : null;
        if (!el) return;
        setReduceMotion(!!el.checked);
        syncMotionControls();
      });
      window.addEventListener('ps-theme-change', syncThemeControls);
      window.addEventListener('ps-motion-change', syncMotionControls);
      if (window.matchMedia) {
        try {
          const tmq = window.matchMedia('(prefers-color-scheme: dark)');
          const onThemeChange = () => {
            if (readThemeMode() === 'auto') applyTheme();
          };
          if (tmq.addEventListener) tmq.addEventListener('change', onThemeChange);
          else if (tmq.addListener) tmq.addListener(onThemeChange);
        } catch (_) {}
      }
      // 兜底轮询：后台标签页/部分 WebView 不派发 matchMedia change 时也保持跟随系统实时联动
      try {
        setInterval(() => {
          if (readThemeMode() !== 'auto') return;
          const should = prefersDarkMedia() ? 'dark' : 'light';
          if (document.documentElement.getAttribute('data-theme') !== should) applyTheme();
        }, 400);
      } catch (_) {}
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden && readThemeMode() === 'auto') applyTheme();
      });
      syncThemeControls();
      syncMotionControls();
    }

    function readStored() {
      try {
        const v = localStorage.getItem(STORAGE_KEY);
        return v === '1' || v === '0' ? v : null;
      } catch (_) { return null; }
    }
    function writeStored(on) {
      try { localStorage.setItem(STORAGE_KEY, on ? '1' : '0'); } catch (_) {}
    }
    function prefersReducedMedia() {
      try {
        return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
      } catch (_) { return false; }
    }
    function applyPreference() {
      const stored = readStored();
      const sys = prefersReducedMedia();
      const reduce = stored === '1' || (stored !== '0' && sys);
      const de = document.documentElement;
      if (!de) return reduce;
      de.classList.toggle('ps-reduce-motion', reduce);
      if (reduce) de.setAttribute('data-reduce-motion', '1');
      else de.removeAttribute('data-reduce-motion');
      de.classList.toggle('ps-force-motion', stored === '0');
      return reduce;
    }
    function isReduced() {
      const de = document.documentElement;
      if (!de) return false;
      if (de.classList.contains('ps-reduce-motion')) return true;
      return prefersReducedMedia() && !de.classList.contains('ps-force-motion');
    }
    // 动画期间（fly/zoom/modal/sheet）在 <html> 上挂 .ps-animating，临时关闭大面积容器 blur；
    // 所有动画结束（无 hold）后自动移除恢复。
    const animHolds = new Set();
    function syncAnimating() {
      const de = document.documentElement;
      if (!de) return;
      const on = activeFlies.size > 0 || !!activeZoom || animHolds.size > 0;
      de.classList.toggle('ps-animating', on);
    }
    function holdAnimating(ms = 200) {
      if (isReduced()) return () => {};
      const token = {};
      animHolds.add(token);
      syncAnimating();
      const release = () => {
        if (!animHolds.delete(token)) return;
        syncAnimating();
      };
      const timer = setTimeout(release, Math.max(40, Number(ms) || 200));
      return () => { clearTimeout(timer); release(); };
    }
    function finishZoom() {
      if (!activeZoom) return;
      const z = activeZoom;
      activeZoom = null;
      if (z.timer) clearTimeout(z.timer);
      if (z.raf1) cancelAnimationFrame(z.raf1);
      if (z.raf2) cancelAnimationFrame(z.raf2);
      z.cancelled = true;
      if (z.layer && z.layer.parentNode) z.layer.parentNode.removeChild(z.layer);
      if (z.clone && z.clone.parentNode) z.clone.parentNode.removeChild(z.clone);
      if (z.stage) z.stage.classList.remove('ps-zoom-pending');
      if (z.modal) z.modal.classList.remove('ps-zoom-opening');
      syncAnimating();
    }
    function finishFly(entry) {
      if (!entry) return;
      if (entry.timer) { clearTimeout(entry.timer); entry.timer = 0; }
      if (entry.el && entry.el.parentNode) entry.el.parentNode.removeChild(entry.el);
      activeFlies.delete(entry);
      syncAnimating();
    }
    function finishAllFlies() {
      Array.from(activeFlies).forEach(finishFly);
      syncAnimating();
    }
    function setReduceMotion(on) {
      writeStored(!!on);
      const reduce = applyPreference();
      if (reduce) { finishAllFlies(); finishZoom(); }
      try {
        window.dispatchEvent(new CustomEvent('ps-motion-change', { detail: { reduce, enabled: !!on } }));
      } catch (_) {}
      return reduce;
    }
    if (window.matchMedia) {
      try {
        const mq = window.matchMedia('(prefers-reduced-motion: reduce)');
        const onChange = () => {
          const stored = readStored();
          if (stored === '1' || stored === '0') return;   // 用户开关优先
          applyPreference();
          if (isReduced()) { finishAllFlies(); finishZoom(); }
        };
        if (mq.addEventListener) mq.addEventListener('change', onChange);
        else if (mq.addListener) mq.addListener(onChange);
      } catch (_) {}
    }
    applyPreference();
    applyTheme();

    // ---- 矩形/可见性（写入前集中读取） ----
    function readRect(el) {
      if (!el) return null;
      const r = el.getBoundingClientRect();
      if (!r || r.width < 1 || r.height < 1) return null;
      return { left: r.left, top: r.top, width: r.width, height: r.height, right: r.right, bottom: r.bottom };
    }
    function rectVisible(rect, margin = 0) {
      if (!rect) return false;
      const vw = window.innerWidth || 1;
      const vh = window.innerHeight || 1;
      return rect.right > -margin && rect.left < vw + margin
        && rect.bottom > -margin && rect.top < vh + margin;
    }
    function elementVisible(el) {
      if (!el || !el.isConnected) return false;
      let node = el;
      while (node && node.nodeType === 1) {
        const cs = getComputedStyle(node);
        if (cs.display === 'none' || cs.visibility === 'hidden') return false;
        node = node.parentElement;
      }
      return rectVisible(readRect(el), 8);
    }
    function resolveTarget(target) {
      if (!target) return null;
      if (typeof target === 'string') {
        const el = document.querySelector(target);
        return el && elementVisible(el) ? { el, rect: readRect(el) } : null;
      }
      if (target instanceof Element) {
        if (!elementVisible(target)) return null;
        const r = readRect(target);
        return r ? { el: target, rect: r } : null;
      }
      if (typeof target === 'object') {
        if (target.rect && target.rect.width > 0 && target.rect.height > 0) {
          const r = target.rect;
          const norm = {
            left: r.left, top: r.top, width: r.width, height: r.height,
            right: r.left + r.width, bottom: r.top + r.height,
          };
          if (rectVisible(norm, 8)) return { el: target.el || null, rect: norm };
        }
        if (target.el && elementVisible(target.el)) {
          const r = readRect(target.el);
          if (r) return { el: target.el, rect: r };
        }
      }
      return null;
    }
    function fallbackTargetRect() {
      const bars = ['#mobile-action-bar', '#ps-grid-toolbar', '.filmstrip-bar', '.mobile-quick-buttons'];
      for (const sel of bars) {
        const el = document.querySelector(sel);
        if (el && elementVisible(el)) {
          const r = readRect(el);
          if (r) return r;
        }
      }
      const vw = window.innerWidth || 400;
      const vh = window.innerHeight || 800;
      return { left: vw / 2 - 24, top: vh - 44, width: 48, height: 48, right: vw / 2 + 24, bottom: vh + 4 };
    }
    function resolveFlyTargetEls(flyTarget) {
      const resolved = resolveTarget(flyTarget);
      if (resolved) return resolved;
      return { el: null, rect: fallbackTargetRect() };
    }

    // ---- 源图快照 ----
    function snapshotSrc(img) {
      const src = img.currentSrc || img.getAttribute('src') || img.src || '';
      if (!src) return '';
      // P2P blob URL 可能随原元素移除被回收：用 canvas 固定一帧，绝不提前 revoke 原 URL
      if (src.startsWith('blob:')) {
        try {
          const iw = img.naturalWidth || 0;
          const ih = img.naturalHeight || 0;
          if (iw > 0 && ih > 0) {
            const scale = Math.min(1, 720 / iw);
            const canvas = document.createElement('canvas');
            canvas.width = Math.max(1, Math.round(iw * scale));
            canvas.height = Math.max(1, Math.round(ih * scale));
            const ctx = canvas.getContext('2d');
            if (ctx) {
              ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
              return canvas.toDataURL('image/jpeg', 0.86);
            }
          }
        } catch (_) { /* 回退原 src */ }
      }
      return src;
    }
    function sourceFromImg(img) {
      if (!img || !img.isConnected) return null;
      const rect = readRect(img);
      if (!rect) return null;
      const cs = getComputedStyle(img);
      let radius = cs.borderTopLeftRadius || '0px';
      if (parseFloat(radius) === 0 && img.parentElement) {
        const pr = getComputedStyle(img.parentElement).borderTopLeftRadius;
        if (pr && parseFloat(pr) > 0) radius = pr;
      }
      return {
        img, src: snapshotSrc(img), rect,
        objectFit: cs.objectFit || 'cover', radius,
      };
    }
    function sourceFromElement(el) {
      if (!el) return null;
      if (el.tagName === 'IMG') return sourceFromImg(el);
      if (el.tagName === 'VIDEO') {
        const poster = el.getAttribute('poster') || '';
        const rect = readRect(el);
        if (!poster || !rect) return null;
        return { img: el, src: poster, rect, objectFit: 'contain', radius: '14px' };
      }
      const img = el.querySelector && el.querySelector('img');
      if (img) return sourceFromImg(img);
      return null;
    }
    function resolveSource(source) {
      if (!source) return null;
      if (source instanceof Element) return sourceFromElement(source);
      if (source.img && source.img.isConnected) {
        if (!source.rect) return sourceFromImg(source.img);
        const cs = getComputedStyle(source.img);
        return {
          img: source.img,
          src: source.src || snapshotSrc(source.img),
          rect: source.rect,
          objectFit: source.objectFit || cs.objectFit || 'cover',
          radius: source.radius || cs.borderTopLeftRadius || '0px',
        };
      }
      if (source.src && source.rect) return source;
      return null;
    }

    function clamp(n, min, max) { return Math.max(min, Math.min(max, n)); }

    // ---- 飞影层：删除 / 分类飞向目标按钮 ----
    function flyToTarget(opts = {}) {
      if (isReduced()) return null;
      const source = resolveSource(opts.source);
      if (!source || !source.src || !source.rect) return null;
      const s = source.rect;
      const t = resolveFlyTargetEls(opts.target).rect;
      // 连续触发：上一个飞影层立刻跳到终态并移除（同时最多 1 个，硬上限 2）
      finishAllFlies();
      const scale = clamp(Math.min(t.width / s.width, t.height / s.height), 0.08, opts.maxScale || 0.14);
      const dx = (t.left + t.width / 2) - (s.left + s.width / 2);
      const dy = (t.top + t.height / 2) - (s.top + s.height / 2);
      const duration = opts.duration || 180;
      const el = document.createElement('img');
      el.className = 'ps-motion-overlay ps-fly-clone';
      el.alt = '';
      el.draggable = false;
      el.decoding = 'async';
      el.dataset.psMotion = 'fly';
      el.src = source.src;
      el.style.left = `${s.left}px`;
      el.style.top = `${s.top}px`;
      el.style.width = `${s.width}px`;
      el.style.height = `${s.height}px`;
      el.style.objectFit = source.objectFit || 'cover';
      el.style.borderRadius = source.radius || '12px';
      el.style.setProperty('--fly-dx', `${dx}px`);
      el.style.setProperty('--fly-dy', `${dy}px`);
      el.style.setProperty('--fly-scale', String(scale));
      el.style.setProperty('--fly-duration', `${duration}ms`);
      document.body.appendChild(el);
      const entry = { el, timer: 0 };
      activeFlies.add(entry);
      syncAnimating();
      while (activeFlies.size > MAX_FLIES) {
        const oldest = activeFlies.values().next().value;
        if (oldest === entry) break;
        finishFly(oldest);
      }
      const cleanup = () => finishFly(entry);
      el.addEventListener('animationend', cleanup, { once: true });
      entry.timer = setTimeout(cleanup, duration + 80);
      return el;
    }

    function currentPreviewImage() {
      const stage = document.querySelector('#preview-modal .preview-stage');
      if (!stage) return null;
      const slides = stage.querySelectorAll('.prerender-slide');
      for (const sl of slides) {
        if (sl.dataset.offset === '0') {
          const im = sl.querySelector('img');
          if (im && (im.getAttribute('src') || im.currentSrc)) return im;
        }
      }
      const img = stage.querySelector('#preview-img');
      if (img && !img.classList.contains('hidden') && (img.getAttribute('src') || img.currentSrc)) return img;
      const vid = stage.querySelector('#preview-video');
      if (vid && !vid.classList.contains('hidden')) return vid;
      return null;
    }
    function currentSortImage() {
      const stage = document.querySelector('#sort-stage');
      if (!stage) return null;
      const slides = stage.querySelectorAll('.prerender-slide');
      for (const sl of slides) {
        if (sl.dataset.offset === '0') {
          const im = sl.querySelector('img');
          if (im && (im.getAttribute('src') || im.currentSrc)) return im;
        }
      }
      const img = stage.querySelector('#sort-img');
      if (img && !img.classList.contains('hidden') && (img.getAttribute('src') || img.currentSrc)) return img;
      const vid = stage.querySelector('#sort-video');
      if (vid && !vid.classList.contains('hidden')) return vid;
      return null;
    }
    function flyFromStage(kind, target) {
      if (isReduced()) return null;
      const el = kind === 'preview' ? currentPreviewImage() : currentSortImage();
      const source = sourceFromElement(el);
      if (!source) return null;
      return flyToTarget({ source, target });
    }
    function flyFromElement(el, target) {
      if (isReduced()) return null;
      const source = sourceFromElement(el);
      if (!source) return null;
      return flyToTarget({ source, target });
    }

    // ---- 缩略图 ↔ 大图源头展开/缩回 ----
    function findVisibleThumb(photoId, kind) {
      const id = String(photoId || '');
      if (!id) return null;
      try {
        const cards = Array.from(document.querySelectorAll(`.photo-card[data-id="${CSS.escape(id)}"]`));
        for (const card of cards) {
          if (!elementVisible(card)) continue;
          const img = card.querySelector('img');
          if (img && elementVisible(img)) return sourceFromImg(img);
        }
        if (kind === 'preview') {
          const item = document.querySelector(`#filmstrip .film-item[data-id="${CSS.escape(id)}"]`);
          if (item) {
            const img = item.querySelector('img');
            if (img && !elementVisible(img)) {
              // 缩略图条先瞬时滚到可见，再取 rect（按滚动偏移推算）
              const strip = item.closest('#filmstrip');
              if (strip) {
                const sr = strip.getBoundingClientRect();
                const ir = item.getBoundingClientRect();
                const delta = (ir.left - sr.left) + strip.scrollLeft;
                strip.scrollLeft = Math.max(0, delta - (strip.clientWidth - item.offsetWidth) / 2);
              }
            }
            if (img && elementVisible(img)) return sourceFromImg(img);
          }
        }
      } catch (_) {}
      return null;
    }
    function containRect(stageRect, aspect, maxHOverride) {
      let maxW = Math.max(20, stageRect.width - 16);
      let maxH = Math.max(20, stageRect.height - 16);
      if (maxHOverride && maxHOverride > 0) maxH = Math.min(maxH, maxHOverride);
      if (!aspect || !Number.isFinite(aspect) || aspect <= 0) aspect = 4 / 3;
      let w = maxW;
      let h = w / aspect;
      if (h > maxH) { h = maxH; w = h * aspect; }
      const cx = stageRect.left + stageRect.width / 2;
      const cy = stageRect.top + stageRect.height / 2;
      return { left: cx - w / 2, top: cy - h / 2, width: w, height: h, right: cx + w / 2, bottom: cy + h / 2 };
    }
    function parseMaxPx(v) {
      if (!v || !String(v).endsWith('px')) return 0;
      const n = parseFloat(v);
      return Number.isFinite(n) ? n : 0;
    }
    function aspectOf(source) {
      if (source && source.img) {
        const iw = source.img.naturalWidth || 0;
        const ih = source.img.naturalHeight || 0;
        if (iw > 0 && ih > 0) return iw / ih;
      }
      return 4 / 3;
    }
    function previewStageTargetRect(source) {
      const stage = document.querySelector('#preview-modal .preview-stage');
      if (!stage) return null;
      const stageRect = readRect(stage);
      if (!stageRect) return null;
      const curImg = currentPreviewImage();
      if (curImg && curImg.tagName === 'IMG') {
        if (curImg.complete && curImg.naturalWidth > 0) {
          const r = readRect(curImg);
          if (r) return { rect: r, stage };
        }
        const cs = getComputedStyle(curImg);
        const maxH = parseMaxPx(cs.maxHeight);
        const aspect = (curImg.naturalWidth && curImg.naturalHeight)
          ? curImg.naturalWidth / curImg.naturalHeight : aspectOf(source);
        return { rect: containRect(stageRect, aspect, maxH), stage };
      }
      return { rect: containRect(stageRect, aspectOf(source), 0), stage };
    }
    // FLIP 读写分帧：rAF1 只读 rect，rAF2 只写克隆层/class，避免同一帧 read→write→read。
    function openPreviewZoom(source) {
      if (isReduced()) { finishZoom(); return null; }
      const src = resolveSource(source);
      if (!src || !src.src || !src.rect) return null;
      const modal = document.querySelector('#preview-modal');
      if (!modal || modal.classList.contains('hidden')) return null;
      finishZoom();
      const z = { clone: null, layer: null, stage: null, modal, timer: 0, raf1: 0, raf2: 0, cancelled: false };
      activeZoom = z;
      syncAnimating();
      z.raf1 = requestAnimationFrame(() => {
        z.raf1 = 0;
        if (activeZoom !== z || z.cancelled) return;
        const targetInfo = previewStageTargetRect(src);   // 读阶段：一次读完 stage/当前图 rect
        if (!targetInfo) { finishZoom(); return; }
        const tr = targetInfo.rect;
        const sr = src.rect;
        const dx = (sr.left + sr.width / 2) - (tr.left + tr.width / 2);
        const dy = (sr.top + sr.height / 2) - (tr.top + tr.height / 2);
        const sx = sr.width / tr.width;
        const sy = sr.height / tr.height;
        z.raf2 = requestAnimationFrame(() => {
          z.raf2 = 0;
          if (activeZoom !== z || z.cancelled) return;
          const clone = document.createElement('img');
          clone.className = 'ps-motion-overlay ps-zoom-clone is-opening';
          clone.dataset.psMotion = 'zoom-open';
          clone.alt = '';
          clone.draggable = false;
          clone.decoding = 'async';
          clone.src = src.src;
          clone.style.left = `${tr.left}px`;
          clone.style.top = `${tr.top}px`;
          clone.style.width = `${tr.width}px`;
          clone.style.height = `${tr.height}px`;
          clone.style.borderRadius = src.radius || '14px';
          clone.style.setProperty('--zoom-dx', `${dx}px`);
          clone.style.setProperty('--zoom-dy', `${dy}px`);
          clone.style.setProperty('--zoom-sx', String(sx));
          clone.style.setProperty('--zoom-sy', String(sy));
          clone.style.setProperty('--zoom-duration', '180ms');
          document.body.appendChild(clone);
          targetInfo.stage.classList.add('ps-zoom-pending');
          modal.classList.add('ps-zoom-opening');
          z.clone = clone;
          z.stage = targetInfo.stage;
          const cleanup = () => {
            if (activeZoom !== z) {
              if (clone.parentNode) clone.parentNode.removeChild(clone);
              return;
            }
            finishZoom();
          };
          // Item 114：FLIP clone 保留到 slide 原图 complete && naturalWidth > 0 再淡出（2500ms 兜底），
          // 避免 180ms 动画结束就撤 clone 时大图还没到，露出空白舞台闪一下。
          const targetImageReady = () => {
            const big = currentPreviewImage();
            if (!big) return false;
            if (big.tagName !== 'IMG') return true;
            return !!(big.complete && big.naturalWidth > 0);
          };
          const fadeOutClone = () => {
            if (activeZoom !== z || z.cancelled) return;
            if (!clone.classList.contains('is-fade')) {
              clone.classList.remove('is-opening');
              clone.classList.add('is-fade');
            }
            clone.addEventListener('animationend', cleanup, { once: true });
            z.timer = setTimeout(cleanup, 200);
          };
          let holdStarted = false;
          const holdUntilReady = () => {
            if (holdStarted || activeZoom !== z || z.cancelled) return;
            holdStarted = true;
            if (z.timer) { clearTimeout(z.timer); z.timer = 0; }
            if (targetImageReady()) { cleanup(); return; }
            const startedAt = Date.now();
            const wait = setInterval(() => {
              if (activeZoom !== z || z.cancelled) { clearInterval(wait); return; }
              if (targetImageReady() || Date.now() - startedAt >= 2500) {
                clearInterval(wait);
                fadeOutClone();
              }
            }, 50);
          };
          clone.addEventListener('animationend', holdUntilReady, { once: true });
          z.timer = setTimeout(holdUntilReady, 180 + 80);
        });
      });
      return null;
    }
    function closePreviewZoom(photo) {
      if (isReduced()) { finishZoom(); return null; }
      const bigEl = currentPreviewImage();
      const big = sourceFromElement(bigEl);           // 读阶段：先读完 rect
      if (!big) return null;
      const thumb = findVisibleThumb(photo && photo.id, 'preview');
      finishZoom();
      const layer = document.createElement('div');
      layer.className = 'ps-motion-overlay ps-zoom-layer';
      layer.dataset.psMotion = 'zoom-close';
      const backdrop = document.createElement('div');
      backdrop.className = 'ps-zoom-backdrop' + (document.body.classList.contains('mobile-ui') ? ' is-mobile' : '');
      layer.appendChild(backdrop);
      const clone = document.createElement('img');
      clone.className = 'ps-motion-overlay ps-zoom-clone is-closing';
      clone.dataset.psMotion = 'zoom-close';
      clone.alt = '';
      clone.draggable = false;
      clone.decoding = 'async';
      clone.src = big.src;
      const br = big.rect;
      clone.style.left = `${br.left}px`;
      clone.style.top = `${br.top}px`;
      clone.style.width = `${br.width}px`;
      clone.style.height = `${br.height}px`;
      clone.style.borderRadius = big.radius || '14px';
      let dx = 0;
      let dy = 0;
      let sx = 0.9;
      let sy = 0.9;
      if (thumb && thumb.rect && rectVisible(thumb.rect, 12)) {
        const tr = thumb.rect;
        dx = (tr.left + tr.width / 2) - (br.left + br.width / 2);
        dy = (tr.top + tr.height / 2) - (br.top + br.height / 2);
        sx = tr.width / br.width;
        sy = tr.height / br.height;
        clone.style.borderRadius = thumb.radius || '12px';
      } else {
        clone.classList.remove('is-closing');
        clone.classList.add('is-fade');
      }
      clone.style.setProperty('--zoom-dx', `${dx}px`);
      clone.style.setProperty('--zoom-dy', `${dy}px`);
      clone.style.setProperty('--zoom-sx', String(sx));
      clone.style.setProperty('--zoom-sy', String(sy));
      clone.style.setProperty('--zoom-duration', '180ms');
      layer.appendChild(clone);
      document.body.appendChild(layer);
      const z = { clone, layer, stage: null, modal: null, timer: 0, raf1: 0, raf2: 0, cancelled: false };
      activeZoom = z;
      syncAnimating();
      const cleanup = () => {
        if (activeZoom !== z) return;
        finishZoom();
      };
      clone.addEventListener('animationend', cleanup, { once: true });
      z.timer = setTimeout(cleanup, 180 + 80);
      return layer;
    }

    // ---- 按压类名 + 松手 Q 弹（纯视觉，不阻塞逻辑） ----
    const PRESS_SELECTOR = 'button, .btn, .pill-btn, .cat-card, .photo-card, .hk-row, .film-item, .slot, .classify-choice, .media-filter-btn, .mode-btn, .hk-crumb, .quick-edit-btn, .quick-btn, .ms-target, .ms-option';
    function compact(el) {
      if (!(el instanceof Element)) return null;
      return el.closest(PRESS_SELECTOR);
    }
    function clearPress() {
      if (pressTimer) { clearTimeout(pressTimer); pressTimer = 0; }
      if (pressEl) { pressEl.classList.remove('ps-pressing'); pressEl = null; }
    }
    // 松手：不强制 reflow、不放大过 1；只做单调收敛（.97→1），松手平滑回到 1
    function markPop(el) {
      if (!el || isReduced() || !el.isConnected) return;
      if (el.classList.contains('is-popping')) return;
      el.classList.add('is-popping');
      let done = false;
      const cleanup = () => {
        if (done) return;
        done = true;
        el.classList.remove('is-popping');
        el.removeEventListener('animationend', cleanup);
        clearTimeout(timer);
      };
      const timer = setTimeout(cleanup, 200);
      el.addEventListener('animationend', cleanup, { once: true });
    }
    function installPressFeedback() {
      if (installPressFeedback.installed) return;
      installPressFeedback.installed = true;
      document.addEventListener('pointerdown', (e) => {
        if (isReduced()) return;
        if (e.pointerType === 'mouse' && e.button !== 0) return;
        const el = compact(e.target);
        if (!el || el.disabled) return;
        clearPress();
        pressEl = el;
        el.classList.add('ps-pressing');
        pressTimer = setTimeout(() => {
          if (pressEl === el) el.classList.remove('ps-pressing');
          pressEl = null;
          pressTimer = 0;
        }, 220);
      }, true);
      const release = () => {
        const el = pressEl;
        clearPress();
        if (el && el.isConnected) markPop(el);
      };
      document.addEventListener('pointerup', release, true);
      document.addEventListener('pointercancel', clearPress, true);
    }

    // 手机端 toast 定位：单槽动态避让——有底部操作栏时抬到栏顶上方 8px，无底栏离底 24px；
    // 同时避开快捷键条/缩略图胶片条，绝不盖住「已选 N」那行。
    // Item 108 审图修订：浮层（底部 sheet / 居中 modal）近乎占满屏时，toast 兜底放顶部安全区下，
    // 保证不与浮层关闭/底部按钮 rect 相交。
    function toastOverlaySurface() {
      const modals = document.querySelectorAll('.modal:not(.hidden):not(.is-closing) .modal-card');
      for (const card of modals) {
        const cs = getComputedStyle(card);
        if (cs.display === 'none' || cs.visibility === 'hidden') continue;
        const r = card.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) return card;
      }
      for (const ov of document.querySelectorAll('.mobile-sheet-overlay')) {
        if (ov.classList.contains('is-closing')) continue;
        const ovCs = getComputedStyle(ov);
        if (ovCs.display === 'none' || ovCs.visibility === 'hidden') continue;
        const sh = ov.querySelector('.mobile-sheet');
        if (!sh) continue;
        const sr = sh.getBoundingClientRect();
        if (sr.width > 0 && sr.height > 0) return sh;
      }
      return null;
    }
    function toastCloseRect(surface, vh) {
      if (!surface) return null;
      let best = null;
      surface.querySelectorAll('button, a.btn').forEach((btn) => {
        const cs = getComputedStyle(btn);
        if (cs.display === 'none' || cs.visibility === 'hidden') return;
        const r = btn.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return;
        if (r.bottom <= 0 || r.top >= vh) return;
        const id = String(btn.id || '').toLowerCase();
        const cls = String(btn.className || '').toLowerCase();
        const text = String(btn.textContent || '').replace(/\s+/g, '');
        const isClose = /(close|cancel)$/.test(id) || id.includes('-close')
          || cls.includes('ms-cancel') || /^(关闭|取消|完成)$/.test(text);
        if (!isClose) return;
        if (!best || r.bottom > best.bottom) best = r;
      });
      return best;
    }
    function positionToast(el) {
      if (!el) return;
      const mobile = document.documentElement.classList.contains('mobile-ui')
        || (() => { try { return window.matchMedia && window.matchMedia('(max-width: 767px)').matches; } catch (_) { return false; } })();
      const wrap = el.parentElement;
      if (!wrap) return;
      if (!mobile) { wrap.style.bottom = ''; wrap.style.top = ''; return; }
      const vh = window.innerHeight || document.documentElement.clientHeight || 0;
      if (!vh) return;
      const h = el.offsetHeight || 38;
      const TOP_SAFE = 12;
      // 有底部 sheet / modal 浮层时：优先抬到浮层顶边上方 10px；浮层近乎占满屏（top < 120）
      // 或上方放不下时，兜底放到顶部安全区下（或关闭按钮上方），确保不与关闭按钮相交。
      const surface = toastOverlaySurface();
      if (surface) {
        const sr = surface.getBoundingClientRect();
        const closeRect = toastCloseRect(surface, vh);
        const fitsAbove = sr.top >= 120 && (sr.top - h - 10 >= TOP_SAFE);
        if (fitsAbove) {
          wrap.style.top = '';
          wrap.style.bottom = `${Math.round(vh - sr.top + 10)}px`;
          return;
        }
        const topRectBottom = TOP_SAFE + h;
        const hitsClose = closeRect
          && !(topRectBottom <= closeRect.top - 6 || TOP_SAFE >= closeRect.bottom + 6);
        if (!hitsClose) {
          wrap.style.bottom = 'auto';
          wrap.style.top = 'calc(env(safe-area-inset-top, 0px) + 12px)';
          return;
        }
        if (closeRect && closeRect.top < vh / 2) {
          wrap.style.bottom = 'auto';
          wrap.style.top = `${Math.ceil(closeRect.bottom + 12)}px`;
        } else if (closeRect) {
          const bottomOffset = Math.max(8, vh - closeRect.top + 12);
          wrap.style.top = '';
          wrap.style.bottom = `calc(${Math.round(bottomOffset)}px + env(safe-area-inset-bottom, 0px))`;
        } else {
          wrap.style.bottom = 'auto';
          wrap.style.top = 'calc(env(safe-area-inset-top, 0px) + 12px)';
        }
        return;
      }
      wrap.style.top = '';
      let barTop = null;
      for (const sel of ['#mobile-action-bar:not(.hidden)', '#ps-grid-toolbar:not(.hidden)']) {
        const bar = document.querySelector(sel);
        if (!bar) continue;
        const cs = getComputedStyle(bar);
        if (cs.display === 'none' || cs.visibility === 'hidden') continue;
        const r = bar.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.bottom <= vh + 2) {
          barTop = barTop === null ? r.top : Math.min(barTop, r.top);
        }
      }
      let bottomY = barTop === null ? vh - 24 : barTop - 8;
      const avoid = [];
      for (const sel of ['.mobile-quick-buttons:not(.hidden)', '.filmstrip-bar']) {
        const node = document.querySelector(sel);
        if (!node) continue;
        const cs = getComputedStyle(node);
        if (cs.display === 'none' || cs.visibility === 'hidden') continue;
        const r = node.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.bottom <= vh + 2 && r.top > 60) avoid.push(r);
      }
      for (let guard = 0; guard < 4; guard += 1) {
        const top = bottomY - h;
        const bottom = bottomY;
        const hit = avoid.find((r) => bottom > r.top - 2 && top < r.bottom + 2);
        if (!hit) break;
        bottomY = hit.top - 8;
      }
      bottomY = Math.max(h + 12, bottomY);
      const bottomOffset = Math.max(8, vh - bottomY);
      wrap.style.bottom = `calc(${bottomOffset}px + env(safe-area-inset-bottom, 0px))`;
    }

    return {
      STORAGE_KEY,
      THEME_KEY,
      isReduced,
      applyPreference,
      setReduceMotion,
      readStored,
      readThemeMode,
      setThemeMode,
      applyTheme,
      syncThemeControls,
      syncMotionControls,
      installThemeMotionControls,
      holdAnimating,
      positionToast,
      readRect,
      rectVisible,
      elementVisible,
      resolveTarget,
      flyToTarget,
      flyFromStage,
      flyFromElement,
      currentPreviewImage,
      currentSortImage,
      findVisibleThumb,
      openPreviewZoom,
      closePreviewZoom,
      finishZoom,
      finishAllFlies,
      installPressFeedback,
    };
  })();
  window.PSMotion = PSMotion;
  try { PSMotion.installPressFeedback(); } catch (_) {}
  try { PSMotion.installThemeMotionControls(); } catch (_) {}

  // 飞影目标解析：优先可见的操作按钮/槽位，找不到则交给 PSMotion 兜底到底部栏/画面下方
  function defaultClassifyTargetEl() {
    const sels = [
      '#ps-grid-classify:not([disabled])',
      '#mobile-action-bar:not(.hidden) button[data-action="classify"]',
      '#btn-classify-selected',
      '#preview-classify',
    ];
    for (const sel of sels) {
      const el = document.querySelector(sel);
      if (el && PSMotion.elementVisible(el)) return el;
    }
    return null;
  }
  function defaultDeleteTargetEl() {
    const sels = [
      '#ps-grid-delete:not([disabled])',
      '#mobile-action-bar:not(.hidden) button[data-action="delete"]',
      '#btn-delete-selected',
      '#preview-delete',
    ];
    for (const sel of sels) {
      const el = document.querySelector(sel);
      if (el && PSMotion.elementVisible(el)) return el;
    }
    return null;
  }
  function slotElementFor(targetPath, hotkey) {
    const slots = Array.from(document.querySelectorAll('#hotkey-slots .slot'));
    if (targetPath) {
      const hit = slots.find((el) => el.dataset.target === targetPath || el.dataset.folder === targetPath);
      if (hit) return hit;
    }
    if (hotkey) {
      const low = String(hotkey).toLowerCase();
      const hit = slots.find((el) => String(el.dataset.hotkey || '').toLowerCase() === low);
      if (hit) return hit;
    }
    return null;
  }
  function flySelectedCards(ids, targetEl) {
    if (PSMotion.isReduced()) return null;
    const list = Array.isArray(ids) ? ids : [];
    for (const id of list) {
      let img = null;
      try {
        const card = document.querySelector(`.photo-card[data-id="${CSS.escape(String(id))}"]`);
        img = card && card.querySelector('img');
      } catch (_) { img = null; }
      if (img && PSMotion.elementVisible(img)) {
        return PSMotion.flyFromElement(img, targetEl || defaultClassifyTargetEl());
      }
    }
    return null;
  }

  const S = {
    view: 'boot',
    state: null,
    multi: false,
    selection: new Set(),
    anchorKey: '',
    cards: {},
    browse: null,
    timeline: null,
    unclassified: null,
    favorites: null,
    vlib: null,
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
  const isActionCategory = (c) => !!c && String(c.folder || c.target || c.path || c.id || '')
    .trim().startsWith('__action:');
  const enabledCategories = () => ((S.state && S.state.counts && S.state.counts.categories) || [])
    .filter((c) => c.enabled && !isActionCategory(c));
  const hotkeySlots = () => enabledCategories().filter((c) => !!String(c.hotkey || '').trim());
  const topCategories = () => enabledCategories()
    .filter((c) => c.is_top !== false && !String(c.folder || '').includes('/'));

  function matchHotkey(e) {
    const result = hotkeyFromEvent(e);
    if (!result.hotkey) return null;
    const low = result.hotkey.toLowerCase();
    return hotkeySlots().find((c) => String(c.hotkey || '').toLowerCase() === low) || null;
  }

  // 从 /api/state 兼容读取动作快捷键：既支持 categories 里的 __action:* 条目，
  // 也支持 action_hotkeys / actions 等 map/array；字段名有细微出入时尽量 || 兜底。
  function getActionBindings() {
    const out = {};
    const st = S.state || {};
    const put = (target, hotkey) => {
      const t = String(target || '').trim();
      if (!t.startsWith('__action:')) return;
      const hk = String(hotkey || '').trim();
      if (hk) out[t.toLowerCase()] = hk;
    };
    const lists = [st.categories, st.action_categories,
      st.counts && st.counts.categories].filter(Array.isArray);
    lists.forEach((list) => list.forEach((c) => {
      if (!c || typeof c !== 'object') return;
      const t = String(c.target || c.folder || c.path || c.id || '').trim();
      if (t.toLowerCase().startsWith('__action:')) put(t, c.hotkey);
    }));
    ['action_hotkeys', 'actions', 'hotkey_actions', 'quick_actions'].forEach((key) => {
      const m = st[key];
      if (!m) return;
      if (Array.isArray(m)) {
        m.forEach((it) => {
          if (!it || typeof it !== 'object') return;
          put(it.target || it.folder || it.id || it.key, it.hotkey || it.key);
        });
      } else if (typeof m === 'object') {
        Object.keys(m).forEach((k) => {
          const v = m[k];
          if (String(k).startsWith('__action:')) {
            put(k, typeof v === 'string' ? v : (v && (v.hotkey || v.key)));
          } else if (typeof v === 'string' && v.startsWith('__action:')) {
            put(v, k);
          }
        });
      }
    });
    // Item 112：__action:favorite 已纳入后端动作白名单正式持久化；仅当旧配置里还没有回显时
    // 兼容迁移一次旧版本地 localStorage（保存后即写到后端并清掉旧键）
    if (!out['__action:favorite']) {
      try {
        const favHk = String(localStorage.getItem('ps_fav_hotkey') || '').trim();
        if (favHk) out['__action:favorite'] = favHk;
      } catch (_) { /* 隐私模式忽略 */ }
    }
    return out;
  }

  function actionDefByTarget(target) {
    const t = String(target || '').trim().toLowerCase();
    return ACTION_DEFS.find((d) => d.target.toLowerCase() === t) || null;
  }

  function matchActionHotkey(e) {
    const result = hotkeyFromEvent(e);
    if (!result.hotkey) return null;
    const low = result.hotkey.toLowerCase();
    const bindings = getActionBindings();
    for (const def of ACTION_DEFS) {
      if (String(bindings[def.target.toLowerCase()] || '').toLowerCase() === low) return def;
    }
    return null;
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
      let msg = (data && data.error) || `请求失败（HTTP ${res.status}）`;
      const lowMsg = String(msg).toLowerCase();
      // Item 113：手机连旧版电脑端时写操作被 403 readonly_mode / Origin 拒绝 → 映射为可读中文提示
      if (Number(res.status) === 403 && (String(msg) === 'readonly_mode' || lowMsg.includes('readonly_mode')
          || String(msg).includes('跨站请求被拒绝') || lowMsg.includes('origin='))) {
        msg = '当前连接的电脑端版本较旧（暂不支持分类/收藏），请重新扫码连接新版电脑端或升级电脑端';
        try {
          if (window.PSMobile && typeof window.PSMobile.onLegacyHostError === 'function') {
            window.PSMobile.onLegacyHostError();
          }
        } catch (_) { /* mobile.js 尚未加载不影响桌面端 */ }
      }
      const err = new Error(msg);
      err.status = res.status;
      err.data = data || {};       // 409 删除分类时会带 count/dirs，供选择弹窗使用
      throw err;
    }
    return data || {};
  }
  const GET = (p, params) => api('GET', p, { params });
  const POST = (p, body) => api('POST', p, { body: body === undefined ? {} : body });

  // 兼容新旧后端路径：只在 404/405/501 时回退到旧接口，业务校验错误原样抛出
  async function postFirst(paths, body) {
    let lastErr = null;
    for (let i = 0; i < paths.length; i += 1) {
      try {
        return await POST(paths[i], body);
      } catch (e) {
        lastErr = e;
        const st = Number(e && e.status);
        if (i === paths.length - 1 || ![404, 405, 501].includes(st)) throw e;
      }
    }
    throw lastErr;
  }

  // 多选批量分类：新契约 POST /api/classify-batch，旧后端回退 /api/classify/batch
  function postClassifyBatch(ids, targetPath, mode, extra = {}) {
    return postFirst(['/api/classify-batch', '/api/classify/batch'],
      { ids, target: targetPath, mode, ...extra });
  }

  // 新建分类：新契约 POST /api/categories/add（name + parent），旧后端回退 category/add / subalbum/add
  async function addCategoryRequest(name, parent = '') {
    const p = String(parent || '').trim();
    if (p) {
      try {
        return await POST('/api/categories/add', { name, parent: p });
      } catch (e) {
        if (![404, 405, 501].includes(Number(e && e.status))) throw e;
        return POST('/api/subalbum/add', { parent: p, name });
      }
    }
    try {
      return await POST('/api/categories/add', { name, parent: '' });
    } catch (e) {
      if (![404, 405, 501].includes(Number(e && e.status))) throw e;
      return POST('/api/category/add', { name });
    }
  }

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
    const wrap = $('#toast-wrap');
    if (!wrap) return;
    const mobile = isMobileUiContext();
    // Item 107：双端统一单槽 toast（新的直接替换旧的，同时最多 1 条），不再堆叠盖住底部按钮
    wrap.querySelectorAll('.toast').forEach((old) => old.remove());
    const el = document.createElement('div');
    el.className = 'toast' + (kind ? ' ' + kind : '');
    el.textContent = String(msg || '');
    wrap.appendChild(el);
    try { PSMotion.positionToast(el); } catch (_) {}
    const stay = mobile ? 1750 : 2800;
    const exitMs = 160;
    const exitEase = 'cubic-bezier(0.16, 1, 0.3, 1)';   // 退出/收起：--ease-return 同值
    setTimeout(() => {
      el.style.opacity = '0';
      el.style.transition = `opacity ${exitMs}ms ${exitEase}, transform ${exitMs}ms ${exitEase}`;
      el.style.transform = 'translateY(6px)';
    }, stay);
    setTimeout(() => el.remove(), stay + exitMs + 40);
  }

  // Item 113：__action:favorite 经 /api/classify(-batch) 返回时按 copied/already 给一致的中文提示
  function isFavoriteActionData(data) {
    return !!(data && data.action === '__action:favorite' && typeof data.copied !== 'undefined');
  }
  function toastFavoriteActionData(data) {
    const done = (data.copied || []).length;
    const already = (data.already || []).length;
    const bad = (data.errors || []).length;
    if (already && !done) { toast('已在收藏夹中', 'ok'); return; }
    toast(`已复制 ${done} 个到「收藏夹」（原照片保留）`
      + (already ? `，${already} 个已在收藏夹中` : '')
      + (bad ? `，${bad} 个失败` : ''), 'ok');
  }

  // --------------------------------------------------------------- 离线二维码（Item 107）
  // 纯 JS QR Model 2（byte 模式，纠错等级 M，版本 1–10 自动选择）；不引外网 CDN、不新增文件。
  // 输出带 4 模块静区的 canvas（浅底深码，尺寸 >= 200px），可被手机相机/扫码器真实解码。
  const PSQr = (() => {
    // 版本 1..10 的纠错等级 M 参数：ec=每块纠错码字数，groups=[块数, 每块数据码字]
    const EC_M = [null,
      { ec: 10, groups: [[1, 16]] },
      { ec: 16, groups: [[1, 28]] },
      { ec: 26, groups: [[1, 44]] },
      { ec: 18, groups: [[2, 32]] },
      { ec: 24, groups: [[2, 43]] },
      { ec: 16, groups: [[4, 27]] },
      { ec: 18, groups: [[4, 31]] },
      { ec: 22, groups: [[2, 38], [2, 39]] },
      { ec: 22, groups: [[3, 36], [2, 37]] },
      { ec: 26, groups: [[4, 43], [1, 44]] },
    ];
    const ALIGN = [null, [], [6, 18], [6, 22], [6, 26], [6, 30], [6, 34], [6, 22, 38], [6, 24, 42], [6, 26, 46], [6, 28, 50]];
    const GF_EXP = new Uint8Array(512);
    const GF_LOG = new Uint8Array(256);
    (function initGf() {
      let x = 1;
      for (let i = 0; i < 255; i += 1) {
        GF_EXP[i] = x;
        GF_LOG[x] = i;
        x <<= 1;
        if (x & 0x100) x ^= 0x11D;
      }
      for (let i = 255; i < 512; i += 1) GF_EXP[i] = GF_EXP[i - 255];
    })();
    function gfMul(a, b) {
      if (a === 0 || b === 0) return 0;
      return GF_EXP[GF_LOG[a] + GF_LOG[b]];
    }
    function rsGenerator(degree) {
      let poly = [1];
      for (let i = 0; i < degree; i += 1) {
        const next = new Array(poly.length + 1).fill(0);
        for (let j = 0; j < poly.length; j += 1) {
          next[j] ^= poly[j];
          next[j + 1] ^= gfMul(poly[j], GF_EXP[i]);
        }
        poly = next;
      }
      return poly;
    }
    function rsRemainder(data, ecLen) {
      const gen = rsGenerator(ecLen);
      const res = new Array(ecLen).fill(0);
      for (let d = 0; d < data.length; d += 1) {
        const factor = data[d] ^ res[0];
        for (let i = 0; i < ecLen - 1; i += 1) res[i] = res[i + 1];
        res[ecLen - 1] = 0;
        if (factor) {
          for (let j = 0; j < ecLen; j += 1) res[j] ^= gfMul(gen[j + 1], factor);
        }
      }
      return res;
    }
    function utf8Bytes(text) {
      try {
        if (typeof TextEncoder !== 'undefined') return Array.from(new TextEncoder().encode(text));
      } catch (_) {}
      const s = unescape(encodeURIComponent(text));
      const out = [];
      for (let i = 0; i < s.length; i += 1) out.push(s.charCodeAt(i));
      return out;
    }
    function bchDigit(data) {
      let d = 0;
      let v = data;
      while (v !== 0) { d += 1; v >>>= 1; }
      return d;
    }
    function formatBits(mask) {
      // 纠错等级 M 的格式位 = 0b00；BCH(15,5) + 掩码 0x5412
      const data = (0 << 3) | mask;
      let d = data << 10;
      while (bchDigit(d) - bchDigit(0x537) >= 0) d ^= 0x537 << (bchDigit(d) - bchDigit(0x537));
      return ((data << 10) | d) ^ 0x5412;
    }
    function versionBits(version) {
      let d = version << 12;
      while (bchDigit(d) - bchDigit(0x1F25) >= 0) d ^= 0x1F25 << (bchDigit(d) - bchDigit(0x1F25));
      return (version << 12) | d;
    }
    function maskBit(pattern, r, c) {
      switch (pattern) {
        case 0: return (r + c) % 2 === 0;
        case 1: return r % 2 === 0;
        case 2: return c % 3 === 0;
        case 3: return (r + c) % 3 === 0;
        case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
        case 5: return ((r * c) % 2) + ((r * c) % 3) === 0;
        case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0;
        default: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0;
      }
    }
    function buildMatrix(version, codewords, mask) {
      const size = version * 4 + 17;
      const modules = Array.from({ length: size }, () => new Array(size).fill(0));
      const func = Array.from({ length: size }, () => new Array(size).fill(false));
      const setFn = (r, c, dark) => {
        if (r < 0 || c < 0 || r >= size || c >= size) return;
        modules[r][c] = dark ? 1 : 0;
        func[r][c] = true;
      };
      const setData = (r, c, dark) => { modules[r][c] = dark ? 1 : 0; };
      // 定位图形 + 分隔符
      const drawFinder = (r0, c0) => {
        for (let dr = -1; dr <= 7; dr += 1) {
          for (let dc = -1; dc <= 7; dc += 1) {
            const r = r0 + dr;
            const c = c0 + dc;
            if (r < 0 || c < 0 || r >= size || c >= size) continue;
            const border = (dr >= 0 && dr <= 6 && (dc === 0 || dc === 6))
              || (dc >= 0 && dc <= 6 && (dr === 0 || dr === 6));
            const core = dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4;
            setFn(r, c, border || core);
          }
        }
      };
      drawFinder(0, 0);
      drawFinder(size - 7, 0);
      drawFinder(0, size - 7);
      // 定位符（timing）
      for (let i = 8; i < size - 8; i += 1) {
        setFn(6, i, i % 2 === 0);
        setFn(i, 6, i % 2 === 0);
      }
      // 校正图形（alignment）
      const pos = ALIGN[version];
      for (let i = 0; i < pos.length; i += 1) {
        for (let j = 0; j < pos.length; j += 1) {
          const r = pos[i];
          const c = pos[j];
          if ((r === 6 && c === 6) || (r === 6 && c === size - 7) || (r === size - 7 && c === 6)) continue;
          for (let dr = -2; dr <= 2; dr += 1) {
            for (let dc = -2; dc <= 2; dc += 1) {
              setFn(r + dr, c + dc, Math.max(Math.abs(dr), Math.abs(dc)) !== 1);
            }
          }
        }
      }
      // 格式信息（15bit）
      const fb = formatBits(mask);
      for (let i = 0; i < 15; i += 1) {
        const dark = ((fb >> i) & 1) === 1;
        if (i < 6) setFn(i, 8, dark);
        else if (i < 8) setFn(i + 1, 8, dark);
        else setFn(size - 15 + i, 8, dark);
        if (i < 8) setFn(8, size - i - 1, dark);
        else if (i < 9) setFn(8, 15 - i, dark);
        else setFn(8, 15 - i - 1, dark);
      }
      setFn(size - 8, 8, true);   // 固定暗模块
      // 版本信息（v7+ 18bit）
      if (version >= 7) {
        const vb = versionBits(version);
        for (let i = 0; i < 18; i += 1) {
          const dark = ((vb >> i) & 1) === 1;
          setFn(Math.floor(i / 3), i % 3 + size - 8 - 3, dark);
          setFn(i % 3 + size - 8 - 3, Math.floor(i / 3), dark);
        }
      }
      // 数据码字布置 + 掩码
      let inc = -1;
      let row = size - 1;
      let bitIndex = 7;
      let byteIndex = 0;
      for (let col = size - 1; col > 0; col -= 2) {
        if (col === 6) col -= 1;
        for (;;) {
          for (let c = 0; c < 2; c += 1) {
            const cc = col - c;
            if (!func[row][cc]) {
              let dark = false;
              if (byteIndex < codewords.length) dark = ((codewords[byteIndex] >>> bitIndex) & 1) === 1;
              if (maskBit(mask, row, cc)) dark = !dark;
              setData(row, cc, dark);
              bitIndex -= 1;
              if (bitIndex === -1) { byteIndex += 1; bitIndex = 7; }
            }
          }
          row += inc;
          if (row < 0 || row >= size) { row -= inc; inc = -inc; break; }
        }
      }
      return modules;
    }
    function penalty(modules) {
      const size = modules.length;
      let score = 0;
      const linePenalty = (get) => {
        let run = 1;
        for (let i = 1; i < size; i += 1) {
          if (get(i) === get(i - 1)) {
            run += 1;
            if (run === 5) score += 3;
            else if (run > 5) score += 1;
          } else run = 1;
        }
        for (let i = 0; i <= size - 11; i += 1) {
          const a = get(i); const b = get(i + 1); const c = get(i + 2);
          if (a === 1 && b === 0 && c === 1 && get(i + 3) === 1 && get(i + 4) === 1
              && get(i + 5) === 0 && get(i + 6) === 1 && get(i + 7) === 0
              && get(i + 8) === 1 && get(i + 9) === 0 && get(i + 10) === 0) score += 40;
          if (a === 0 && b === 0 && c === 1 && get(i + 3) === 0 && get(i + 4) === 1
              && get(i + 5) === 1 && get(i + 6) === 1 && get(i + 7) === 0
              && get(i + 8) === 1 && get(i + 9) === 0 && get(i + 10) === 1) score += 40;
        }
      };
      for (let r = 0; r < size; r += 1) linePenalty((i) => modules[r][i]);
      for (let c = 0; c < size; c += 1) linePenalty((i) => modules[i][c]);
      for (let r = 0; r < size - 1; r += 1) {
        for (let c = 0; c < size - 1; c += 1) {
          const v = modules[r][c];
          if (v === modules[r][c + 1] && v === modules[r + 1][c] && v === modules[r + 1][c + 1]) score += 3;
        }
      }
      let dark = 0;
      for (let r = 0; r < size; r += 1) for (let c = 0; c < size; c += 1) dark += modules[r][c];
      const ratio = Math.abs((dark * 100) / (size * size) - 50);
      score += Math.floor(ratio / 5) * 10;
      return score;
    }
    function encode(text) {
      const bytes = utf8Bytes(String(text == null ? '' : text));
      let version = 0;
      for (let v = 1; v <= 10; v += 1) {
        const info = EC_M[v];
        const dataCw = info.groups.reduce((sum, g) => sum + g[0] * g[1], 0);
        const countBits = v < 10 ? 8 : 16;
        const needBits = 4 + countBits + bytes.length * 8;
        if (needBits <= dataCw * 8) { version = v; break; }
      }
      if (!version) throw new Error('二维码内容过长');
      const info = EC_M[version];
      const totalData = info.groups.reduce((sum, g) => sum + g[0] * g[1], 0);
      // 位流：byte 模式 0100 + 字符数 + 数据
      const bits = [];
      const pushBits = (value, len) => {
        for (let i = len - 1; i >= 0; i -= 1) bits.push((value >> i) & 1);
      };
      pushBits(4, 4);
      pushBits(bytes.length, version < 10 ? 8 : 16);
      bytes.forEach((b) => pushBits(b, 8));
      const capBits = totalData * 8;
      for (let i = 0; i < 4 && bits.length < capBits; i += 1) bits.push(0);
      while (bits.length % 8 !== 0) bits.push(0);
      const dataCw = [];
      for (let i = 0; i < bits.length; i += 8) {
        let v = 0;
        for (let j = 0; j < 8; j += 1) v = (v << 1) | bits[i + j];
        dataCw.push(v);
      }
      let pad = true;
      while (dataCw.length < totalData) {
        dataCw.push(pad ? 0xEC : 0x11);
        pad = !pad;
      }
      // 分块 + RS 纠错 + 交错
      const dataBlocks = [];
      const ecBlocks = [];
      let offset = 0;
      for (let g = 0; g < info.groups.length; g += 1) {
        const [count, dataLen] = info.groups[g];
        for (let b = 0; b < count; b += 1) {
          const block = dataCw.slice(offset, offset + dataLen);
          offset += dataLen;
          dataBlocks.push(block);
          ecBlocks.push(rsRemainder(block, info.ec));
        }
      }
      const maxData = Math.max.apply(null, dataBlocks.map((b) => b.length));
      const codewords = [];
      for (let i = 0; i < maxData; i += 1) {
        for (let b = 0; b < dataBlocks.length; b += 1) {
          if (i < dataBlocks[b].length) codewords.push(dataBlocks[b][i]);
        }
      }
      for (let i = 0; i < info.ec; i += 1) {
        for (let b = 0; b < ecBlocks.length; b += 1) codewords.push(ecBlocks[b][i]);
      }
      // 选惩罚分最低的掩码
      let best = null;
      let bestScore = Infinity;
      for (let mask = 0; mask < 8; mask += 1) {
        const m = buildMatrix(version, codewords, mask);
        const score = penalty(m);
        if (score < bestScore) { bestScore = score; best = { mask, modules: m }; }
      }
      return { version, mask: best.mask, size: best.modules.length, modules: best.modules };
    }
    function drawCanvas(canvas, text, px) {
      if (!canvas) return null;
      const qr = encode(text);
      const sizePx = Math.max(200, Math.floor(Number(px) || 224));
      canvas.width = sizePx;
      canvas.height = sizePx;
      const ctx = canvas.getContext && canvas.getContext('2d');
      if (!ctx) return qr;
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, sizePx, sizePx);
      const total = qr.size + 8;              // 4 模块静区
      const cell = Math.max(1, Math.floor(sizePx / total));
      const offset = Math.floor((sizePx - cell * total) / 2);
      ctx.fillStyle = '#000000';
      for (let r = 0; r < qr.size; r += 1) {
        for (let c = 0; c < qr.size; c += 1) {
          if (!qr.modules[r][c]) continue;
          ctx.fillRect(offset + (c + 4) * cell, offset + (r + 4) * cell, cell, cell);
        }
      }
      return qr;
    }
    return { encode, drawCanvas };
  })();
  window.PSQr = PSQr;

  const QR_RELEASE_URL = 'https://github.com/kesvin1/photo-sorter/releases/latest';
  let qrMode = 'release';
  let qrCurrentUrl = QR_RELEASE_URL;
  let qrLanUrl = '';
  let qrApkUrl = '';
  let qrApkProbed = false;
  let qrReqSeq = 0;

  async function fetchLanAccessUrl() {
    try {
      const res = await fetch('/api/lan/info', { cache: 'no-store', credentials: 'same-origin' });
      if (!res.ok) return '';
      const data = await res.json();
      if (!data || data.ok === false) return '';
      const urls = Array.isArray(data.address_urls) ? data.address_urls : [];
      if (urls.length && urls[0]) return String(urls[0]).trim();
      const addrs = Array.isArray(data.addresses) ? data.addresses : [];
      if (addrs.length && addrs[0] && addrs[0].url) return String(addrs[0].url).trim();
      if (Array.isArray(data.lan_urls) && data.lan_urls[0]) return String(data.lan_urls[0]).trim();
      if (data.url) return String(data.url).trim();
    } catch (_) { /* 局域网信息读不到时走 location.origin 兜底 */ }
    return '';
  }
  function qrFallbackLanUrl() {
    try {
      const origin = String(location.origin || '').replace(/\/+$/, '');
      return isMobileUiContext() ? origin : `${origin}/connect`;
    } catch (_) { return ''; }
  }
  function probeQrApkUrl() {
    if (qrApkProbed) return;
    qrApkProbed = true;
    // 能力探测：后端若提供 APK 下载信息则显示「下载安卓 App」按钮；404/未实现静默忽略
    fetch('/api/apk/info', { cache: 'no-store', credentials: 'same-origin' })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        const url = data && data.ok !== false && (data.url || data.apk_url || data.download_url);
        if (!url) return;
        qrApkUrl = String(url);
        const btn = $('#qr-apk-btn');
        if (btn) { btn.href = qrApkUrl; btn.classList.remove('hidden'); }
      })
      .catch(() => {});
  }
  function renderQrPanel() {
    const modal = $('#qr-modal');
    if (!modal) return;
    const isLan = qrMode === 'lan';
    $$('#qr-mode [data-qr-mode]').forEach((btn) => {
      const on = btn.dataset.qrMode === qrMode;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    const url = isLan ? (qrLanUrl || qrFallbackLanUrl()) : QR_RELEASE_URL;
    qrCurrentUrl = url;
    const titleEl = $('#qr-title');
    if (titleEl) titleEl.textContent = isLan ? '📱 扫码打开手机版' : '📱 扫码下载手机版';
    const urlEl = $('#qr-url');
    if (urlEl) urlEl.textContent = url;
    const hintEl = $('#qr-hint');
    if (hintEl) {
      hintEl.textContent = isLan
        ? '手机扫码打开手机版（同一 Wi-Fi 局域网直连）；安卓 App 安装包由电脑端『下载手机版』入口获取'
        : '手机扫码前往官方 Release 下载最新安卓安装包 PhotoSorter-mobile.apk';
    }
    const copyBtn = $('#qr-copy-btn');
    if (copyBtn) copyBtn.dataset.qrToast = isLan ? '已复制' : '已复制下载链接';
    const apkBtn = $('#qr-apk-btn');
    if (apkBtn) {
      if (qrApkUrl) { apkBtn.href = qrApkUrl; apkBtn.classList.remove('hidden'); }
      else apkBtn.classList.add('hidden');
    }
    const canvas = $('#qr-canvas');
    if (canvas) {
      try { PSQr.drawCanvas(canvas, url, 280); } catch (_) { /* 内容过长等极端情况不影响其他 UI */ }
    }
  }
  async function refreshQrLanUrl() {
    const seq = ++qrReqSeq;
    let url = await fetchLanAccessUrl();
    if (!url) url = qrFallbackLanUrl();
    if (seq !== qrReqSeq) return;
    qrLanUrl = url;
    if (qrMode === 'lan') renderQrPanel();
  }
  // --------------------------------------------------------------- Item 108：下载手机版卡片（共用渲染）
  // 同一套「电脑先下 / 局域网扫码直传」逻辑同时挂载到：
  //   1) 电脑端「手机连接」弹层顶部（mobile.js ensureConnectModal）；
  //   2) ⚙ 设置 → 连接与信令 →「📱 下载手机版 / 扫码安装」打开的 #qr-modal（桌面/手机同一弹层）。
  const APK_RELEASE_URL = 'https://github.com/kesvin1/photo-sorter/releases/latest';
  const APK_CARD_CONTROLLERS = new WeakMap();
  const APKCard = (() => {
    const POLL_MS = 1500;
    const TIMEOUT_MS = 120000;

    function hasAndroidBridge() {
      try { return !!(window.PhotoSorterAndroid && typeof window.PhotoSorterAndroid === 'object'); } catch (_) { return false; }
    }

    function normalizeInfo(raw) {
      const obj = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : null;
      const urls = [];
      const seen = new Set();
      const push = (v) => {
        if (v == null) return;
        if (Array.isArray(v)) { v.forEach(push); return; }
        if (typeof v === 'object') {
          push(v.url || v.href || v.download_url || v.lan_url || v.link || '');
          return;
        }
        const s = String(v).trim();
        if (!s || seen.has(s)) return;
        seen.add(s);
        urls.push(s);
      };
      if (obj) {
        push(obj.lan_download_urls);
        push(obj.lan_urls);
        push(obj.urls);
        push(obj.url);
        if (!urls.length) push(obj.apk_url);
        if (!urls.length) push(obj.download_url);
      }
      if (!urls.length) {
        // 兼容：缺失局域网下载地址时回退 location.origin + '/api/apk/download'
        let origin = '';
        try { origin = String(location.origin || '').replace(/\/+$/, ''); } catch (_) {}
        urls.push(origin && origin !== 'null' ? origin + '/api/apk/download' : '/api/apk/download');
      }
      const available = !!(obj && (obj.available === true || obj.available === 'true'
        || obj.ready === true
        || (obj.available === undefined && obj.ok !== false
            && (obj.lan_download_urls || obj.lan_urls || obj.urls || obj.url))));
      return {
        available,
        urls,
        filename: String((obj && (obj.filename || obj.file || obj.name)) || '').trim(),
        version: String((obj && (obj.version || obj.apk_version)) || '').trim(),
        size: Number((obj && (obj.size || obj.bytes || obj.size_bytes)) || 0) || 0,
        raw: obj,
      };
    }

    function formatMeta(info) {
      if (!info) return '';
      const bits = [];
      if (info.filename) bits.push(String(info.filename));
      if (info.version) bits.push('v' + String(info.version).replace(/^v/i, ''));
      if (info.size) bits.push(fmtSize(info.size));
      return bits.join(' · ');
    }

    // Item 108 审图修订：局域网 URL 只在「/」后换行（<wbr>），避免在 api/apk 等词中间断开
    function formatUrlBreaks(raw) {
      const parts = String(raw == null ? '' : raw).split('/');
      let out = '';
      parts.forEach((part, i) => {
        out += esc(part);
        if (i < parts.length - 1) out += '/<wbr>';
      });
      return out;
    }

    async function requestInfo() {
      try {
        const res = await fetch('/api/apk/info', { cache: 'no-store', credentials: 'same-origin' });
        const status = Number(res && res.status) || 0;
        if (!res || !res.ok) return { ok: false, status, info: null };
        let data = null;
        try { data = await res.json(); } catch (_) { data = null; }
        if (!data || typeof data !== 'object') return { ok: false, status, info: null, invalid: true };
        return { ok: true, status, info: normalizeInfo(data) };
      } catch (e) {
        return { ok: false, status: 0, info: null, error: (e && e.message) || '网络错误' };
      }
    }

    function stopTimers(ctrl) {
      if (ctrl.pollTimer) { clearTimeout(ctrl.pollTimer); ctrl.pollTimer = 0; }
      if (ctrl.elapsedTimer) { clearInterval(ctrl.elapsedTimer); ctrl.elapsedTimer = 0; }
    }

    function endBusy(ctrl) {
      ctrl.busy = false;
      ctrl.polling = false;
      stopTimers(ctrl);
    }

    function render(ctrl) {
      if (ctrl.destroyed) return;
      const host = ctrl.container;
      const mobile = ctrl.opts.variant === 'mobile';
      const android = hasAndroidBridge();
      const busy = !!ctrl.busy;
      const phase = ctrl.phase;
      const url = ctrl.url || '';
      host.dataset.apkState = phase;
      host.dataset.apkBusy = busy ? '1' : '0';
      host.dataset.apkVariant = mobile ? 'mobile' : 'desktop';
      if (url) host.dataset.apkUrl = url; else delete host.dataset.apkUrl;

      const badge = android ? '<span class="apk-card-badge">当前已安装</span>' : '';
      const head = `<div class="apk-card-head">
          <span class="apk-card-ico" aria-hidden="true">📱</span>
          <span class="apk-card-main">
            <b class="apk-card-title">下载手机版${badge}</b>
            <span class="apk-card-sub">局域网扫码直传安装包 · 无需外网 / 免梯子</span>
          </span>
        </div>`;

      const errorHtml = ctrl.error ? `<p class="apk-error" role="alert">${esc(ctrl.error)}</p>` : '';
      let body = '';
      if (phase === 'loading') {
        body = '<div class="apk-skeleton" role="status"><span class="apk-spinner" aria-hidden="true"></span>检查本机安装包…</div>';
      } else if (phase === 'unavailable') {
        const label = mobile ? '⬇ 让电脑先下载安装包' : '⬇ 电脑端先下载手机安装包';
        const elapsed = ctrl.pollStart ? Math.max(0, Math.floor((Date.now() - ctrl.pollStart) / 1000)) : 0;
        const btnHtml = busy
          ? `<button type="button" class="btn primary apk-fetch-btn" data-apk-fetch disabled aria-busy="true"><span class="apk-spinner" aria-hidden="true"></span><span>正在下载手机安装包… <span data-apk-elapsed>${elapsed}</span>s</span></button>`
          : `<button type="button" class="btn primary apk-fetch-btn" data-apk-fetch>${esc(label)}</button>`;
        body = btnHtml
          + '<p class="apk-fetch-hint">先在电脑下载缓存安装包（约 10–40 秒），完成后自动生成局域网直传二维码</p>'
          + errorHtml;
      } else {
        // ready：已缓存安装包 → 局域网直传二维码 / 手机直接下载按钮
        const meta = formatMeta(ctrl.info);
        const metaHtml = meta ? `<p class="apk-card-meta">${esc(meta)}</p>` : '';
        const qrHtml = '<div class="apk-qr-box"><canvas class="apk-qr-canvas" width="224" height="224" role="img" aria-label="局域网直传下载二维码"></canvas></div>';
        const urlRow = `<div class="apk-url-row"><code class="apk-url-text">${formatUrlBreaks(url)}</code><button type="button" class="btn ghost small apk-copy-btn" data-apk-copy>复制链接</button></div>`;
        const refetchLabel = busy
          ? '<span class="apk-spinner" aria-hidden="true"></span><span>正在拉取…</span>'
          : '重新拉取更新';
        const refetchBtn = `<button type="button" class="btn ghost small apk-refetch-btn" data-apk-refetch${busy ? ' disabled' : ''}>${refetchLabel}</button>`;
        const note = '<p class="apk-ready-note">手机连同一 Wi-Fi 直接扫码秒下载（无需外网 / 免梯子）</p>';
        if (mobile) {
          body = `<a class="btn primary apk-download-main" href="${esc(url)}" download>⬇ 下载安装包</a>`
            + note
            + `<details class="apk-qr-details" open><summary>二维码与复制链接</summary>${qrHtml}${urlRow}</details>`
            + `<div class="apk-ready-actions">${refetchBtn}</div>`
            + metaHtml + errorHtml;
        } else {
          body = qrHtml + note + urlRow
            + `<div class="apk-ready-actions">${refetchBtn}<a class="apk-local-download" href="/api/apk/download" download>或让电脑直接下载到本机</a></div>`
            + metaHtml + errorHtml;
        }
      }

      const fallback = `<div class="apk-card-fallback">
          <span>备用：<a href="${APK_RELEASE_URL}" target="_blank" rel="noopener noreferrer" data-apk-release>GitHub Release 下载页（需可访问 GitHub）</a></span>
          <button type="button" class="apk-fallback-copy" data-apk-copy-release>复制</button>
        </div>`;

      host.innerHTML = `<section class="apk-card settings-group-card" data-apk-card="1" aria-label="下载手机版">${head}<div class="apk-card-body">${body}</div>${fallback}</section>`;

      const fetchBtn = host.querySelector('[data-apk-fetch]');
      if (fetchBtn) fetchBtn.addEventListener('click', () => { startFetch(ctrl); });
      const refetchBtn = host.querySelector('[data-apk-refetch]');
      if (refetchBtn) refetchBtn.addEventListener('click', () => { startFetch(ctrl); });
      const copyBtn = host.querySelector('[data-apk-copy]');
      if (copyBtn) copyBtn.addEventListener('click', () => { copySupportValue(ctrl.url, '已复制下载链接'); });
      const copyRel = host.querySelector('[data-apk-copy-release]');
      if (copyRel) copyRel.addEventListener('click', () => { copySupportValue(APK_RELEASE_URL, '已复制'); });
      const relLink = host.querySelector('[data-apk-release]');
      if (relLink && hasAndroidBridge()) {
        relLink.addEventListener('click', (e) => {
          if (typeof openExternalLink === 'function') {
            e.preventDefault();
            openExternalLink(APK_RELEASE_URL);
          }
        });
      }
      if (phase === 'ready') {
        const canvas = host.querySelector('.apk-qr-canvas');
        if (canvas && url) {
          try {
            PSQr.drawCanvas(canvas, url, 224);
            canvas.dataset.apkUrl = url;
          } catch (_) { /* 内容过长等极端情况不影响其他 UI */ }
        }
      }
    }

    function startElapsed(ctrl) {
      if (ctrl.elapsedTimer) clearInterval(ctrl.elapsedTimer);
      ctrl.elapsedTimer = setInterval(() => {
        if (ctrl.destroyed) { clearInterval(ctrl.elapsedTimer); ctrl.elapsedTimer = 0; return; }
        const el = ctrl.container.querySelector('[data-apk-elapsed]');
        if (el) el.textContent = String(Math.max(0, Math.floor((Date.now() - ctrl.pollStart) / 1000)));
        if (ctrl.busy && Date.now() - ctrl.pollStart >= TIMEOUT_MS) {
          endBusy(ctrl);
          ctrl.error = '拉取超时，请重试';
          render(ctrl);
        }
      }, 500);
    }

    function startPolling(ctrl) {
      if (ctrl.destroyed) return;
      ctrl.polling = true;
      if (ctrl.pollTimer) { clearTimeout(ctrl.pollTimer); ctrl.pollTimer = 0; }
      ctrl.pollTimer = setTimeout(() => {
        ctrl.pollTimer = 0;
        pollOnce(ctrl);
      }, POLL_MS);
    }

    async function pollOnce(ctrl) {
      if (ctrl.destroyed || !ctrl.polling) return;
      const res = await requestInfo();
      if (ctrl.destroyed || !ctrl.polling) return;
      if (res.ok && res.info && res.info.available) {
        ctrl.info = res.info;
        ctrl.url = res.info.urls[0];
        ctrl.phase = 'ready';
        ctrl.error = '';
        endBusy(ctrl);
        render(ctrl);
        return;
      }
      if (Date.now() - ctrl.pollStart >= TIMEOUT_MS) {
        endBusy(ctrl);
        ctrl.error = '拉取超时，请重试';
        render(ctrl);
        return;
      }
      ctrl.pollTimer = setTimeout(() => {
        ctrl.pollTimer = 0;
        pollOnce(ctrl);
      }, POLL_MS);
    }

    async function startFetch(ctrl) {
      if (ctrl.destroyed || ctrl.busy) return;
      ctrl.busy = true;
      ctrl.error = '';
      ctrl.polling = false;
      ctrl.pollStart = Date.now();
      startElapsed(ctrl);
      render(ctrl);
      let res = null;
      try {
        res = await fetch('/api/apk/fetch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
          body: '{}',
          cache: 'no-store',
          credentials: 'same-origin',
        });
      } catch (e) {
        if (ctrl.destroyed) return;
        endBusy(ctrl);
        ctrl.error = '下载失败：' + ((e && e.message) || '网络错误') + '，可重试';
        render(ctrl);
        return;
      }
      if (ctrl.destroyed) return;
      const status = Number(res && res.status) || 0;
      let data = null;
      try { data = res && res.json ? await res.json() : null; } catch (_) { data = null; }
      if (ctrl.destroyed) return;
      if (status === 404) {
        endBusy(ctrl);
        ctrl.error = '当前服务不支持自动拉取，请升级后端或手动下载';
        render(ctrl);
        return;
      }
      if (!res || !res.ok || (data && data.ok === false)) {
        const reason = (data && (data.error || data.message)) || ('HTTP ' + (status || '错误'));
        endBusy(ctrl);
        ctrl.error = '下载失败：' + reason + '，可重试';
        render(ctrl);
        return;
      }
      const syncDone = !!(data && data.ok !== false && (data.available === true || data.ready === true));
      if (syncDone) {
        // 同步完成：立刻重新 GET /api/apk/info 刷新并生成二维码
        const res2 = await requestInfo();
        if (ctrl.destroyed) return;
        if (res2.ok && res2.info && res2.info.available) {
          ctrl.info = res2.info;
          ctrl.url = res2.info.urls[0];
          ctrl.phase = 'ready';
          ctrl.error = '';
          endBusy(ctrl);
          render(ctrl);
          return;
        }
        startPolling(ctrl);
        return;
      }
      // 202 / {status:'fetching'} / {pending:true} / 其它 2xx 异步返回：每 1.5s 轮询，120s 超时
      startPolling(ctrl);
    }

    async function loadInfo(ctrl, opts) {
      const o = opts || {};
      const seq = ++ctrl.infoSeq;
      if (o.initial) {
        ctrl.phase = 'loading';
        ctrl.busy = false;
        ctrl.error = '';
        ctrl.url = '';
        render(ctrl);
      }
      const res = await requestInfo();
      if (ctrl.destroyed || seq !== ctrl.infoSeq) return;
      if (res.ok && res.info) {
        ctrl.info = res.info;
        if (res.info.available) {
          ctrl.phase = 'ready';
          ctrl.url = res.info.urls[0];
          ctrl.error = '';
        } else {
          ctrl.phase = 'unavailable';
          ctrl.url = '';
        }
      } else {
        // 请求失败 / 404 / 非 JSON：按 available:false 处理并保留重试，不 console.error
        if (ctrl.phase !== 'ready') {
          ctrl.phase = 'unavailable';
          ctrl.url = '';
        }
        ctrl.getStatus = res.status || 0;
      }
      render(ctrl);
    }

    function mount(container, opts) {
      if (!container) return null;
      const prev = APK_CARD_CONTROLLERS.get(container);
      if (prev && typeof prev.destroy === 'function') prev.destroy();
      const ctrl = {
        container,
        opts: Object.assign({ variant: 'desktop' }, opts || {}),
        destroyed: false,
        phase: 'loading',
        busy: false,
        polling: false,
        error: '',
        info: null,
        url: '',
        pollStart: 0,
        pollTimer: 0,
        elapsedTimer: 0,
        infoSeq: 0,
        getStatus: 0,
      };
      ctrl.destroy = function destroy() {
        ctrl.destroyed = true;
        ctrl.busy = false;
        ctrl.polling = false;
        stopTimers(ctrl);
        if (APK_CARD_CONTROLLERS.get(container) === ctrl) APK_CARD_CONTROLLERS.delete(container);
      };
      APK_CARD_CONTROLLERS.set(container, ctrl);
      try { container.__psApkCard = ctrl; } catch (_) {}
      render(ctrl);
      loadInfo(ctrl, { initial: true });
      return ctrl;
    }

    return { mount, normalizeInfo, hasAndroidBridge, RELEASE_URL: APK_RELEASE_URL };
  })();
  window.PSApkCard = APKCard;

  function mountQrApkCard() {
    const host = $('#qr-apk-card');
    if (!host) return;
    try {
      const mobileVariant = isMobileUiContext()
        || !!(document.body && document.body.classList.contains('mobile-ui'));
      if (window.PSApkCard && typeof window.PSApkCard.mount === 'function') {
        window.PSApkCard.mount(host, { variant: mobileVariant ? 'mobile' : 'desktop', context: 'qr-modal' });
      }
      const badge = $('#qr-title-badge');
      if (badge) {
        let android = false;
        try { android = !!(window.PhotoSorterAndroid && typeof window.PhotoSorterAndroid === 'object'); } catch (_) {}
        badge.classList.toggle('hidden', !android);
      }
    } catch (_) { /* 卡片渲染失败不影响原有二维码弹层 */ }
  }

  function openQrPanel(mode) {
    const modal = $('#qr-modal');
    if (!modal) return;
    // 手机设置 sheet / 连接 sheet 打开时先收起，避免高 z-index 的 sheet 遮住下载手机版弹层
    try {
      if (window.PSMobile && typeof window.PSMobile.closeAllSheets === 'function') {
        window.PSMobile.closeAllSheets();
      } else {
        $$('.mobile-sheet-overlay').forEach((el) => el.remove());
      }
    } catch (_) {}
    qrMode = mode === 'lan' ? 'lan' : 'release';
    showModalAnimated(modal);
    renderQrPanel();
    mountQrApkCard();
    if (qrMode === 'lan') refreshQrLanUrl();
  }

  // 弹窗进出场：进入 180ms（CSS），关闭 160ms --ease-return；动画期间挂 .ps-animating 临时关大面积 blur
  const modalHideTimers = new WeakMap();
  function showModalAnimated(el) {
    if (!el) return;
    const prev = modalHideTimers.get(el);
    if (prev) { clearTimeout(prev); modalHideTimers.delete(el); }
    el.classList.remove('is-closing');
    el.classList.remove('hidden');
    try { PSMotion.holdAnimating(240); } catch (_) {}
  }
  // 弹窗是否处于打开态（正在收起淡出的 is-closing 视为已关闭，不拦键盘/选区/刷新逻辑）
  function modalOpen(elOrSel) {
    const el = typeof elOrSel === 'string' ? $(elOrSel) : elOrSel;
    return !!el && !el.classList.contains('hidden') && !el.classList.contains('is-closing');
  }
  function hideModalAnimated(el) {
    if (!el) return;
    const prev = modalHideTimers.get(el);
    if (prev) { clearTimeout(prev); modalHideTimers.delete(el); }
    if (PSMotion.isReduced()) {
      el.classList.remove('is-closing');
      el.classList.add('hidden');
      return;
    }
    el.classList.add('is-closing');
    const release = PSMotion.holdAnimating(200);
    const t = setTimeout(() => {
      el.classList.remove('is-closing');
      el.classList.add('hidden');
      modalHideTimers.delete(el);
      release();
    }, 160);
    modalHideTimers.set(el, t);
  }

  // --------------------------------------------------------------- 支持与联系作者（Item 107）
  function copyTextFallback(value) {
    try {
      const ta = document.createElement('textarea');
      ta.value = value;
      ta.setAttribute('readonly', 'readonly');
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
  }
  function copyTextToClipboard(text) {
    const value = String(text == null ? '' : text);
    if (!value) return Promise.resolve(false);
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        return Promise.resolve(navigator.clipboard.writeText(value))
          .then(() => true)
          .catch(() => copyTextFallback(value));
      }
    } catch (_) { /* 非安全上下文：走 execCommand 兜底 */ }
    return Promise.resolve(copyTextFallback(value));
  }
  function openExternalLink(url) {
    const href = String(url || '').trim();
    if (!href) return;
    // APK / WebView：若原生桥提供系统浏览器打开方法，优先走桥（避免被 WebView 拦截）
    try {
      const bridge = window.PhotoSorterAndroid;
      if (bridge) {
        for (const fn of ['openExternalUrl', 'openExternal', 'openBrowser', 'openUrl']) {
          if (typeof bridge[fn] === 'function') {
            try { bridge[fn](href); return; } catch (_) { /* 继续走 window.open */ }
          }
        }
      }
    } catch (_) {}
    let win = null;
    try { win = window.open(href, '_blank', 'noopener'); } catch (_) { win = null; }
    if (!win) {
      // 弹窗被拦截时用临时 <a target=_blank rel=noopener> 兜底
      try {
        const a = document.createElement('a');
        a.href = href;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.style.position = 'fixed';
        a.style.opacity = '0';
        document.body.appendChild(a);
        a.click();
        a.remove();
      } catch (_) {}
    }
  }
  function copySupportValue(value, doneMsg) {
    const text = String(value == null ? '' : value);
    return copyTextToClipboard(text).then((ok) => {
      if (ok) toast(doneMsg || '已复制', 'ok');
      else toast(`复制失败，请手动复制：${text}`, 'error');
      return ok;
    });
  }
  function installSupportLinks() {
    if (installSupportLinks.installed) return;
    installSupportLinks.installed = true;
    document.addEventListener('click', (e) => {
      const t = e.target instanceof Element ? e.target : null;
      if (!t) return;
      const sponsorRow = t.closest('[data-support-sponsor]');
      if (sponsorRow) {
        e.preventDefault();
        openSponsorModal();
        return;
      }
      const directBtn = t.closest('[data-support-direct]');
      if (directBtn) {
        e.preventDefault();
        e.stopPropagation();
        openExternalLink(directBtn.getAttribute('data-support-direct'));
        return;
      }
      const copyBtn = t.closest('[data-support-copy]');
      if (copyBtn) {
        e.preventDefault();
        e.stopPropagation();
        copySupportValue(copyBtn.getAttribute('data-support-copy'),
          copyBtn.getAttribute('data-support-toast'));
        return;
      }
      const rowCopy = t.closest('[data-support-row-copy]');
      if (rowCopy) {
        e.preventDefault();
        const btn = rowCopy.querySelector('[data-support-copy]');
        copySupportValue(rowCopy.getAttribute('data-support-row-copy'),
          (btn && btn.getAttribute('data-support-toast')) || '已复制');
        return;
      }
      const openRow = t.closest('[data-support-open]');
      if (openRow) {
        e.preventDefault();
        openExternalLink(openRow.getAttribute('data-support-open'));
      }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      const t = e.target instanceof Element ? e.target : null;
      if (!t || t.closest('button')) return;
      const row = t.closest('.support-row');
      if (!row) return;
      e.preventDefault();
      if (row.hasAttribute('data-support-sponsor')) {
        openSponsorModal();
        return;
      }
      const copyVal = row.getAttribute('data-support-row-copy');
      if (copyVal) {
        const btn = row.querySelector('[data-support-copy]');
        copySupportValue(copyVal, (btn && btn.getAttribute('data-support-toast')) || '已复制');
        return;
      }
      const url = row.getAttribute('data-support-open');
      if (url) openExternalLink(url);
    });
  }

  // --------------------------------------------------------------- 支持作者（随心赞赏）弹层
  // 收款码区域：优先探测 web/sponsor_qr.png；不存在/加载失败无缝降级为占位卡（无裂图、无异常）。
  const SPONSOR_QR_PLACEHOLDER_TEXT = '作者赞赏码占位（可随时替换为微信/支付宝赞赏码），感谢每一份支持';
  function renderSponsorQr(host) {
    if (!host) return;
    host.innerHTML = '';
    const placeholder = document.createElement('div');
    placeholder.className = 'sponsor-placeholder';
    placeholder.innerHTML = '<div class="sponsor-placeholder-qr" aria-hidden="true">'
      + '<span class="spq-finder tl"></span><span class="spq-finder tr"></span><span class="spq-finder bl"></span>'
      + '<span class="spq-pattern"></span></div>'
      + `<p class="sponsor-placeholder-text">${SPONSOR_QR_PLACEHOLDER_TEXT}</p>`;
    host.appendChild(placeholder);
    let img = null;
    try {
      img = new Image();
      img.className = 'sponsor-qr-img';
      img.alt = '微信赞赏码';
      img.decoding = 'async';
      img.style.display = 'none';
      let settled = false;
      img.onload = function onSponsorQrLoad() {
        if (settled) return;
        settled = true;
        if (img.naturalWidth > 0) {
          if (placeholder.parentNode === host) placeholder.remove();
          img.style.display = 'block';
        } else {
          img.style.display = 'none';
          if (img.parentNode) img.remove();
        }
      };
      img.onerror = function onSponsorQrError() {
        if (settled) return;
        settled = true;
        img.style.display = 'none';
        if (img.parentNode) img.remove();
      };
      host.appendChild(img);
      img.src = 'sponsor_qr.png';
    } catch (_) {
      if (img && img.parentNode) img.remove();
    }
  }

  function closeSponsorModal() {
    const modal = $('#sponsor-modal');
    if (!modal) return;
    if (typeof hideModalAnimated === 'function') hideModalAnimated(modal);
    else modal.classList.add('hidden');
  }

  function openSponsorModal() {
    // 手机端：底部 sheet；桌面端：轻量居中弹窗
    try {
      if (window.PSMobile && typeof window.PSMobile.isMobile === 'function'
          && window.PSMobile.isMobile()
          && typeof window.PSMobile.openSponsorSheet === 'function') {
        window.PSMobile.openSponsorSheet();
        return;
      }
    } catch (_) {}
    const modal = $('#sponsor-modal');
    if (!modal) return;
    renderSponsorQr($('#sponsor-qr-wrap', modal));
    if (typeof showModalAnimated === 'function') showModalAnimated(modal);
    else modal.classList.remove('hidden');
  }

  // --------------------------------------------------------------- Item 112：桌面主页右下角「联系与支持作者」浮窗
  const SUPPORT_FLOAT_DISMISS_KEY = 'ps_author_card_dismissed_at';
  const SUPPORT_FLOAT_DISMISS_MS = 3 * 24 * 60 * 60 * 1000; // 关闭后 72 小时内不再弹出，满 3 天后再冒一次
  function supportFloatDismissed() {
    try {
      const raw = localStorage.getItem(SUPPORT_FLOAT_DISMISS_KEY);
      if (!raw) return false;
      const ts = Number(raw);
      if (!Number.isFinite(ts) || ts <= 0) return false;
      if (Date.now() - ts < SUPPORT_FLOAT_DISMISS_MS) return true;
      localStorage.removeItem(SUPPORT_FLOAT_DISMISS_KEY);
      return false;
    } catch (_) { return false; }
  }
  function syncSupportFloat() {
    const el = $('#support-float');
    if (!el) return;
    let mobileUi = false;
    try {
      mobileUi = !!(document.documentElement.classList.contains('mobile-ui')
        || document.body.classList.contains('mobile-ui')
        || document.documentElement.classList.contains('ps-readonly')
        || (window.matchMedia && window.matchMedia('(max-width: 767px)').matches)
        || (window.PSMobile && typeof window.PSMobile.isMobile === 'function'
            && window.PSMobile.isMobile()));
    } catch (_) {}
    const previewEl = $('#preview-modal');
    const previewOpen = !!(previewEl && !previewEl.classList.contains('hidden'));
    const view = String(S.view || '');
    const visible = !supportFloatDismissed() && !mobileUi && !previewOpen
      && (view === 'cards' || view === 'empty');
    el.classList.toggle('hidden', !visible);
    document.body.classList.toggle('has-support-float', visible);
  }
  function installSupportFloat() {
    const box = $('#support-float');
    if (!box || box.dataset.supportFloatBound === '1') return;
    box.dataset.supportFloatBound = '1';
    const closeBtn = $('#support-float-close', box);
    if (closeBtn) {
      closeBtn.addEventListener('click', (e) => {
        try { e.preventDefault(); e.stopPropagation(); } catch (_) {}
        try { localStorage.setItem(SUPPORT_FLOAT_DISMISS_KEY, String(Date.now())); } catch (_) {}
        syncSupportFloat();
      });
    }
    window.addEventListener('resize', syncSupportFloat);
    try {
      const mo = new MutationObserver(() => syncSupportFloat());
      ['#preview-modal', '#view-cards', '#view-empty', '#view-sort', '#view-browse',
       '#view-timeline', '#view-unclassified', '#view-favorites', '#view-vlibrary', '#view-trash']
        .forEach((sel) => {
          const node = document.querySelector(sel);
          if (node) mo.observe(node, { attributes: true, attributeFilter: ['class'] });
        });
    } catch (_) {}
    syncSupportFloat();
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
    $('#app-version').textContent = 'v' + (st.version || '1.4.0');
    const libPathEl = $('#hotkey-lib-path');
    if (libPathEl) libPathEl.textContent = st.root || '未选择';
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
    try { syncStartupControls(); } catch (_) {}
    try {
      if (window.PSMobile && typeof window.PSMobile.onState === 'function') window.PSMobile.onState(st);
    } catch (_) { /* mobile.js 尚未加载或异常不影响桌面端 */ }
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
    return { mode: 'bad', text: '● 连接中' };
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
      $('#hb-text').textContent = info.text || '● 连接中';
      return;
    }
    box.classList.remove('ok', 'bad');
    if (mode) box.classList.add(mode);
    $('#hb-text').textContent = text;
  }

  // --------------------------------------------------------------- Item 116：电脑端子视图悬浮玻璃返回胶囊
  function syncDesktopBackPill() {
    const topbar = document.querySelector('.topbar');
    let top = 88;
    if (topbar) {
      const rect = topbar.getBoundingClientRect();
      if (rect.height > 0) top = Math.max(12, Math.round(rect.bottom) + 8);
    }
    document.documentElement.style.setProperty('--desktop-back-top', `${top}px`);
    $$('.desktop-back-pill').forEach((pill) => {
      const sec = pill.closest('.view');
      pill.classList.toggle('is-scrolled', !!(sec && sec.scrollTop > 8));
    });
  }
  function installDesktopBackPills() {
    if (installDesktopBackPills.installed) return;
    installDesktopBackPills.installed = true;
    window.addEventListener('resize', syncDesktopBackPill);
    $$('.view-scroll').forEach((sec) => {
      sec.addEventListener('scroll', () => {
        const pill = sec.querySelector('.desktop-back-pill');
        if (pill) pill.classList.toggle('is-scrolled', sec.scrollTop > 8);
      }, { passive: true });
    });
    syncDesktopBackPill();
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
    $$('.view').forEach((v) => {
      const on = v.id === 'view-' + name;
      v.classList.toggle('hidden', !on);
      if (on) v.removeAttribute('hidden');
      else v.setAttribute('hidden', '');
    });
    syncSupportFloat();
    syncDesktopBackPill();
    if (changed && S.preview) closePreview();
    if (changed && oldView === 'sort') releaseMediaEl($('#sort-video'));
    if (changed) closePhotoMenu();
    if (changed) clearSelection();          // 跨视图绝不带着 cat:/photo: 选择走
    if (name !== 'browse' && name !== 'timeline' && name !== 'unclassified'
        && name !== 'favorites' && name !== 'vlibrary') {
      setMulti(false, { silent: true });
    }
    syncMediaFilterControls();
    try {
      if (window.PSMobile && typeof window.PSMobile.onViewChange === 'function') {
        window.PSMobile.onViewChange(name);
      }
    } catch (_) { /* mobile.js 尚未加载 */ }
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
      else if (isVlibTimeMode()) await loadVlibTimeline();
      else if (S.view === 'vlibrary') renderVlib();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  function showEmpty() { showView('empty'); }
  function showBoot() { showView('boot'); }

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
        img.draggable = false;
        img.setAttribute('draggable', 'false');
        img.style.pointerEvents = 'none';
        img.style.webkitUserDrag = 'none';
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
          // 优先使用后端统计出的图库封面（人工指定优先，失效自动回退最新一张）
          const coverId = card.dataset.coverId || '';
          const coverRel = card.dataset.coverRel || '';
          let list = [];
          try {
            const d = await GET('/api/browse', { dir: card.dataset.dir, limit: 3, recursive: 1 });
            list = (d.photos || []).slice(0, 3);
          } catch (_) { list = []; }
          if (coverId) {
            const coverPhoto = list.find((p) => p.id === coverId)
              || { id: coverId, rel: coverRel, thumb: thumbUrl({ id: coverId }, 192) };
            photos = [coverPhoto, ...list.filter((p) => p.id !== coverId)].slice(0, 3);
          } else {
            photos = list;
          }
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
    const enabled = cats.filter((c) => c.enabled && !isActionCategory(c));

    // Item 110：时间分类并入虚拟图库的「时间」维度，主画布不再单独列「时间分类」卡；
    // 保留实体图库卡片体系（未分类 / 收藏夹 / 回收站 / 自定义分类 / 子图库 / 添加分类）。
    const vlibCard = makeCard({
      kind: 'vlibrary', title: '虚拟图库', icon: 'facets', tone: 'cyan', badge: '虚拟',
      sub: '按时间 / 来源 / 相机 / 地点筛选，不移动原文件', count: counts.total,
    });
    vlibCard.addEventListener('click', () => openVlib());
    grid.appendChild(vlibCard);

    const looseCard = makeCard({
      kind: 'unclassified', title: '未分类', icon: 'sort', tone: 'amber', badge: '待分拣',
      sub: '没有放进任何分类的照片', count: counts.unclassified,
    });
    looseCard.addEventListener('click', () => openUnclassified());
    installDropTarget(looseCard, UNCLASSIFIED, '拖拽导入 · 未分类');
    grid.appendChild(looseCard);

    const favCard = makeCard({
      kind: 'favorites', title: '收藏夹', icon: 'star', tone: 'violet', badge: '收藏',
      sub: '收藏 = 复制进来 · 原照片留在原处', count: counts.favorites,
    });
    favCard.addEventListener('click', () => openFavorites());
    installDropTarget(favCard, '收藏夹', '拖拽导入 · 收藏夹');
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
      if (c.cover && c.cover.id) {
        card.dataset.coverId = String(c.cover.id);
        card.dataset.coverRel = String(c.cover.rel || '');
        card.dataset.coverManual = c.cover.manual ? '1' : '0';
      }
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
      installDropTarget(card, c.folder, '拖拽导入 · ' + c.name);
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
    add.innerHTML = `<span class="plus">＋</span><span class="add-text">创建图库</span>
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
        invalidateTargetsCache();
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
        kind: 'subdir', title: d.name,
        sub: isMobileUiContext() ? '点按进入 · 长按更多操作' : '左键进入 · 右键更多操作',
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
      installDropTarget(card, d.rel, '拖拽导入 · ' + d.name);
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
        label: `将直接添加到当前图库「${parentRel}」下`,
        value: '',
        okLabel: '创建',
        onSubmit: async (name) => {
          const data = await POST('/api/subalbum/add', { parent: parentRel, name });
          applyState(data.state);
          toast(`已创建子图库「${data.rel}」`, 'ok');
          invalidateTargetsCache();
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
          invalidateTargetsCache();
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
      invalidateTargetsCache();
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
    const multiTip = isMobileUiContext()
      ? '点选多张，用底部「分类」批量归类'
      : '左键拉框可多选，顶部「分类」批量归类';
    $('#unclassified-sub').textContent = filterActive
      ? `${mediaLabel(S.mediaFilter)}：${U.total} 个（全部 ${U.allTotal} 个）· ${multiTip}`
      : `${U.total} 个没有放进任何分类的照片/视频 · ${multiTip}`;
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
    const multiTip = isMobileUiContext()
      ? '点选多张，用底部「分类」批量归类'
      : '左键拉框可多选';
    $('#favorites-sub').textContent = filterActive
      ? `${mediaLabel(S.mediaFilter)}：${F.total} 个（全部 ${F.allTotal} 个）· ${multiTip}`
      : `${F.total} 个收藏 · 收藏是复制进来的，原照片/视频仍在原分类 · ${multiTip}`;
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

  // --------------------------------------------------------------- 虚拟图库（时间 / 来源 / 相机 / 地点）
  // Item 110：把原「时间分类」并入虚拟图库的「时间」维度（时间在第一位且为默认），
  // 时间维度直接复用原 #view-timeline / 时间线渲染函数；来源/相机/地点仍走 /api/meta/facets。
  const VLIB_FACETS = [
    { key: 'time', label: '时间', icon: '🕒' },
    { key: 'source', label: '来源', icon: '🗂' },
    { key: 'camera', label: '相机', icon: '📷' },
    { key: 'location', label: '地点', icon: '📍' },
  ];
  const VLIB_FACET_PREF_KEY = 'ps_vlib_facet';
  const VLIB_EMPTY_TEXT = '暂无元数据，升级后端或重新扫描后可用';
  let vlibToken = 0;

  function vlibFacetDef(key) {
    return VLIB_FACETS.find((f) => f.key === key) || VLIB_FACETS[0];
  }
  function readVlibFacetPreference() {
    try {
      const saved = localStorage.getItem(VLIB_FACET_PREF_KEY);
      if (saved && VLIB_FACETS.some((f) => f.key === saved)) return saved;
    } catch (_) { /* 隐私模式等不可写时静默回退默认 */ }
    return 'time';
  }
  function writeVlibFacetPreference(key) {
    try { localStorage.setItem(VLIB_FACET_PREF_KEY, String(key || '')); } catch (_) {}
  }
  function isVlibTimeMode() {
    return !!(S.view === 'vlibrary' && S.vlib && S.vlib.facet === 'time');
  }
  function isTimelineMode() {
    return S.view === 'timeline' || isVlibTimeMode();
  }

  // 兼容多种 facets 形状：{facets:{source:[{value,count}]}} / {source:{value:count}} /
  // 顶层 {source:...} / [{type:'source'|'camera'|'location', value, count}]
  function normalizeFacetList(raw) {
    const out = [];
    const seen = new Set();
    const push = (value, count) => {
      const v = String(value == null ? '' : value).trim();
      if (!v) return;
      const low = v.toLowerCase();
      if (seen.has(low)) return;
      seen.add(low);
      out.push({ value: v, count: Math.max(0, Number(count) || 0) });
    };
    if (Array.isArray(raw)) {
      raw.forEach((it) => {
        if (it == null) return;
        if (typeof it === 'string' || typeof it === 'number') { push(it, 0); return; }
        if (typeof it === 'object') {
          const value = it.value !== undefined ? it.value
            : (it.name !== undefined ? it.name : (it.label !== undefined ? it.label : it.key));
          const count = it.count !== undefined ? it.count
            : (it.total !== undefined ? it.total : (it.n !== undefined ? it.n : 0));
          push(value, count);
        }
      });
    } else if (raw && typeof raw === 'object') {
      Object.entries(raw).forEach(([k, v]) => {
        if (Array.isArray(v)) {
          normalizeFacetList(v).forEach((x) => push(x.value, x.count));
        } else if (v && typeof v === 'object') {
          const value = v.value !== undefined ? v.value
            : (v.name !== undefined ? v.name : (v.label !== undefined ? v.label : k));
          const count = v.count !== undefined ? v.count
            : (v.total !== undefined ? v.total : (v.n !== undefined ? v.n : 0));
          push(value, count);
        } else {
          push(k, v);
        }
      });
    }
    return out;
  }

  function normalizeFacetsPayload(data) {
    const result = { source: [], camera: [], location: [] };
    const mergeInto = (key, incoming) => {
      const list = result[key] || (result[key] = []);
      const seen = new Set(list.map((x) => x.value.toLowerCase()));
      incoming.forEach((x) => {
        if (seen.has(x.value.toLowerCase())) return;
        seen.add(x.value.toLowerCase());
        list.push(x);
      });
    };
    const ingest = (node) => {
      if (!node) return;
      if (Array.isArray(node)) {
        node.forEach((it) => {
          if (!it || typeof it !== 'object') return;
          const type = String(it.type !== undefined ? it.type
            : (it.facet !== undefined ? it.facet : (it.kind !== undefined ? it.kind : it.dimension)) || '')
            .toLowerCase();
          if (!(type in result)) return;
          const value = it.value !== undefined ? it.value
            : (it.name !== undefined ? it.name : it.label);
          const count = it.count !== undefined ? it.count
            : (it.total !== undefined ? it.total : it.n);
          mergeInto(type, normalizeFacetList([{ value, count }]));
        });
        return;
      }
      if (typeof node !== 'object') return;
      Object.keys(result).forEach((k) => {
        if (node[k] !== undefined) mergeInto(k, normalizeFacetList(node[k]));
      });
      ['facets', 'facet', 'values', 'groups', 'data', 'items', 'results'].forEach((key) => {
        const child = node[key];
        if (child && typeof child === 'object') ingest(child);
      });
    };
    ingest(data);
    Object.keys(result).forEach((k) => {
      result[k].sort((a, b) => (b.count - a.count)
        || String(a.value).localeCompare(String(b.value), 'zh-Hans-CN', { numeric: true }));
    });
    return result;
  }

  function normalizeMetaPhotos(data) {
    if (Array.isArray(data)) return data;
    if (!data || typeof data !== 'object') return [];
    if (Array.isArray(data.photos)) return data.photos;
    if (Array.isArray(data.items)) return data.items;
    if (Array.isArray(data.results)) return data.results;
    return [];
  }

  async function openVlib(facet) {
    clearSelection();
    const explicit = typeof facet === 'string' && VLIB_FACETS.some((f) => f.key === facet);
    const targetFacet = explicit ? facet : readVlibFacetPreference();
    S.vlib = {
      facets: null, facet: targetFacet, value: '', photos: [],
      loading: false, state: 'ready', error: '',
    };
    if (explicit) writeVlibFacetPreference(targetFacet);
    showView('vlibrary');
    renderVlib();
    if (targetFacet === 'time') {
      await loadVlibTimeline();
    } else {
      await loadVlibFacets(true);
    }
  }

  async function loadVlibFacets(force = false) {
    const V = S.vlib;
    if (!V) return;
    if (!force && V.facets) { renderVlib(); return; }
    const token = ++vlibToken;
    V.state = 'loading';
    V.error = '';
    renderVlib();
    let data = null;
    try {
      data = await GET('/api/meta/facets');
    } catch (_) {
      // 404 / 500 / 网络异常一律优雅降级为空态，不报错、不阻塞其它页面
      data = null;
    }
    if (token !== vlibToken || S.vlib !== V) return;
    V.facets = normalizeFacetsPayload(data);
    V.state = 'ready';
    renderVlib();
  }

  async function loadVlibPhotos(facet, value) {
    const V = S.vlib;
    if (!V) return;
    const token = ++vlibToken;
    V.loading = true;
    V.state = 'loading';
    V.error = '';
    renderVlib();
    let data = null;
    let failed = false;
    try {
      data = await GET('/api/meta/photos', { facet, value });
    } catch (e) {
      failed = true;
      V.error = (e && e.status && e.status !== 404 && e.status !== 500)
        ? (e.message || '读取失败，请稍后重试')
        : '暂时读不到这个维度的照片，请稍后重试';
    }
    if (token !== vlibToken || S.vlib !== V) return;
    V.photos = failed ? [] : normalizeMetaPhotos(data);
    V.state = 'ready';
    V.loading = false;
    renderVlib();
  }

  async function setVlibFacet(key) {
    const V = S.vlib;
    if (!V || !VLIB_FACETS.some((f) => f.key === key)) return;
    if (V.facet === key && !V.value) return;
    V.facet = key;
    V.value = '';
    V.photos = [];
    V.loading = false;
    V.state = 'ready';
    V.error = '';
    clearSelection();
    writeVlibFacetPreference(key);
    renderVlib();
    if (key === 'time') {
      await loadVlibTimeline();
    } else if (!V.facets) {
      await loadVlibFacets(true);
    }
  }

  async function openVlibFacet(value) {
    const V = S.vlib;
    if (!V) return;
    const val = String(value == null ? '' : value);
    if (!val) return;
    clearSelection();
    V.value = val;
    V.photos = [];
    await loadVlibPhotos(V.facet, val);
  }

  function vlibBack() {
    const V = S.vlib;
    if (V && V.value) {
      V.value = '';
      V.photos = [];
      V.loading = false;
      V.error = '';
      V.state = 'ready';
      clearSelection();
      renderVlib();
      return;
    }
    showCards();
  }

  function renderVlibCrumbs() {
    const V = S.vlib;
    const host = $('#vlib-crumbs');
    if (!host || !V) return;
    host.innerHTML = '';
    const def = vlibFacetDef(V.facet);
    const crumbs = [
      { label: '虚拟图库', action: () => { if (V.value) { V.value = ''; V.photos = []; renderVlib(); } } },
      { label: def.label, action: () => { if (V.value) { V.value = ''; V.photos = []; renderVlib(); } } },
    ];
    if (V.value) crumbs.push({ label: V.value, current: true });
    crumbs.forEach((c, i) => {
      if (i > 0) {
        const sep = document.createElement('span');
        sep.className = 'vlib-crumb-sep';
        sep.setAttribute('aria-hidden', 'true');
        sep.textContent = '›';
        host.appendChild(sep);
      }
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'vlib-crumb' + (c.current ? ' is-current' : '');
      btn.textContent = c.label;
      btn.dataset.crumb = c.label;
      if (!c.current && c.action) {
        btn.addEventListener('click', (e) => { e.preventDefault(); e.stopPropagation(); c.action(); });
      }
      host.appendChild(btn);
    });
  }

  function renderVlib() {
    const V = S.vlib;
    if (!V) return;
    const isTime = V.facet === 'time';
    const showPhotos = !isTime && !!V.value;
    const def = vlibFacetDef(V.facet);
    const vlibCountPill = $('#vlib-count');
    if (vlibCountPill) vlibCountPill.classList.toggle('hidden', isTime);
    $$('#vlib-segments [data-vlib-facet]').forEach((btn) => {
      const on = btn.dataset.vlibFacet === V.facet;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    const seg = $('#vlib-segments');
    if (seg) seg.classList.toggle('hidden', showPhotos);
    const facetHost = $('#vlib-facets');
    if (facetHost) facetHost.classList.toggle('hidden', isTime || showPhotos);
    const timePanel = $('#view-timeline');
    if (timePanel) timePanel.classList.toggle('hidden', !isTime);
    const photosHost = $('#vlib-photos');
    if (photosHost) photosHost.classList.toggle('hidden', !showPhotos);
    const emptyEl = $('#vlib-empty');
    if (emptyEl) emptyEl.classList.add('hidden');
    const stateBox = $('#vlib-state');
    if (stateBox) { stateBox.hidden = true; stateBox.classList.add('hidden'); }

    const backBtn = $('#vlib-back');
    if (backBtn) backBtn.textContent = showPhotos ? '← 返回虚拟图库' : '← 返回我的图库';
    const titleEl = $('#vlib-title');
    if (titleEl) titleEl.textContent = showPhotos ? `${def.label} · ${V.value}` : '虚拟图库';
    const subEl = $('#vlib-sub');
    if (subEl) {
      subEl.textContent = showPhotos
        ? `虚拟图库 › ${def.label} › ${V.value} · 只查询不搬动原文件`
        : '按时间 / 来源 / 相机 / 地点筛选，不移动原文件';
    }
    renderVlibCrumbs();

    if (isTime) {
      // 时间维度：直接复用原时间线渲染（面板内 #timeline / #timeline-empty / #timeline-more）
      if (S.timeline && !V.loading && !S.timeline.loading) renderTimelineAll();
      updateSelectionButtons();
      return;
    }

    if (!showPhotos) {
      renderVlibFacets();
      updateSelectionButtons();
      return;
    }

    if (photosHost) photosHost.innerHTML = '';
    const countEl = $('#vlib-count');
    if (countEl) countEl.textContent = '';
    if (V.loading) {
      if (stateBox) {
        stateBox.hidden = false;
        stateBox.classList.remove('hidden');
        const t = $('#vlib-state-title'); if (t) t.textContent = '正在读取照片…';
        const p = $('#vlib-state-text'); if (p) p.textContent = '正在查询这个维度下的照片 / 视频';
      }
      updateSelectionButtons();
      return;
    }
    if (V.error) {
      if (stateBox) {
        stateBox.hidden = false;
        stateBox.classList.remove('hidden');
        const t = $('#vlib-state-title'); if (t) t.textContent = '读取失败';
        const p = $('#vlib-state-text'); if (p) p.textContent = V.error;
      }
      updateSelectionButtons();
      return;
    }
    const shown = (V.photos || []).filter((p) => photoMatchesFilter(p));
    if (photosHost) {
      shown.forEach((photo) => {
        photosHost.appendChild(makePhotoCard(photo, {
          kind: 'vlib',
          onOpen: () => openPreview(photo, {
            kind: 'vlib', facet: V.facet, value: V.value, title: `${def.label} · ${V.value}`,
          }),
        }));
      });
    }
    prefetchNextScreen(shown);
    if (countEl) countEl.textContent = `${shown.length} 个`;
    if (!(V.photos || []).length) {
      if (emptyEl) {
        emptyEl.classList.remove('hidden');
        const t = $('#vlib-empty-title'); if (t) t.textContent = '这个维度下还没有照片或视频';
        const p = $('#vlib-empty-text'); if (p) p.textContent = '换个时间 / 来源 / 相机 / 地点看看，或重新扫描图库后再试。';
      }
    } else if (!shown.length) {
      if (emptyEl) {
        emptyEl.classList.remove('hidden');
        const t = $('#vlib-empty-title'); if (t) t.textContent = `当前筛选「${mediaLabel(S.mediaFilter)}」下没有内容`;
        const p = $('#vlib-empty-text'); if (p) p.textContent = '切回「全部」或换个维度查看。';
      }
    }
    updateSelectionButtons();
  }

  function renderVlibFacets() {
    const V = S.vlib;
    if (!V) return;
    const host = $('#vlib-facets');
    if (!host) return;
    host.innerHTML = '';
    const stateBox = $('#vlib-state');
    const emptyEl = $('#vlib-empty');
    const countEl = $('#vlib-count');
    if (countEl) countEl.textContent = '';
    if (!V.facets) {
      if (stateBox) {
        stateBox.hidden = false;
        stateBox.classList.remove('hidden');
        const t = $('#vlib-state-title'); if (t) t.textContent = '正在读取元数据…';
        const p = $('#vlib-state-text'); if (p) p.textContent = '正在从后端读取时间 / 来源 / 相机 / 地点信息';
      }
      return;
    }
    const list = V.facets[V.facet] || [];
    if (!list.length) {
      if (emptyEl) {
        emptyEl.classList.remove('hidden');
        const t = $('#vlib-empty-title'); if (t) t.textContent = VLIB_EMPTY_TEXT;
        const p = $('#vlib-empty-text'); if (p) p.textContent = VLIB_EMPTY_TEXT;
      }
      return;
    }
    if (stateBox) { stateBox.hidden = true; stateBox.classList.add('hidden'); }
    if (emptyEl) emptyEl.classList.add('hidden');
    const def = vlibFacetDef(V.facet);
    list.forEach((item, idx) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'vlib-facet-card';
      btn.dataset.facet = V.facet;
      btn.dataset.value = item.value;
      btn.style.animationDelay = `${Math.min(idx * 18, 180)}ms`;
      btn.innerHTML = `<span class="vlib-facet-ico" aria-hidden="true">${esc(def.icon)}</span>`
        + `<span class="vlib-facet-main"><b>${esc(item.value)}</b><span>${esc(def.label)}</span></span>`
        + `<span class="vlib-facet-count">${Number(item.count) || 0}</span>`;
      btn.setAttribute('aria-label', `${def.label}：${item.value}，${Number(item.count) || 0} 张`);
      btn.addEventListener('click', () => openVlibFacet(item.value));
      host.appendChild(btn);
    });
    if (countEl) countEl.textContent = `${list.length} 项`;
  }

  // --------------------------------------------------------------- 时间维度（原时间分类，已并入虚拟图库）
  let timelineToken = 0;

  async function loadVlibTimeline() {
    const token = ++timelineToken;
    const V = S.vlib;
    clearSelection();
    S.timeline = {
      items: [], total: 0, allTotal: 0, hasMore: true, loading: true, seq: 0,
      dayTotals: new Map(), labels: new Map(),
    };
    if (V) {
      V.facet = 'time';
      V.value = '';
      V.photos = [];
      V.loading = true;
      V.state = 'loading';
      V.error = '';
    }
    renderVlib();
    const tl = $('#timeline'); if (tl) tl.innerHTML = '';
    const tc = $('#timeline-count'); if (tc) tc.textContent = '';
    const te = $('#timeline-empty'); if (te) te.classList.add('hidden');
    await loadTimeline(true, token);
    if (V && S.vlib === V) {
      V.loading = false;
      V.state = 'ready';
      renderVlib();
    }
  }

  async function openTimeline() {
    // 时间分类入口统一走虚拟图库「时间」维度，复用同一套时间线渲染与数据
    if (S.view === 'vlibrary' && S.vlib) {
      S.vlib.facet = 'time';
      S.vlib.value = '';
      S.vlib.photos = [];
      writeVlibFacetPreference('time');
      renderVlib();
      await loadVlibTimeline();
      return;
    }
    await openVlib('time');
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
    const timelineCountText = S.mediaFilter === 'all'
      ? `共 ${T.total} 个`
      : `${mediaLabel(S.mediaFilter)} ${T.total} 个`;
    const timelineCountEl = $('#timeline-count');
    if (timelineCountEl) timelineCountEl.textContent = timelineCountText;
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
    btn.textContent = S.multi ? (isMobileUiContext() ? '多选' : '多选中') : '多选';
    const allBtn = $('#btn-select-all');
    if (allBtn) {
      allBtn.classList.toggle('hidden', !S.multi);
      allBtn.classList.toggle('slide-in-left', !!S.multi);
    }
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
    const btnFav = null;
    const photos = selectedOf('photo:').length;
    const dirs = selectedOf('dir:').length;
    const total = photos + dirs;
    const mobile = isMobileUiContext();
    if (btnDel) {
      btnDel.disabled = total === 0;
      btnDel.textContent = total ? (mobile ? `删除(${total})` : `删除（${total}）`) : '删除';
    }
    if (btnClassify) {
      btnClassify.disabled = total === 0;
      btnClassify.textContent = total ? (mobile ? `分类(${total})` : `分类（${total}）`) : '分类';
    }
    if (btnFav) {
      btnFav.disabled = total === 0 || S.view === 'favorites';
      btnFav.textContent = total ? `复制到收藏夹（${total}）` : '复制到收藏夹';
    }
    // 手机底部网格工具栏即时同步选中数（不等 250ms 轮询，点选后立刻更新「已选 N」）
    try {
      if (window.PSMobile && typeof window.PSMobile.updateGridToolbar === 'function') {
        window.PSMobile.updateGridToolbar();
      }
    } catch (_) {}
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
    else if (S.view === 'vlibrary') renderVlib();
  }

  async function deleteSelected(flyTarget) {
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
        // 飞影层先快照当前选中缩略图，再刷新网格（纯视觉、不阻塞）
        flySelectedCards(ids, flyTarget || defaultDeleteTargetEl());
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
               label: '时间库：仅复制到图库（原照片和所在分类都不动）' };
    }
    if (source.kind === 'unclassified') {
      return { modes: ['move'], default: 'move',
               label: '未分类：移动到图库（移出未分类，原处不留）' };
    }
    if (source.kind === 'favorites') {
      return { modes: ['move', 'copy'], default: 'move',
               label: '收藏夹：可移动到其它图库，或复制一份（原照片保留）' };
    }
    if (source.kind === 'vlib') {
      return { modes: ['move', 'copy'], default: 'move',
               label: '虚拟图库：只是查询视图，分类会移动或复制原文件' };
    }
    return { modes: ['move', 'copy'], default: 'move',
             label: '分类图库：自己选「移动到图库」还是「复制到图库」' };
  }

  function classifyContext() {
    if (isTimelineMode()) return modeContextForSource({ kind: 'timeline' });
    if (S.view === 'unclassified') return modeContextForSource({ kind: 'unclassified' });
    if (S.view === 'favorites') return modeContextForSource({ kind: 'favorites' });
    if (S.view === 'browse') return modeContextForSource({ kind: 'category' });
    if (S.view === 'vlibrary') return modeContextForSource({ kind: 'vlib' });
    if (S.view === 'sort') return modeContextForSource(S.sort && S.sort.source);
    return modeContextForSource(null);
  }

  function modeLabel(mode) {
    return mode === 'copy' ? '复制到图库（原图保留）' : '移动到图库';
  }

  let targetsPromise = null;
  let targetsGeneration = 0;
  function currentTargetsRoot() {
    try { return String((S.state && S.state.root) || ''); } catch (_) { return ''; }
  }
  // Item 109 关联修复：切换图库/重新扫描后让目标树缓存与在途请求一起失效（TTL 仍为 15s，不改规则）
  function invalidateTargetsCache() {
    targetsGeneration += 1;
    targetsPromise = null;
    S.targetsCache = null;
    S.targetsCacheAt = 0;
  }
  async function getTargets(force = false) {
    if (!force && S.targetsCache && Date.now() - S.targetsCacheAt < 15000) {
      return S.targetsCache;
    }
    if (!targetsPromise) {
      const gen = targetsGeneration;
      const rootAtStart = currentTargetsRoot();
      const raw = GET('/api/targets').then((data) => {
        const rootNow = currentTargetsRoot();
        if (gen !== targetsGeneration || rootNow !== rootAtStart) {
          // 图库已切换 / 缓存已失效：旧图库的目标树绝不回填缓存，按当前图库重新拉取
          return getTargets(true);
        }
        // Item 115：保留置顶系统实体库（未分类/收藏夹/回收站/跳过）供分类菜单置顶展示
        S.targetsCache = (data.targets || []);
        S.targetsCacheAt = Date.now();
        return S.targetsCache;
      });
      const wrapped = raw.finally(() => {
        if (targetsPromise === wrapped) targetsPromise = null;
      });
      targetsPromise = wrapped;
      return wrapped;
    }
    return targetsPromise;
  }

  function renderClassifyPicker() {
    const st = classifyState;
    if (!st) return;
    const count = Number(st.count) || 0;
    const multi = count > 1;
    const titleEl = $('#classify-title') || document.querySelector('#classify-modal h3');
    if (titleEl) {
      titleEl.textContent = multi
        ? (st.isDir ? `批量归类（共 ${count} 个图库）` : `批量归类（共 ${count} 张）`)
        : '归类到';
    }
    $('#classify-text').textContent = multi
      ? `已勾选 ${count} ${st.isDir ? '个图库/子图库' : '张照片'} · ${st.label}`
      : `分类当前${st.isDir ? '图库' : '照片'} · ${st.label}`;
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
    const tree = buildTargetTree(st.targets);
    if (st.targets.length && !targetNodeAtPath(tree, st.drillPath)) st.drillPath = '';
    const node = targetNodeAtPath(tree, st.drillPath) || tree;
    if (st.drillPath) {
      const nav = document.createElement('div');
      nav.className = 'classify-nav';
      const up = document.createElement('button');
      up.type = 'button';
      up.id = 'classify-up';
      up.className = 'classify-up';
      up.textContent = '← 返回上一级';
      up.title = '回到上一级图库列表';
      up.addEventListener('click', () => {
        st.drillPath = targetParentPath(st.drillPath);
        renderClassifyPicker();
      });
      nav.appendChild(up);
      const cur = document.createElement('span');
      cur.className = 'classify-current';
      cur.textContent = st.drillPath;
      nav.appendChild(cur);
      host.appendChild(nav);
    }
    // Item 115：置顶系统实体库由 /api/targets 排在最前，不再重复插入收藏夹快捷项
    const children = Array.from(node && node.children ? node.children.values() : []);
    children.forEach((child) => {
      const path = child.path || (child.target && child.target.path) || child.name;
      if (!path) return;
      const label = (child.target && child.target.name) || child.name || path;
      const hasKids = !!(child.children && child.children.size);
      const tgtMeta = child.target || {};
      const isSystem = !!(tgtMeta.pinned || tgtMeta.system || tgtMeta.kind);
      const row = document.createElement('div');
      row.className = 'classify-split-row' + (isSystem ? ' is-system' : '');
      row.dataset.path = path;
      const pick = document.createElement('button');
      pick.type = 'button';
      pick.className = 'classify-choice classify-pick'
        + (isSystem ? ' is-system pinned-choice' : '');
      pick.dataset.target = path;
      pick.dataset.hotkey = (child.target && child.target.hotkey) || '';
      pick.title = '直接归类/存入「' + path + '」';
      pick.innerHTML = `<span class="slot-label"><span class="classify-row-name">${esc(label)}</span>`
        + `<i class="slot-path">${esc(path)}</i></span>`;
      pick.addEventListener('click', () => closeClassify({ target: path, mode: st.mode }));
      row.appendChild(pick);
      if (hasKids) {
        const drill = document.createElement('button');
        drill.type = 'button';
        drill.className = 'classify-drill';
        drill.dataset.action = 'drill';
        drill.dataset.drill = path;
        drill.dataset.target = path;
        drill.setAttribute('aria-label', `进入「${label}」的下一级子图库`);
        drill.title = '进入下一级';
        drill.textContent = '›';
        drill.addEventListener('click', () => {
          st.drillPath = path;
          renderClassifyPicker();
        });
        row.appendChild(drill);
      }
      host.appendChild(row);
    });
    if (!st.targets.length) {
      const p = document.createElement('p');
      p.className = 'muted';
      p.textContent = '还没有分类：先点「＋ 创建图库」，或进入图库视图添加子图库。';
      host.appendChild(p);
    } else if (!children.length) {
      const p = document.createElement('p');
      p.className = 'muted';
      p.textContent = '这一层没有子图库：点上方「← 返回上一级」。';
      host.appendChild(p);
    }
  }

  function openClassifyPicker(targets, count, ctx, isDir = false, favoriteIds = null) {
    const modes = (ctx && ctx.modes) || ['move'];
    const mode = (ctx && modes.includes(ctx.default)) ? ctx.default : modes[0];
    classifyState = {
      resolve: null, targets, count, modes, mode, isDir, drillPath: '',
      label: (ctx && ctx.label) || '',
      favoriteIds: isDir ? [] : (Array.isArray(favoriteIds)
        ? favoriteIds.map((x) => String(x || '')).filter(Boolean) : []),
      favoriteBusy: false,
    };
    renderClassifyPicker();
    showModalAnimated($('#classify-modal'));
    return new Promise((resolve) => { classifyState.resolve = resolve; });
  }

  function closeClassify(result) {
    hideModalAnimated($('#classify-modal'));
    if (classifyState && classifyState.resolve) {
      classifyState.resolve(result || null);
    }
    classifyState = null;
  }

  // Item 111：分类选单里的「⭐ 复制到收藏夹」：直接 POST /api/favorite {ids}，成功即关闭并刷新
  async function favoriteFromClassifyPicker() {
    const st = classifyState;
    if (!st || st.favoriteBusy) return;
    const ids = Array.isArray(st.favoriteIds) ? st.favoriteIds : [];
    if (!ids.length) return;
    st.favoriteBusy = true;
    const errEl = $('#classify-error');
    if (errEl) errEl.textContent = '';
    const wasPreview = !!S.preview;
    const focusId = ids[0];
    try {
      const data = await POST('/api/favorite', { ids });
      const done = (data.copied || []).length;
      const already = (data.already || []).length;
      closeClassify(null);
      toast(already && !done ? '已在收藏夹中' : '已复制到收藏夹', 'ok');
      clearSelection();
      await refreshState();
      if (wasPreview && S.preview) {
        try { await refreshPreviewAfter({ focusId }); } catch (_) {}
      } else {
        await refreshCurrentView();
      }
    } catch (e) {
      st.favoriteBusy = false;
      const msg = (e && e.message) || String(e);
      if (errEl) errEl.textContent = '复制到收藏夹失败：' + msg;
      toast('复制到收藏夹失败：' + msg, 'error');
    }
  }

  async function classifySelected(flyTarget) {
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
      const filtered = targets.filter((t) => !t.pinned && !t.system
        && !String(t.path || '').startsWith('__action:')
        && t.path !== '未分类' && t.path !== '收藏夹'
        && !dirs.some((d) => t.path === d || t.path.startsWith(d + '/')));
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
        invalidateTargetsCache();
        await refreshState();
        await refreshCurrentView();
      } catch (e) {
        toast(e.message, 'error');
      }
      return;
    }
    if (!targets.length) { toast('还没有图库，先点「＋ 创建图库」', 'error'); return; }
    const ctx = classifyContext();
    // 分类图库/收藏夹必须让用户显式选「移动」还是「复制」。
    const choice = await openClassifyPicker(targets, ids.length, ctx, false, ids);
    if (!choice) return;
    const targetPath = choice.target || '';
    const target = targets.find((t) => t.path === targetPath);
    const label = target ? (target.name || target.path) : targetPath;
    try {
      const data = await postClassifyBatch(ids, targetPath, choice.mode);
      if (isFavoriteActionData(data)) {
        toastFavoriteActionData(data);
      } else if (data.action === '__action:skip') {
        toast(`已跳过 ${(data.skipped || []).length} 张（不移动文件，已记分类断点）`, 'ok');
      } else if (data.action === '__action:trash') {
        toast(`已把 ${(data.trashed || []).length} 张照片移入内置回收站（可撤回）`, 'ok');
      } else {
        const done = (data.moved || data.results || []).length;
        const bad = (data.errors || []).length;
        const verb = choice.mode === 'copy' ? '复制' : '移动';
        toast(`已把 ${done} 张照片${verb}到「${label}」` +
          (choice.mode === 'copy' ? '（原照片保留）' : '') +
          (bad ? `，${bad} 张失败` : '') + '（Backspace 可整批撤回）', 'ok');
      }
      flySelectedCards(ids, flyTarget || defaultClassifyTargetEl());
      S.selection.clear();
      S.anchorKey = '';
      invalidateTargetsCache();
      updateSelectionButtons();
      await refreshState();
      await refreshCurrentView();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  // Item 105：手机端多选批量分类（POST /api/classify-batch，兼容旧路径与结果字段）
  async function classifyIds(ids, targetPath, modeArg, flyTarget) {
    const list = (Array.isArray(ids) ? ids : []).filter((id) => id !== undefined && id !== null && id !== '');
    if (!list.length) { toast('请先勾选要分类的照片/视频', 'error'); return { ok: false, count: 0 }; }
    if (!targetPath) { toast('请选择分类图库', 'error'); return { ok: false, count: 0 }; }
    const ctx = classifyContext();
    const modes = (ctx && ctx.modes) || ['move'];
    const mode = modes.includes(modeArg) ? modeArg : ((ctx && ctx.default) || modes[0]);
    let label = String(targetPath);
    let targets = [];
    try {
      targets = await getTargets(true);
      const target = targets.find((t) => t.path === targetPath);
      if (target) label = target.name || target.path;
    } catch (_) { /* 标签只是展示 */ }
    try {
      const data = await postClassifyBatch(list, targetPath, mode);
      const moved = data.moved || data.results || [];
      const bad = (data.errors || []).length;
      const cat = data.category || {};
      const finalLabel = cat.name || cat.folder || label;
      const verb = mode === 'copy' ? '复制' : '移动';
      if (isFavoriteActionData(data)) {
        toastFavoriteActionData(data);
      } else if (data.action === '__action:skip') {
        toast(`已跳过 ${(data.skipped || []).length} 张（不移动文件，已记分类断点）`, 'ok');
      } else if (data.action === '__action:trash') {
        toast(`已把 ${(data.trashed || []).length} 张照片移入内置回收站（可撤回）`, 'ok');
      } else {
        toast(`已把 ${moved.length} 张照片${verb}到「${finalLabel}」` +
          (mode === 'copy' ? '（原照片保留）' : '') +
          (bad ? `，${bad} 张失败` : '') + '（可撤回）', 'ok');
      }
      flySelectedCards(list, flyTarget || defaultClassifyTargetEl());
      S.selection.clear();
      S.anchorKey = '';
      invalidateTargetsCache();
      updateSelectionButtons();
      await refreshState();
      await refreshCurrentView();
      return { ok: true, count: moved.length, bad, label: finalLabel };
    } catch (e) {
      toast(e.message, 'error');
      return { ok: false, error: e.message };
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
        const already = (data.already || []).length;
        const bad = (data.errors || []).length;
        toast(already && !done ? '已在收藏夹中'
          : `已复制 ${done} 张到「收藏夹」（原照片保留）${already ? `，${already} 张已在收藏夹中` : ''}${bad ? `，${bad} 张跳过/失败` : ''}`, 'ok');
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
      const already = (data.already || []).length;
      const bad = (data.errors || []).length;
      toast(already && !done ? '已在收藏夹中'
        : `已复制 ${done} 个到「收藏夹」（原文件保留）${already ? `，${already} 个已在收藏夹中` : ''}${bad ? `，${bad} 个跳过/失败` : ''}`, 'ok');
      await refreshState();
    } catch (e) {
      toast(e.message, 'error');
    } finally {
      if (released && S.sort === R) renderSort();
      R.busy = false;
    }
  }

  // Item 111：「⭐ 复制到收藏夹」动作绑定（__action:favorite）：复制收藏后前进下一张（copy 语义，不移动原文件）
  async function favoriteSortAction(flyTarget) {
    const R = S.sort;
    if (!R) return false;
    if (R.busy) { toast('上一步还在处理，稍等一下再按', ''); return false; }
    const photo = R.items[R.cursor];
    if (!photo) { toast('没有可收藏的照片', 'error'); return false; }
    if (R.source && R.source.kind === 'favorites') {
      toast('这张照片已经在收藏夹里了', '');
      await moveSort(1);
      return true;
    }
    R.busy = true;
    let released = false;
    try {
      released = await releaseSortVideo();
      const data = await POST('/api/favorite', { ids: [photo.id] });
      const done = (data.copied || []).length;
      const already = (data.already || []).length;
      const bad = (data.errors || []).length;
      toast(already && !done ? '已在收藏夹中'
        : `已复制到收藏夹${already ? `（${already} 个已在收藏夹中）` : ''}${bad ? `（${bad} 个跳过/失败）` : ''}`, 'ok');
      optimisticAdvanceSortPhoto(photo);
      await refreshState();
    } catch (e) {
      toast(e.message, 'error');
    } finally {
      if (released && S.sort === R) renderSort();
      R.busy = false;
    }
    return true;
  }

  // --------------------------------------------------------------- 左键拉框多选（Marquee）
  const marquee = {
    pending: false, active: false,
    startClientX: 0, startClientY: 0, lastClientX: 0, lastClientY: 0,
    startDocX: 0, startDocY: 0,
    base: null, container: null, scroller: null, raf: 0, autoRaf: 0,
    lastAutoTs: 0, suppressUntil: 0, wasMulti: false, toggleMode: false,
  };

  function marqueeContainerFor(target) {
    if (!(target instanceof Element)) return null;
    if (target.closest('button, a, input, textarea, select, .modal, .ctx-menu, .trash-row')) {
      return null;
    }
    return target.closest('#timeline, #browse-photos, #unclassified-grid, #favorites-grid, #card-grid, #browse-dirs');
  }

  function marqueeScrollOffset() {
    const sc = marquee.scroller;
    if (sc && sc.isConnected) {
      return { x: sc.scrollLeft || 0, y: sc.scrollTop || 0, el: sc };
    }
    return {
      x: window.scrollX || window.pageXOffset || 0,
      y: window.scrollY || window.pageYOffset || 0,
      el: null,
    };
  }

  function marqueeScrollerFor(container) {
    let el = container;
    while (el && el !== document.body && el !== document.documentElement) {
      let cs = null;
      try { cs = window.getComputedStyle(el); } catch (_) { cs = null; }
      if (cs) {
        const oy = String(cs.overflowY || '');
        const ox = String(cs.overflowX || '');
        if (/(auto|scroll|overlay)/.test(oy) || /(auto|scroll|overlay)/.test(ox)) return el;
      }
      el = el.parentElement;
    }
    return null;
  }

  function marqueeEdgeStep(clientY) {
    // 拖拽到滚动容器/视口顶/底边缘 48px 内时按距离比例平滑滚动（rAF 每帧调用）
    const threshold = 48;
    const maxStep = 18;
    const vh = window.innerHeight || document.documentElement.clientHeight || 0;
    if (!vh) return 0;
    let topEdge = 0;
    let bottomEdge = vh;
    const sc = marquee.scroller;
    if (sc && sc.isConnected) {
      const sr = sc.getBoundingClientRect();
      if (sr.height > 0) {
        topEdge = Math.max(0, sr.top);
        bottomEdge = Math.min(vh, sr.bottom);
      }
    }
    const topDist = threshold - (clientY - topEdge);
    if (topDist > 0) {
      return -Math.max(2, Math.min(maxStep, Math.ceil(maxStep * Math.min(threshold, topDist) / threshold)));
    }
    const bottomDist = threshold - (bottomEdge - clientY);
    if (bottomDist > 0) {
      return Math.max(2, Math.min(maxStep, Math.ceil(maxStep * Math.min(threshold, bottomDist) / threshold)));
    }
    return 0;
  }

  function marqueeDocRect() {
    // 文档/滚动容器绝对坐标：起点 startDocY = clientY + scrollTop 固定锚定在按下那排照片上
    const s = marqueeScrollOffset();
    const curX = marquee.lastClientX + s.x;
    const curY = marquee.lastClientY + s.y;
    const x1 = Math.min(marquee.startDocX, curX);
    const x2 = Math.max(marquee.startDocX, curX);
    const y1 = Math.min(marquee.startDocY, curY);
    const y2 = Math.max(marquee.startDocY, curY);
    return { x1, y1, x2, y2, scrollX: s.x, scrollY: s.y };
  }

  function paintMarquee() {
    marquee.raf = 0;
    if (!marquee.active) return;
    const rect = marqueeDocRect();
    const box = $('#marquee-box');
    // 选框 overlay 是 fixed：绝对坐标减当前滚动量还原到视口坐标
    box.style.left = `${rect.x1 - rect.scrollX}px`;
    box.style.top = `${rect.y1 - rect.scrollY}px`;
    box.style.width = `${Math.max(0, rect.x2 - rect.x1)}px`;
    box.style.height = `${Math.max(0, rect.y2 - rect.y1)}px`;
    const base = new Set(marquee.base || []);
    const hits = new Set();
    if (marquee.container) {
      marquee.container.querySelectorAll('.photo-card, .cat-card[data-dir]').forEach((card) => {
        const r = card.getBoundingClientRect();
        const docLeft = r.left + rect.scrollX;
        const docRight = r.right + rect.scrollX;
        const docTop = r.top + rect.scrollY;
        const docBottom = r.bottom + rect.scrollY;
        if (docLeft < rect.x2 && docRight > rect.x1
            && docTop < rect.y2 && docBottom > rect.y1) {
          const key = cardSelectionKey(card);
          if (key) hits.add(key);
        }
      });
    }
    const keys = new Set(base);
    if (marquee.toggleMode) {
      // 多选态：框内每一项与点击一致做 toggle（未选→选中，已选→取消），框外保留原选中
      hits.forEach((key) => {
        if (keys.has(key)) keys.delete(key);
        else keys.add(key);
      });
    } else {
      hits.forEach((key) => keys.add(key));
    }
    applyMarqueeSelection(keys, marquee.container);
  }

  function autoScrollMarqueeTick(ts) {
    marquee.autoRaf = 0;
    if (!marquee.active) return;
    const now = (typeof ts === 'number' && ts > 0)
      ? ts : (performance.now ? performance.now() : Date.now());
    const prev = marquee.lastAutoTs || 0;
    marquee.lastAutoTs = now;
    // 按帧间隔换算速度（60fps 下即 edgeStep 像素/帧；rAF 被节流时也能按时间补足滚动）
    const dt = prev > 0 ? Math.min(0.25, Math.max(0, (now - prev) / 1000)) : (1 / 60);
    const rate = marqueeEdgeStep(marquee.lastClientY);
    const step = rate === 0 ? 0 : rate * dt * 60;
    let moved = false;
    if (step !== 0) {
      const s = marqueeScrollOffset();
      if (s.el) {
        const max = Math.max(0, s.el.scrollHeight - s.el.clientHeight);
        const before = s.el.scrollTop;
        s.el.scrollTop = Math.max(0, Math.min(max, before + step));
        moved = s.el.scrollTop !== before;
      } else {
        const before = window.scrollY || window.pageYOffset || 0;
        window.scrollBy(0, step);
        moved = (window.scrollY || window.pageYOffset || 0) !== before;
      }
    }
    if (moved && !marquee.raf) marquee.raf = requestAnimationFrame(paintMarquee);
    marquee.autoRaf = requestAnimationFrame(autoScrollMarqueeTick);
  }

  function cancelMarquee() {
    if (!marquee.pending && !marquee.active) return;
    marquee.pending = false;
    marquee.active = false;
    marquee.container = null;
    marquee.scroller = null;
    marquee.base = null;
    marquee.toggleMode = false;
    marquee.wasMulti = false;
    if (marquee.raf) { cancelAnimationFrame(marquee.raf); marquee.raf = 0; }
    if (marquee.autoRaf) { cancelAnimationFrame(marquee.autoRaf); marquee.autoRaf = 0; }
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
          || modalOpen('#classify-modal')
          || modalOpen('#hotkey-modal')
          || modalOpen('#hotkey-bind-modal')
          || modalOpen('#feed-modal')
          || !$('#preview-modal').classList.contains('hidden')) {
        return;
      }
      const container = marqueeContainerFor(e.target);
      if (!container) return;
      const scroller = marqueeScrollerFor(container);
      let offX = 0;
      let offY = 0;
      if (scroller) {
        offX = scroller.scrollLeft || 0;
        offY = scroller.scrollTop || 0;
      } else {
        offX = window.scrollX || window.pageXOffset || 0;
        offY = window.scrollY || window.pageYOffset || 0;
      }
      marquee.pending = true;
      marquee.active = false;
      marquee.container = container;
      marquee.scroller = scroller;
      marquee.startClientX = e.clientX;
      marquee.startClientY = e.clientY;
      marquee.lastClientX = e.clientX;
      marquee.lastClientY = e.clientY;
      marquee.startDocX = e.clientX + offX;
      marquee.startDocY = e.clientY + offY;
      marquee.lastAutoTs = 0;
      const wasMulti = !!S.multi;
      marquee.wasMulti = wasMulti;
      marquee.toggleMode = wasMulti;
      marquee.base = (wasMulti || e.ctrlKey || e.metaKey || e.shiftKey)
        ? new Set(S.selection) : new Set();
    });

    document.addEventListener('mousemove', (e) => {
      if (!marquee.pending) return;
      marquee.lastClientX = e.clientX;
      marquee.lastClientY = e.clientY;
      if (!marquee.active) {
        if (Math.abs(e.clientX - marquee.startClientX) < 5
            && Math.abs(e.clientY - marquee.startClientY) < 5) {
          return;
        }
        marquee.active = true;
        if (!S.multi) enterMultiUI();
        document.body.classList.add('marquee-active');
        $('#marquee-box').classList.remove('hidden');
        if (!marquee.autoRaf) marquee.autoRaf = requestAnimationFrame(autoScrollMarqueeTick);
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
      marquee.scroller = null;
      marquee.base = null;
      marquee.toggleMode = false;
      marquee.wasMulti = false;
      if (marquee.raf) { cancelAnimationFrame(marquee.raf); marquee.raf = 0; }
      if (marquee.autoRaf) { cancelAnimationFrame(marquee.autoRaf); marquee.autoRaf = 0; }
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

  // --------------------------------------------------------------- Item 116：桌面端大图滚轮缩放 / 左键拖动 / 右键取消放大
  let previewZoomCtl = null;
  let sortZoomCtl = null;
  function makeImageZoom(stage, img) {
    if (!stage || !img) return null;
    const MIN_SCALE = 1;
    const MAX_SCALE = 5;
    const state = {
      scale: 1, tx: 0, ty: 0,
      dragging: false, startClientX: 0, startClientY: 0, startTx: 0, startTy: 0,
    };
    function stageMetrics() {
      const r = stage.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height };
    }
    function clampPan() {
      if (state.scale <= 1 + 0.0001) {
        state.scale = 1;
        state.tx = 0;
        state.ty = 0;
        return;
      }
      state.scale = Math.min(MAX_SCALE, Math.max(MIN_SCALE, state.scale));
      const c = stageMetrics();
      const bw = img.offsetWidth || 0;
      const bh = img.offsetHeight || 0;
      const maxTx = Math.max(0, (bw * state.scale - c.w) / 2);
      const maxTy = Math.max(0, (bh * state.scale - c.h) / 2);
      state.tx = Math.min(maxTx, Math.max(-maxTx, state.tx));
      state.ty = Math.min(maxTy, Math.max(-maxTy, state.ty));
    }
    function apply() {
      const zoomed = state.scale > 1 + 0.0001;
      if (!zoomed) {
        state.scale = 1;
        state.tx = 0;
        state.ty = 0;
      }
      img.style.transformOrigin = 'center center';
      img.style.transform = zoomed
        ? `translate(${state.tx.toFixed(2)}px, ${state.ty.toFixed(2)}px) scale(${state.scale.toFixed(4)})`
        : 'translate(0px, 0px) scale(1)';
      img.style.cursor = zoomed ? (state.dragging ? 'grabbing' : 'grab') : '';
      const scaleText = String(Number(state.scale.toFixed(4)));
      const xText = String(Number(state.tx.toFixed(2)));
      const yText = String(Number(state.ty.toFixed(2)));
      img.dataset.zoomScale = scaleText;
      img.dataset.zoomX = xText;
      img.dataset.zoomY = yText;
      stage.dataset.zoomScale = scaleText;
      stage.dataset.zoomX = xText;
      stage.dataset.zoomY = yText;
      stage.classList.toggle('is-zoomed', zoomed);
    }
    function reset() {
      stopDrag();
      state.scale = 1;
      state.tx = 0;
      state.ty = 0;
      apply();
    }
    function imageReady() {
      return !!(img && !img.classList.contains('hidden') && img.getAttribute('src'));
    }
    function onMouseMove(e) {
      if (!state.dragging) return;
      e.preventDefault();
      state.tx = state.startTx + (e.clientX - state.startClientX);
      state.ty = state.startTy + (e.clientY - state.startClientY);
      clampPan();
      apply();
    }
    function stopDrag() {
      if (!state.dragging) return;
      state.dragging = false;
      window.removeEventListener('mousemove', onMouseMove);
      window.removeEventListener('mouseup', onMouseUp);
      document.body.classList.remove('zoom-panning');
      img.style.cursor = state.scale > 1 + 0.0001 ? 'grab' : '';
    }
    function onMouseUp() {
      stopDrag();
    }
    function onMouseDown(e) {
      if (isMobileUiContext()) return;
      if (e.button !== 0 || state.scale <= 1 + 0.0001) return;
      if (!imageReady()) return;
      if (e.target instanceof Element
          && e.target.closest('button, a, input, textarea, select, video')) return;
      if (e.target !== img && !stage.contains(e.target)) return;
      e.preventDefault();
      stopDrag();
      state.dragging = true;
      state.startClientX = e.clientX;
      state.startClientY = e.clientY;
      state.startTx = state.tx;
      state.startTy = state.ty;
      img.style.cursor = 'grabbing';
      document.body.classList.add('zoom-panning');
      window.addEventListener('mousemove', onMouseMove);
      window.addEventListener('mouseup', onMouseUp);
    }
    function onWheel(e) {
      if (isMobileUiContext()) return;
      if (!imageReady()) return;
      if (e.target instanceof Element && e.target.closest('button')) return;
      e.preventDefault();
      const oldScale = state.scale;
      const delta = Number(e.deltaY) || 0;
      const factor = Math.exp(-delta * 0.0015);
      const nextScale = Math.min(MAX_SCALE, Math.max(MIN_SCALE, oldScale * factor));
      if (Math.abs(nextScale - oldScale) < 0.0001) {
        apply();
        return;
      }
      const c = stageMetrics();
      const ratio = nextScale / oldScale;
      const px = e.clientX - c.x - state.tx;
      const py = e.clientY - c.y - state.ty;
      state.scale = nextScale;
      state.tx = state.tx + px * (1 - ratio);
      state.ty = state.ty + py * (1 - ratio);
      clampPan();
      apply();
    }
    function onContextMenu(e) {
      if (isMobileUiContext()) return;
      if (state.scale <= 1 + 0.0001) return;  // 1x：保持原上下文菜单/右键行为
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      reset();
    }
    function onDragStart(e) {
      if (state.scale > 1 + 0.0001) e.preventDefault();
    }
    stage.addEventListener('wheel', onWheel, { passive: false });
    stage.addEventListener('mousedown', onMouseDown);
    stage.addEventListener('contextmenu', onContextMenu, true);
    img.addEventListener('dragstart', onDragStart);
    apply();
    return { state, reset, apply, get scale() { return state.scale; } };
  }
  function installDesktopImageZoom() {
    if (previewZoomCtl) return;
    previewZoomCtl = makeImageZoom(document.querySelector('#preview-modal .preview-stage'), $('#preview-img'));
    sortZoomCtl = makeImageZoom($('#sort-stage'), $('#sort-img'));
  }
  function resetPreviewZoom() {
    try { if (previewZoomCtl) previewZoomCtl.reset(); } catch (_) {}
  }
  function resetSortZoom() {
    try { if (sortZoomCtl) sortZoomCtl.reset(); } catch (_) {}
  }

  // --------------------------------------------------------------- 看原图（大图预览弹窗）
  function previewItemsFor(source) {
    if (!source) return [];
    let items = [];
    if (source.kind === 'timeline') items = (S.timeline && S.timeline.items) || [];
    else if (source.kind === 'unclassified') items = (S.unclassified && S.unclassified.items) || [];
    else if (source.kind === 'favorites') items = (S.favorites && S.favorites.items) || [];
    else if (source.kind === 'dir') items = (S.browse && S.browse.items) || [];
    else if (source.kind === 'vlib') items = (S.vlib && S.vlib.photos) || [];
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
    // 源头展开：打开前先记录被点击的缩略图 rect/src（FLIP 起点）；精简动效时直接跳过
    const zoomSource = (!PSMotion.isReduced() && photo && !isVideo(photo))
      ? PSMotion.findVisibleThumb(photo.id, 'preview') : null;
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
    syncSupportFloat();
    renderPreview();
    try { if (window.PSMobile && typeof window.PSMobile.updateActionBar === 'function') window.PSMobile.updateActionBar(); } catch (_) {}
    try { if (window.PSMobile && typeof window.PSMobile.updateGridToolbar === 'function') window.PSMobile.updateGridToolbar(); } catch (_) {}
    try { PSMotion.holdAnimating(240); } catch (_) {}
    if (zoomSource) {
      try { PSMotion.openPreviewZoom(zoomSource); } catch (_) {}
    }
  }

  function closePreview(opts = {}) {
    resetPreviewZoom();
    const P = S.preview;
    const photo = P && P.items ? P.items[P.cursor] : null;
    // 回哪去：状态立刻切换，固定层只做视觉上的反向 FLIP（精简动效时跳过）
    if (opts.zoom !== false && !PSMotion.isReduced() && photo && !isVideo(photo)) {
      try { PSMotion.closePreviewZoom(photo); } catch (_) {}
    } else {
      try { PSMotion.finishZoom(); } catch (_) {}
    }
    const vid = $('#preview-video');
    blurIfActive(vid);
    releaseMediaEl(vid);
    vid.classList.add('hidden');
    $('#preview-modal').classList.add('hidden');
    syncSupportFloat();
    const img = $('#preview-img');
    if (img) {
      img.removeAttribute('src');
      img.alt = '';
      img.classList.remove('hidden');
    }
    S.preview = null;
    try {
      if (window.PSMobile && typeof window.PSMobile.syncPreviewTrack === 'function') {
        window.PSMobile.syncPreviewTrack();
      }
      if (window.PSMobile && typeof window.PSMobile.updateActionBar === 'function') {
        window.PSMobile.updateActionBar();
      }
      if (window.PSMobile && typeof window.PSMobile.updateGridToolbar === 'function') {
        window.PSMobile.updateGridToolbar();
      }
    } catch (_) { /* 忽略 */ }
  }

  function renderPreview() {
    const P = S.preview;
    if (!P) return;
    resetPreviewZoom();
    const photo = P.items[P.cursor];
    if (!photo) { closePreview(); return; }
    const total = P.items.length;
    const video = isVideo(photo);
    $('#preview-title').textContent = photo.name;
    const sourceLabel = (P.source && (P.source.title || P.source.rel)) || '图库';
    $('#preview-meta').textContent =
      `第 ${P.cursor + 1} / ${total} 张 · ${sourceLabel}`;
    const img = $('#preview-img');
    const vid = $('#preview-video');
    let trackSynced = false;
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
      img.dataset.media = 'image';
      // Item 114：手机预渲染轨道已接管舞台时，不再给被 CSS 隐藏的 #preview-img 赋 /api/file src，
      // 避免重复拉原图/空帧抢占；轨道落定前先 sync 拿到是否激活。
      let trackUsed = false;
      try {
        if (window.PSMobile && typeof window.PSMobile.syncPreviewTrack === 'function') {
          trackUsed = !!window.PSMobile.syncPreviewTrack();
          trackSynced = true;
        }
      } catch (_) { trackUsed = false; }
      if (trackUsed) {
        if (img.getAttribute('src')) img.removeAttribute('src');
      } else if (img.getAttribute('src') !== fileUrl(photo)) {
        img.src = fileUrl(photo);
      }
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
    if (!trackSynced) {
      try {
        if (window.PSMobile && typeof window.PSMobile.syncPreviewTrack === 'function') {
          window.PSMobile.syncPreviewTrack();
        }
      } catch (_) { /* 手机预渲染轨道失败不影响预览 */ }
    }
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
      closePreview({ zoom: false });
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
    const choice = await openClassifyPicker(targets, 1, ctx, false, [photo.id]);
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
      if (isFavoriteActionData(data)) {
        toastFavoriteActionData(data);
      } else {
        toast(`已${verb}到「${moved.category || label}」` +
          (moved.renamed ? `（同名，改名为 ${moved.dest_name}）` : '') +
          (choice.mode === 'copy' ? '（原照片保留）' : ''), 'ok');
      }
      PSMotion.flyFromStage('preview', document.querySelector('#preview-classify') || defaultClassifyTargetEl());
      if (choice.mode === 'move') {
        // 飞影层已快照旧图：同步把下一张预渲染好的图切上来，再后台刷新状态
        if (nextId) {
          const ni = P.items.findIndex((p) => p.id === nextId);
          if (ni >= 0) {
            P.stepSeq = (P.stepSeq || 0) + 1;
            P.cursor = ni;
            renderPreview();
          }
        }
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

  // Item 105：手机端大图预览单张分类（POST /api/classify），成功后自动前进下一张并提示可撤回
  async function previewClassifyTarget(targetPath, modeArg, flyTarget) {
    const P = S.preview;
    if (!P) return { ok: false };
    const photo = P.items[P.cursor];
    if (!photo) return { ok: false };
    if (!targetPath) { toast('请选择分类图库', 'error'); return { ok: false }; }
    if (String(targetPath) === '__action:skip') {
      try {
        const nextId = await previewNextId();
        await releasePreviewVideo();
        await POST('/api/classify', { id: photo.id, target: '__action:skip', mode: 'move' });
        toast('已跳过（不移动文件），下一张', '');
        invalidateTargetsCache();
        if (!S.preview) return { ok: true, label: '跳过' };
        if (nextId) {
          const ni = P.items.findIndex((p) => p.id === nextId);
          if (ni >= 0) { P.stepSeq = (P.stepSeq || 0) + 1; P.cursor = ni; renderPreview(); }
        }
        await refreshPreviewAfter({ focusId: nextId || photo.id });
        return { ok: true, label: '跳过' };
      } catch (e) {
        toast(e.message, 'error');
        return { ok: false, error: e.message };
      }
    }
    if (String(targetPath) === '__action:trash') {
      await previewDelete(flyTarget);
      return { ok: true, label: '回收站' };
    }
    if (String(targetPath) === '__action:favorite') {
      await previewFavorite();
      return { ok: true, label: '收藏夹' };
    }
    const ctx = modeContextForSource(P.source);
    const mode = ctx.modes.includes(modeArg) ? modeArg : ctx.default;
    let label = String(targetPath);
    try {
      const targets = await getTargets(true);
      const target = targets.find((t) => t.path === targetPath);
      if (target) label = target.name || target.path;
    } catch (_) { /* 标签只是展示 */ }
    const nextId = await previewNextId();
    await releasePreviewVideo();
    try {
      const data = await POST('/api/classify', {
        id: photo.id, target: targetPath, mode,
      });
      const moved = data.moved || {};
      const verb = mode === 'copy' ? '复制' : '移动';
      if (isFavoriteActionData(data)) {
        toastFavoriteActionData(data);
      } else {
        toast(`已${verb}到「${moved.category || label}」` +
          (moved.renamed ? `（同名，改名为 ${moved.dest_name}）` : '') +
          (mode === 'copy' ? '（原照片保留）' : '') + '（可撤回）', 'ok');
      }
      const targetEl = flyTarget
        || document.querySelector('#mobile-action-bar:not(.hidden) button[data-action="classify"]')
        || defaultClassifyTargetEl()
        || document.querySelector('#preview-classify');
      PSMotion.flyFromStage('preview', targetEl);
      invalidateTargetsCache();
      if (mode === 'move') {
        if (nextId) {
          const ni = P.items.findIndex((p) => p.id === nextId);
          if (ni >= 0) {
            P.stepSeq = (P.stepSeq || 0) + 1;
            P.cursor = ni;
            renderPreview();
          }
        }
        await refreshPreviewAfter({ focusId: nextId });
      } else {
        await refreshPreviewAfter({ focusId: photo.id });
      }
      return { ok: true, label: moved.category || label };
    } catch (e) {
      toast(e.message, 'error');
      if (S.preview) renderPreview();
      return { ok: false, error: e.message };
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
      const already = (data.already || []).length;
      const bad = (data.errors || []).length;
      toast(already && !done ? '已在收藏夹中'
        : `已复制 ${done} 个到「收藏夹」（原文件保留）${already ? `，${already} 个已在收藏夹中` : ''}${bad ? `，${bad} 个跳过/失败` : ''}`, 'ok');
      await refreshPreviewAfter({ focusId: photo.id });
    } catch (e) {
      toast(e.message, 'error');
      if (S.preview) renderPreview();
    }
  }

  async function previewDelete(flyTarget) {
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
      PSMotion.flyFromStage('preview', flyTarget || defaultDeleteTargetEl() || document.querySelector('#preview-delete'));
      if (nextId) {
        const ni = P.items.findIndex((p) => p.id === nextId);
        if (ni >= 0) {
          P.stepSeq = (P.stepSeq || 0) + 1;
          P.cursor = ni;
          renderPreview();
        }
      }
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
      invalidateTargetsCache();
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
    // 从大图浏览态点「开始分类」进入分类态：退出分类（返回/关闭）时回到这张大图，
    // 夹层恢复「开始分类 + 自定义图库」。
    const previewReturn = {
      source: { ...P.source, media: P.source.media || S.mediaFilter },
      photoId: photo.id,
      photo: { ...photo },
    };
    await releasePreviewVideo();
    closePreview({ zoom: false });
    openSort({ ...source, previewReturn }, photo.id);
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
    if (S.view === 'vlibrary') {
      if (S.vlib && S.vlib.facet === 'time') {
        // 虚拟图库「时间」维度 = 原时间分类：只复制不移动，来源判定与时间线一致
        return { kind: 'timeline', title: '时间分类' };
      }
      return {
        kind: 'vlib', title: '虚拟图库',
        facet: (S.vlib && S.vlib.facet) || 'source',
        value: (S.vlib && S.vlib.value) || '',
      };
    }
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
    if (S.view === 'vlibrary') {
      if (S.vlib && S.vlib.facet === 'time') return (S.timeline && S.timeline.items) || [];
      return (S.vlib && S.vlib.photos) || [];
    }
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

  function coverCategoryForPhoto(photo) {
    if (!photo) return null;
    const rel = String(photo.rel || '').replace(/\\/g, '/');
    const top = rel.split('/')[0] || '';
    if (!top || !rel.includes('/')) return null;
    const cats = (S.state && S.state.counts && S.state.counts.categories) || [];
    const hit = cats.find((c) => String(c.folder || '').toLowerCase() === top.toLowerCase());
    if (!hit) return null;
    return { folder: String(hit.folder || top), name: String(hit.name || top) };
  }

  async function setCoverFromPhotoMenu() {
    const state = photoMenu;
    if (!state || state.kind !== 'photo' || !state.photos || state.photos.length !== 1) {
      closePhotoMenu();
      return;
    }
    const photo = state.photos[0];
    const cat = coverCategoryForPhoto(photo);
    closePhotoMenu();
    if (!cat) {
      toast('这张照片不在图库分类内，无法设为封面', 'error');
      return;
    }
    try {
      const data = await POST('/api/category/cover', {
        category: cat.folder, folder: cat.folder, id: photo.id, rel: photo.rel,
      });
      if (data && data.state) applyState(data.state);
      renderCards();
      toast(`已将「${cat.name}」的封面设为 ${photo.name || photo.rel}`, 'ok');
    } catch (e) {
      toast((e && e.message) || '设为封面失败', 'error');
    }
  }

  function showItemMenu(state, x, y) {
    photoMenu = state;
    const menu = $('#photo-ctx-menu');
    const count = state.kind === 'photo' ? state.photos.length : state.dirs.length;
    const multi = count > 1;
    const classify = menu.querySelector('button[data-action="classify"]');
    const fav = menu.querySelector('button[data-action="favorite"]');
    const rename = menu.querySelector('button[data-action="rename"]');
    const info = menu.querySelector('button[data-action="info"]');
    const cover = menu.querySelector('button[data-action="cover"]');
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
    // 多选时批量重命名/具体信息没有意义：只保留 分类▸/收藏/删除，单选才给重命名与具体信息。
    rename.classList.toggle('hidden', multi);
    if (info) info.classList.toggle('hidden', multi || state.kind !== 'photo');
    if (cover) {
      const singlePhoto = state.kind === 'photo' && !multi ? state.photos[0] : null;
      const coverCat = coverCategoryForPhoto(singlePhoto);
      cover.classList.toggle('hidden', !coverCat);
      if (coverCat) {
        cover.disabled = false;
        cover.dataset.coverFolder = coverCat.folder;
        cover.title = `将「${singlePhoto.name || singlePhoto.rel}」设为图库「${coverCat.name}」的封面`;
      } else {
        cover.dataset.coverFolder = '';
      }
    }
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
    const root = { path: '', name: '', target: null, children: new Map() };
    (targets || []).forEach((t) => {
      const parts = String(t.path || '').split('/').filter(Boolean);
      if (!parts.length) return;
      let node = root;
      let prefix = '';
      parts.forEach((part, i) => {
        prefix = prefix ? `${prefix}/${part}` : part;
        if (!node.children.has(part)) {
          node.children.set(part, { name: part, path: prefix, target: null, children: new Map() });
        }
        node = node.children.get(part);
        if (i === parts.length - 1) {
          node.target = t;
          if (t && t.name) node.name = String(t.name);
        }
      });
    });
    return root;
  }

  function targetNodeAtPath(root, path) {
    const text = String(path || '').replace(/^\/+|\/+$/g, '');
    if (!text) return root;
    let node = root;
    for (const part of text.split('/').filter(Boolean)) {
      if (!node || !node.children) return null;
      node = node.children.get(part);
    }
    return node || null;
  }

  function targetParentPath(path) {
    const parts = String(path || '').split('/').filter(Boolean);
    parts.pop();
    return parts.join('/');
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
      // 批量移动/复制目录：目标不能是系统库/动作目标，也不能是已选目录自身或其子目录（防自嵌套）。
      targets = targets.filter((t) => !t.pinned && !t.system
        && !String(t.path || '').startsWith('__action:')
        && t.path !== '未分类' && t.path !== '收藏夹');
      const chosen = state.dirs.map((d) => d.rel);
      targets = targets.filter((t) => !chosen.some(
        (rel) => t.path === rel || String(t.path || '').startsWith(rel + '/')));
    }
    const tree = buildTargetTree(targets);
    let currentPath = '';

    const renderLevel = () => {
      // Item 116：单层左右拆分下钻菜单——左直接存入，右 › 原地替换为下一级（不叠弹窗/不缩进套娃）
      menu.innerHTML = '';
      const node = targetNodeAtPath(tree, currentPath) || tree;
      if (currentPath) {
        const up = document.createElement('button');
        up.type = 'button';
        up.className = 'ctx-back ctx-up';
        up.dataset.action = 'back';
        up.textContent = '← 返回上一级';
        up.title = '回到上一级图库列表';
        up.addEventListener('click', (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          currentPath = targetParentPath(currentPath);
          renderLevel();
          placePhotoSubmenu(menu, anchorRow.getBoundingClientRect());
        });
        menu.appendChild(up);
      } else {
        menu.appendChild(makeCtxBackButton(1, () => photoMenuBackFrom(menu, anchorRow)));
      }
      if (state.ctx.modes.length > 1) {
        const bar = document.createElement('div');
        bar.className = 'ctx-mode';
        state.ctx.modes.forEach((mode) => {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.dataset.mode = mode;
          btn.className = photoMenu && photoMenu.mode === mode ? 'is-active' : '';
          btn.textContent = mode === 'copy' ? '复制到' : '移动到';
          btn.addEventListener('click', (ev) => {
            ev.stopPropagation();
            if (!photoMenu) return;
            photoMenu.mode = mode;
            renderLevel();
            placePhotoSubmenu(menu, anchorRow.getBoundingClientRect());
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
      if (currentPath) {
        const cur = document.createElement('div');
        cur.className = 'ctx-current-path';
        cur.textContent = currentPath;
        menu.appendChild(cur);
      }
      const children = Array.from((node && node.children ? node.children.values() : []));
      if (!children.length) {
        const empty = document.createElement('div');
        empty.className = 'ctx-loading';
        empty.textContent = '这一层没有子图库';
        menu.appendChild(empty);
        return;
      }
      children.forEach((child) => {
        const path = child.path || (child.target && child.target.path) || child.name;
        if (!path) return;
        const label = (child.target && child.target.name) || child.name || path;
        const hasChildren = !!(child.children && child.children.size);
        const row = document.createElement('div');
        row.className = 'ctx-split-row';
        row.dataset.path = path;
        const pick = document.createElement('button');
        pick.type = 'button';
        pick.className = 'ctx-target ctx-pick';
        pick.dataset.target = path;
        pick.title = '直接归类/存入「' + path + '」';
        pick.innerHTML = `<span class="ctx-target-name">${esc(label)}</span>`;
        pick.addEventListener('click', (ev) => {
          ev.stopPropagation();
          if (!photoMenu) return;
          const targetRect = PSMotion.readRect(pick);
          classifyFromPhotoMenu(path, targetRect ? { rect: targetRect } : null);
        });
        row.appendChild(pick);
        if (hasChildren) {
          const drill = document.createElement('button');
          drill.type = 'button';
          drill.className = 'ctx-drill';
          drill.dataset.action = 'drill';
          drill.dataset.drill = path;
          drill.dataset.target = path;
          drill.setAttribute('aria-label', `进入「${label}」的下一级子图库`);
          drill.title = '进入下一级';
          drill.textContent = '›';
          drill.addEventListener('click', (ev) => {
            ev.stopPropagation();
            currentPath = path;
            renderLevel();
            placePhotoSubmenu(menu, anchorRow.getBoundingClientRect());
          });
          row.appendChild(drill);
        }
        menu.appendChild(row);
      });
    };
    renderLevel();
    placePhotoSubmenu(menu, anchorRow.getBoundingClientRect());
  }

  async function classifyFromPhotoMenu(targetPath, flyTarget) {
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
        invalidateTargetsCache();
        await refreshState();
        await refreshCurrentView();
        return;
      }
      const ids = state.photos.map((p) => p.id);
      const data = await postClassifyBatch(ids, targetPath, mode);
      const movedList = data.moved || data.results || [];
      const done = movedList.length;
      const bad = (data.errors || []).length;
      const renamed = movedList.filter((m) => m.renamed).length;
      const verb = mode === 'copy' ? '复制' : '移动';
      const cat = data.category || {};
      const label = cat.name || cat.folder || targetPath;
      if (isFavoriteActionData(data)) {
        toastFavoriteActionData(data);
      } else if (data.action === '__action:skip') {
        toast(`已跳过 ${(data.skipped || ids).length} 张（不移动文件，已记分类断点）`, 'ok');
      } else if (data.action === '__action:trash') {
        toast(`已把 ${(data.trashed || []).length} 张照片移入内置回收站（可撤回）`, 'ok');
      } else {
        toast(`已把 ${done} 张照片${verb}到「${label}」` +
          (renamed ? `（${renamed} 张同名，已自动加序号）` : '') +
          (mode === 'copy' ? '（原照片保留）' : '') +
          (bad ? `，${bad} 张失败` : '') + '（Backspace 可整批撤回）', 'ok');
      }
      flySelectedCards(ids, flyTarget || defaultClassifyTargetEl());
      clearSelection();
      invalidateTargetsCache();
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
        const already = (data.already || []).length;
        const bad = (data.errors || []).length;
        toast(already && !done ? '已在收藏夹中'
          : `已复制 ${done} 张到「收藏夹」（原照片保留）${already ? `，${already} 张已在收藏夹中` : ''}`
            + (bad ? `，${bad} 张跳过/失败` : ''), 'ok');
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
      flySelectedCards(photos.map((p) => p.id), defaultDeleteTargetEl());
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
          invalidateTargetsCache();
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
      invalidateTargetsCache();
      if (opts.refresh !== false) await refreshCurrentView();
      return true;
    } catch (e) {
      toast(e.message, 'error');
      return false;
    }
  }

  // --------------------------------------------------------------- 大图分拣页
  let sortToken = 0;
  let progressLastId = '';
  let progressTimer = 0;

  // Item 115：分类断点自动保存（防抖 180ms），重开分拣页自动跳到上次停下的位置
  function saveClassifyProgress() {
    try {
      const R = S.sort;
      if (!R || !R.source || !R.items || !R.items.length) return;
      const photo = R.items[R.cursor];
      if (!photo || !photo.id) return;
      if (photo.id === progressLastId && !progressTimer) return;
      progressLastId = photo.id;
      const send = () => {
        const pid = progressLastId;
        if (!pid) return;
        POST('/api/classify/progress', { id: pid }).then((d) => {
          if (d && S.state && typeof d.classify_resume === 'object') {
            S.state.classify_resume = d.classify_resume;
          }
        }).catch(() => {});
      };
      if (progressTimer) { clearTimeout(progressTimer); progressTimer = 0; }
      progressTimer = setTimeout(send, 180);
    } catch (_) {}
  }

  async function resetClassifyProgress() {
    progressLastId = '';
    if (progressTimer) { clearTimeout(progressTimer); progressTimer = 0; }
    try {
      const d = await POST('/api/classify/progress', { reset: true });
      if (d && S.state && typeof d.classify_resume === 'object') {
        S.state.classify_resume = d.classify_resume;
      }
    } catch (_) {}
  }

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
      mode: ctx.default, offset: 0, resumed: false, resumeRel: '',
    };
    setMulti(false, { silent: true });
    showView('sort');
    renderHotkeys();
    renderSortMode();
    // Item 115 P3-3：未分类 6000+ 张时不再只翻前 5 页硬找；直接用 resume.index 跳页加载
    const resume = (!focusId && S.state && S.state.classify_resume) || {};
    const resumeRel = String(resume.rel || '');
    let resumeStartOffset = 0;
    if (resumeRel && sortSource.kind === 'unclassified') {
      try {
        const head = await GET('/api/unclassified', {
          offset: 0, limit: 1, media: sortSource.media,
        });
        const info = (head && head.resume) || {};
        const idx = Number(info.index);
        if (info.rel === resumeRel && Number.isInteger(idx) && idx > 0) {
          resumeStartOffset = idx;
        }
      } catch (_) { resumeStartOffset = 0; }
      if (token !== sortToken) return;
    }
    await loadSort(true, false, token, resumeStartOffset);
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
    } else if (resumeRel) {
      let idx = S.sort.items.findIndex((p) => p.rel === resumeRel);
      let guard = 0;
      while (idx < 0 && S.sort.hasMore && guard < 5) {
        await loadSort(false, false, token);
        if (token !== sortToken) return;
        idx = S.sort.items.findIndex((p) => p.rel === resumeRel);
        guard += 1;
      }
      if (idx >= 0) {
        S.sort.cursor = idx;
        S.sort.resumed = true;
        S.sort.resumeRel = resumeRel;
        progressLastId = S.sort.items[idx].id || '';
      }
    }
    renderSortMode();
    renderSort();
  }

  async function loadSort(reset, render = true, token = sortToken, startOffset = 0) {
    const R = S.sort;
    if (!R || R.loading) return;
    if (!reset && !R.hasMore) return;
    R.loading = true;
    try {
      const nextOffset = reset
        ? Math.max(0, Number(startOffset) || 0)
        : ((Number(R.offset) || 0) + R.items.length);
      const data = await fetchSortPage(R.source, nextOffset, 300);
      if (token !== sortToken) return;
      if (reset) {
        R.items = [];
        R.cursor = 0;
        R.filmCount = -1;
        R.offset = nextOffset;
      }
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
      const params = { dir: source.rel, offset, limit, media };
      if (source.recursive) params.recursive = 1;
      const d = await GET('/api/browse', params);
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
      btn.dataset.folder = c.folder || '';
      btn.dataset.target = c.folder || '';
      const label = c.is_top === false ? `${c.name}` : c.name;
      btn.innerHTML = `<span class="slot-key">${esc(c.hotkey)}</span>
        <span class="slot-label">${esc(label)}</span>`;
      btn.title = `按 ${c.hotkey} 归到「${c.folder}」`;
      btn.addEventListener('click', () => classifyCurrent(c.hotkey, btn));
      host.appendChild(btn);
    });
    // 动作快捷键（删除 / 复制到收藏夹）也显示在分拣页快捷键条里，点击同样立刻执行
    const actionBindings = getActionBindings();
    ACTION_DEFS.forEach((def) => {
      const hk = actionBindings[def.target.toLowerCase()];
      if (!hk) return;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'slot slot-action';
      btn.dataset.hotkey = hk;
      btn.dataset.target = def.target;
      const actLabel = def.slotLabel || def.name;
      btn.innerHTML = `<span class="slot-key">${esc(hk)}</span>
        <span class="slot-label">${esc(actLabel)}</span>`;
      btn.title = `按 ${hk} ${def.name}`;
      btn.addEventListener('click', () => sortQuickAction(def.target, btn));
      host.appendChild(btn);
    });
    const hint = $('#sort-hint-keys');
    if (hint) {
      const actKeys = ACTION_DEFS.map((d) => actionBindings[d.target.toLowerCase()]).filter(Boolean);
      const keys = cats.map((c) => c.hotkey).concat(actKeys);
      hint.textContent = keys.length
        ? `${keys.join(' / ')} 归类 / 动作`
        : '还没有绑定快捷键 — 点右上角「⌨️ 绑定快捷键」选卡片后再按按键';
    }
  }

  function renderSortMode() {
    const R = S.sort;
    if (!R) return;
    const ctx = modeContextForSource(R.source);
    if (!ctx.modes.includes(R.mode)) R.mode = ctx.default;
    $('#sort-mode-label').textContent = ctx.label;
    const sortTitle = $('#sort-title');
    if (sortTitle) {
      const sourceTitle = (R.source && R.source.title) || '当前视图';
      const kind = R.source && R.source.kind;
      let modeShort;
      if (kind === 'timeline') modeShort = '仅复制';
      else if (kind === 'favorites') modeShort = '仅复制';
      else if (kind === 'unclassified') modeShort = '移动移出';
      else modeShort = R.mode === 'copy' ? '复制到图库' : '移动到图库';
      sortTitle.textContent = `${sourceTitle} · ${modeShort}`;
    }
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
    const restartBtn = $('#btn-sort-restart');
    if (restartBtn) {
      restartBtn.disabled = !R.resumed;
      restartBtn.classList.toggle('hidden', !R.resumed);
    }
    // 手机精简顶栏的模式切换按钮（普通分类可切换 移动到/复制到；时间库/未分类/收藏夹只读展示当前模式）
    try {
      if (window.PSMobile && typeof window.PSMobile.onSortModeChange === 'function') {
        window.PSMobile.onSortModeChange();
      }
    } catch (_) {}
  }

  // 手机端普通分类分拣页切换 移动到/复制到（受来源库规则约束：不在 ctx.modes 内的模式直接忽略）
  function setSortMode(mode) {
    const R = S.sort;
    if (!R) return false;
    const ctx = modeContextForSource(R.source);
    if (!ctx.modes.includes(mode)) return false;
    if (R.mode === mode) return true;
    R.mode = mode;
    renderSortMode();
    return true;
  }

  function renderSort() {
    const R = S.sort;
    if (!R) return;
    resetSortZoom();
    const cur = R.items[R.cursor];
    const img = $('#sort-img');
    const vid = $('#sort-video');
    let trackSynced = false;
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
      $('#sort-counter').textContent = `${(Number(R.offset) || 0) + R.cursor + 1} / ${R.total || R.items.length}`;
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
      // Item 114：手机预渲染轨道接管舞台时不再给被隐藏的 #sort-img 赋 /api/file src
      let trackUsed = false;
      try {
        if (window.PSMobile && typeof window.PSMobile.syncSortTrack === 'function') {
          trackUsed = !!window.PSMobile.syncSortTrack();
          trackSynced = true;
        }
      } catch (_) { trackUsed = false; }
      if (trackUsed) {
        if (img.getAttribute('src')) img.removeAttribute('src');
        img.dataset.id = cur.id;
        R.imgKey = cur.id;
      } else if (R.imgKey !== cur.id || img.getAttribute('src') !== fileUrl(cur)) {
        img.src = fileUrl(cur);
        img.dataset.id = cur.id;
        R.imgKey = cur.id;
      }
      img.alt = cur.name;
      $('#sort-empty').classList.add('hidden');
      $('#sort-meta').classList.remove('hidden');
      $('#sort-name').textContent = cur.name;
      $('#sort-counter').textContent = `${(Number(R.offset) || 0) + R.cursor + 1} / ${R.total || R.items.length}`;
    }
    renderFilmstrip(false);
    if (!trackSynced) {
      try {
        if (window.PSMobile && typeof window.PSMobile.syncSortTrack === 'function') {
          window.PSMobile.syncSortTrack();
        }
      } catch (_) { /* 手机预渲染轨道失败不影响分拣 */ }
    }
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
        item.dataset.id = photo.id;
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

  // Item 105 追加：分拣动作乐观推进 + 顺序队列。
  // 每次按键同步推进索引/状态、立即切到下一张预渲染图；网络请求按队列顺序提交，飞影动画不 await。
  function ensureSortQueue() {
    const R = S.sort;
    if (!R) return null;
    if (!R.queue) R.queue = Promise.resolve();
    if (typeof R.pendingOps !== 'number') R.pendingOps = 0;
    return R;
  }
  function enqueueSortOp(task) {
    const R = ensureSortQueue();
    if (!R) return Promise.resolve();
    R.pendingOps += 1;
    const run = () => Promise.resolve().then(task).catch((e) => {
      toast(e && e.message ? e.message : String(e), 'error');
      if (S.sort === R) {
        // 后台失败：重新拉一次当前列表，避免乐观推进与真实状态偏差
        loadSort(true, true).catch(() => {});
      }
    }).finally(() => {
      R.pendingOps -= 1;
      if (S.sort === R && R.pendingOps === 0) {
        saveClassifyProgress();
        refreshState();
        if (R.hasMore) maybeLoadMoreSort().catch(() => {});
      }
    });
    R.queue = R.queue.then(run, run);
    return R.queue;
  }
  function optimisticRemoveSortPhoto(photo) {
    const R = S.sort;
    if (!R || !photo) return;
    const idx = R.items.findIndex((p) => p.id === photo.id);
    if (idx < 0) return;
    R.items.splice(idx, 1);
    R.total = Math.max(0, R.total - 1);
    R.filmCount = -1;
    if (R.cursor > idx) R.cursor -= 1;
    if (R.cursor >= R.items.length) R.cursor = Math.max(0, R.items.length - 1);
    renderSort();
  }
  // 复制分类（时间库/收藏夹/普通库复制模式）：原照片留在来源库，流里不删项，但立即乐观切到下一张预渲染图
  function optimisticAdvanceSortPhoto(photo) {
    const R = S.sort;
    if (!R || !photo) return;
    const idx = R.items.findIndex((p) => p.id === photo.id);
    if (idx < 0) return;
    if (idx < R.items.length - 1) {
      R.cursor = idx + 1;
      renderSort();
      return;
    }
    if (R.hasMore) {
      maybeLoadMoreSort().then(() => {
        if (S.sort !== R) return;
        const j = R.items.findIndex((p) => p.id === photo.id);
        if (j >= 0 && j < R.items.length - 1) {
          R.cursor = j + 1;
          renderSort();
        }
      }).catch(() => {});
    }
  }
  function cachedTargetLabel(targetPath) {
    const p = String(targetPath || '');
    const hit = (S.targetsCache || []).find((t) => t.path === p);
    return hit ? (hit.name || hit.path) : p;
  }

  async function classifyCurrent(hotkey, flyTarget) {
    const R = S.sort;
    if (!R) return;
    const cat = hotkeyInfo(hotkey);
    if (!cat) {
      toast(`快捷键 ${hotkey} 还没有绑定分类/子图库（点右上角「⌨️ 绑定快捷键」）`, 'error');
      return;
    }
    const photo = R.items[R.cursor];
    if (!photo) { toast('没有可归类的照片', 'error'); return; }
    const mode = R.mode || modeContextForSource(R.source).default;
    // 同步视觉推进（不 await 动画/网络）
    try {
      PSMotion.flyFromStage('sort', flyTarget || slotElementFor(cat.folder, hotkey) || defaultClassifyTargetEl());
    } catch (_) {}
    if (mode === 'move') optimisticRemoveSortPhoto(photo);
    return enqueueSortOp(async () => {
      if (isVideo(photo)) await waitMediaRelease(90);
      const data = await POST('/api/classify', {
        id: photo.id, hotkey: String(hotkey), mode,
      });
      const moved = data.moved || {};
      const verb = mode === 'copy' ? '复制' : '归类';
      if (isFavoriteActionData(data)) {
        toastFavoriteActionData(data);
      } else {
        toast(`已${verb}到「${moved.category || cat.name}」` +
          (moved.renamed ? `（同名，改名为 ${moved.dest_name}）` : '') +
          (mode === 'copy' ? '（原照片保留）' : ''), 'ok');
      }
    });
  }

  // 手机分拣页底部「分类」按钮选择目标后的归类（复用现有分拣流程与 releaseSortVideo）
  async function sortClassifyTarget(targetPath, mode, flyTarget) {
    const R = S.sort;
    if (!R) return false;
    const photo = R.items[R.cursor];
    if (!photo) { toast('没有可归类的照片', 'error'); return false; }
    if (!targetPath) { toast('请选择分类图库', 'error'); return false; }
    if (String(targetPath) === '__action:skip') return skipCurrent(flyTarget);
    if (String(targetPath) === '__action:trash') return trashCurrent(flyTarget);
    if (String(targetPath) === '__action:favorite') return favoriteSortAction(flyTarget);
    const chosen = mode || R.mode || modeContextForSource(R.source).default;
    const label = cachedTargetLabel(targetPath);
    try {
      PSMotion.flyFromStage('sort', flyTarget || slotElementFor(targetPath, '') || defaultClassifyTargetEl());
    } catch (_) {}
    if (chosen === 'move') optimisticRemoveSortPhoto(photo);
    else optimisticAdvanceSortPhoto(photo);
    return enqueueSortOp(async () => {
      if (isVideo(photo)) await waitMediaRelease(90);
      const data = await POST('/api/classify', {
        id: photo.id, target: targetPath, mode: chosen,
      });
      const moved = data.moved || {};
      const verb = chosen === 'copy' ? '复制' : '归类';
      if (isFavoriteActionData(data)) {
        toastFavoriteActionData(data);
      } else {
        toast(`已${verb}到「${moved.category || label}」` +
          (moved.renamed ? `（同名，改名为 ${moved.dest_name}）` : '') +
          (chosen === 'copy' ? '（原照片保留）' : ''), 'ok');
      }
    });
  }

  async function skipCurrent(flyTarget) {
    const R = S.sort;
    if (!R) return false;
    const photo = R.items[R.cursor];
    if (!photo) { toast('没有可跳过的照片', 'error'); return false; }
    optimisticAdvanceSortPhoto(photo);
    return enqueueSortOp(async () => {
      await POST('/api/classify', {
        id: photo.id, target: '__action:skip', mode: R.mode || 'move',
      });
      toast('已跳过（不移动文件），下一张', '');
    });
  }

  // Item 113+114 + Item 115：动作快捷键与手机端 5 按钮共用的单张动作入口
  async function sortQuickAction(target, flyTarget) {
    const R = S.sort;
    if (!R) return false;
    const text = String(target || '').trim();
    if (text === '__action:trash') {
      return trashCurrent(flyTarget || slotElementFor('__action:trash') || defaultDeleteTargetEl());
    }
    if (text === '__action:favorite') {
      return favoriteSortAction(flyTarget || slotElementFor('__action:favorite') || defaultClassifyTargetEl());
    }
    if (text === '__action:skip') return skipCurrent(flyTarget);
    if (text === '__action:unclassified') {
      return sortClassifyTarget('未分类', 'move',
        flyTarget || slotElementFor('__action:unclassified'));
    }
    if (!text) { toast('请先给这个按钮绑定图库或动作', 'error'); return false; }
    return sortClassifyTarget(text, R.mode || modeContextForSource(R.source).default,
      flyTarget || slotElementFor(text, ''));
  }

  async function trashCurrent(flyTarget) {
    const R = S.sort;
    if (!R) return false;
    const photo = R.items[R.cursor];
    if (!photo) { toast('没有可删除的照片/视频', 'error'); return false; }
    try {
      PSMotion.flyFromStage('sort', flyTarget || slotElementFor('__action:trash') || defaultDeleteTargetEl());
    } catch (_) {}
    optimisticRemoveSortPhoto(photo);
    return enqueueSortOp(async () => {
      if (isVideo(photo)) await waitMediaRelease(90);
      const data = await POST('/api/trash', { ids: [photo.id] });
      const bad = (data.errors || []).length;
      toast(`已移入内置回收站${bad ? '（部分失败）' : ''}，按 Backspace 可撤回`, 'ok');
    });
  }

  async function undoLast() {
    const inSort = S.view === 'sort';
    const R = S.sort;
    if (inSort && (!R || R.busy)) {
      if (R && R.busy) toast('上一次撤回还在处理，稍等一下再按', '');
      return;
    }
    if (inSort && R && R.queue) {
      // 先等在途的乐观删除/分类请求落盘，再提交撤回，避免撤回顺序错位
      try { await R.queue; } catch (_) {}
    }
    if (inSort && R) R.busy = true;
    let released = false;
    try {
      if (inSort) released = await releaseSortVideo();
      const data = await POST('/api/undo');
      toast(data.detail || '已撤回', 'ok');
      invalidateTargetsCache();                  // 撤回会改目录/分类，目标列表缓存必须作废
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
    if (R.resumed) { R.resumed = false; R.resumeRel = ''; }
    saveClassifyProgress();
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
    saveClassifyProgress();
    const back = R && R.source && R.source.back;
    const previewReturn = R && R.source && R.source.previewReturn;
    const currentPhoto = R && R.items && R.items[R.cursor];
    if (previewReturn && currentPhoto) {
      previewReturn.photo = { ...currentPhoto };
      previewReturn.photoId = currentPhoto.id;
    }
    const reopenPreview = () => {
      if (!previewReturn) return;
      setTimeout(() => {
        try {
          const source = previewReturn.source || {};
          const wantedId = previewReturn.photoId;
          const list = previewItemsFor(source);
          const photo = list.find((p) => p.id === wantedId) || previewReturn.photo;
          if (photo) openPreview({ ...photo }, source);
        } catch (_) {}
      }, 120);
    };
    if (!back || back.view === 'cards') { showCards(); reopenPreview(); return; }
    if (back.view === 'browse') { openBrowse(back.history || []); reopenPreview(); return; }
    if (back.view === 'timeline') { openTimeline(); reopenPreview(); return; }
    if (back.view === 'unclassified') { openUnclassified(); reopenPreview(); return; }
    if (back.view === 'favorites') { openFavorites(); reopenPreview(); return; }
    showCards();
    reopenPreview();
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
        title: '创建图库',
        label: '分类名（同时作为图库下的文件夹名；数量不限）',
        value: '',
        okLabel: '添加',
        onSubmit: async (name) => {
          const data = await addCategoryRequest(name, '');
          invalidateTargetsCache();
          if (data.state) applyState(data.state);
          else await refreshState();
          const cat = data.category || {};
          toast(`已添加分类「${cat.name || name}」` +
            (cat.hotkey ? `，快捷键 ${cat.hotkey}` : ''), 'ok');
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
          invalidateTargetsCache();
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
      invalidateTargetsCache();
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
      if (modalOpen('#hotkey-bind-modal')) {
        await refreshHotkeyEditor();
      }
      return true;
    } catch (e) {
      toast(e.message, 'error');
      return false;
    }
  }

  async function renamePhoto(photo) {
    if (!photo || !photo.id) return null;
    try {
      return await promptDialog({
        title: '重命名照片',
        label: '新文件名（扩展名保持不变；同名不会覆盖）',
        value: photo.name,
        okLabel: '重命名',
        onSubmit: async (name) => {
          const data = await POST('/api/photo/rename', { id: photo.id, name });
          toast(`已重命名为 ${data.renamed.name}`, 'ok');
          applyState(data.state);
          const R = S.sort;
          const P = S.preview;
          let previewUpdated = false;
          if (P && P.items && data.photo) {
            const pi = P.items.findIndex((p) => p.id === photo.id || p.rel === data.renamed.old_rel);
            if (pi >= 0) {
              P.items[pi] = { ...P.items[pi], ...data.photo };
              P.videoId = '';
              renderPreview();
              previewUpdated = true;
            }
          }
          if (S.view === 'sort' && R && R.items[R.cursor]
              && (R.items[R.cursor].id === photo.id || R.items[R.cursor].rel === data.renamed.old_rel)
              && data.photo) {
            R.items[R.cursor] = { ...R.items[R.cursor], ...data.photo };
            R.imgKey = '';
            R.filmCount = -1;
            renderSort();
          } else {
            await refreshCurrentView();
          }
          if (previewUpdated && S.preview && data.photo) {
            const cur = S.preview.items[S.preview.cursor];
            if (cur && cur.rel === data.renamed.rel) {
              S.preview.videoId = '';
              renderPreview();
            }
          }
          return data;
        },
      });
    } catch (e) {
      if (e && e.message) toast(e.message, 'error');
      return null;
    }
  }

  // Item 116：照片「ⓘ 具体信息」弹层（双端共用）
  async function showPhotoInfo(photo) {
    if (!photo || !photo.id) return;
    const modal = $('#photo-info-modal');
    const body = $('#photo-info-body');
    if (!modal || !body) return;
    body.innerHTML = '<p class="muted">正在读取照片信息…</p>';
    showModalAnimated(modal);
    try {
      const data = await GET('/api/photo/info', { id: photo.id });
      const p = (data && data.photo) || {};
      const rows = [
        ['文件名', p.name || photo.name || '未知'],
        ['路径', p.path || p.rel || '未知'],
        ['大小', typeof p.size === 'number' ? `${fmtSize(p.size)}（${p.size} 字节）` : '未知'],
        ['分辨率', p.resolution || '未知'],
        ['拍摄时间', p.taken_at || '未知'],
        ['相机', p.camera || '未知设备'],
        ['地点', p.location || '默认地点'],
        ['来源', p.source || '未知来源'],
        ['媒体类型', p.media_type === 'video' ? '视频' : '图片'],
        ['修改时间', p.modified_at || '未知'],
        ['SHA-256', p.sha256 || '未记录（下次扫描后补全）'],
      ];
      body.innerHTML = rows.map(([k, v]) => (
        `<div class="photo-info-row" data-info-key="${esc(k)}"><span class="photo-info-k">${esc(k)}</span>`
        + `<span class="photo-info-v">${esc(v)}</span></div>`
      )).join('');
    } catch (e) {
      body.innerHTML = `<p class="form-error">读取照片信息失败：${esc((e && e.message) || e)}</p>`;
    }
  }

  function closePhotoInfo() {
    const modal = $('#photo-info-modal');
    if (modal) hideModalAnimated(modal);
  }

  function previewCurrentPhoto() {
    const P = S.preview;
    return P && P.items ? P.items[P.cursor] : null;
  }

  function installPhotoInfoModalHandlers() {
    const modal = $('#photo-info-modal');
    if (!modal) return;
    const closeBtn = $('#photo-info-close');
    if (closeBtn) closeBtn.addEventListener('click', closePhotoInfo);
    $$('[data-photo-info-cancel="1"]').forEach((el) => bindBackdropDismiss(el, closePhotoInfo));
    const renameBtn = $('#preview-rename');
    if (renameBtn) renameBtn.addEventListener('click', () => {
      const photo = previewCurrentPhoto();
      if (photo) renamePhoto(photo);
    });
    const infoBtn = $('#preview-info');
    if (infoBtn) infoBtn.addEventListener('click', () => {
      const photo = previewCurrentPhoto();
      if (photo) showPhotoInfo(photo);
    });
    const saveAsBtn = $('#preview-save-as');
    if (saveAsBtn) saveAsBtn.addEventListener('click', () => {
      const photo = previewCurrentPhoto();
      if (!photo) return;
      if (isMobileUiContext() || document.documentElement.classList.contains('ps-readonly')) return;
      const a = document.createElement('a');
      a.href = `/api/file?id=${encodeURIComponent(photo.id)}&download=1`;
      a.download = photo.name || 'photo';
      a.rel = 'noopener';
      a.style.display = 'none';
      document.body.appendChild(a);
      a.click();
      setTimeout(() => { try { a.remove(); } catch (_) {} }, 0);
      toast(`正在另存原图：${photo.name || ''}`, 'ok');
    });
    const revealBtn = $('#preview-reveal');
    if (revealBtn) revealBtn.addEventListener('click', async () => {
      const photo = previewCurrentPhoto();
      if (!photo) return;
      if (isMobileUiContext() || document.documentElement.classList.contains('ps-readonly')) return;
      revealBtn.disabled = true;
      try {
        const data = await POST('/api/photo/reveal', { id: photo.id });
        toast(`已在资源管理器中定位：${(data && data.name) || photo.name || ''}`, 'ok');
      } catch (e) {
        toast((e && e.message) || '打开所在位置失败', 'error');
      } finally {
        revealBtn.disabled = false;
      }
    });
  }

  // 分页视图刷新：重拉 offset=0 到原来已加载的条数，不重置回第一页 200 条导致预览 focusId 丢失。
  async function restoreLoadedWindow(view, want) {
    const target = Number(want) || 0;
    if (target <= 200) return;
    const sameView = () => (view === 'timeline' ? isTimelineMode() : S.view === view);
    if (!sameView()) return;
    for (let guard = 0; guard < 60; guard += 1) {
      if (!sameView()) return;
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
    } else if (S.view === 'vlibrary') {
      if (S.vlib && S.vlib.facet === 'time') {
        const want = (S.timeline && S.timeline.items.length) || 0;
        await loadVlibTimeline();
        await restoreLoadedWindow('timeline', want);
      } else if (S.vlib && S.vlib.value) await loadVlibPhotos(S.vlib.facet, S.vlib.value);
      else { clearSelection(); await loadVlibFacets(true); }
    } else if (S.view === 'trash') await loadTrash(true);
    else if (S.view === 'sort') { await loadSort(true); renderSort(); }
  }

  // --------------------------------------------------------------- 图库路径 / 快捷键绑定弹窗
  // 用户定稿：图库（分类/子图库）与快捷键彻底解耦——独立绑定弹窗只按层级列出图库，
  // 点一行选中后直接按键就绑定；Delete/Backspace 或行上的「删除快捷键」只解绑，
  // 绝不删除文件夹、绝不移动照片。
  // Item 105 新手友好重构：置顶两个动作卡片；一级分类用平铺卡片；子图库点卡片上的
  // 「子图库 N」按钮进入，顶部变成面包屑，下面平铺展开子卡片（不再用隐藏的折叠树/二级下拉）。
  // 点卡片选中后直接按键绑定；Delete/Backspace 或「删除快捷键」只解绑，绝不删除文件夹或照片。
  let hkTree = null;                    // { children: [node…] }；node = {path,name,hotkey,slotId,enabled,depth,children,isAction}
  let hkActions = [];                   // 置顶的动作卡片节点（__action:trash / __action:favorite）
  let hkLoadSeq = 0;                    // 加载序号：并发刷新时旧响应作废
  let hkGroupPath = '';                 // 当前进入的分类路径（'' = 顶层；面包屑由它生成）
  let hkSelectedPath = '';              // 当前选中的节点 path
  let hkSelected = null;                // 当前选中的行元素
  const HK_HINT_IDLE = '点选卡片后按下快捷键即可绑定';
  const HK_HINT_PICK = '已选中「%s」：按下快捷键绑定 · Esc 取消';
  const HK_MODIFIER_ONLY = new Set(['Shift', 'Control', 'Alt', 'Meta', 'CapsLock']);

  function setHotkeyHint(text) {
    const hint = $('#hk-brief') || $('#hotkey-hint');
    if (hint) hint.textContent = text;
  }

  function hkAllNodes() {
    const out = [];
    (hkActions || []).forEach((n) => out.push(n));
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
    return $$('#hotkey-actions .hk-row, #hotkey-rows .hk-row')
      .find((r) => r.dataset.folder === path) || null;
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

  // 卡片副标题：动作卡片写动作说明；分类卡片仅当路径不同于名称时显示路径小字
  function hkNodeSubtitle(node) {
    if (!node) return '';
    if (node.isAction) return node.sub || '';
    const bits = [];
    const path = String(node.path || '');
    const name = String(node.name || '');
    if (path && path !== name && (Number(node.depth) || 1) > 1) bits.push(path.split('/').join(' / '));
    const stats = hkDescendantStats(node);
    if (stats.count) {
      bits.push(`共 ${stats.count} 个子图库`);
      if (stats.bound) bits.push(`已绑 ${stats.bound} 键`);
    }
    if (node.enabled === false) bits.push('已停用 · 点「启用」恢复');
    return bits.join(' · ');
  }

  function selectHotkeyPath(path) {
    hkSelectedPath = path || '';
    $$('#hotkey-actions .hk-row, #hotkey-rows .hk-row').forEach((r) => {
      const on = r.dataset.folder === hkSelectedPath;
      r.classList.toggle('is-selected', on);
      r.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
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

  function syncMotionSwitch() {
    try { PSMotion.syncMotionControls(); } catch (_) {}
    try { PSMotion.syncThemeControls(); } catch (_) {}
  }

  // Item 116：设置里的「开机自启」「后台静默启动（仅托盘驻留不弹窗）」开关
  function syncStartupControls() {
    const auto = $('#autostart-toggle');
    const bg = $('#background-start-toggle');
    const note = $('#startup-status-note');
    if (!auto && !bg) return;
    const st = S.state || {};
    const startup = st.startup || {};
    const settings = st.settings || {};
    const supported = startup.supported !== false;
    if (auto) {
      auto.checked = !!(startup.enabled !== undefined ? startup.enabled : settings.autostart);
      auto.disabled = !supported;
    }
    if (bg) {
      bg.checked = !!settings.background_startup;
      bg.disabled = !supported;
    }
    if (note) {
      if (!supported) {
        note.textContent = '当前系统不支持开机自启' + (startup.error ? '：' + startup.error : '');
      } else if (startup.enabled) {
        note.textContent = settings.background_startup
          ? '已开启开机自启 · 后台静默启动（仅托盘驻留，不弹窗；点托盘图标打开）'
          : '已开启开机自启 · 登录后自动弹出主窗口';
      } else if (settings.background_startup) {
        note.textContent = '已记住「后台静默启动」偏好；开启「开机自启」后生效';
      } else {
        note.textContent = '开机自启默认关闭；开启后登录 Windows 自动启动（异常时会自动回退）';
      }
    }
  }

  async function saveStartupSettings(patch) {
    try {
      const data = await POST('/api/settings', patch);
      if (data && data.state) applyState(data.state);
      else if (data && data.settings && S.state) {
        S.state.settings = data.settings;
        S.state.startup = data.startup || S.state.startup;
      }
      if (data && data.settings) {
        const bgOn = !!data.settings.background_startup;
        const autoOn = !!data.settings.autostart;
        toast(autoOn
          ? (bgOn ? '已开启开机自启（后台静默启动，仅托盘驻留）' : '已开启开机自启（登录后启动主窗口）')
          : '已关闭开机自启', 'ok');
      }
      syncStartupControls();
      return data;
    } catch (e) {
      syncStartupControls();
      toast(e.message || '设置启动项失败', 'error');
      return null;
    }
  }

  function installStartupSettingsControls() {
    const auto = $('#autostart-toggle');
    const bg = $('#background-start-toggle');
    if (auto) {
      auto.addEventListener('change', () => {
        const patch = { autostart: !!auto.checked };
        if (auto.checked) patch.background_startup = !!(bg && bg.checked);
        saveStartupSettings(patch);
      });
    }
    if (bg) {
      bg.addEventListener('change', () => {
        saveStartupSettings({ background_startup: !!bg.checked });
      });
    }
    syncStartupControls();
  }

  // Item 112：⚙ 设置只保留 3 块（外观与动效 / 图库与扫描 / 支持与联系作者），
  // 不再包含连接与信令分组和快捷键绑定内容（连接统一在「📱 手机连接」，绑定在「开始分类」）
  function openSettingsModal() {
    if (!S.state) { toast('还没有连接本地服务', 'error'); return; }
    syncMotionSwitch();
    syncStartupControls();
    applyDesktopBridgeRows(desktopBridgeActive);
    const root = S.state.root || '';
    const libPath = $('#hotkey-lib-path');
    if (libPath) libPath.textContent = root || '未选择';
    showModalAnimated($('#hotkey-modal'));
    try { refreshMobilePairInfo(); } catch (_) {}
  }

  function closeSettingsModal() {
    hideModalAnimated($('#hotkey-modal'));
  }

  // 独立快捷键绑定弹窗：只从「开始分类」快捷键栏的「⌨️ 绑定快捷键」打开
  async function openHotkeyModal() {
    if (!S.state) { toast('还没有连接本地服务', 'error'); return; }
    $('#hotkey-error').textContent = '';
    $('#hotkey-save').disabled = true;
    hkTree = null;                      // 加载完成前保存按钮禁用，绝不把空树写回吞掉全部图库
    hkActions = [];
    hkGroupPath = '';                   // 每次打开绑定弹窗：回到顶层（动作置顶 + 一级分类卡片）
    hkSelectedPath = '';
    hkSelected = null;
    setHotkeyHint(HK_HINT_IDLE);
    const rules = $('#hk-rules');
    if (rules) rules.classList.add('hidden');
    const helpBtn = $('#hk-help-btn');
    if (helpBtn) helpBtn.setAttribute('aria-expanded', 'false');
    showModalAnimated($('#hotkey-bind-modal'));
    await refreshHotkeyEditor();
  }

  function closeHotkeyModal() {
    hkGroupPath = '';
    hkSelectedPath = '';
    hkSelected = null;
    hideModalAnimated($('#hotkey-bind-modal'));
  }

  // 当前图库的全部图库：磁盘上真实存在的来自 /api/targets；
  // 配置里有、磁盘上暂时没建的槽位也补进来（否则连解绑都没地方解）。
  function buildHotkeyRows(targets) {
    const rows = [];
    const seen = new Set();
    ((S.state && S.state.counts && S.state.counts.categories) || []).forEach((c) => {
      const path = String(c.folder || '').trim();
      if (!path || path.startsWith('__action:') || path === '未分类' || path === '收藏夹'
          || seen.has(path.toLowerCase())) return;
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
      if (!path || path.startsWith('__action:') || path === '未分类' || path === '收藏夹'
          || (t && (t.pinned || t.system)) || seen.has(path.toLowerCase())) return;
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
    if (!modalOpen('#hotkey-bind-modal')) return;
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
    if (seq !== hkLoadSeq || !modalOpen('#hotkey-bind-modal')) return;
    hkTree = buildHotkeyTree(hasLib ? buildHotkeyRows(targets) : []);
    // 动作卡片：始终置顶，快捷键从 state 里兼容读取
    const actionBindings = getActionBindings();
    hkActions = ACTION_DEFS.map((def) => ({
      path: def.target,
      target: def.target,
      name: def.name,
      sub: def.sub,
      icon: def.icon,
      depth: 1,
      hotkey: String(actionBindings[def.target.toLowerCase()] || ''),
      slotId: '',
      enabled: true,
      isAction: true,
      children: [],
    }));
    // 保留仍然存在的层级；选中的节点没了就清掉
    const alive = new Set(hkAllNodes().map((n) => n.path));
    if (hkGroupPath && !alive.has(hkGroupPath)) hkGroupPath = '';
    if (hkSelectedPath && !alive.has(hkSelectedPath)) hkSelectedPath = '';
    renderHotkeyTree();
    if (btn) btn.disabled = false;      // 加载完成（哪怕是 0 个分类的空树）才允许保存
  }

  function renderHkBreadcrumb() {
    const host = $('#hk-breadcrumb');
    if (!host) return;
    host.innerHTML = '';
    const crumbs = [{ label: '全部分类', path: '' }];
    if (hkGroupPath) {
      const parts = String(hkGroupPath).split('/').filter(Boolean);
      let prefix = '';
      parts.forEach((part) => {
        prefix = prefix ? `${prefix}/${part}` : part;
        const node = findHotkeyNode(prefix);
        crumbs.push({ label: (node && node.name) || part, path: prefix });
      });
    }
    crumbs.forEach((c, i) => {
      if (i > 0) {
        const sep = document.createElement('span');
        sep.className = 'hk-crumb-sep';
        sep.textContent = '›';
        host.appendChild(sep);
      }
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'hk-crumb' + (c.path === hkGroupPath ? ' is-current' : '');
      btn.dataset.path = c.path;
      btn.textContent = c.label;
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (c.path === hkGroupPath) return;
        hkGroupPath = c.path;
        renderHotkeyTree();
      });
      host.appendChild(btn);
    });
  }

  function renderHotkeyTree() {
    const host = $('#hotkey-rows');
    if (!host) return;
    // 1) 置顶动作卡片
    const actionHost = $('#hotkey-actions');
    if (actionHost) {
      actionHost.innerHTML = '';
      hkActions.forEach((node) => actionHost.appendChild(makeHotkeyRow(node)));
    }
    // 2) 面包屑 + 当前层级的平铺子卡片网格
    renderHkBreadcrumb();
    host.innerHTML = '';
    const groupNode = hkGroupPath ? findHotkeyNode(hkGroupPath) : null;
    const visibleNodes = groupNode
      ? (groupNode.children || [])
      : ((hkTree && hkTree.children) || []);
    visibleNodes.forEach((child) => {
      host.appendChild(makeHotkeyRow(child));
    });
    if (!visibleNodes.length) {
      const p = document.createElement('p');
      p.className = 'muted';
      if (groupNode) {
        p.textContent = `「${groupNode.name}」下面还没有子图库。`;
      } else if (S.state && S.state.root) {
        p.textContent = '这个图库里还没有分类：先回主画布点「＋ 创建图库」，或在文件夹里「添加子图库」。';
      } else {
        p.textContent = '还没有打开图库：先在 ⚙ 设置 →「图库与扫描」打开图库，再回来绑快捷键。';
      }
      host.appendChild(p);
    }
    hkSelected = null;
    if (hkSelectedPath) {
      const row = hkRowFor(hkSelectedPath);
      if (row) {
        row.classList.add('is-selected');
        row.setAttribute('aria-pressed', 'true');
        hkSelected = row;
      } else {
        // 选中的卡片不在当前平铺网格里（已进入别的分组）：清掉选中，避免按键绑到看不见的图库
        hkSelectedPath = '';
        setHotkeyHint(HK_HINT_IDLE);
      }
    }
  }

  // 进入某分类：标题/面包屑变成层级，下面平铺它的子图库卡片（不隐藏、不需要反复展开）
  function enterHotkeyGroup(path) {
    const node = findHotkeyNode(path);
    if (!node || !node.children || !node.children.length) return;
    hkGroupPath = node.path;
    renderHotkeyTree();
    const crumb = $('#hk-breadcrumb .hk-crumb.is-current');
    if (crumb) crumb.focus({ preventScroll: true });
  }

  function syncHotkeyBadge(row) {
    const badge = row.querySelector('.hk-badge');
    const hk = String(row.dataset.hotkey || '');
    if (badge) {
      badge.textContent = hk || '未绑定';
      badge.title = hk ? `已绑定键帽：${hk}` : '还没有绑定快捷键';
    }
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
    btn.title = '这个分类在旧版里被停用了：点「启用」或直接给它绑个快捷键即可恢复显示（点「完成」生效）';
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
    toast(`已重新启用「${node.name}」，点「完成」生效`, 'ok');
    return true;
  }

  function makeHotkeyRow(node) {
    const row = document.createElement('div');
    row.className = 'hk-row' + (node.enabled === false ? ' is-off' : '');
    row.tabIndex = 0;
    row.setAttribute('role', 'button');
    row.setAttribute('aria-pressed', 'false');
    row.dataset.folder = node.path;
    row.dataset.name = node.name;
    row.dataset.slotId = node.slotId || '';
    row.dataset.hotkey = node.hotkey || '';
    row.dataset.enabled = node.enabled === false ? '0' : '1';
    row.dataset.depth = String(node.depth || 1);
    row.dataset.kind = node.isAction ? 'action' : (node.children.length ? 'group' : 'library');
    if (node.isAction) row.dataset.target = node.path;
    row.title = node.path;

    const icon = document.createElement('span');
    icon.className = 'hk-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.innerHTML = ICONS[node.icon] || ICONS.folder;
    row.appendChild(icon);

    const lib = document.createElement('div');
    lib.className = 'hk-lib';
    const name = document.createElement('span');
    name.className = 'hk-name';
    name.textContent = node.name;
    lib.appendChild(name);
    const subtitle = hkNodeSubtitle(node);
    if (subtitle) {
      const sub = document.createElement('span');
      sub.className = node.isAction ? 'hk-sub' : 'hk-path';
      sub.textContent = subtitle;
      lib.appendChild(sub);
    }
    row.appendChild(lib);

    const check = document.createElement('span');
    check.className = 'hk-check';
    check.textContent = '✓';
    check.setAttribute('aria-hidden', 'true');
    row.appendChild(check);

    const badge = document.createElement('span');
    badge.className = 'hk-badge';
    row.appendChild(badge);
    syncHotkeyBadge(row);

    if (node.children.length) {
      const toggle = document.createElement('button');
      toggle.type = 'button';
      toggle.className = 'hk-toggle';
      toggle.dataset.action = 'toggle';
      toggle.dataset.path = node.path;
      toggle.setAttribute('aria-expanded', 'false');
      toggle.textContent = `子图库 ${hkDescendantStats(node).count}`;
      toggle.title = `进入「${node.name}」查看平铺子图库卡片`;
      toggle.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();        // 进入分组只切层级，不改选中/快捷键
        enterHotkeyGroup(node.path);
      });
      row.appendChild(toggle);
    }

    if (node.enabled === false) ensureEnableButton(row, node);
    if (row.dataset.hotkey) ensureUnbindButton(row, node);

    row.addEventListener('click', (e) => {
      if (e.target.closest('.hk-unbind') || e.target.closest('.hk-toggle')
          || e.target.closest('.hk-enable-btn')) return;
      selectHotkeyRow(row);
    });
    row.addEventListener('focus', () => {
      if (hkSelectedPath !== node.path) selectHotkeyPath(node.path);
    });
    return row;
  }

  // 把快捷键绑到选中的那个图库：只改本地状态（保留展开/选中），点「完成」才落盘。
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
    toast(`已把快捷键 ${hotkey} 绑给「${node.name}」，点「完成」生效`, 'ok');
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
    toast(`已清除「${node.name}」的快捷键 ${old}（只解绑，文件夹和照片不动；点「完成」生效）`, 'ok');
    return true;
  }

  // 读整棵树（包含动作卡片与当前不可见的其它层级），保存时一个都不能漏。
  function readHotkeyEditor() {
    return hkAllNodes().map((n) => ({
      id: n.slotId || '',
      hotkey: String(n.hotkey || '').trim(),
      name: n.name || '',
      folder: n.path || '',
      enabled: n.enabled !== false,
      isAction: !!n.isAction,
      target: n.isAction ? n.path : '',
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
      // Item 112：后端 /api/categories 支持 __action:trash / __action:favorite 两个动作槽位，
      // 全部走同一次保存持久化并可回显；不再把收藏夹动作拆到 localStorage。
      // 只持久化：已绑快捷键的、原本就有槽位的、以及全部顶级分类（顶级分类本身就是槽位，
      // 少了它等于删分类）。动作卡片只在绑了快捷键时写入，并同时带 target 字段兼容后端。
      const payload = rows
        .filter((r) => (r.isAction ? !!r.hotkey
        : (r.hotkey || r.id || r.folder.split('/').filter(Boolean).length === 1)))
        .map((r) => {
          const item = {
            id: r.id,
            hotkey: r.hotkey,
            name: r.name,
            folder: r.folder,
            enabled: r.enabled,
          };
          if (r.isAction) {
            item.target = r.target || r.folder;
            item.action = true;
            item.kind = 'action';
          }
          return item;
        });
      const order = configOrderIndex();
      const rank = (f) => (order.has(String(f).toLowerCase()) ? order.get(String(f).toLowerCase()) : 1e6);
      payload.sort((a, b) => {
        const aa = String(a.folder || '').startsWith('__action:') ? -1 : rank(a.folder);
        const bb = String(b.folder || '').startsWith('__action:') ? -1 : rank(b.folder);
        return aa - bb;
      });   // 动作卡片在前，其余保住主画布卡片顺序
      const data = await POST('/api/categories', { categories: payload });
      try { localStorage.removeItem('ps_fav_hotkey'); } catch (_) { /* 隐私模式忽略 */ }
      applyState(data.state);
      invalidateTargetsCache();
      renderHotkeys();
      if (S.view === 'cards') renderCards();
      closeHotkeyModal();
      const bound = payload.filter((r) => r.hotkey).length;
      const unbound = Math.max(0, payload.length - bound);
      toast(`已保存快捷键：${bound} 个图库已绑定，${unbound} 个未绑定（文件夹一个没动）`, 'ok');
    } catch (e) {
      $('#hotkey-error').textContent = e.message;
    } finally {
      btn.disabled = false;
    }
  }

  // --------------------------------------------------------------- 图库
  // 「开始分类」= 把当前所在文件夹（或未分类/收藏夹）变成单张快捷分拣页；
  // 在主画布/时间分类/空状态默认从「未分类」开始。快捷键条只在这时出现。
  async function unclassifiedHasStartablePhotos() {
    try {
      const d = await GET('/api/unclassified', {
        offset: 0, limit: 1, media: S.mediaFilter || 'all',
      });
      return !!(d && ((d.photos && d.photos.length) || Number(d.total) > 0));
    } catch (_) {
      return false;
    }
  }

  async function startUnclassifiedOrToast(back) {
    // 当前视图没有照片（图库总览首页 / 空图库 / 空分类 / 空时间库 / 空收藏夹）：
    // 自动回退到「未分类」照片流（沿用当前 全部/仅图片/仅视频 筛选）；未分类也为空则提示，不进入空舞台。
    if (!(await unclassifiedHasStartablePhotos())) {
      toast('暂无可分类的照片', '');
      return false;
    }
    await openSort({ kind: 'unclassified', title: '未分类', back: back || { view: 'cards' } });
    return true;
  }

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
      const back = { view: 'browse', history: (B.history || []).map((h) => ({ ...h })) };
      // 只分拣当前这个图库（含其子图库照片），绝不在空图库/子图库时悄悄跳去分拣未分类
      await openSort({
        kind: 'dir', rel: B.rel, title: B.title, back, recursive: true,
      });
      return;
    }
    if (S.view === 'unclassified') {
      const U = S.unclassified;
      if (U && U.items && U.items.length) {
        await openSort({
          kind: 'unclassified', title: '未分类', back: { view: 'unclassified' },
        });
        return;
      }
      await startUnclassifiedOrToast({ view: 'unclassified' });
      return;
    }
    if (S.view === 'favorites') {
      const F = S.favorites;
      if (F && F.items && F.items.length) {
        await openSort({
          kind: 'favorites', title: '收藏夹', back: { view: 'favorites' },
        });
        return;
      }
      await startUnclassifiedOrToast({ view: 'favorites' });
      return;
    }
    if (isTimelineMode()) {
      const T = S.timeline;
      if (T && T.items && T.items.length) {
        // 时间库 = 当前时间流快筛：仅复制（不移动原文件），与电脑端 modeContextForSource 对齐
        await openSort({
          kind: 'timeline', title: '时间分类', back: { view: 'timeline' },
        });
        return;
      }
      await startUnclassifiedOrToast({ view: 'timeline' });
      return;
    }
    // 图库总览首页（cards）没有照片流：自动加载「未分类」开始分类
    await startUnclassifiedOrToast({ view: 'cards' });
  }

  async function openLibrary(path) {
    const text = String(path || '').trim();
    if (!text) { toast('先填写图库路径', 'error'); return; }
    try {
      const data = await POST('/api/library', { path: text });
      S.mediaFilter = 'all';
      syncMediaFilterControls();
      applyState(data.state);
      invalidateTargetsCache();   // 切换图库后旧目标树（含在途请求）立即失效，避免 15s TTL 残留
      toast(`已打开图库：${data.root}（${data.total} 个媒体）`, 'ok');
      if (data.expired > 0) {
        toast(`回收站有 ${data.expired} 张已到期，去回收站确认后才会清理`, '');
      }
      // 换库后同步当前打开的弹窗：设置里更新路径回显；绑定弹窗里按新库重画目标树
      if (modalOpen('#hotkey-bind-modal')) {
        await refreshHotkeyEditor();
      }
      if (modalOpen('#hotkey-modal')) {
        const libPath = $('#hotkey-lib-path');
        if (libPath) libPath.textContent = (data.state && data.state.root) || '未选择';
      }
      await showCards();
    } catch (e) {
      toast(e.message, 'error');
    }
  }

  async function promptLibraryPath() {
    try {
      await promptDialog({
        title: '手动输入图库路径',
        label: '图库文件夹路径（例如 D:\\照片）',
        value: (S.state && S.state.root) || '',
        okLabel: '打开图库',
        onSubmit: async (val) => {
          const text = String(val || '').trim();
          if (!text) throw new Error('请填写图库文件夹路径');
          await openLibrary(text);
          return true;
        },
      });
    } catch (e) {
      toast(e.message || String(e), 'error');
    }
  }

  async function pickLibrary() {
    try {
      const data = await POST('/api/library/pick');
      if (data.path) await openLibrary(data.path);
      else toast('没有选择文件夹', '');
    } catch (e) {
      // 没有原生文件夹选择框（无 tkinter / 权限受限 / 跨平台）时退化为手动输入路径弹窗
      toast((e.message || '无法弹出选择框') + '，可手动输入路径', '');
      await promptLibraryPath();
    }
  }

  // Item 112：图库路径收口为「当前路径 + 选择 + 扫描」一行；空状态「手动输入路径」改为输入弹窗
  async function focusLibraryPath() {
    await promptLibraryPath();
  }

  async function refreshLibrary() {
    const btn = $('#btn-refresh') || $('#btn-settings-refresh');
    if (btn) btn.disabled = true;
    try {
      const data = await POST('/api/refresh');
      applyState(data.state);
      invalidateTargetsCache();   // 重新扫描后目录/目标树可能变化，缓存立即失效
      toast(`已重新扫描：${data.total} 张照片`, 'ok');
      if (S.view === 'cards') renderCards();
      else if (S.view === 'timeline') await openTimeline();
      else if (S.view === 'unclassified') await openUnclassified();
      else if (S.view === 'favorites') await loadFavorites(true);
      else if (S.view === 'browse') await loadBrowse(true);
      else if (S.view === 'sort') { await loadSort(true); renderSort(); }
      else if (S.view === 'trash') await loadTrash(true);
      else if (S.view === 'vlibrary') {
        if (S.vlib && S.vlib.facet === 'time') await loadVlibTimeline();
        else if (S.vlib && S.vlib.value) await loadVlibPhotos(S.vlib.facet, S.vlib.value);
        else await loadVlibFacets(true);
      }
      else await showCards();
    } catch (e) {
      toast(e.message, 'error');
    } finally {
      if (btn) btn.disabled = false;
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

  let feedMode = 'unclassified';
  const FEED_MODE_UI = {
    unclassified: {
      title: '📥 投喂进未分类',
      desc: '零散照片/视频或待整理文件夹都会按原格式、原扩展名、原修改时间复制进当前图库的「未分类」文件夹（同名自动加序号，绝不覆盖；相同内容按 SHA-256 自动跳过并写入元数据账本）；投喂后自动重扫，立刻出现在「虚拟图库」和「未分类」里。非图片/视频或损坏文件会如实跳过。',
      dropTitle: '把照片、视频或待整理的整个文件夹拖到这里',
      dropSub: '全部进入「未分类」；零散文件 / 待整理文件夹用这个入口',
      folderBtn: '选择待整理的整个文件夹…',
      placeholder: '或粘贴本机文件夹路径（服务器直接复制进「未分类」，适合大批量）',
      pathBtn: '添加这个文件夹',
      showFiles: true,
      showKeep: true,
    },
    gallery: {
      title: '🗂️ 导入文件夹成图库',
      desc: '把已分好类的文件夹直接复制到图库根目录，并保留原文件夹层级（如「旅行/京都」），自动形成对应的一级/多级图库；相同内容按 SHA-256 自动跳过，绝不混进「未分类」。',
      dropTitle: '把已分好类的整个文件夹拖到这里',
      dropSub: '保留原文件夹名与全部子目录层级并立即生成图库；零散照片/视频请用「📥 投喂进未分类」',
      folderBtn: '选择已分好类的文件夹…',
      placeholder: '粘贴本机已分类文件夹路径（如 D:\\照片\\旅行，复制后生成图库「旅行」及子图库）',
      pathBtn: '🗂️ 导入文件夹成图库',
      showFiles: false,
      showKeep: false,
    },
  };
  function setFeedMode(mode) {
    feedMode = mode === 'gallery' ? 'gallery' : 'unclassified';
    const conf = FEED_MODE_UI[feedMode];
    const modal = $('#feed-modal');
    if (modal) modal.dataset.feedMode = feedMode;
    $$('#feed-mode-tabs .feed-mode-tab').forEach((btn) => {
      const on = (btn.dataset.feedMode || 'unclassified') === feedMode;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    const setText = (sel, text) => { const el = $(sel); if (el) el.textContent = text; };
    setText('#feed-title', conf.title);
    setText('#feed-desc', conf.desc);
    setText('#feed-drop-title', conf.dropTitle);
    setText('#feed-drop-sub', conf.dropSub);
    setText('#btn-feed-folder', conf.folderBtn);
    setText('#btn-feed-path', conf.pathBtn);
    const filesBtn = $('#btn-feed-files');
    if (filesBtn) filesBtn.classList.toggle('hidden', !conf.showFiles);
    const keepInput = $('#feed-keep-structure');
    const keepLabel = keepInput ? keepInput.closest('.feed-check') : null;
    if (keepLabel) keepLabel.classList.toggle('hidden', !conf.showKeep);
    const pathInput = $('#feed-path-input');
    if (pathInput) pathInput.placeholder = conf.placeholder;
  }
  function openFeedModal(mode = 'unclassified') {
    if (!S.state || !S.state.root) {
      toast('先打开一个图库，再投喂照片/视频', 'error');
      return false;
    }
    $('#feed-result').classList.add('hidden');
    $('#feed-result').innerHTML = '';
    $('#feed-progress').classList.add('hidden');
    setFeedMode(typeof mode === 'string' ? mode : 'unclassified');
    showModalAnimated($('#feed-modal'));
    return true;
  }
  function closeFeedModal() {
    hideModalAnimated($('#feed-modal'));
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

  async function uploadOneFeedFile(file, relPath, opts = {}) {
    const qs = new URLSearchParams({
      name: file.name,
      rel: relPath || '',
      mtime: String(file.lastModified || Date.now()),
      refresh: '0',
    });
    if (opts.target) qs.set('target', String(opts.target));
    if (opts.source) qs.set('source', String(opts.source));
    if (opts.gallery) qs.set('gallery', '1');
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

  async function collectDropEntry(entry, prefix, out) {
    if (!entry) return;
    if (entry.isFile) {
      await new Promise((resolve) => {
        entry.file((f) => {
          try { f._rel = (prefix || '') + f.name; } catch (_) {}
          out.push(f);
          resolve();
        }, () => resolve());
      });
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      for (let guard = 0; guard < 40; guard += 1) {
        const batch = await new Promise((resolve) => {
          reader.readEntries((rows) => resolve(rows || []), () => resolve([]));
        });
        if (!batch.length) break;
        for (const child of batch) {
          await collectDropEntry(child, (prefix || '') + entry.name + '/', out);
        }
      }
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
      for (const entry of entries) await collectDropEntry(entry, '', out);
      if (out.length) return out;
    }
    return Array.from(dt && dt.files ? dt.files : []);
  }

  async function uploadFilesToTarget(files, targetRel, sourceLabel) {
    const target = String(targetRel || '').trim();
    if (!target) return { added: 0, dup: 0, failed: 0 };
    const list = Array.from(files || []);
    const media = list.filter((f) => isMediaFile(f.name));
    if (!media.length) { toast('没有可导入的照片或视频', 'error'); return { added: 0, dup: 0, failed: 0 }; }
    toast(`正在导入 ${media.length} 张到「${target}」…`, '');
    let added = 0; let dup = 0; let failed = 0;
    const errors = [];
    for (const file of media) {
      try {
        const data = await uploadOneFeedFile(file, '', {
          target, source: sourceLabel || ('拖拽导入 · ' + target),
        });
        if (data && data.duplicate) dup += 1;
        else added += 1;
      } catch (e) {
        failed += 1;
        errors.push(`${file.name}：${(e && e.message) || e}`);
      }
    }
    try {
      const refreshed = await POST('/api/refresh');
      applyState(refreshed.state || await GET('/api/state'));
      invalidateTargetsCache();
      if (S.view === 'cards') renderCards();
      else if (S.view === 'browse') await loadBrowse(true);
      else if (S.view === 'unclassified') await loadUnclassified(true);
      else if (S.view === 'favorites') await loadFavorites(true);
      else if (S.view === 'sort') { await loadSort(true); renderSort(); }
    } catch (_) {}
    toast(`导入「${target}」完成：新增 ${added} 张` + (dup ? `，重复跳过 ${dup} 张` : '')
      + (failed ? `，失败 ${failed} 张` : ''), failed ? 'error' : 'ok');
    if (errors.length) toast(errors.slice(0, 2).join('；'), 'error');
    return { added, dup, failed };
  }

  function installDropTarget(el, getTarget, sourceLabel) {
    if (!el) return;
    let depth = 0;
    const hasFiles = (e) => !!(e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files'));
    el.addEventListener('dragenter', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault(); e.stopPropagation();
      depth += 1;
      el.classList.add('is-drop-target');
    });
    el.addEventListener('dragover', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault(); e.stopPropagation();
      try { e.dataTransfer.dropEffect = 'copy'; } catch (_) {}
      el.classList.add('is-drop-target');
    });
    el.addEventListener('dragleave', (e) => {
      if (!hasFiles(e)) return;
      depth = Math.max(0, depth - 1);
      if (!depth) el.classList.remove('is-drop-target');
    });
    el.addEventListener('drop', async (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault(); e.stopPropagation();
      depth = 0;
      el.classList.remove('is-drop-target');
      const target = typeof getTarget === 'function' ? getTarget() : getTarget;
      if (!target) return;
      const files = await filesFromDataTransfer(e.dataTransfer);
      await uploadFilesToTarget(files, target, sourceLabel);
    });
  }

  async function uploadFeedFiles(files, mode = feedMode) {
    const galleryMode = mode === 'gallery';
    const box = $('#feed-result');
    box.classList.add('hidden');
    const keep = $('#feed-keep-structure') ? $('#feed-keep-structure').checked : true;
    const list = Array.from(files || []);
    const images = [];
    const skipped = [];
    list.forEach((f) => {
      if (isMediaFile(f.name)) images.push(f);
      else skipped.push({ name: f.name, reason: '不是受支持的图片或视频' });
    });
    if (!images.length) {
      showFeedResult(0, skipped, galleryMode
        ? '没有可导入的文件夹照片/视频'
        : '没有可投喂的照片/视频');
      return;
    }
    let archived = 0;
    let dup = 0;
    const galleryTops = new Set();
    let done = 0;
    for (const file of images) {
      done += 1;
      showFeedProgress(done, images.length, file.name);
      let rel = '';
      if (galleryMode) {
        const fullRel = String(file._rel || file.webkitRelativePath || '')
          .replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
        const parts = fullRel.split('/').filter(Boolean);
        if (parts.length < 2) {
          skipped.push({ name: file.name, reason: '导入成图库请选择/拖入整个文件夹（需保留文件夹层级）' });
          continue;
        }
        rel = parts.slice(0, -1).join('/');
        galleryTops.add(parts[0]);
      } else if (keep) {
        rel = file._rel || file.webkitRelativePath || '';
        const parts = String(rel).split('/');
        parts.pop();
        rel = parts.join('/');
      }
      try {
        const data = await uploadOneFeedFile(file, rel, {
          gallery: galleryMode,
          source: galleryMode ? '导入文件夹' : '',
        });
        if (data && data.duplicate) {
          dup += 1;
          skipped.push({ name: file.name, reason: '内容重复（SHA-256），已跳过' });
        } else {
          archived += 1;
        }
      } catch (e) {
        skipped.push({ name: file.name, reason: e.message || String(e) });
      }
    }
    try {
      const refreshed = await POST('/api/refresh');
      applyState(refreshed.state);
      invalidateTargetsCache();   // 投喂后重新扫描同样让目标树缓存失效
      if (S.view === 'cards') renderCards();
      else if (S.view === 'unclassified') await openUnclassified();
      else if (S.view === 'timeline') await openTimeline();
      else if (S.view === 'browse') await loadBrowse(true);
      else if (S.view === 'vlibrary') {
        if (S.vlib && S.vlib.facet === 'time') await loadVlibTimeline();
        else if (S.vlib && S.vlib.value) await loadVlibPhotos(S.vlib.facet, S.vlib.value);
        else await loadVlibFacets(true);
      }
    } catch (e) {
      skipped.push({ name: '重新扫描', reason: e.message });
    }
    if (galleryMode) {
      const extra = `已导入图库：${Array.from(galleryTops).join('、') || '（无）'}`
        + (dup ? ` · 重复跳过 ${dup} 张` : '');
      showFeedResult(archived, skipped, extra);
      toast(`导入图库完成：成功 ${archived} 张` + (dup ? `，重复跳过 ${dup} 张` : '')
        + `，跳过 ${skipped.length} 个`, archived ? 'ok' : (dup ? 'ok' : 'error'));
    } else {
      const extra = `已复制进「${UNCLASSIFIED}」文件夹` + (dup ? ` · 重复跳过 ${dup} 张` : '');
      showFeedResult(archived, skipped, extra);
      toast(`投喂完成：成功 ${archived} 张` + (dup ? `，重复跳过 ${dup} 张` : '')
        + `，跳过 ${skipped.length} 个`, archived ? 'ok' : (dup ? 'ok' : 'error'));
    }
  }

  async function feedByPath() {
    const input = $('#feed-path-input');
    const path = String(input.value || '').trim();
    if (!path) { toast('先填写本机文件夹路径', 'error'); return; }
    const mode = feedMode;
    $('#feed-result').classList.add('hidden');
    $('#feed-progress').classList.remove('hidden');
    $('#feed-bar-fill').style.width = '35%';
    $('#feed-status').textContent = mode === 'gallery'
      ? '服务器正在导入文件夹为图库…' : '服务器正在按原格式复制…';
    try {
      if (mode === 'gallery') {
        const data = await POST('/api/feed', { paths: [path], mode: 'gallery' });
        applyState(data.state);
        invalidateTargetsCache();
        const dupN = Number(data.deduped_count) || 0;
        const galleries = (data.galleries || []).join('、');
        showFeedResult(Number(data.archived_count) || 0, data.skipped || [],
          `已导入图库：${galleries || path} · 当前图库 ${data.total} 张`
          + (dupN ? ` · 重复跳过 ${dupN} 张` : ''));
        toast(`导入图库完成：成功 ${data.archived_count} 张`
          + (dupN ? `，重复跳过 ${dupN} 张` : '')
          + `，跳过 ${data.skipped_count} 个`,
              data.archived_count ? 'ok' : (dupN ? 'ok' : 'error'));
        if (S.view === 'cards') renderCards();
        else if (S.view === 'browse') await loadBrowse(true);
        else if (S.view === 'unclassified') await openUnclassified();
        input.value = '';
        return;
      }
      const data = await POST('/api/feed', {
        paths: [path], keep_structure: $('#feed-keep-structure').checked,
        mode: 'unclassified',
      });
      applyState(data.state);
      invalidateTargetsCache();
      const dupN = Number(data.deduped_count) || 0;
      showFeedResult(Number(data.archived_count) || 0, data.skipped || [],
        `已复制进「${UNCLASSIFIED}」文件夹 · 当前图库 ${data.total} 张`
        + (dupN ? ` · 重复跳过 ${dupN} 张` : ''));
      toast(`投喂完成：成功 ${data.archived_count} 张`
        + (dupN ? `，重复跳过 ${dupN} 张` : '')
        + `，跳过 ${data.skipped_count} 个`,
            data.archived_count ? 'ok' : (dupN ? 'ok' : 'error'));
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
  async function heartbeat() {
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
            try { if (client && !client._reconnecting) client.reconnect(); } catch (_) {}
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
      if (e && e.status === 401) setHeartbeat('bad', '需要 PIN 解锁');
      else setHeartbeat('bad', isMobileUiContext() ? '连不上电脑，正在重试…' : '服务无响应，正在重试…');
    }
  }

  // --------------------------------------------------------------- 事件绑定
  function bind() {
    $('#btn-pick-library').addEventListener('click', pickLibrary);
    $('#hero-pick').addEventListener('click', pickLibrary);
    $('#hero-manual').addEventListener('click', focusLibraryPath);
    $('#hero-feed').addEventListener('click', () => openFeedModal('unclassified'));
    const heroImportLibraryBtn = $('#hero-import-library');
    if (heroImportLibraryBtn) heroImportLibraryBtn.addEventListener('click', () => openFeedModal('gallery'));

    $('#btn-add-category').addEventListener('click', addCategory);
    $('#btn-feed').addEventListener('click', () => openFeedModal('unclassified'));
    const importLibraryBtn = $('#btn-import-library');
    if (importLibraryBtn) importLibraryBtn.addEventListener('click', () => openFeedModal('gallery'));
    const mobileFeedBtn = $('#btn-mobile-feed');
    if (mobileFeedBtn) mobileFeedBtn.addEventListener('click', () => openFeedModal('unclassified'));
    $('#btn-start-classify').addEventListener('click', startClassify);
    $('#hero-start-classify').addEventListener('click', startClassify);
    $('#btn-multiselect').addEventListener('click', () => setMulti(!S.multi));
    $('#btn-select-all').addEventListener('click', selectAllVisible);
    $$('.media-filter-btn').forEach((btn) => {
      btn.addEventListener('click', () => setMediaFilter(btn.dataset.media));
    });
    $('#btn-delete-selected').addEventListener('click', deleteSelected);
    $('#btn-classify-selected').addEventListener('click', () => classifySelected());
    $('#btn-settings').addEventListener('click', openSettingsModal);
    // Item 107：虚拟图库视图 + 支持与联系作者（桌面弹窗与手机 sheet 共用 data-support-* 委托）
    const vlibBackBtn = $('#vlib-back');
    if (vlibBackBtn) vlibBackBtn.addEventListener('click', vlibBack);
    const vlibSeg = $('#vlib-segments');
    if (vlibSeg) {
      vlibSeg.addEventListener('click', (e) => {
        const btn = e.target instanceof Element ? e.target.closest('[data-vlib-facet]') : null;
        if (btn) setVlibFacet(btn.dataset.vlibFacet);
      });
    }
    installSupportLinks();
    // Item 107：下载手机版 / 扫码安装（桌面设置弹窗 + 手机设置 sheet + 手机连接弹窗共用委托）
    document.addEventListener('click', (e) => {
      const t = e.target instanceof Element ? e.target.closest('[data-open-qr]') : null;
      if (!t) return;
      e.preventDefault();
      openQrPanel(t.getAttribute('data-open-qr') || 'release');
    });
    const qrModalEl = $('#qr-modal');
    if (qrModalEl) {
      $$('[data-qr-cancel="1"]', qrModalEl).forEach((el) => {
        el.addEventListener('click', () => hideModalAnimated(qrModalEl));
      });
      const qrCloseBtn = $('#qr-close-btn');
      if (qrCloseBtn) qrCloseBtn.addEventListener('click', () => hideModalAnimated(qrModalEl));
      const qrModeEl = $('#qr-mode');
      if (qrModeEl) {
        qrModeEl.addEventListener('click', (e) => {
          const btn = e.target instanceof Element ? e.target.closest('[data-qr-mode]') : null;
          if (!btn) return;
          const next = btn.dataset.qrMode === 'lan' ? 'lan' : 'release';
          if (next === qrMode) return;
          qrMode = next;
          renderQrPanel();
          if (qrMode === 'lan') refreshQrLanUrl();
        });
      }
      const qrCopyBtn = $('#qr-copy-btn');
      if (qrCopyBtn) {
        qrCopyBtn.addEventListener('click', (e) => {
          e.preventDefault();
          copySupportValue(qrCurrentUrl, qrCopyBtn.dataset.qrToast || '已复制');
        });
      }
    }
    const hkHelpBtn = $('#hk-help-btn');
    if (hkHelpBtn) {
      hkHelpBtn.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        const rules = $('#hk-rules');
        if (!rules) return;
        const open = rules.classList.toggle('hidden') === false;
        hkHelpBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
    }

    // 主题/动效开关由 PSMotion 全局委托处理（支持桌面弹窗与手机设置 sheet 中的多个控件）
    // Item 116：首页「重新扫描」已取消，扫描只留在 ⚙ 设置 → 图库路径旁
    const settingsRefreshBtn = $('#btn-settings-refresh');
    if (settingsRefreshBtn) settingsRefreshBtn.addEventListener('click', refreshLibrary);
    installStartupSettingsControls();
    installPhotoInfoModalHandlers();
    const browseViewEl = $('#view-browse');
    if (browseViewEl) {
      installDropTarget(browseViewEl,
        () => (S.view === 'browse' && S.browse ? S.browse.rel : ''),
        '拖拽导入当前图库');
    }
    ['dragover', 'drop'].forEach((ev) => {
      document.addEventListener(ev, (e) => {
        if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files')) {
          e.preventDefault();
        }
      });
    });
    const restartSortBtn = $('#btn-sort-restart');
    if (restartSortBtn) {
      restartSortBtn.addEventListener('click', async () => {
        const R = S.sort;
        if (!R || !R.resumed) return;
        R.resumed = false;
        R.resumeRel = '';
        R.offset = 0;
        R.cursor = 0;
        await resetClassifyProgress();
        await loadSort(true, false);
        if (S.sort !== R) return;
        R.cursor = 0;
        renderSortMode();
        renderSort();
        toast('已清除分类断点，从第一张重新开始', 'ok');
      });
    }

    $('#browse-back').addEventListener('click', browseBack);
    $('#browse-more').querySelector('button').addEventListener('click', () => loadBrowse(false));
    $('#btn-add-subalbum').addEventListener('click', () => {
      if (S.browse) addSubalbumAt(S.browse.rel);
    });
    $('#btn-browse-sort').addEventListener('click', startClassify);

    $('#timeline-more').querySelector('button').addEventListener('click', () => loadTimeline(false));

    $('#unclassified-back').addEventListener('click', showCards);
    $('#unclassified-more').querySelector('button').addEventListener('click', () => loadUnclassified(false));
    $('#btn-unclassified-sort').addEventListener('click', startClassify);

    $('#favorites-back').addEventListener('click', showCards);
    $('#favorites-more').querySelector('button').addEventListener('click', () => loadFavorites(false));
    $('#btn-favorites-sort').addEventListener('click', startClassify);
    const timelineSortBtn = $('#btn-timeline-sort');
    if (timelineSortBtn) timelineSortBtn.addEventListener('click', startClassify);

    $('#sort-back').addEventListener('click', sortBack);
    const sortHotkeySettingsBtn = $('#btn-hotkey-settings');
    if (sortHotkeySettingsBtn) sortHotkeySettingsBtn.addEventListener('click', openHotkeyModal);
    const sortBindHotkeysBtn = $('#btn-sort-bind-hotkeys');
    if (sortBindHotkeysBtn) sortBindHotkeysBtn.addEventListener('click', openHotkeyModal);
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
    installDesktopImageZoom();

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
    ['favorite', 'rename', 'info', 'cover', 'delete'].forEach((action) => {
      const btn = photoMenuEl.querySelector(`button[data-action="${action}"]`);
      if (btn) btn.addEventListener('mouseenter', () => trimPhotoSubmenus(1));
    });
    photoMenuEl.querySelector('button[data-action="favorite"]')
      .addEventListener('click', favoriteFromPhotoMenu);
    photoMenuEl.querySelector('button[data-action="rename"]')
      .addEventListener('click', renameFromPhotoMenu);
    const infoMenuBtn = photoMenuEl.querySelector('button[data-action="info"]');
    if (infoMenuBtn) infoMenuBtn.addEventListener('click', () => {
      const st = photoMenu;
      if (!st || st.kind !== 'photo' || !st.photos || st.photos.length !== 1) { closePhotoMenu(); return; }
      const photo = st.photos[0];
      closePhotoMenu();
      showPhotoInfo(photo);
    });
    const coverMenuBtn = photoMenuEl.querySelector('button[data-action="cover"]');
    if (coverMenuBtn) coverMenuBtn.addEventListener('click', setCoverFromPhotoMenu);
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
    $$('#feed-mode-tabs .feed-mode-tab').forEach((btn) => {
      btn.addEventListener('click', () => setFeedMode(btn.dataset.feedMode || 'unclassified'));
    });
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
      if (!openFeedModal('unclassified')) return;
      const files = await filesFromDataTransfer(e.dataTransfer);
      await uploadFeedFiles(files, 'unclassified');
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

    $('#hotkey-cancel').addEventListener('click', closeSettingsModal);
    const hkBindCancel = $('#hotkey-bind-cancel');
    if (hkBindCancel) hkBindCancel.addEventListener('click', closeHotkeyModal);
    $('#hotkey-save').addEventListener('click', saveHotkeySettings);
    $$('[data-hotkey-cancel="1"]').forEach((el) => bindBackdropDismiss(el, closeHotkeyModal));
    $$('[data-settings-cancel="1"]').forEach((el) => bindBackdropDismiss(el, closeSettingsModal));
    const sponsorClose = $('#sponsor-close');
    if (sponsorClose) sponsorClose.addEventListener('click', closeSponsorModal);
    $$('[data-sponsor-cancel="1"]').forEach((el) => bindBackdropDismiss(el, closeSponsorModal));

    document.addEventListener('keydown', onKeydown);

    document.addEventListener('visibilitychange', () => { if (!document.hidden) heartbeat(); });
    window.addEventListener('focus', heartbeat);
    window.addEventListener('pageshow', heartbeat);
    setInterval(heartbeat, 5000);
    refreshMobilePairInfo();
    setInterval(refreshMobilePairInfo, 4000);
  }

  // --------------------------------------------------------------- 顶栏「手机连接」
  // 显示本机配对码（机器码）与密码（PIN）：手机端「照片筛选器」入口页输入这两个值即可连上这台电脑。
  // 只在桌面端本地页面显示；手机端 / P2P 客户端本身不显示；非 bridge 模式（接口 404）自动隐藏。
  let desktopBridgeActive = false;
  // Item 108 追加：连接码 / PIN 默认掩码，显示状态只存内存（不写 localStorage/sessionStorage）。
  // Item 112：配对码升级为 20 位高熵长密钥，展示按 5 位一组分块，掩码同步分块。
  const MOBILE_PAIR_MASK = '••••••';
  const MOBILE_PAIR_CHUNK_MASK = '•••••-•••••-•••••-•••••';
  const mobilePairSecrets = { code: '', pin: '', revealCode: false, revealPin: false };

  function pairCodeDisplayText(raw) {
    const PC = window.PSPairCode;
    if (PC && typeof PC.format === 'function') return PC.format(raw);
    const c = String(raw || '').trim().toUpperCase().replace(/[\s\-_]+/g, '');
    return c.length === 20 ? c.replace(/(.{5})(?=.)/g, '$1-') : c;
  }
  function pairCodeMaskText(raw) {
    const PC = window.PSPairCode;
    if (PC && typeof PC.mask === 'function') return PC.mask(raw);
    const c = String(raw || '').trim().toUpperCase().replace(/[\s\-_]+/g, '');
    return c.length === 20 ? MOBILE_PAIR_CHUNK_MASK : MOBILE_PAIR_MASK;
  }

  // Item 107/112：桌面「手机连接」弹窗里本机没开手机桥接 / 没配对客户端时隐藏仅桥接态有意义的项；
  // 手机设置 sheet 不受影响（始终显示）。
  function applyDesktopBridgeRows(active) {
    const on = !!active;
    $$('#hotkey-modal [data-desktop-bridge-only], #mobile-connect-modal [data-desktop-bridge-only]').forEach((el) => {
      el.classList.toggle('hidden', !on);
    });
  }

  function setMobilePairToggleState(btn, revealed, kind) {
    if (!btn) return;
    const name = kind === 'pin' ? '密码' : '配对码';
    const label = (revealed ? '隐藏' : '显示') + name;
    btn.setAttribute('aria-label', label);
    btn.setAttribute('title', label);
    btn.setAttribute('aria-pressed', revealed ? 'true' : 'false');
    const txt = btn.querySelector('.secret-toggle-text');
    if (txt) txt.textContent = revealed ? '隐藏' : '显示';
  }

  function syncMobilePairSecretUI() {
    const codeEl = $('#mp-code');
    const pinEl = $('#mp-pin');
    if (codeEl) {
      codeEl.textContent = mobilePairSecrets.code
        ? (mobilePairSecrets.revealCode
          ? pairCodeDisplayText(mobilePairSecrets.code)
          : pairCodeMaskText(mobilePairSecrets.code))
        : '—';
    }
    if (pinEl) {
      pinEl.textContent = mobilePairSecrets.pin
        ? (mobilePairSecrets.revealPin ? mobilePairSecrets.pin : MOBILE_PAIR_MASK)
        : '—';
    }
    setMobilePairToggleState($('#mp-toggle-code'), mobilePairSecrets.revealCode, 'code');
    setMobilePairToggleState($('#mp-toggle-pin'), mobilePairSecrets.revealPin, 'pin');
  }

  function clearMobilePairSecrets(hide) {
    mobilePairSecrets.code = '';
    mobilePairSecrets.pin = '';
    mobilePairSecrets.revealCode = false;
    mobilePairSecrets.revealPin = false;
    syncMobilePairSecretUI();
    if (hide) {
      const box = $('#mobile-pair');
      if (box) box.classList.add('hidden');
    }
  }

  async function refreshMobilePairInfo() {
    const box = $('#mobile-pair');
    if (!box) return;
    try {
      if (window.P2PClient && window.P2PClient.current) {
        clearMobilePairSecrets(true);
        desktopBridgeActive = true;
        applyDesktopBridgeRows(true);
        return;
      }
      const res = await fetch('/api/p2p/status', { cache: 'no-store' });
      if (!res.ok) {
        clearMobilePairSecrets(true);
        desktopBridgeActive = false;
        applyDesktopBridgeRows(false);
        return;
      }
      const data = await res.json();
      const bridgeActive = !!(data && data.enabled !== false
        && (data.code || data.pin || Number(data.authed_sessions) > 0
            || Number(data.sessions) > 0 || Number(data.registered) > 0));
      desktopBridgeActive = bridgeActive;
      applyDesktopBridgeRows(bridgeActive);
      if (!data || data.enabled === false || !data.code || !data.pin) { clearMobilePairSecrets(true); return; }
      const nextCode = String(data.code_display || data.code);
      const nextPin = String(data.pin);
      if (mobilePairSecrets.code !== nextCode) {
        mobilePairSecrets.code = nextCode;
        mobilePairSecrets.revealCode = false;
      }
      if (mobilePairSecrets.pin !== nextPin) {
        mobilePairSecrets.pin = nextPin;
        mobilePairSecrets.revealPin = false;
      }
      syncMobilePairSecretUI();
      const stEl = $('#mp-state');
      const online = Number(data.authed_sessions || 0) > 0;
      if (stEl) {
        stEl.textContent = online ? '手机已连接' : (data.registered ? '等待手机连接' : '正在注册…');
        stEl.classList.toggle('is-on', online);
      }
      box.classList.remove('hidden');
      if (!box.dataset.bound) {
        box.dataset.bound = '1';
        $('#mp-copy-code').addEventListener('click', () => copyMobilePairField('code'));
        $('#mp-copy-pin').addEventListener('click', () => copyMobilePairField('pin'));
        const toggleCode = $('#mp-toggle-code');
        if (toggleCode) toggleCode.addEventListener('click', () => {
          if (!mobilePairSecrets.code) return;
          mobilePairSecrets.revealCode = !mobilePairSecrets.revealCode;
          syncMobilePairSecretUI();
        });
        const togglePin = $('#mp-toggle-pin');
        if (togglePin) togglePin.addEventListener('click', () => {
          if (!mobilePairSecrets.pin) return;
          mobilePairSecrets.revealPin = !mobilePairSecrets.revealPin;
          syncMobilePairSecretUI();
        });
        const editPinBtn = $('#mp-edit-pin');
        if (editPinBtn) editPinBtn.addEventListener('click', () => {
          try {
            if (window.PSMobile && typeof window.PSMobile.openConnectModal === 'function') {
              window.PSMobile.openConnectModal({ editPin: true });
            }
          } catch (_) {}
        });
      }
    } catch (_) {
      clearMobilePairSecrets(true);
      desktopBridgeActive = false;
      applyDesktopBridgeRows(false);
    }
  }

  // Item 116：PIN 修改/随机更换成功后立即同步顶栏掩码状态（不显示明文、不写 storage）
  window.addEventListener('ps-pin-changed', (e) => {
    const nextPin = String((e && e.detail && e.detail.pin) || '').trim();
    if (nextPin) {
      mobilePairSecrets.pin = nextPin;
      mobilePairSecrets.revealPin = false;
      syncMobilePairSecretUI();
    }
    try { refreshMobilePairInfo(); } catch (_) {}
  });

  function copyMobilePairField(which) {
    try {
      const raw = which === 'pin' ? mobilePairSecrets.pin : mobilePairSecrets.code;
      if (!raw) return;
      const text = which === 'pin' ? raw : pairCodeDisplayText(raw);
      copyTextToClipboard(text).then((ok) => {
        toast(ok ? (which === 'pin' ? '已复制密码' : '已复制配对码') : '复制失败，请手动复制',
          ok ? 'ok' : 'error');
      });
    } catch (_) {}
  }

  function onKeydown(e) {
    if (!S.state) return;
    const tag = (e.target && e.target.tagName) || '';
    const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(tag)
      || (e.target && e.target.isContentEditable);
    if (typing) {
      // 焦点在「图片路径」输入框里按 Esc 也能关掉设置弹窗
      if (e.key === 'Escape') {
        if (modalOpen('#hotkey-modal')) { e.preventDefault(); closeSettingsModal(); return; }
        if (modalOpen('#hotkey-bind-modal')) { e.preventDefault(); closeHotkeyModal(); }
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
    if (modalOpen('#sponsor-modal')) {
      if (e.key === 'Escape') { e.preventDefault(); closeSponsorModal(); }
      return;
    }
    if (!$('#choice-modal').classList.contains('hidden')) {
      if (e.key === 'Escape') { e.preventDefault(); closeChoice(null); }
      return;
    }
    if (modalOpen('#classify-modal')) {
      // 归类弹窗里纯粹鼠标点目标：不再监听分类快捷键。
      if (e.key === 'Escape') { e.preventDefault(); closeClassify(null); }
      return;
    }
    if (modalOpen('#hotkey-modal')) {
      // ⚙ 设置弹窗：只负责 Esc 关闭，不再承载任何快捷键绑定键盘逻辑
      if (e.key === 'Escape') { e.preventDefault(); closeSettingsModal(); }
      return;
    }
    if (modalOpen('#hotkey-bind-modal')) {
      // 独立绑定弹窗：选中一行图库后，直接按键盘就把快捷键绑给它；Delete / Backspace 只解绑。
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
    if (modalOpen('#feed-modal')) {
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
      const act = matchActionHotkey(e);
      if (act) { e.preventDefault(); sortQuickAction(act.target); return; }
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
        || S.view === 'favorites' || S.view === 'cards' || S.view === 'vlibrary') {
      // 浏览视图/主画布不再截胡分类快捷键（快捷键只属于「开始分类」的单张分拣页）；
      // 只保留 Backspace 撤回，方便右键批量操作（含图库卡片）后立刻撤整批。
      if (e.key === 'Backspace') { e.preventDefault(); undoLast(); return; }
    }

    if (e.key === 'Escape') {
      if (S.view === 'browse') browseBack();
      else if (S.view === 'vlibrary') vlibBack();
      else if (S.view === 'timeline' || S.view === 'trash'
               || S.view === 'unclassified' || S.view === 'favorites') showCards();
    }
  }

  // --------------------------------------------------------------- 启动
  async function boot() {
    bind();
    installSupportFloat();
    installDesktopBackPills();
    try {
      window.addEventListener('ps-connection-state', () => {
        if (!isMobileBridgeContext()) return;
        setHeartbeat('ok', '');
        syncMobileBridgeState();
      });
      if (isMobileBridgeContext()) {
        setInterval(() => { try { heartbeat(); } catch (_) {} }, 5000);
      }
    } catch (_) {}
    let stateLoaded = false;
    try {
      applyState(await GET('/api/state'));
      stateLoaded = true;
    } catch (e) {
      if (isMobileBridgeContext()) {
        setHeartbeat('bad', '');
      } else if (e && e.status === 401) {
        setHeartbeat('bad', '需要 PIN 解锁');
      } else {
        setHeartbeat('bad', isMobileUiContext() ? '连不上电脑，正在重试…' : '连不上本地服务');
        toast(e.message, 'error');
      }
    }
    if (stateLoaded) {
      if (S.state && S.state.root) await showCards();
      else showEmpty();
    } else if (isMobileBridgeContext()) {
      // Item 114：手机桥接上下文等待连接就绪期间保持极简「● 连接中」占位，不先画「先选一个照片图库」
      showBoot();
    } else if (S.state && S.state.root) {
      await showCards();
    } else {
      showEmpty();
    }
    syncSupportFloat();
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
    get vlib() { return S.vlib; },
    get preview() { return S.preview; },
    get trash() { return S.trash; },
    get multi() { return S.multi; },
    get mediaFilter() { return S.mediaFilter; },
    get selection() { return Array.from(S.selection); },
    setMediaFilter,
    openLibrary,
    pickLibrary,
    refreshLibrary,
    openUnclassified,
    openVlib,
    openTimeline,
    vlibBack,
    setVlibFacet,
    openVlibFacet,
    openQr: openQrPanel,
    apkCard: APKCard,
    toast,
    openFeed: openFeedModal,
    feedFiles: uploadFeedFiles,
    targets: getTargets,
    classify: classifyCurrent,
    classifySelected,
    classifyIds,
    classifyContext,
    modeContext: modeContextForSource,
    refresh: refreshState,
    refreshView: refreshCurrentView,
    // mobile.js 复用电脑端同一套来源库 mode 判定 / 开始分类入口
    startClassify,
    setSortMode,
    sponsorQr: renderSponsorQr,
    openSponsor: openSponsorModal,
    // mobile.js 底部触控栏 / 滑动手势复用的现有入口
    previewStep,
    previewClassify,
    previewClassifyTarget,
    previewOpenSort,
    previewFavorite,
    previewDelete,
    previewUndo,
    previewClose: closePreview,
    previewCurrentPhoto,
    renamePhoto,
    showPhotoInfo,
    closePhotoInfo,
    moveSort,
    favoriteCurrent,
    trashCurrent,
    undoLast,
    sortClassifyTarget,
    sortQuickAction,
    sortBack,
  };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
