/* =============================================================================
 * 照片筛选器 · 纯 JS WebRTC P2P 只读客户端（web/p2p_client.js）
 *
 * 能力：
 *   1. 输入搭桥地址 + 配对码 + 6 位 PIN；先按「局域网 IPv4 → 全局 IPv6」探直连，
 *      不通或指定 forceP2P 时通过 /bridge/signal 交换 SDP/ICE 建立 RTCDataChannel；
 *   2. DataChannel 上先做 PIN 校验（auth 控制帧，由本机 lan_access 6 位 PIN + 限流把关），
 *      未解锁前宿主端拒绝一切数据请求；
 *   3. 只读浏览请求全部经 DataChannel 分片协议（控制帧 JSON + 4 字节大端请求号二进制分片），
 *      支持 Range 请求与 AbortSignal 取消；
 *   4. P2P 模式或 ?readonly=1 时劫持 fetch / img / video 的 /api/thumb、/api/file 请求，
 *      缩略图/图片/视频按 Blob URL 呈现（视频按 512KB Range 分片拉取，可取消），
 *      并在 UI 层彻底进入只读浏览模式（隐藏/禁用一切修改入口 + 顶部「P2P 只读浏览」状态标）。
 * ========================================================================== */
(() => {
  'use strict';

  const nativeFetch = window.fetch.bind(window);
  const query = new URLSearchParams(location.search);
  const PIN_KEY_PREFIX = 'ps_p2p_pin:';
  const READONLY_MODE = 'readonly_mode';
  // Item 112：长高熵配对码 / 二维码密钥工具（20 位，展示按 5 位一组分块；输入允许带连字符/空白）
  const PAIR_CODE_LEN = 20;
  const PAIR_CODE_GROUP = 5;
  const PAIR_CODE_MASK = '•••••-•••••-•••••-•••••';
  function normalizePairCode(raw) {
    return String(raw == null ? '' : raw).trim().toUpperCase().replace(/[\s\-_]+/g, '');
  }
  function formatPairCode(raw) {
    const code = normalizePairCode(raw);
    if (!code) return '';
    if (code.length === PAIR_CODE_LEN) {
      const parts = [];
      for (let i = 0; i < code.length; i += PAIR_CODE_GROUP) {
        parts.push(code.slice(i, i + PAIR_CODE_GROUP));
      }
      return parts.join('-');
    }
    return code;
  }
  function maskPairCode(raw) {
    const code = normalizePairCode(raw);
    return code.length === PAIR_CODE_LEN ? PAIR_CODE_MASK : '••••••';
  }
  window.PSPairCode = {
    LENGTH: PAIR_CODE_LEN,
    GROUP: PAIR_CODE_GROUP,
    MASK: PAIR_CODE_MASK,
    normalize: normalizePairCode,
    format: formatPairCode,
    mask: maskPairCode,
  };
  // 原地直连 / 原生隧道适配器保持与 P2P 宿主一致的受限边界：
  // 只读白名单 GET/HEAD + 已鉴权手机整理写白名单（与后端 p2p_host.MOBILE_WRITE_PATHS 对齐）。
  const DIRECT_READONLY_PATHS = new Set([
    '/api/state', '/api/health', '/api/healthz', '/api/categories', '/api/browse',
    '/api/timeline', '/api/unclassified', '/api/favorites', '/api/category',
    '/api/targets', '/api/thumb', '/api/thumbs', '/api/file',
    '/api/meta/facets', '/api/meta/photos',
    // Item 113：手机连接就绪后读取电脑端 allowed_writes，识别旧版电脑端并提示中文
    '/api/p2p/status',
    // Item 116：照片「ⓘ 具体信息」只读接口
    '/api/photo/info',
  ]);
  const DIRECT_ALLOWED_WRITES = new Set([
    '/api/trash',
    '/api/favorite',
    '/api/categories/add',
    '/api/classify',
    '/api/classify/batch',
    '/api/classify-batch',
    '/api/classify/progress',
    '/api/photo/rename',
    '/api/undo',
    '/api/mobile/quick-buttons',
    '/api/backup/check',
    '/api/backup/upload',
    '/api/feed/upload',
  ]);

  // ===========================================================================
  // Item 115：免费公共信标通道（ntfy.sh 公共免费信令，零配置、不绑定私人 IP）
  // 与 public_beacon.py / Android BeaconBridge.java 保持完全一致的：
  //   话题名 = <prefix>-<sha256(prefix+":"+code).hex().slice(0,20)>
  //   房间消息 kind=register/refresh/unregister；信令 kind=signal（host 发布带数字 id）
  // 手机端 JS 直接读写 ntfy 公共话题，对上层 P2PClientInstance 暴露与 /bridge/* 等价的
  // fetch 风格接口，原有 resolve/offer/ICE 逻辑一行不用重写。
  // ===========================================================================
  const DEFAULT_BEACON_URL = 'https://ntfy.sh/photosorter-v1';
  const PUBLIC_STUN_ICE = [
    { urls: 'stun:stun.l.google.com:19302' },
    { urls: 'stun:stun.cloudflare.com:3478' },
    { urls: 'stun:stun.miwifi.com:3478' },
  ];

  function isBeaconBridgeUrl(url) {
    const text = String(url || '').trim();
    if (!text) return false;
    const low = text.toLowerCase();
    if (low.startsWith('ntfy://')) return true;
    try {
      const u = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(text) ? text : ('https://' + text));
      const host = String(u.hostname || '').toLowerCase();
      return host === 'ntfy.sh' || host.endsWith('.ntfy.sh');
    } catch (_) { return false; }
  }

  function beaconBaseHttp(url) {
    const text = String(url || '').trim().replace(/\/+$/, '');
    if (!text) return '';
    if (text.toLowerCase().startsWith('ntfy://')) {
      const rest = text.slice(7);
      const host = rest.split('/')[0].split(':')[0].toLowerCase();
      const scheme = (host === '127.0.0.1' || host === 'localhost' || host === '[::1]') ? 'http' : 'https';
      return scheme + '://' + rest;
    }
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) return 'https://' + text;
    return text;
  }

  function beaconOrigin(url) {
    const base = beaconBaseHttp(url);
    try { return new URL(base).origin; } catch (_) { return base; }
  }

  function beaconPrefix(url) {
    try {
      const u = new URL(beaconBaseHttp(url));
      const parts = u.pathname.split('/').filter(Boolean);
      const raw = parts.length ? parts[parts.length - 1] : 'photosorter-v1';
      const clean = raw.replace(/[^A-Za-z0-9_-]/g, '') || 'photosorter';
      return clean.slice(0, 32);
    } catch (_) { return 'photosorter-v1'; }
  }

  // 纯 JS SHA-256（非安全上下文 http 局域网页 crypto.subtle 不可用时仍能派生话题名）
  const _sha256 = (() => {
    const K = [
      0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
      0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
      0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
      0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
      0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
      0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
      0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
      0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    ];
    const rotr = (x, n) => ((x >>> n) | (x << (32 - n))) >>> 0;
    return function sha256Hex(input) {
      const bytes = new TextEncoder().encode(String(input));
      const bitLen = bytes.length * 8;
      const withOne = bytes.length + 1;
      const padded = new Uint8Array(Math.ceil((withOne + 8) / 64) * 64);
      padded.set(bytes);
      padded[bytes.length] = 0x80;
      const dv = new DataView(padded.buffer);
      dv.setUint32(padded.length - 8, Math.floor(bitLen / 0x100000000), false);
      dv.setUint32(padded.length - 4, bitLen >>> 0, false);
      const h = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
      const w = new Uint32Array(64);
      for (let off = 0; off < padded.length; off += 64) {
        for (let i = 0; i < 16; i += 1) w[i] = dv.getUint32(off + i * 4, false);
        for (let i = 16; i < 64; i += 1) {
          const s0 = (rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3)) >>> 0;
          const s1 = (rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10)) >>> 0;
          w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
        }
        let [a, b, c, d, e, f, g, hh] = h;
        for (let i = 0; i < 64; i += 1) {
          const S1 = (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) >>> 0;
          const ch = ((e & f) ^ (~e & g)) >>> 0;
          const t1 = (hh + S1 + ch + K[i] + w[i]) >>> 0;
          const S0 = (rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) >>> 0;
          const maj = ((a & b) ^ (a & c) ^ (b & c)) >>> 0;
          const t2 = (S0 + maj) >>> 0;
          hh = g; g = f; f = e; e = (d + t1) >>> 0;
          d = c; c = b; b = a; a = (t1 + t2) >>> 0;
        }
        h[0] = (h[0] + a) >>> 0; h[1] = (h[1] + b) >>> 0;
        h[2] = (h[2] + c) >>> 0; h[3] = (h[3] + d) >>> 0;
        h[4] = (h[4] + e) >>> 0; h[5] = (h[5] + f) >>> 0;
        h[6] = (h[6] + g) >>> 0; h[7] = (h[7] + hh) >>> 0;
      }
      return h.map((v) => v.toString(16).padStart(8, '0')).join('');
    };
  })();

  function beaconTopicFor(url, code) {
    const prefix = beaconPrefix(url);
    const norm = String(code == null ? '' : code).toUpperCase().replace(/[^A-Z0-9]/g, '');
    const digest = _sha256(prefix + ':' + norm).slice(0, 20);
    return (prefix + '-' + digest).slice(0, 64);
  }

  function beaconNewMid() {
    try {
      const b = new Uint8Array(10);
      crypto.getRandomValues(b);
      return Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('');
    } catch (_) {
      return Math.random().toString(16).slice(2) + Date.now().toString(16);
    }
  }

  const beaconPollCache = new Map();
  function beaconParseLines(text) {
    const out = [];
    String(text || '').split(/\r?\n/).forEach((line) => {
      const s = line.trim();
      if (!s) return;
      let item = null;
      try { item = JSON.parse(s); } catch (_) { return; }
      if (!item || typeof item !== 'object') return;
      if (String(item.event || 'message') !== 'message') return;
      let inner = item.message;
      if (typeof inner === 'string') {
        try { inner = JSON.parse(inner); } catch (_) { return; }
      }
      if (!inner || typeof inner !== 'object') return;
      out.push({ ntfy_id: String(item.id || ''), time: Number(item.time) || 0, payload: inner });
    });
    return out;
  }

  async function beaconPoll(url, topic, forceAll) {
    const origin = beaconOrigin(url);
    const key = origin + '/' + topic;
    const now = Date.now();
    const cached = beaconPollCache.get(key);
    if (cached && !forceAll && (now - cached.at) < 500) return cached.items.slice();
    let since = 'all';
    if (cached && cached.items && cached.items.length) {
      const times = cached.items.map((x) => Number(x.time) || 0).filter((x) => x > 0);
      if (times.length) since = String(Math.max(0, Math.max(...times) - 2));
    }
    const urlText = `${origin}/${encodeURIComponent(topic)}/json?poll=1&since=${encodeURIComponent(since)}`;
    const res = await nativeFetch(urlText, { cache: 'no-store', credentials: 'omit' });
    if (!res.ok) throw new Error('公共信标轮询失败（HTTP ' + res.status + '）');
    let text = '';
    try { text = await res.text(); } catch (_) { text = ''; }
    const fresh = beaconParseLines(text);
    const items = [];
    const seen = new Set();
    const prev = (cached && since !== 'all') ? cached.items : [];
    prev.forEach((it) => {
      const k = it.ntfy_id || (String(it.time) + JSON.stringify(it.payload));
      if (seen.has(k)) return;
      seen.add(k);
      items.push(it);
    });
    fresh.forEach((it) => {
      const k = it.ntfy_id || (String(it.time) + JSON.stringify(it.payload));
      if (seen.has(k)) return;
      seen.add(k);
      items.push(it);
    });
    beaconPollCache.set(key, { at: now, items: items.slice(-1200) });
    return items;
  }

  async function beaconPublish(url, topic, envelope) {
    const origin = beaconOrigin(url);
    const res = await nativeFetch(`${origin}/${encodeURIComponent(topic)}`, {
      method: 'POST',
      cache: 'no-store',
      credentials: 'omit',
      headers: { 'Content-Type': 'text/plain; charset=utf-8' },
      body: JSON.stringify(envelope),
    });
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (!res.ok) {
      throw new Error((data && (data.error || data.message)) || ('公共信标发布失败（HTTP ' + res.status + '）'));
    }
    return data || {};
  }

  function beaconJsonResponse(status, data) {
    const body = data && typeof data === 'object' ? data : { ok: status >= 200 && status < 300 };
    return {
      ok: status >= 200 && status < 300,
      status,
      json: async () => body,
      text: async () => JSON.stringify(body),
      clone() { return beaconJsonResponse(status, body); },
    };
  }

  function beaconCodeOf(raw) {
    return String(raw == null ? '' : raw).toUpperCase().replace(/[^A-Z0-9]/g, '');
  }

  async function beaconRoomState(url, code) {
    const topic = beaconTopicFor(url, code);
    const items = await beaconPoll(url, topic, true);
    let latest = null;
    items.forEach((it) => {
      const p = it.payload || {};
      const kind = String(p.kind || '');
      if (kind !== 'register' && kind !== 'refresh' && kind !== 'unregister') return;
      if (beaconCodeOf(p.code) !== beaconCodeOf(code)) return;
      if (!latest || Number(p.ts || 0) >= Number(latest.ts || 0)) latest = p;
    });
    return { topic, items, latest };
  }

  async function beaconResolveRaw(url, code) {
    const norm = beaconCodeOf(code);
    if (norm.length < 4) return beaconJsonResponse(404, { ok: false, error: '配对码不存在或已过期' });
    let state;
    try {
      state = await beaconRoomState(url, norm);
    } catch (e) {
      return beaconJsonResponse(502, { ok: false, error: (e && e.message) || '公共信标网络不可达' });
    }
    const latest = state.latest;
    const now = Date.now() / 1000;
    if (!latest || latest.kind === 'unregister') {
      return beaconJsonResponse(404, { ok: false, error: '配对码不存在或已过期' });
    }
    const ts = Number(latest.ts || 0);
    const ttl = Number(latest.ttl || 900);
    if (!ts || (now - ts) > ttl) {
      return beaconJsonResponse(404, { ok: false, error: '配对码不存在或已过期' });
    }
    return beaconJsonResponse(200, {
      ok: true, code: norm,
      candidates: Array.isArray(latest.candidates) ? latest.candidates : [],
      ice_servers: PUBLIC_STUN_ICE,
      stun_urls: ['stun:stun.l.google.com:19302', 'stun:stun.cloudflare.com:3478', 'stun:stun.miwifi.com:3478'],
      expires_in: Math.max(0, ttl - Math.max(0, now - ts)),
      relay_policy: 'address-exchange-only',
    });
  }

  // 兼容 /bridge/* 路径的 beaconFetch：返回 Response 风格对象，供 P2PClientInstance 原样调用
  async function beaconFetch(url, pathWithQuery, opts) {
    const optsObj = opts || {};
    const method = String(optsObj.method || 'GET').toUpperCase();
    const parsed = new URL(pathWithQuery, 'http://beacon.local');
    const path = parsed.pathname;
    const q = parsed.searchParams;
    try {
      if (path === '/bridge/health') {
        return beaconJsonResponse(200, { ok: true, service: 'photo-sorter-public-beacon', mode: 'ntfy-public' });
      }
      if (path === '/bridge/resolve') {
        return await beaconResolveRaw(url, q.get('code') || '');
      }
      if (path === '/bridge/signal' && method === 'GET') {
        const code = beaconCodeOf(q.get('code') || '');
        const role = String(q.get('role') || '').toLowerCase();
        const clientId = String(q.get('client_id') || 'default');
        let after = parseInt(q.get('after') || '0', 10) || 0;
        if (after < 0) after = 0;
        const syncOnly = after >= 999999999;
        const state = await beaconRoomState(url, code);
        const latestRoom = state.latest;
        if (!latestRoom || latestRoom.kind === 'unregister') {
          return beaconJsonResponse(404, { ok: false, error: '配对码不存在或已过期' });
        }
        const roomTs = Number(latestRoom.ts || 0);
        const ttl = Number(latestRoom.ttl || 900);
        const now = Date.now() / 1000;
        if (roomTs && (now - roomTs) > ttl) {
          return beaconJsonResponse(404, { ok: false, error: '配对码不存在或已过期' });
        }
        const messages = [];
        let latestId = 0;
        state.items.forEach((it) => {
          const p = it.payload || {};
          if (p.kind !== 'signal') return;
          if (beaconCodeOf(p.code) !== code) return;
          const msgTs = Number(it.time || p.ts || 0);
          if (msgTs && msgTs < roomTs - 3) return;
          const fromRole = String(p.from_role || (p.from === 'host' ? 'host' : 'client'));
          const toRole = String(p.to_role || (p.to === 'host' ? 'host' : 'client'));
          if (role === 'host') {
            if (fromRole === 'host') return;
            if (toRole !== 'host' && p.to !== 'host' && p.to !== '*') return;
          } else if (role === 'client') {
            if (fromRole === 'client' && String(p.client_id || '') === clientId) return;
            if (toRole !== 'client' && p.to !== 'client' && p.to !== '*') return;
            const target = String(p.to_client || p.client_id || '');
            if (fromRole === 'host' && target && target !== clientId) return;
          }
          let sid = 0;
          if (fromRole === 'host' && Number.isFinite(Number(p.id))) sid = Number(p.id);
          if (!sid) sid = Math.max(latestId + 1, Math.floor(Number(p.ts || now) * 1000) * 1000);
          if (sid > latestId) latestId = sid;
          if (syncOnly || sid <= after) return;
          messages.push({
            id: sid, from: fromRole === 'host' ? 'host' : (p.from || 'client'),
            to: p.to || role, payload: p.payload && typeof p.payload === 'object' ? p.payload : {},
            ts: Number(p.ts || 0), from_role: fromRole, to_role: toRole,
            client_id: String(p.client_id || ''), to_client: String(p.to_client || ''),
          });
        });
        messages.sort((a, b) => Number(a.id) - Number(b.id));
        const next = messages.length ? Number(messages[messages.length - 1].id) : after;
        return beaconJsonResponse(200, {
          ok: true, code, messages, next, latest_id: latestId,
          expires_in: Math.max(0, ttl - Math.max(0, now - roomTs)),
        });
      }
      if (path === '/bridge/signal' && method === 'POST') {
        let body = {};
        try { body = JSON.parse(String(optsObj.body || '{}')); } catch (_) { body = {}; }
        const code = beaconCodeOf(body.code || '');
        const state = await beaconRoomState(url, code);
        const latestRoom = state.latest;
        if (!latestRoom || latestRoom.kind === 'unregister') {
          return beaconJsonResponse(404, { ok: false, error: '配对码不存在或已过期' });
        }
        const sender = String(body.from || 'client').toLowerCase();
        const fromRole = sender === 'host' ? 'host' : 'client';
        const receiver = String(body.to || (fromRole === 'host' ? 'client' : 'host'));
        const env = {
          v: 1, kind: 'signal', code,
          from_role: fromRole, to_role: receiver === 'host' ? 'host' : 'client',
          from: fromRole === 'host' ? 'host' : 'client', to: receiver,
          client_id: String(body.client_id || ''),
          to_client: receiver === 'host' ? '' : String(body.client_id || ''),
          payload: body.payload && typeof body.payload === 'object' ? body.payload : {},
          ts: Date.now() / 1000, mid: beaconNewMid(),
        };
        try {
          await beaconPublish(url, state.topic, env);
        } catch (e) {
          return beaconJsonResponse(502, { ok: false, error: (e && e.message) || '公共信标发布失败' });
        }
        return beaconJsonResponse(200, { ok: true, code, id: 0, queued: 1 });
      }
      if (path === '/bridge/signal/ack' && method === 'POST') {
        return beaconJsonResponse(200, { ok: true, removed: 0, queued: 0 });
      }
      if (path.startsWith('/bridge/relay/')) {
        return beaconJsonResponse(403, { ok: false, error: 'relay_not_supported_on_public_beacon' });
      }
      return beaconJsonResponse(404, { ok: false, error: 'not_found' });
    } catch (e) {
      return beaconJsonResponse(502, { ok: false, error: (e && e.message) || 'beacon_error' });
    }
  }

  async function bridgeFetch(bridgeUrl, pathWithQuery, opts) {
    if (isBeaconBridgeUrl(bridgeUrl)) return beaconFetch(bridgeUrl, pathWithQuery, opts);
    return nativeFetch(String(bridgeUrl).replace(/\/+$/, '') + pathWithQuery, opts);
  }

  // 解析电脑端二维码（LAN /connect 链接、photosorter://pair、或 JSON）：返回 {code, bridge, lan, pin}
  function parsePairingPayload(raw) {
    let text = String(raw == null ? '' : raw).trim();
    const out = { code: '', bridge: '', lan: '', pin: '', mode: 'link' };
    if (!text) return out;
    if (text.startsWith('{')) {
      try {
        const obj = JSON.parse(text);
        if (obj && typeof obj === 'object') {
          out.code = beaconCodeOf(obj.code || obj.pair_code || '');
          out.bridge = String(obj.bridge || obj.bridge_url || obj.signal || '').trim();
          out.lan = String(obj.lan || obj.lan_url || obj.address || obj.url || '').trim();
          out.pin = String(obj.pin || '').replace(/\D/g, '').slice(0, 6);
          out.mode = 'json';
          return out;
        }
      } catch (_) { /* fallthrough */ }
    }
    let u = null;
    try {
      if (/^photosorter:\/\//i.test(text)) {
        u = new URL(text.replace(/^photosorter:\/\//i, 'https://pair/'));
        out.mode = 'scheme';
      } else {
        u = new URL(text);
        out.mode = 'link';
      }
    } catch (_) { return out; }
    out.code = beaconCodeOf(u.searchParams.get('code') || u.searchParams.get('pair') || '');
    out.bridge = String(u.searchParams.get('bridge') || u.searchParams.get('bridge_url') || '').trim();
    out.pin = String(u.searchParams.get('pin') || '').replace(/\D/g, '').slice(0, 6);
    if (u.protocol === 'http:' || u.protocol === 'https:') {
      out.lan = u.origin + (u.pathname && u.pathname !== '/connect' ? '' : '');
    }
    if (u.hash && u.hash.length > 1) {
      try {
        const hp = new URLSearchParams(u.hash.slice(1));
        if (!out.pin) out.pin = String(hp.get('pin') || '').replace(/\D/g, '').slice(0, 6);
      } catch (_) {}
    }
    return out;
  }

  window.PSBeaconBridge = {
    DEFAULT_URL: DEFAULT_BEACON_URL,
    isBeaconUrl: isBeaconBridgeUrl,
    baseHttp: beaconBaseHttp,
    topicFor: beaconTopicFor,
    sha256Hex: _sha256,
    resolve: async (url, code) => {
      const res = await beaconResolveRaw(url || DEFAULT_BEACON_URL, code);
      const data = await res.json();
      if (!res.ok) {
        const err = new Error((data && data.error) || '公共信标查询失败');
        err.status = res.status;
        throw err;
      }
      return data;
    },
    fetch: beaconFetch,
    parsePairingPayload,
  };

  // 手机端可写白名单上下文：APK 入口（mobile-entry.html）固定带 ?mobile=1&readonly=1&bridge&code，
  // 传输层仍按只读白名单把关（DIRECT_ALLOWED_WRITES = p2p_host.MOBILE_WRITE_PATHS），
  // 但 UI 不能再套用桌面只读隐藏/点击拦截，否则「开始分类」、分类弹层、5 按钮都会被藏掉/拦掉。
  function isMobileWhitelistContext() {
    try {
      if (query.get('mobile') === '1' || query.get('mobile') === 'true') return true;
      if (String(location.origin || '') === 'https://appassets.androidplatform.net') return true;
      if (document.documentElement && document.documentElement.classList.contains('mobile-ui')) return true;
      if (document.body && document.body.classList.contains('mobile-ui')) return true;
    } catch (_) { /* 忽略 */ }
    return false;
  }

  let readonly = false;
  let readonlyKind = '';          // 'p2p' | 'direct'
  let mediaProxyEnabled = false;
  let mediaHooksInstalled = false;
  let fetchPatched = false;
  let guardsInstalled = false;
  let current = null;
  const mediaStates = new WeakMap();

  // --------------------------------------------------------------- 基础小工具
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function randomHex(n) {
    const bytes = new Uint8Array(n);
    try { crypto.getRandomValues(bytes); } catch (_) {
      for (let i = 0; i < n; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    }
    return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  }

  function androidPrefs() {
    try {
      const b = window.PhotoSorterAndroid;
      if (b && typeof b.getPref === 'function' && typeof b.setPref === 'function') return b;
    } catch (_) {}
    return null;
  }
  function storageGet(key, session) {
    if (session) {
      try { const v = sessionStorage.getItem(key) || ''; if (v) return v; } catch (_) {}
      // 会话里没有就回落到持久存储：APK 重启后仍能用记住的 PIN 自动解锁
    }
    try {
      const prefs = androidPrefs();
      if (prefs) { const v = prefs.getPref(key); if (v) return String(v); }
    } catch (_) {}
    try { return localStorage.getItem(key) || ''; } catch (_) { return ''; }
  }
  function storageSet(key, value, session) {
    if (session) {
      try {
        if (value) sessionStorage.setItem(key, value); else sessionStorage.removeItem(key);
      } catch (_) {}
      if (value) return;
    }
    try {
      const prefs = androidPrefs();
      if (prefs) prefs.setPref(key, value == null ? '' : String(value));
    } catch (_) {}
    try {
      if (value) localStorage.setItem(key, value); else localStorage.removeItem(key);
    } catch (_) { /* 隐私模式忽略 */ }
  }
  function pinStorageKey(code) {
    return PIN_KEY_PREFIX + normalizePairCode(code);
  }
  function storePin(bridgeUrl, code, pin) {
    const value = String(pin == null ? '' : pin);
    storageSet(pinStorageKey(code), value, true);     // 本次会话
    storageSet(pinStorageKey(code), value, false);    // 持久：localStorage + APK 原生 SharedPreferences
  }
  function loadStoredPin(bridgeUrl, code) {
    const key = pinStorageKey(code);
    return storageGet(key, true) || storageGet(key, false);
  }
  function clearStoredPin(bridgeUrl, code) {
    const key = pinStorageKey(code);
    storageSet(key, '', true);
    storageSet(key, '', false);
  }

  function consumePinFromFragment() {
    // 仅从 URL fragment (#pin=...) 临时读取 PIN，并立刻 replaceState 清除地址栏/历史里的明文；
    // 绝不从 query string 读取或保留 pin=，避免上送 HTTP 服务端/Referer。
    let pin = '';
    try {
      const hash = String(location.hash || '');
      if (hash && hash.length > 1) {
        const hp = new URLSearchParams(hash.slice(1));
        if (hp.has('pin')) pin = String(hp.get('pin') || '');
        try { history.replaceState(null, '', location.pathname + location.search); } catch (_) {}
      }
      const u = new URL(location.href);
      if (u.searchParams.has('pin')) {
        u.searchParams.delete('pin');
        try { history.replaceState(null, '', u.pathname + (u.search || '')); } catch (_) {}
      }
    } catch (_) {}
    return pin;
  }

  function normalizeBridge(raw) {
    let text = String(raw || '').trim().replace(/\/+$/, '');
    if (!text) return '';
    if (/^ntfy:\/\//i.test(text)) return text;
    if (!/^https?:\/\//i.test(text)) text = 'http://' + text;
    return text;
  }

  function utf8ToBase64(text) {
    const bytes = new TextEncoder().encode(String(text == null ? '' : text));
    let bin = '';
    const STEP = 0x8000;
    for (let i = 0; i < bytes.length; i += STEP) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + STEP));
    }
    return btoa(bin);
  }

  function bytesToBase64(u8) {
    let bin = '';
    const STEP = 0x8000;
    for (let i = 0; i < u8.length; i += STEP) {
      bin += String.fromCharCode.apply(null, u8.subarray(i, i + STEP));
    }
    return btoa(bin);
  }

  function androidBridge() {
    try {
      if (window.PhotoSorterAndroid &&
          typeof window.PhotoSorterAndroid.beginSave === 'function' &&
          typeof window.PhotoSorterAndroid.appendSaveChunk === 'function' &&
          typeof window.PhotoSorterAndroid.finishSave === 'function') {
        return window.PhotoSorterAndroid;
      }
    } catch (_) {}
    return null;
  }

  // Android 原生加密 UDP 隧道 JS 桥（Item 90 Part 2；仅 APK 内有）
  function nativeTunnelBridge() {
    try {
      const b = window.PhotoSorterAndroid;
      if (b && typeof b.nativeTunnelConnect === 'function'
          && typeof b.nativeTunnelStatus === 'function') {
        return b;
      }
    } catch (_) {}
    return null;
  }

  async function waitNativeTunnelReady(bridge, timeoutMs) {
    const deadline = Date.now() + Math.max(1000, Number(timeoutMs) || 14000);
    while (Date.now() < deadline) {
      let st = null;
      try { st = parseBridgeResult(bridge.nativeTunnelStatus()); } catch (_) { st = null; }
      if (st && st.state === 'connected' && st.connected && st.authOk) return st;
      if (st && st.state === 'auth_failed') {
        const err = new Error(st.error || 'PIN 不正确');
        err.authFailed = true;
        err.status = Number(st.status) || 401;
        err.remaining = Number(st.remaining) || 0;
        err.retry_after = Number(st.retryAfter || st.retry_after) || 0;
        err.nativeState = st;
        throw err;
      }
      if (st && (st.state === 'failed' || st.state === 'closed')) {
        const err = new Error(st.error || '原生 UDP 隧道连接失败');
        err.nativeFailed = true;
        err.nativeState = st;
        const status = Number(st.status) || 0;
        if (st.codeInvalid || status === 404) {
          err.status = 404;
          err.codeInvalid = true;
        } else if (status === 429) {
          err.status = 429;
          err.retryable = true;
        }
        throw err;
      }
      await sleep(110);
    }
    const err = new Error('原生 UDP 隧道连接超时');
    err.nativeTimeout = true;
    err.network = true;
    throw err;
  }

  function parseBridgeResult(raw) {
    if (raw && typeof raw === 'object') return raw;
    const text = String(raw == null ? '' : raw);
    if (!text) return { ok: false, error: '原生桥接无返回' };
    try { return JSON.parse(text); } catch (_) {
      return { ok: text === 'ok' || text === 'true', raw: text };
    }
  }

  function bridgeEnsureOk(raw, fallback) {
    const data = parseBridgeResult(raw);
    if (!data.ok) throw new Error(data.error || fallback || '原生保存失败');
    return data;
  }

  function sanitizeDownloadName(raw) {
    let name = String(raw == null ? '' : raw).replace(/\\/g, '/');
    name = name.split('/').pop() || '';
    name = name.replace(/[<>:"|?*\u0000-\u001f]/g, '_').replace(/^\.+/, '').trim();
    if (!name) name = 'photo-sorter-' + Date.now();
    if (name.length > 120) {
      const dot = name.lastIndexOf('.');
      const base = dot > 0 ? name.slice(0, dot) : name;
      let ext = dot > 0 ? name.slice(dot) : '';
      if (ext.length > 40) ext = ext.slice(0, 40);   // 超长扩展名也要限长，确保最终 ≤120
      name = base.slice(0, Math.max(1, 120 - ext.length)) + ext;
      if (name.length > 120) name = name.slice(0, 120);
    }
    return name;
  }

  const liveBlobUrls = new Set();

  function createTrackedBlobUrl(blob) {
    const url = URL.createObjectURL(blob);
    liveBlobUrls.add(url);
    return url;
  }

  function revokeTrackedBlobUrl(url) {
    if (!url) return;
    liveBlobUrls.delete(url);
    try { URL.revokeObjectURL(url); } catch (_) {}
  }

  function revokeAllBlobUrls() {
    for (const url of Array.from(liveBlobUrls)) {
      liveBlobUrls.delete(url);
      try { URL.revokeObjectURL(url); } catch (_) {}
    }
  }

  function guessMimeFromName(name, mediaType) {
    const ext = (String(name || '').match(/\.([a-z0-9]+)$/i) || [])[1] || '';
    const low = ext.toLowerCase();
    const map = {
      jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png', webp: 'image/webp',
      gif: 'image/gif', bmp: 'image/bmp', mp4: 'video/mp4', m4v: 'video/x-m4v',
      webm: 'video/webm', mov: 'video/quicktime', mkv: 'video/x-matroska',
      avi: 'video/x-msvideo',
    };
    if (map[low]) return map[low];
    return mediaType === 'video' ? 'video/mp4' : 'application/octet-stream';
  }

  function triggerBrowserDownload(blob, filename) {
    const url = createTrackedBlobUrl(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    a.style.display = 'none';
    (document.body || document.documentElement).appendChild(a);
    try { a.click(); } catch (_) {}
    setTimeout(() => {
      try { a.remove(); } catch (_) {}
      revokeTrackedBlobUrl(url);
    }, 4000);
  }

  function jsonResponse(obj, status) {
    const code = (status >= 200 && status <= 599) ? status : 200;
    return new Response(JSON.stringify(obj), {
      status: code,
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
    });
  }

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
    if (text.split(':').length === 2 && /^\d+$/.test(text.split(':')[1])) {
      return text.split(':')[0];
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

  async function probeDirectUrl(url, timeoutMs = 1500) {
    const base = String(url || '').trim().replace(/\/+$/, '');
    if (!base) return false;
    const controller = new AbortController();
    const timer = setTimeout(() => { try { controller.abort(); } catch (_) {} }, timeoutMs);
    try {
      await nativeFetch(`${base}/api/health`, {
        method: 'GET', mode: 'no-cors', cache: 'no-store',
        credentials: 'omit', signal: controller.signal,
      });
      return true;
    } catch (_) {
      return false;
    } finally {
      clearTimeout(timer);
    }
  }

  async function probeDirectCandidates(candidates, timeoutMs = 1200) {
    // 并发探测（短超时）全部候选，再按优先级取第一个可达：不会卡在某个假地址/黑洞地址上
    const ranked = rankCandidates(candidates);
    if (!ranked.length) return '';
    const urls = ranked.map((entry) => candidateUrl(entry));
    if (urls.length === 1) return (await probeDirectUrl(urls[0], timeoutMs)) ? urls[0] : '';
    const flags = await Promise.all(urls.map((url) => probeDirectUrl(url, timeoutMs)));
    for (let i = 0; i < urls.length; i += 1) {
      if (flags[i]) return urls[i];
    }
    return '';
  }

  // --------------------------------------------------------------- 只读 UI 模式
  function injectReadonlyStyle() {
    if (document.getElementById('p2p-readonly-style')) return;
    const css = `
      .p2p-readonly-badge{position:fixed;top:8px;left:50%;transform:translateX(-50%);z-index:100000;
        background:var(--glass-bg,rgba(255,255,255,.68));
        color:var(--ink,#1c1c1e);padding:6px 14px;border-radius:999px;
        border:1px solid var(--glass-border-color,rgba(255,255,255,.55));
        -webkit-backdrop-filter:var(--glass-blur,blur(20px) saturate(170%));
        backdrop-filter:var(--glass-blur,blur(20px) saturate(170%));
        font:600 13px/1.2 -apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Segoe UI","Microsoft YaHei",sans-serif;
        box-shadow:var(--glass-shadow,0 12px 32px rgba(0,0,0,.12)),var(--glass-highlight,inset 0 1px 0 rgba(255,255,255,.6));
        pointer-events:none;white-space:nowrap;letter-spacing:.2px}
      html.ps-readonly:not(.mobile-ui) .actions-pill,
      html.ps-readonly:not(.mobile-ui) #btn-feed, html.ps-readonly:not(.mobile-ui) #btn-refresh,
      html.ps-readonly:not(.mobile-ui) #hero-pick, html.ps-readonly:not(.mobile-ui) #hero-feed,
      html.ps-readonly:not(.mobile-ui) #hero-start-classify, html.ps-readonly:not(.mobile-ui) #hero-manual,
      html.ps-readonly:not(.mobile-ui) #btn-start-classify, html.ps-readonly:not(.mobile-ui) #btn-add-category,
      html.ps-readonly:not(.mobile-ui) #btn-multiselect, html.ps-readonly:not(.mobile-ui) #btn-select-all,
      html.ps-readonly:not(.mobile-ui) #btn-delete-selected, html.ps-readonly:not(.mobile-ui) #btn-classify-selected,
      html.ps-readonly:not(.mobile-ui) #btn-favorite-selected, html.ps-readonly:not(.mobile-ui) #btn-settings,
      html.ps-readonly:not(.mobile-ui) #btn-hotkey-settings, html.ps-readonly:not(.mobile-ui) #btn-add-subalbum,
      html.ps-readonly:not(.mobile-ui) #btn-browse-sort, html.ps-readonly:not(.mobile-ui) #btn-unclassified-sort,
      html.ps-readonly:not(.mobile-ui) #btn-favorites-sort,
      html.ps-readonly:not(.mobile-ui) #preview-sort, html.ps-readonly:not(.mobile-ui) #preview-classify,
      html.ps-readonly:not(.mobile-ui) #preview-favorite, html.ps-readonly:not(.mobile-ui) #preview-delete,
      html.ps-readonly:not(.mobile-ui) .preview-actions, html.ps-readonly:not(.mobile-ui) #view-sort,
      html.ps-readonly:not(.mobile-ui) #view-trash,
      html.ps-readonly:not(.mobile-ui) .cat-card[data-kind="add"], html.ps-readonly:not(.mobile-ui) .cat-card[data-kind="trash"],
      html.ps-readonly:not(.mobile-ui) #photo-ctx-menu, html.ps-readonly:not(.mobile-ui) #ctx-menu,
      html.ps-readonly:not(.mobile-ui) #sub-ctx-menu, html.ps-readonly:not(.mobile-ui) #feed-modal,
      html.ps-readonly:not(.mobile-ui) #hotkey-modal, html.ps-readonly:not(.mobile-ui) #hotkey-bind-modal, html.ps-readonly:not(.mobile-ui) #prompt-modal,
      html.ps-readonly:not(.mobile-ui) #choice-modal, html.ps-readonly:not(.mobile-ui) #classify-modal,
      html.ps-readonly:not(.mobile-ui) #trash-retention, html.ps-readonly:not(.mobile-ui) #trash-restore,
      html.ps-readonly:not(.mobile-ui) #trash-empty-btn,
      html.ps-readonly:not(.mobile-ui) #mobile-action-bar button[data-action="classify"],
      html.ps-readonly:not(.mobile-ui) #mobile-action-bar button[data-action="favorite"],
      html.ps-readonly:not(.mobile-ui) #mobile-action-bar button[data-action="undo"] { display:none !important; }
    `;
    const style = document.createElement('style');
    style.id = 'p2p-readonly-style';
    style.textContent = css;
    (document.head || document.documentElement).appendChild(style);
  }

  function directKindOf(inst) {
    const url = inst && inst.directUrl ? String(inst.directUrl) : '';
    try {
      const host = String(new URL(url).hostname || '').replace(/^\[|\]$/g, '');
      if (host.includes(':')) return 'ipv6';
      return 'lan';
    } catch (_) { return 'lan'; }
  }

  function connectionInfo() {
    const inst = current;
    const kind = directKindOf(inst);
    const directText = kind === 'ipv6' ? 'IPv6 直连' : '局域网直连';
    if (!inst) return { state: 'connecting', kind, mode: 'bad', text: '● 连接中' };
    if (inst.connected && inst.mode === 'direct') {
      if (inst.authOk) return { state: 'direct', kind, mode: 'ok', text: directText };
      return { state: 'auth_needed', kind, mode: 'bad', text: '需要 PIN 解锁' };
    }
    if (inst.connected && inst.mode === 'native') {
      if (inst.authOk) return { state: 'native', kind: 'native', mode: 'ok', text: '⚡ 原生加密直连' };
      return { state: 'auth_needed', kind: 'native', mode: 'bad', text: '需要 PIN 解锁' };
    }
    if (inst.connected && inst.mode === 'relay') {
      if (inst.authOk) return { state: 'p2p', kind: 'p2p', mode: 'ok', text: '中转加速' };
      return { state: 'auth_needed', kind: 'p2p', mode: 'bad', text: '需要 PIN 解锁' };
    }
    if (inst.connected && inst.mode === 'p2p') {
      if (inst.authOk) return { state: 'p2p', kind: 'p2p', mode: 'ok', text: 'P2P 直连' };
      return { state: 'auth_needed', kind: 'p2p', mode: 'bad', text: '需要 PIN 解锁' };
    }
    if (inst.failedReason === 'pair_code') {
      return { state: 'failed', kind, mode: 'bad', text: '配对码失效，请重新输入' };
    }
    if (inst._reconnecting) return { state: 'reconnecting', kind, mode: 'bad', text: '网络切换，正在重新连接…' };
    if (inst.retrying) return { state: 'retrying', kind, mode: 'bad', text: '网络不通，正在重试…' };
    if (inst.connectFailed) return { state: 'failed', kind, mode: 'bad', text: '连接失败：' + (inst.lastError || '请稍后重试') };
    return { state: 'connecting', kind, mode: 'bad', text: '● 连接中' };
  }

  function dispatchConnectionEvent() {
    try {
      window.dispatchEvent(new CustomEvent('ps-connection-state', { detail: connectionInfo() }));
    } catch (_) {}
  }

  function badgeTextFor(mode, status) {
    if (status === 'connecting') return '🔄 正在连接…';
    if (status === 'reconnecting') return '🔄 网络切换，正在重新连接…';
    if (status === 'retrying') return '🔄 网络不通，正在重试…';
    if (status === 'auth_needed') {
      if (mode === 'native') return '⚡ 原生加密直连 · 需要 PIN';
      return mode === 'direct' ? '📶 直连 · 需要 PIN' : '🔒 P2P 安全直连 · 需要 PIN';
    }
    if (status === 'failed') return '⚠️ 连接失败';
    if (mode === 'native') return '⚡ 原生加密直连 · 浏览/下载/删除';
    if (mode === 'direct') {
      return directKindOf(current) === 'ipv6'
        ? '📶 IPv6 直连 · 浏览/下载/删除'
        : '📶 局域网直连 · 浏览/下载/删除';
    }
    return '🔒 P2P 安全直连 · 浏览/下载/删除';
  }

  function isMobileDocument() {
    try {
      if (document.documentElement.classList.contains('mobile-ui')) return true;
      if (document.body && document.body.classList.contains('mobile-ui')) return true;
      return !!(window.matchMedia && window.matchMedia('(max-width: 767px)').matches);
    } catch (_) { return false; }
  }

  function setBadgeState(mode, status) {
    const el = ensureBadge();
    if (!el) return;
    el.textContent = badgeTextFor(mode, status || 'ready');
    const titlePrefix = mode === 'direct' ? '直连：'
      : (mode === 'native' ? '原生加密直连（AES-256-GCM 端到端加密）：' : 'P2P 安全直连：');
    el.title = titlePrefix
      + '手机端已鉴权白名单：可浏览、下载原图/视频、分类/批量分类、收藏（复制到收藏夹）、移入回收站、撤回、新建分类与快捷按钮绑定；清空回收站/重命名/投喂/设置保存需在电脑端操作';
  }

  function ensureBadge() {
    if (!document.body) return null;
    if (isMobileDocument()) {
      // 手机端不再创建/显示常驻连接浮条：连接状态收进顶栏状态胶囊与连接 sheet
      const existing = document.getElementById('p2p-readonly-badge');
      if (existing) existing.style.display = 'none';
      return null;
    }
    let el = document.getElementById('p2p-readonly-badge');
    if (!el) {
      el = document.createElement('div');
      el.id = 'p2p-readonly-badge';
      el.className = 'p2p-readonly-badge';
      el.setAttribute('role', 'status');
      el.setAttribute('aria-live', 'polite');
      document.body.appendChild(el);
    }
    if (!el.textContent) el.textContent = badgeTextFor(readonlyKind === 'p2p' ? 'p2p' : 'direct', 'ready');
    el.title = '安全直连：手机端已鉴权白名单可浏览、下载原图/视频、分类/批量分类、收藏（复制到收藏夹）、移入回收站、撤回、新建分类与快捷按钮绑定；清空回收站/重命名/投喂/设置保存需在电脑端操作';
    return el;
  }

  function installReadonlyGuards() {
    if (guardsInstalled) return;
    guardsInstalled = true;
    window.addEventListener('contextmenu', (e) => {
      if (!readonly || isMobileWhitelistContext()) return;
      e.preventDefault();
      e.stopImmediatePropagation();
    }, true);
    // 只读模式禁止把文件拖进页面触发投喂上传
    window.addEventListener('dragover', (e) => {
      if (!readonly || isMobileWhitelistContext()) return;
      e.preventDefault();
      e.stopImmediatePropagation();
    }, true);
    window.addEventListener('drop', (e) => {
      if (!readonly || isMobileWhitelistContext()) return;
      e.preventDefault();
      e.stopImmediatePropagation();
    }, true);
    window.addEventListener('keydown', (e) => {
      if (!readonly || isMobileWhitelistContext()) return;
      const target = e.target;
      const tag = (target && target.tagName) || '';
      if (['INPUT', 'TEXTAREA', 'SELECT'].includes(tag) || (target && target.isContentEditable)) return;
      const k = e.key;
      const blocked = k === 'Delete' || k === 'Backspace' || k === 'f' || k === 'F' || /^[0-9]$/.test(k);
      if (blocked && !e.ctrlKey && !e.altKey && !e.metaKey) {
        e.preventDefault();
        e.stopImmediatePropagation();
      }
    }, true);
    const writeSelector = [
      '#btn-feed', '#btn-start-classify', '#btn-add-category',
      '#btn-classify-selected', '#btn-favorite-selected', '#btn-settings', '#btn-hotkey-settings',
      '#btn-refresh', '#btn-add-subalbum', '#btn-browse-sort', '#btn-unclassified-sort',
      '#btn-favorites-sort', '#preview-classify', '#preview-favorite', '#preview-delete',
      '#preview-sort', '#btn-sort-favorite', '.cat-card[data-kind="add"]',
      '.cat-card[data-kind="trash"]', '#trash-restore', '#trash-empty-btn',
    ].join(',');
    window.addEventListener('click', (e) => {
      if (!readonly || isMobileWhitelistContext()) return;
      if (e.target instanceof Element && e.target.closest(writeSelector)) {
        e.preventDefault();
        e.stopImmediatePropagation();
      }
    }, true);
  }

  function enterReadonlyMode(kind) {
    readonly = true;
    readonlyKind = kind === 'p2p' ? 'p2p' : 'direct';
    injectReadonlyStyle();
    const apply = () => {
      document.documentElement.classList.add('ps-readonly');
      if (document.body) document.body.classList.add('ps-readonly');
      ensureBadge();
    };
    if (document.body) apply();
    else document.addEventListener('DOMContentLoaded', apply, { once: true });
    installReadonlyGuards();
  }

  // --------------------------------------------------------------- DataChannel 分片响应
  class P2PClientInstance {
    constructor(opts = {}) {
      this.bridgeUrl = normalizeBridge(opts.bridgeUrl || query.get('bridge') || '');
      this.code = normalizePairCode(opts.code || query.get('code') || '');
      this.clientId = String(opts.clientId || '').trim() || ('c-' + randomHex(8));
      this.forceP2P = opts.forceP2P === true;
      this.allowDirect = opts.allowDirect !== false;
      this.pin = opts.pin === undefined ? undefined : String(opts.pin);
      this.options = opts;
      this.mode = '';
      this.pc = null;
      this.dc = null;
      this.connected = false;
      this.authOk = false;
      this.authError = null;
      this.resolved = null;
      this.iceServers = [];
      this.candidates = [];
      this.directUrl = '';
      this.directBase = '';
      this.directOrigin = '';
      this.directToken = '';
      this.directInPlace = false;
      this.nativeProxyBase = '';
      this.nativeProxyPort = 0;
      this.nativeProxyToken = '';
      this.nativeInfo = null;
      this._nativeAttempted = false;
      this._nativeLastError = '';
      this._nativeTimeoutMs = 14000;
      this._startupResolved = false;
      this._startupWaiters = [];
      this._closed = false;
      this._openWaiters = [];
      this._pending = new Map();
      this._authWaiters = new Map();
      this._rid = Math.floor(Math.random() * 100000) + 1;
      this._signalCursor = 0;
      this._pollTimer = null;
      this._pollBusy = false;
      this._stopPollingAfter = 0;
      this._remoteDescSet = false;
      this._iceQueue = [];
      this._connectPromise = null;
      this._connectResult = null;
      this._reconnecting = null;
      this._initialPin = '';
      this._authGate = null;
      this._authOutcome = null;
      this.stats = { requests: 0, chunks: 0, bytesReceived: 0, bytesSent: 0, cancels: 0 };
      this.onStateChange = typeof opts.onStateChange === 'function' ? opts.onStateChange : null;
      this.lastError = '';
      this.retrying = false;
      this.failedReason = '';
      this.connectFailed = false;
      this.autoReconnect = opts.autoReconnect === true;
      // 发送优先级调度：high(点击查看的原图/海报) > normal(视口内缩略图等) > low
      // 普通/低优先级最多同时占 LOW_INFLIGHT 个槽位，任何时刻 high 都能插队（有连接就不要发之外的「先发谁」）
      this.MAX_INFLIGHT = 6;
      this.LOW_INFLIGHT = 2;
      this._sendQueue = [];
      this._sendSeq = 0;
      this._inflight = 0;
      this._inflightLowRids = new Set();   // 在途的普通/低优先级请求，供「点击查看」到来时让路（cancel 掉重发）
    }

    _notifyState(extra) {
      const ev = extra || {};
      if (ev.type === 'retrying') this.retrying = true;
      else if (ev.type === 'connecting' || ev.type === 'direct' || ev.type === 'open'
               || ev.type === 'connected') this.retrying = false;
      if (ev.type === 'failed') this.connectFailed = true;
      else if (ev.type === 'connected' || ev.type === 'direct' || ev.type === 'connecting') {
        this.connectFailed = false;
      }
      if (this.onStateChange) {
        try { this.onStateChange(Object.assign({ client: this }, ev)); } catch (_) {}
      }
      if (this === current) dispatchConnectionEvent();
    }

    _allocRid() {
      this._rid = (this._rid + 1) >>> 0;
      if (this._rid === 0) this._rid = 1;
      return this._rid;
    }

    _resolveStartup() {
      if (this._startupResolved) return;
      this._startupResolved = true;
      const waiters = this._startupWaiters.splice(0);
      for (const waiter of waiters) {
        try { clearTimeout(waiter.timer); } catch (_) {}
        waiter.resolve(this);
      }
    }

    _waitStartup(timeoutMs = 30000) {
      if (this._startupResolved) return Promise.resolve(this);
      return new Promise((resolve, reject) => {
        const waiter = { resolve, reject, timer: null };
        waiter.timer = setTimeout(() => {
          const idx = this._startupWaiters.indexOf(waiter);
          if (idx >= 0) this._startupWaiters.splice(idx, 1);
          reject(new Error('p2p_startup_timeout'));
        }, Math.max(1000, timeoutMs));
        this._startupWaiters.push(waiter);
      });
    }

    waitOpen(timeoutMs = 30000) {
      if (this.mode === 'direct') return this._waitStartup(timeoutMs).then(() => this);
      if (this.mode === 'native' && this.connected) return Promise.resolve(this);
      if (!this._startupResolved && this._connectPromise) {
        return this._waitStartup(timeoutMs).then(() => {
          if (this.mode === 'direct') return this;
          if (this.mode === 'native' && this.connected) return this;
          return this.waitOpen(timeoutMs);
        });
      }
      if (this.connected && this.dc && this.dc.readyState === 'open') return Promise.resolve(this);
      if (this._closed) return Promise.reject(new Error('p2p_closed'));
      return new Promise((resolve, reject) => {
        const waiter = { resolve, reject, timer: null };
        waiter.timer = setTimeout(() => {
          const idx = this._openWaiters.indexOf(waiter);
          if (idx >= 0) this._openWaiters.splice(idx, 1);
          reject(new Error('p2p_connect_timeout'));
        }, Math.max(1000, timeoutMs));
        this._openWaiters.push(waiter);
      });
    }

    _resolveOpen() {
      const waiters = this._openWaiters.splice(0);
      for (const waiter of waiters) {
        clearTimeout(waiter.timer);
        waiter.resolve(this);
      }
    }

    _rejectOpen(err) {
      const waiters = this._openWaiters.splice(0);
      for (const waiter of waiters) {
        clearTimeout(waiter.timer);
        waiter.reject(err);
      }
    }

    _handleClosed(reason) {
      if (this._closed) return;
      this._closed = true;
      this.connected = false;
      this.lastError = reason || 'p2p_closed';
      this._stopPolling();
      if (this.mode === 'native') {
        try {
          const nb = nativeTunnelBridge();
          if (nb && typeof nb.nativeTunnelClose === 'function') nb.nativeTunnelClose();
        } catch (_) {}
      }
      try { this._teardownPool(); } catch (_) {}
      try {
        if (this.pc && this.pc.signalingState !== 'closed') this.pc.close();
      } catch (_) {}
      revokeAllBlobUrls();
      const err = new Error(this.lastError);
      this._rejectOpen(err);
      for (const [rid, entry] of Array.from(this._pending.entries())) {
        this._pending.delete(rid);
        if (entry.onAbort && entry.signal) {
          try { entry.signal.removeEventListener('abort', entry.onAbort); } catch (_) {}
        }
        entry.reject(err);
      }
      for (const [aid, waiter] of Array.from(this._authWaiters.entries())) {
        this._authWaiters.delete(aid);
        try { waiter.resolve({ ok: false, status: 503, error: 'P2P 通道已断开', remaining: 0 }); } catch (_) {}
      }
      this._notifyState({ type: 'closed', reason: this.lastError });
      // P2P 通道意外断开（网络切换/对端关闭）：自动重新走一遍选路重连，不再靠调用方触发
      if (this.autoReconnect && !this._reconnecting && reason !== 'client_closed') {
        setTimeout(() => {
          if (!this._closed || this._reconnecting) return;
          try { this.reconnect(); } catch (_) {}
        }, 400);
      }
    }

    async resolveBridge() {
      if (!this.bridgeUrl) throw new Error('缺少桥接服务地址');
      if (!this.code) throw new Error('缺少配对码');
      let res;
      let timedOut = false;
      try {
        // 给 resolve 加 12s 超时：WebView 网络偶发挂起时不能永远卡在「正在连接电脑…」
        const ctrl = new AbortController();
        const timer = setTimeout(() => { timedOut = true; try { ctrl.abort(); } catch (_) {} }, 12000);
        try {
          res = await bridgeFetch(
            this.bridgeUrl,
            `/bridge/resolve?code=${encodeURIComponent(this.code)}`,
            { cache: 'no-store', credentials: 'omit', signal: ctrl.signal });
        } finally {
          clearTimeout(timer);
        }
      } catch (err) {
        const e = new Error('连不上搭桥服务（网络不通）');
        e.network = true;
        e.cause = err;
        e.timeout = timedOut;
        throw e;
      }
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (!res.ok || !data || data.ok === false) {
        const status = Number(res.status) || 0;
        const msg = status === 404 ? '配对码不存在或已过期'
          : (status === 429 ? '查询过于频繁，请稍后再试'
            : ((data && data.error) || `桥接服务返回 HTTP ${res.status}`));
        const err = new Error(msg);
        err.status = status;
        if (status === 404) err.codeInvalid = true;      // 配对码失效 / 房间不存在：提示重新输入
        else if (status === 429 || status >= 500) err.retryable = true;
        throw err;
      }
      this.resolved = data;
      this._bridgeTimeouts = 0;
      this.iceServers = Array.isArray(data.ice_servers) ? data.ice_servers : [];
      this.candidates = Array.isArray(data.candidates) ? data.candidates : [];
      return data;
    }

    async _postSignal(payload) {
      try {
        const ctrl = new AbortController();
        const timer = setTimeout(() => { try { ctrl.abort(); } catch (_) {} }, 6000);
        let res;
        try {
          res = await bridgeFetch(this.bridgeUrl, '/bridge/signal', {
            method: 'POST',
            cache: 'no-store',
            credentials: 'omit',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              code: this.code,
              from: 'client',
              to: 'host',
              client_id: this.clientId,
              payload,
            }),
            signal: ctrl.signal,
          });
        } finally {
          clearTimeout(timer);
        }
        if (!res.ok) {
          let data = null;
          try { data = await res.json(); } catch (_) { data = null; }
          this.lastError = (data && data.error) || ('信令发送失败 HTTP ' + res.status);
        }
      } catch (err) {
        this.lastError = '信令发送失败：' + (err && err.message ? err.message : err);
      }
    }

    /** 清掉本 client 信箱里 <= upTo 的已读信令，防止桥接信令队列堆满（满了之后新 offer/ICE 全 429）。 */
    _ackSignals(upTo) {
      const id = Number(upTo) || 0;
      if (id <= 0 || !this.bridgeUrl || !this.code || !this.clientId) return;
      try {
        bridgeFetch(this.bridgeUrl, '/bridge/signal/ack', {
          method: 'POST',
          cache: 'no-store',
          credentials: 'omit',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: this.code, role: 'client', client_id: this.clientId, up_to: id }),
        }).catch(() => {});
      } catch (_) {}
    }

    async _pollOnce() {
      if (this._pollBusy || this._closed) return;
      this._pollBusy = true;
      const ctrl = new AbortController();
      this._pollAbort = ctrl;
      // 5s 强制超时：蜂窝网络瞬断时 WebView 的 fetch 可能挂死占住每源 6 条连接，导致后面 resolve/signal 全部排队卡死
      const timer = setTimeout(() => { try { ctrl.abort(); } catch (_) {} }, 5000);
      try {
        const url = `/bridge/signal?code=${encodeURIComponent(this.code)}` +
          `&role=client&client_id=${encodeURIComponent(this.clientId)}&after=${this._signalCursor}`;
        const res = await bridgeFetch(this.bridgeUrl, url, { cache: 'no-store', credentials: 'omit', signal: ctrl.signal });
        let data = null;
        try { data = await res.json(); } catch (_) { data = null; }
        if (!res.ok || !data || !data.ok) return;
        const messages = Array.isArray(data.messages) ? data.messages : [];
        for (const msg of messages) {
          try { await this._handleSignal(msg); } catch (_) {}
        }
        const latest = Number(data.latest_id) || 0;
        if (latest > this._signalCursor) this._signalCursor = latest;
        // 消费后 ack 清掉 client 信箱里已处理的信令（answer/ICE）：原来不 ack，宿主发来的信令在桥接
        // 房间信号队列里堆到 100 条就「信令队列已满」，新连接/聚合通道打洞全被 429 挡死
        if (messages.length > 0 && this._signalCursor > 0) this._ackSignals(this._signalCursor);
        if (this.connected) {
          if (!this._stopPollingAfter) this._stopPollingAfter = Date.now() + 8000;
          if (Date.now() > this._stopPollingAfter) this._stopPolling();
        }
      } catch (_) { /* 网络抖动：下一轮重试 */ }
      finally {
        clearTimeout(timer);
        if (this._pollAbort === ctrl) this._pollAbort = null;
        this._pollBusy = false;
      }
    }

    _startPolling() {
      if (this._pollTimer) return;
      const interval = isBeaconBridgeUrl(this.bridgeUrl) ? 650 : 250;
      this._pollTimer = setInterval(() => { this._pollOnce(); }, interval);
      this._pollOnce();
    }

    _stopPolling() {
      if (this._pollTimer) {
        clearInterval(this._pollTimer);
        this._pollTimer = null;
      }
      if (this._pollAbort) {
        try { this._pollAbort.abort(); } catch (_) {}
        this._pollAbort = null;
      }
    }

    async _handleSignal(msg) {
      if (!msg || typeof msg !== 'object') return;
      const payload = msg.payload;
      if (!payload || typeof payload !== 'object') return;
      const type = String(payload.type || '').toLowerCase();
      if (type === 'answer' && payload.sdp && this.pc) {
        if (this.pc.signalingState === 'have-local-offer') {
          await this.pc.setRemoteDescription({ type: 'answer', sdp: String(payload.sdp) });
          this._remoteDescSet = true;
          for (const ice of this._iceQueue.splice(0)) {
            try { await this.pc.addIceCandidate(ice); } catch (_) {}
          }
        }
        return;
      }
      if (type === 'ice' && payload.candidate && this.pc) {
        if (this._remoteDescSet) {
          try { await this.pc.addIceCandidate(payload.candidate); } catch (_) {}
        } else {
          if (this._iceQueue.length < 128) this._iceQueue.push(payload.candidate);
        }
      }
    }

    async _syncSignalCursorToLatest() {
      // 同一 client_id 重连时先跳过房间里历史 Answer/ICE，避免把旧 SDP 套到新连接上
      const ctrl = new AbortController();
      const timer = setTimeout(() => { try { ctrl.abort(); } catch (_) {} }, 5000);
      try {
        const url = `/bridge/signal?code=${encodeURIComponent(this.code)}` +
          `&role=client&client_id=${encodeURIComponent(this.clientId)}&after=999999999`;
        const res = await bridgeFetch(this.bridgeUrl, url, { cache: 'no-store', credentials: 'omit', signal: ctrl.signal });
        let data = null;
        try { data = await res.json(); } catch (_) { data = null; }
        if (res.ok && data && data.ok) {
          this._signalCursor = Math.max(this._signalCursor, Number(data.latest_id) || 0);
          if (this._signalCursor > 0) this._ackSignals(this._signalCursor);
        }
      } catch (_) { /* 忽略：下面轮询仍会正常工作 */ }
      finally { clearTimeout(timer); }
    }

    // --------------------------------------------------------------- [已停用] 数据中转通道
    // 按用户要求 bridge 只做地址交换/信令、不中转数据：以下 relay 相关代码不在任何连接路径上被调用（仅存档）。
    _makeRelayDc() {
      const queue = [];
      let pumping = false;
      const dc = {
        __relay: true,
        readyState: 'open',
        binaryType: 'arraybuffer',
        bufferedAmountLowThreshold: 0,
        __buffered: 0,
        get bufferedAmount() { return dc.__buffered || 0; },
        addEventListener() {},
        removeEventListener() {},
        dispatchEvent() { return true; },
        send: (data) => {
          if (dc.readyState !== 'open') throw new Error('channel_closed');
          let item;
          if (typeof data === 'string') {
            item = { kind: 'txt', data, size: data.length };
          } else {
            const u8 = data instanceof ArrayBuffer ? new Uint8Array(data)
              : new Uint8Array(data.buffer || data, data.byteOffset || 0, data.byteLength || 0);
            item = { kind: 'bin', data: bytesToBase64(u8), size: u8.length };
          }
          queue.push(item);
          dc.__buffered += item.size;
          pumpRelay();
        },
        close: () => {
          if (dc.readyState === 'closed') return;
          dc.readyState = 'closed';
          queue.length = 0;
          dc.__buffered = 0;
          // 与真实 DataChannel 一致：onclose 异步派发，避免同步回调里重入
          setTimeout(() => { try { if (typeof dc.onclose === 'function') dc.onclose({}); } catch (_) {} }, 0);
        },
        __deliver: (kind, data) => {
          if (dc.readyState !== 'open') return;
          let payload;
          if (kind === 'bin') {
            const bin = atob(String(data || ''));
            const u8 = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i += 1) u8[i] = bin.charCodeAt(i);
            payload = u8.buffer;
          } else {
            payload = String(data == null ? '' : data);
          }
          try { if (typeof dc.onmessage === 'function') dc.onmessage({ data: payload }); } catch (_) {}
        },
      };
      const pumpRelay = async () => {
        if (pumping) return;
        pumping = true;
        try {
          while (queue.length && dc.readyState === 'open') {
            const item = queue[0];
            const res = await nativeFetch(`${this.bridgeUrl}/bridge/relay/send`, {
              method: 'POST', cache: 'no-store', credentials: 'omit',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                code: this.code, role: 'client', client_id: this.clientId,
                kind: item.kind, data: item.data,
              }),
            });
            let j = null;
            try { j = await res.json(); } catch (_) { j = null; }
            if (!res.ok || !j || !j.ok) throw new Error('relay_send_' + res.status);
            queue.shift();
            dc.__buffered = Math.max(0, dc.__buffered - item.size);
            this.stats.bytesSent += item.size;
          }
        } catch (_) {
          try { dc.close(); } catch (_) {}
        } finally {
          pumping = false;
        }
        if (queue.length && dc.readyState === 'open') setTimeout(pumpRelay, 150);
      };
      return dc;
    }

    async _tryRelay() {
      if (this._relayUnsupported) return false;
      let probeRes = null;
      try {
        const ctrl = new AbortController();
        const timer = setTimeout(() => { try { ctrl.abort(); } catch (_) {} }, 8000);
        try {
          probeRes = await nativeFetch(
            `${this.bridgeUrl}/bridge/relay/recv?code=${encodeURIComponent(this.code)}&role=client&client_id=${encodeURIComponent(this.clientId)}&after=0&wait=0`,
            { cache: 'no-store', credentials: 'omit', signal: ctrl.signal });
        } finally {
          clearTimeout(timer);
        }
      } catch (_) { return false; }
      let probe = null;
      try { probe = await probeRes.json(); } catch (_) { probe = null; }
      if (probeRes.status === 404) {
        // 区分「旧版 bridge 没这个接口」(未知接口 → 永久回退 P2P) 与「房间不在了」(配对码错误 → 交给上层重试)
        if (probe && String(probe.error || '').includes('未知接口')) {
          this._relayUnsupported = true;
          return false;
        }
        const e = new Error((probe && probe.error) || '中转配对码不可用');
        e.network = true;
        throw e;
      }
      if (!probeRes.ok || !probe || !probe.ok) return false;
      const dc = this._makeRelayDc();
      const dcRef = dc;
      this.mode = 'relay';
      this.pc = null;
      this.dc = dc;
      this._relayStop = false;
      this._relayCursor = Number(probe.cursor) || 0;
      this._relayPending = new Map();       // 宿主并发 POST 可能乱序到达：按 seq 重排后再交付
      this._relayNextSeq = null;            // 收到宿主第一条消息（hello）时以其 seq 作为基准
      this._lastRelayRx = Date.now();
      this._lastRelayPing = Date.now();
      this._notifyState({ type: 'relay', transport: 'relay' });
      dc.onopen = () => {
        if (this.dc !== dcRef) return;
        this.connected = true;
        this._notifyState({ type: 'open' });
        if (this._initialPin) {
          const outcome = this.authenticate(this._initialPin).then((result) => {
            if (result.ok) return result;
            const err = new Error(result.error || 'PIN 不正确');
            err.authFailed = true;
            err.status = result.status;
            err.remaining = result.remaining;
            err.retry_after = result.retry_after;
            this.authError = err;
            this._notifyState({ type: 'auth_failed', error: err });
            throw err;
          });
          this._authOutcome = outcome;
          this._authGate = outcome.then(() => null, () => null);
        } else {
          this._authGate = Promise.resolve(null);
        }
        this._resolveOpen();
      };
      dc.onclose = () => {
        if (this.dc === dcRef && this.connected) this._handleClosed('channel_closed');
      };
      dc.onmessage = (ev) => { if (this.dc === dcRef) this._onMessage(ev.data); };
      // 让宿主把本会话 host→client 的 seq 归零（重连后序号基准重新对齐），再开始收消息
      try { dc.send(JSON.stringify({ t: 'relay_reset' })); } catch (_) {}
      this._relayLoop(dcRef).catch(() => {});
      dc.onopen();
      return true;
    }

    async _relayLoop(dcRef) {
      let failures = 0;
      while (!this._relayStop && this.dc === dcRef && dcRef.readyState === 'open') {
        let res = null;
        try {
          res = await nativeFetch(
            `${this.bridgeUrl}/bridge/relay/recv?code=${encodeURIComponent(this.code)}&role=client&client_id=${encodeURIComponent(this.clientId)}&after=${this._relayCursor}&wait=12`,
            { cache: 'no-store', credentials: 'omit' });
        } catch (_) {
          failures += 1;
          if (failures >= 4) { try { dcRef.close(); } catch (_) {} return; }
          await sleep(400 * failures);
          continue;
        }
        if (res.status === 404) {
          // 房间没了（bridge 重启/过期）：宿主页会自动催重新登记；这里断开让客户端走一次自动重连
          // （connect() 的 resolve 有 3 次重试宽限，重连后序号/会话全部对齐）
          try { dcRef.close(); } catch (_) {}
          return;
        }
        if (!res.ok) {
          failures += 1;
          if (failures >= 4) { try { dcRef.close(); } catch (_) {} return; }
          await sleep(400 * failures);
          continue;
        }
        let data = null;
        try { data = await res.json(); } catch (_) { data = null; }
        if (!data || !data.ok) { await sleep(300); continue; }
        failures = 0;
        const messages = Array.isArray(data.messages) ? data.messages : [];
        if (messages.length) this._lastRelayRx = Date.now();
        for (const msg of messages) {
          if (!msg) continue;
          if (Number(msg.id) > this._relayCursor) this._relayCursor = Number(msg.id);
          if (msg.from !== 'host') continue;
          if (typeof msg.seq === 'number') {
            if (this._relayNextSeq === null) {
              this._relayNextSeq = msg.seq;      // 以宿主本会话第一条（hello）的 seq 为基准
            }
            this._relayPending.set(msg.seq, msg);
            while (this._relayPending.has(this._relayNextSeq)) {
              const m = this._relayPending.get(this._relayNextSeq);
              this._relayPending.delete(this._relayNextSeq);
              this._relayNextSeq += 1;
              dcRef.__deliver(m.kind, m.data);
            }
          } else {
            dcRef.__deliver(msg.kind, msg.data);
          }
        }
        const cur = Number(data.cursor) || 0;
        if (cur > this._relayCursor) this._relayCursor = cur;
        // 保活：空闲 9s 发一次 ping（宿主回 pong），30s 没收到任何帧就认为中转断了自己重连
        if (Date.now() - this._lastRelayRx > 30000) { try { dcRef.close(); } catch (_) {} return; }
        if (Date.now() - this._lastRelayPing > 9000) {
          this._lastRelayPing = Date.now();
          try { dcRef.send(JSON.stringify({ t: 'ping', id: 'r' + Date.now() })); } catch (_) {}
        }
        if (!messages.length) await sleep(25);
      }
    }

    _stopRelay() {
      this._relayStop = true;
      if (this.dc && this.dc.__relay) { try { this.dc.close(); } catch (_) {} }
    }

    // ---- ICE 候选工具：区分 IPv4/IPv6（学 Peergine：先 IPv4 UDP 打洞，失败再放开 IPv6 直连） ----
    static candidateIsIpv6(str) {
      const m = /candidate:\S+ \d+ \w+ \d+ (\S+)/.exec(String(str || ''));
      return !!(m && m[1].includes(':'));
    }

    static stripIpv6Candidates(sdp) {
      return String(sdp || '').split('\r\n').filter((line) => {
        if (!line.startsWith('a=candidate:')) return true;
        return !P2PClientInstance.candidateIsIpv6(line.slice(2));
      }).join('\r\n');
    }

    // --------------------------------------------------------------- 多连接并行聚合
    // 蜂窝 UDP 直连单流被 ~16KB 突发窗口卡在 ~0.5MB/s；主连接连上后再开 N 条独立 WebRTC 连接
    // （各自独立 SCTP/端口/会话），请求按负载分流、缩略图批次拆开到各通道同时下载 → 总吞吐 ≈ 单流 × 通道数。
    _teardownPool() {
      const extras = this._poolExtras || [];
      this._poolExtras = [];
      this._poolReady = [];
      this._poolStarting = false;
      for (const inst of extras) {
        try { inst.autoReconnect = false; } catch (_) {}
        try { inst.close(); } catch (_) {}
      }
    }

    _startPoolOnce() {
      if (this._noPool || this !== current || this.mode !== 'p2p') return;
      if (this._poolStarting || (this._poolExtras && this._poolExtras.length)) return;
      const extraCount = (typeof P2PClientInstance.POOL_EXTRA === 'number') ? P2PClientInstance.POOL_EXTRA : 2;
      if (extraCount <= 0) return;
      if (!this._poolWrapped) {
        this._poolWrapped = true;
        const origRaw = this.rawRequest.bind(this);
        this._origRawRequest = origRaw;
        this.rawRequest = (path, opts) => {
          const ready = (this._poolReady || []).filter((x) => x.connected && x.dc && x.dc.readyState === 'open');
          if (this.mode !== 'p2p' || !ready.length || String(path).indexOf('/api/p2p/') === 0) {
            return origRaw(path, opts);
          }
          let best = this;
          let bestLoad = this._pending.size + this._sendQueue.length;
          for (const ch of ready) {
            const load = ch._pending.size + ch._sendQueue.length;
            if (load < bestLoad) { bestLoad = load; best = ch; }
          }
          if (best === this) return origRaw(path, opts);
          return best.rawRequest(path, opts);
        };
      }
      this._poolStarting = true;
      const base = String(this.clientId || '').slice(0, 56);
      const extras = [];
      for (let i = 0; i < extraCount; i += 1) {
        const inst = new P2PClientInstance({
          bridgeUrl: this.bridgeUrl,
          code: this.code,
          clientId: `${base}m${i + 2}`,
        });
        inst._noPool = true;
        inst._natAttempt = 1;          // 下一轮直接 all（跳过 IPv4 打洞，加速加通道）
        extras.push(inst);
      }
      this._poolExtras = extras;
      this._poolReady = [];
      const pin = this._initialPin || this.pin || loadStoredPin(this.bridgeUrl, this.code);
      Promise.all(extras.map(async (inst) => {
        try {
          await inst.connect({ pin: pin ? String(pin) : undefined, allowDirect: false, retryNetwork: true });
        } catch (_) {}
      })).then(() => {
        if (this._poolExtras !== extras) return;
        this._poolReady = extras.filter((x) => x.connected && x.mode === 'p2p' && x.authOk);
        this._notifyState({ type: 'pool', ready: this._poolReady.length });
      }).catch(() => {}).finally(() => { this._poolStarting = false; });
    }

    async _startRTC() {
      await this._syncSignalCursorToLatest();
      if (!this.pc) {
        this.pc = new RTCPeerConnection({
          iceServers: Array.isArray(this.iceServers) ? this.iceServers : [],
        });
      }
      this.dc = this.pc.createDataChannel('photosorter', { ordered: true });
      this.dc.binaryType = 'arraybuffer';
      const pcRef = this.pc;        // 本轮连接的实例引用：老 pc/dc 的迟到事件不得影响新连接
      const dcRef = this.dc;
      this.pc.onicecandidate = (ev) => {
        if (!ev || !ev.candidate) return;
        if (this.pc !== pcRef) return;
        // IPv4 打洞优先模式（ice_policy=ipv4）：IPv6 候选不发给对端（否则 ICE 会优先选慢的 IPv6 host 直连）
        if (this._icePolicy === 'ipv4' && P2PClientInstance.candidateIsIpv6(ev.candidate.candidate)) return;
        this._postSignal({ type: 'ice', candidate: ev.candidate.toJSON() });
      };
      this.pc.onconnectionstatechange = () => {
        const st = pcRef.connectionState;
        // 「有连接就不要发」：只有 ICE 明确 failed/closed 才按断线处理；
        // disconnected 只是瞬态（WebView 切前后台/短暂丢包都会出现），不据此重连，等它自己恢复或后续 failed/dc close。
        if (st === 'failed' || st === 'closed') {
          if (this.pc !== pcRef) return;
          if (this.connected) { this._handleClosed('connection_' + st); return; }
          if (st === 'failed') {
            // 首次打洞失败：别干等 waitOpen 25s，立刻结束这一轮让 connect() 重试循环马上重来
            const err = new Error('ICE 连接失败（P2P 打洞不通）');
            err.network = true;
            this._rejectOpen(err);
          }
        }
      };
      this.dc.onopen = () => {
        if (this.dc !== dcRef) return;
        this.connected = true;
        this._notifyState({ type: 'open' });
        if (this._initialPin) {
          const outcome = this.authenticate(this._initialPin).then((result) => {
            if (result.ok) return result;
            const err = new Error(result.error || 'PIN 不正确');
            err.authFailed = true;
            err.status = result.status;
            err.remaining = result.remaining;
            err.retry_after = result.retry_after;
            this.authError = err;
            this._notifyState({ type: 'auth_failed', error: err });
            throw err;
          });
          this._authOutcome = outcome;
          // gate 永远在首次 PIN 尝试结束后才放行请求（失败也放行，让宿主返回 401 触发解锁弹层）
          this._authGate = outcome.then(() => null, () => null);
        } else {
          this._authGate = Promise.resolve(null);
        }
        this._resolveOpen();
      };
      this.dc.onclose = () => {
        if (this.dc === dcRef && this.connected) this._handleClosed('channel_closed');
      };
      this.dc.onerror = () => { /* onclose 会跟着触发 */ };
      this.dc.onmessage = (ev) => { if (this.dc === dcRef) this._onMessage(ev.data); };
      const offer = await this.pc.createOffer();
      await this.pc.setLocalDescription(offer);
      let offerSdp = this.pc.localDescription ? this.pc.localDescription.sdp : offer.sdp;
      if (this._icePolicy === 'ipv4') {
        offerSdp = P2PClientInstance.stripIpv6Candidates(offerSdp);
      }
      await this._postSignal({
        type: 'offer',
        sdp: offerSdp,
        ice_policy: this._icePolicy || 'all',
      });
      this._startPolling();
    }

    async connect(opts = {}) {
      if (this._connectPromise) return this._connectPromise;
      if (opts.pin !== undefined) this.pin = String(opts.pin);
      const retryNetwork = opts.retryNetwork === true;
      this._connectPromise = (async () => {
        let attempt = 0;
        for (;;) {
          try {
            const result = await this._connectOnce(opts);
            this._codeMiss = 0;
            this._natAttempt = 0;        // 连接成功后重置：下次断线重连仍先尝试 IPv4 打洞
            return result;
          } catch (err) {
            if (err && err.status === 404) err.codeInvalid = true;
            // WebView 网络栈挂死自愈：resolve 连续 2 次都是 12s 超时（手机 shell 网络其实正常）→ 让原生重启 App
            if (err && err.timeout) {
              this._bridgeTimeouts = (this._bridgeTimeouts || 0) + 1;
              if (this._bridgeTimeouts >= 2 && !this._restarting) {
                try {
                  const ab = window.PhotoSorterAndroid;
                  if (ab && typeof ab.restartApp === 'function') {
                    this._restarting = true;
                    ab.restartApp();
                    return new Promise(() => {});   // 等 App 重启，不再往下重试
                  }
                } catch (_) {}
              }
            } else if (err && !err.codeInvalid) {
              this._bridgeTimeouts = 0;
            }
            // bridge 重启/重新登记有短暂窗口：404 不立刻判「配对码失效」清掉凭据，重试 ~6s 仍 404 才认
            if (err && err.codeInvalid && !this._closed) {
              this._codeMiss = (this._codeMiss || 0) + 1;
              if (this._codeMiss <= 3) {
                this._notifyState({ type: 'retrying', attempt: this._codeMiss,
                  error: err && err.message ? err.message : String(err) });
                await sleep(2000);
                if (this._closed) throw err;
                continue;
              }
            }
            // 无 HTTP 状态码且非 PIN 校验失败的错误（P2P 建连超时/信令失败/WebRTC 异常）也按可重试处理
            const retryable = !!(err && (err.network || err.retryable
              || (!err.status && !err.authFailed)));
            if (!retryNetwork || !retryable || this._closed) throw err;
            attempt += 1;
            const delay = Math.min(15000, 1200 * Math.min(attempt, 10));
            this._notifyState({
              type: 'retrying', attempt,
              error: err && err.message ? err.message : String(err),
            });
            await sleep(delay);
            if (this._closed) throw err;
            this._resetForRetry();
          }
        }
      })();
      this._connectPromise.catch(() => {});
      return this._connectPromise;
    }

    async reconnect() {
      // 连接中断后重新走一遍完整选路（resolve → 并发探测 LAN/IPv6 → 不行就 P2P/TURN），沿用已记住的 PIN
      if (this._reconnecting) return this._reconnecting;
      // 有连接就不要发：P2P 通道还开着就别重连（避免瞬态误判把好连接拆掉）
      if (this.connected && this.mode === 'p2p'
          && this.dc && this.dc.readyState === 'open') return true;
      this._reconnecting = (async () => {
        try {
          this._stopPolling();
          this._stopRelay();
          try { this._teardownPool(); } catch (_) {}
          try { if (this.dc && this.dc.readyState !== 'closed') this.dc.close(); } catch (_) {}
          try { if (this.pc && this.pc.signalingState !== 'closed') this.pc.close(); } catch (_) {}
          this.pc = null;
          this.dc = null;
          this.connected = false;
          this.authOk = false;
          this._closed = false;
          this._connectPromise = null;
          this._connectResult = null;
          this._remoteDescSet = false;
          this._iceQueue = [];
          this._signalCursor = 0;
          this._pollBusy = false;
          this._stopPollingAfter = 0;
          this._startupResolved = false;
          this._startupWaiters = [];
          this.mode = '';
          this.directUrl = '';
          this.directBase = '';
          this.directOrigin = '';
          this.directToken = '';
          this.nativeProxyBase = '';
          this.nativeProxyPort = 0;
          this.nativeProxyToken = '';
          this.nativeInfo = null;
          this._nativeAttempted = false;
          this._nativeLastError = '';
          try {
            const nb = nativeTunnelBridge();
            if (nb && typeof nb.nativeTunnelClose === 'function') nb.nativeTunnelClose();
          } catch (_) {}
          this.authError = null;
          this._authGate = null;
          this._authOutcome = null;
          this._sendQueue = [];
          this._inflight = 0;
          this._inflightLowRids.clear();
          const pin = this._initialPin || this.pin || loadStoredPin(this.bridgeUrl, this.code);
          this._notifyState({ type: 'reconnecting' });
          await this.connect({ pin: pin ? String(pin) : undefined, retryNetwork: true });
          return true;
        } catch (err) {
          this.lastError = err && err.message ? err.message : String(err);
          if (err && (err.codeInvalid || err.status === 404)) {
            this.failedReason = 'pair_code';
            try { handleInvalidPairCode(this); } catch (_) {}
          }
          this._notifyState({ type: 'failed', error: err });
          return false;
        } finally {
          this._reconnecting = null;
        }
      })();
      return this._reconnecting;
    }

    _resetForRetry() {
      // 重试前复位半截连接状态，避免把上一次失败的 RTCPeerConnection/游标带进下一轮
      this._stopPolling();
      try { if (this.dc && this.dc.readyState !== 'closed') this.dc.close(); } catch (_) {}
      try { if (this.pc && this.pc.signalingState !== 'closed') this.pc.close(); } catch (_) {}
      this.pc = null;
      this.dc = null;
      this.connected = false;
      this.authOk = false;
      this._remoteDescSet = false;
      this._iceQueue = [];
      this._signalCursor = 0;
      this._pollBusy = false;
      this._stopPollingAfter = 0;
      this._connectResult = null;
      this.mode = '';
      this.directUrl = '';
      this.directBase = '';
      this.directOrigin = '';
      this.directToken = '';
      this.nativeProxyBase = '';
      this.nativeProxyPort = 0;
      this.nativeProxyToken = '';
      this.nativeInfo = null;
      this._nativeAttempted = false;
      this._nativeLastError = '';
      this.authError = null;
      this.authOk = false;
      this._sendQueue = [];
      this._inflight = 0;
      this._inflightLowRids.clear();
    }

    async _connectOnce(opts = {}) {
      this._notifyState({ type: 'connecting' });
      let data;
      try {
        data = await this.resolveBridge();
      } catch (err) {
        this._resolveStartup();
        throw err;
      }
      let pinToUse = opts.pin !== undefined ? opts.pin : this.pin;
      if (pinToUse === undefined || pinToUse === null || String(pinToUse) === '') {
        pinToUse = loadStoredPin(this.bridgeUrl, this.code);
      }
      this._initialPin = (pinToUse === undefined || pinToUse === null || String(pinToUse) === '')
        ? '' : String(pinToUse);
      if (!this.forceP2P && this.allowDirect && opts.allowDirect !== false) {
        const directUrl = await probeDirectCandidates(this.candidates, 1200);
        if (directUrl) {
          this.mode = 'direct';
          this.directUrl = directUrl;
          this.directBase = String(directUrl).replace(/\/+$/, '');
          try { this.directOrigin = new URL(directUrl).origin; } catch (_) { this.directOrigin = directUrl; }
          this.directInPlace = this.directOrigin !== location.origin;
          this.connected = true;
          this._notifyState({ type: 'direct', url: directUrl });
          if (this._initialPin) {
            const result = await this.authenticateDirect(this._initialPin);
            if (!result.ok) {
              const err = new Error(result.error || 'PIN 不正确');
              err.authFailed = true;
              err.status = result.status;
              err.remaining = result.remaining;
              err.retry_after = result.retry_after;
              this.authError = err;
              this._notifyState({ type: 'auth_failed', mode: 'direct', error: err });
              this._resolveStartup();
              throw err;
            }
          }
          this._resolveStartup();
          this._connectResult = { mode: 'direct', url: directUrl, inPlace: this.directInPlace,
            candidates: this.candidates, client: this, authOk: this.authOk, data };
          this._notifyState({ type: 'connected', mode: 'direct', authOk: this.authOk });
          return this._connectResult;
        }
      }
      this._resolveStartup();
      // 第 2 级：Android 原生加密 UDP 隧道（ECDH P-256 + HKDF-SHA256 + AES-256-GCM；
      // 打通后直接走 App 内 127.0.0.1 本地回环代理，不走 Edge WebRTC / DataChannel）。
      if (nativeTunnelBridge()) {
        const nativeResult = await this._tryNativeTunnel();
        if (nativeResult) return nativeResult;
      }
      // 第 3 级：原 WebRTC P2P / TURN 兜底（原生 UDP 超时/打洞失败时自动落回这里）。
      // 地址交换直连：局域网 IPv4 → 全局 IPv6（上面 probeDirectCandidates）→ WebRTC P2P（搭桥只交换
      // 地址与信令，不中转任何数据）。
      // NAT 穿透顺序（学 Peergine/公开方案）：第 1 轮只带 IPv4 候选走 STUN 反射地址 UDP 打洞；
      // 打洞失败下一轮放开全部候选（含 IPv6 host 直连）；成功后重置计数，下次重连仍从 IPv4 打洞开始。
      this._natAttempt = (this._natAttempt || 0) + 1;
      this._icePolicy = (this._natAttempt % 2 === 1) ? 'ipv4' : 'all';
      this.mode = 'p2p';
      // 注意：聚合通道必须等主连接连上后再建（并行起 3 路 offer/ICE 会把桥接信令队列挤爆导致主连接超时）
      await this._startRTC();
      // IPv4 打洞轮只等 5s（对称 CGNAT 打不通就尽快让下一轮「放开全部候选」接手，别干等 25s）
      const openTimeout = this._icePolicy === 'ipv4' ? 5000 : (opts.timeoutMs || 25000);
      try {
        await this.waitOpen(openTimeout);
      } catch (err) {
        const e = new Error(err && err.message ? err.message : 'p2p_connect_timeout');
        e.network = true;             // P2P 建连超时：让 connect() 的 retryNetwork 循环自动重试
        throw e;
      }
      if (this._authOutcome) {
        try { await this._authOutcome; } catch (err) { throw err; }
      }
      this._connectResult = { mode: 'p2p', client: this, authOk: this.authOk, data };
      this._notifyState({ type: 'connected', mode: 'p2p', authOk: this.authOk });
      this._startPoolOnce();
      return this._connectResult;
    }

    // --------------------------------------------------------------- 第 2 级：原生加密 UDP 隧道
    async _tryNativeTunnel() {
      const bridge = nativeTunnelBridge();
      if (!bridge) return null;
      if (!this.bridgeUrl || !this.code) return null;
      const pin = this._initialPin || this.pin || loadStoredPin(this.bridgeUrl, this.code) || '';
      this._nativeAttempted = true;
      this._notifyState({ type: 'native_connecting' });
      let outcome = null;
      try {
        const started = parseBridgeResult(bridge.nativeTunnelConnect(
          this.bridgeUrl, this.code, String(pin || ''), this.clientId));
        if (!started || !started.ok) {
          throw new Error((started && started.error) || '无法启动原生 UDP 隧道');
        }
        outcome = await waitNativeTunnelReady(bridge, this._nativeTimeoutMs || 14000);
      } catch (err) {
        if (err && err.authFailed) {
          this.mode = 'native';
          this.connected = true;
          this.authOk = false;
          this.authError = err;
          this._notifyState({ type: 'auth_failed', mode: 'native', error: err });
          // 关键：放行正在排队 waitOpen 的 /api/state 等请求，让其走到 _nativeRequest 拿到
          // 401 auth_required，mobile.js fetch 包装据此立刻弹出 PIN 解锁层。
          this._resolveOpen();
          throw err;
        }
        if (err && (err.codeInvalid || err.status === 404)) {
          const e = new Error(err.message || '配对码不存在或已过期');
          e.status = 404;
          e.codeInvalid = true;
          throw e;
        }
        // 原生 UDP 超时/打洞失败（如双随机严格对称 NAT 无 IPv6）：优雅回落第 3 级 WebRTC/TURN
        this._nativeLastError = err && err.message ? err.message : String(err);
        try {
          if (typeof bridge.nativeTunnelClose === 'function') bridge.nativeTunnelClose();
        } catch (_) {}
        this._notifyState({ type: 'native_fallback', error: this._nativeLastError });
        return null;
      }
      const port = Number(outcome.proxyPort) || 0;
      const proxyUrl = outcome.proxyUrl || (port ? ('http://127.0.0.1:' + port) : '');
      if (!proxyUrl) {
        this._nativeLastError = '原生代理端口无效';
        try {
          if (typeof bridge.nativeTunnelClose === 'function') bridge.nativeTunnelClose();
        } catch (_) {}
        this._notifyState({ type: 'native_fallback', error: this._nativeLastError });
        return null;
      }
      this.mode = 'native';
      this.nativeProxyBase = String(proxyUrl).replace(/\/+$/, '');
      this.nativeProxyPort = port;
      this.nativeProxyToken = String(outcome.proxyToken || '');
      this.nativeInfo = outcome;
      this.connected = true;
      this.authOk = true;
      this.authError = null;
      this.failedReason = '';
      if (pin) { try { storePin(this.bridgeUrl, this.code, String(pin)); } catch (_) {} }
      this._resolveOpen();
      this._notifyState({ type: 'connected', mode: 'native', authOk: true });
      return { mode: 'native', url: this.nativeProxyBase, inPlace: false, client: this, authOk: true };
    }

    async _authenticateNative(pin) {
      const text = String(pin == null ? '' : pin).replace(/\D/g, '').slice(0, 6);
      const bridge = nativeTunnelBridge();
      if (!bridge) {
        return { ok: false, status: 503, error: '原生 UDP 隧道不可用', remaining: 0 };
      }
      try {
        const started = parseBridgeResult(bridge.nativeTunnelConnect(
          this.bridgeUrl, this.code, text, this.clientId));
        if (!started || !started.ok) {
          throw new Error((started && started.error) || '无法启动原生 UDP 隧道');
        }
        const st = await waitNativeTunnelReady(bridge, this._nativeTimeoutMs || 14000);
        const port = Number(st.proxyPort) || 0;
        const proxyUrl = st.proxyUrl || (port ? ('http://127.0.0.1:' + port) : '');
        if (!proxyUrl) throw new Error('原生代理端口无效');
        this.mode = 'native';
        this.nativeProxyBase = String(proxyUrl).replace(/\/+$/, '');
        this.nativeProxyPort = port;
        this.nativeProxyToken = String(st.proxyToken || '');
        this.nativeInfo = st;
        this.connected = true;
        this.authOk = true;
        this.authError = null;
        this.failedReason = '';
        this._initialPin = text;
        try { storePin(this.bridgeUrl, this.code, text); } catch (_) {}
        this._resolveOpen();
        this._notifyState({ type: 'auth_ok', mode: 'native' });
        return { ok: true, status: 200, error: '', remaining: 0, retry_after: 0,
          token: 'native-session' };
      } catch (err) {
        if (err && err.authFailed) {
          this.mode = 'native';
          this.connected = true;
          this.authOk = false;
          this.authError = err;
          this._notifyState({ type: 'auth_failed', mode: 'native', error: err });
          this._resolveOpen();
          return {
            ok: false,
            status: Number(err.status) || 401,
            error: err.message || 'PIN 不正确',
            remaining: Number(err.remaining) || 0,
            retry_after: Number(err.retry_after) || 0,
          };
        }
        return {
          ok: false, status: 503,
          error: (err && err.message) || '原生 UDP 隧道连接失败', remaining: 0,
        };
      }
    }

    async _nativeNeedsReconnect(res) {
      if (!res) return false;
      if (res.status === 504 || res.status === 503) return true;
      if (res.status !== 502) return false;
      let data = null;
      try { data = JSON.parse(await res.clone().text()); } catch (_) { data = null; }
      const err = String((data && data.error) || '');
      // 502 可能是宿主上游可达性错误（upstream_unreachable），只有本机代理的隧道错误才重连
      if (!err) return true;
      return err === 'tunnel_error' || err === 'tunnel_timeout'
        || err === 'native_tunnel_not_connected';
    }

    async _nativeRequest(path, opts = {}, methodArg) {
      const method = String(methodArg || opts.method || 'GET').toUpperCase();
      const textPath = String(path || '');
      const pathOnly = textPath.split('?')[0];
      const allowedRead = (method === 'GET' || method === 'HEAD')
        && DIRECT_READONLY_PATHS.has(pathOnly);
      const allowedWrite = method === 'POST' && DIRECT_ALLOWED_WRITES.has(pathOnly);
      if (!allowedRead && !allowedWrite) {
        return jsonResponse({
          ok: false, error: READONLY_MODE,
          message: '原生加密直连浏览模式：只允许浏览/下载与安全移入回收站',
        }, 403);
      }
      if (!this.authOk) {
        return jsonResponse({
          ok: false, error: 'auth_required', auth_required: true,
          message: '需要输入 6 位 PIN 解锁',
        }, 401);
      }
      if (!this.nativeProxyBase) throw new Error('原生代理地址未就绪');
      const headers = {};
      const copyHeader = (key, value) => {
        const low = String(key).toLowerCase();
        if (low === 'range') headers['Range'] = String(value);
        else if (low === 'content-type') headers['Content-Type'] = String(value);
        else if (low === 'x-photosorter') headers['X-PhotoSorter'] = String(value);
      };
      const rawHeaders = opts.headers;
      if (rawHeaders) {
        if (typeof Headers !== 'undefined' && rawHeaders instanceof Headers) {
          rawHeaders.forEach((value, key) => copyHeader(key, value));
        } else if (Array.isArray(rawHeaders)) {
          for (const pair of rawHeaders) if (pair) copyHeader(pair[0], pair[1]);
        } else if (typeof rawHeaders === 'object') {
          Object.keys(rawHeaders).forEach((key) => copyHeader(key, rawHeaders[key]));
        }
      }
      if (method === 'POST') {
        if (!headers['Content-Type']) headers['Content-Type'] = 'application/json';
      }
      if (this.nativeProxyToken) headers['X-PS-Proxy-Token'] = String(this.nativeProxyToken);
      const targetUrl = this.nativeProxyBase + (textPath.startsWith('/') ? textPath : ('/' + textPath));
      const fetchOpts = { method, headers, cache: 'no-store', credentials: 'omit' };
      if (opts.signal) fetchOpts.signal = opts.signal;
      if (opts.body !== undefined && opts.body !== null && method !== 'GET' && method !== 'HEAD') {
        if (typeof opts.body === 'string' || opts.body instanceof Uint8Array
            || opts.body instanceof ArrayBuffer) {
          fetchOpts.body = opts.body;
        } else {
          fetchOpts.body = String(opts.body);
        }
      }
      let res = null;
      try {
        res = await nativeFetch(targetUrl, fetchOpts);
      } catch (err) {
        if (err && err.name === 'AbortError') throw err;
        if (!opts._retriedAfterReconnect) {
          const ok = await this.reconnect();
          if (ok) return this.rawRequest(path, Object.assign({}, opts, { _retriedAfterReconnect: true }));
        }
        throw new Error('原生加密直连请求失败：' + (err && err.message ? err.message : err));
      }
      if (!opts._retriedAfterReconnect && await this._nativeNeedsReconnect(res)) {
        let reconnected = false;
        try { reconnected = await this.reconnect(); } catch (_) { reconnected = false; }
        if (reconnected) {
          return this.rawRequest(path, Object.assign({}, opts, { _retriedAfterReconnect: true }));
        }
      }
      this.stats.requests += 1;
      if (opts.streaming) {
        const metaHeaders = {};
        try { res.headers.forEach((value, key) => { metaHeaders[key] = value; }); } catch (_) {}
        if (!res.ok) {
          let bodyText = '';
          try { bodyText = await res.text(); } catch (_) {}
          return { status: res.status, headers: metaHeaders, received: 0, bodyText, streamed: true };
        }
        const reader = res.body ? res.body.getReader() : null;
        let received = 0;
        if (reader) {
          try {
            for (;;) {
              const { done, value } = await reader.read();
              if (done) break;
              if (value && value.length) {
                received += value.length;
                this.stats.bytesReceived += value.length;
                if (opts.onChunk) opts.onChunk(value, received);
              }
            }
          } finally {
            try { reader.releaseLock(); } catch (_) {}
          }
        }
        return { status: res.status, headers: metaHeaders, received, streamed: true };
      }
      const clen = Number(res.headers.get('content-length') || 0);
      if (clen > 0) this.stats.bytesReceived += clen;
      return res;
    }

    async authenticateDirect(pin) {
      if (!this.directBase) {
        return { ok: false, status: 503, error: '直连地址未就绪', remaining: 0 };
      }
      let res = null;
      try {
        res = await nativeFetch(`${this.directBase}/api/lan/auth`, {
          method: 'POST',
          cache: 'no-store',
          credentials: 'omit',
          headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
          body: JSON.stringify({ pin: String(pin == null ? '' : pin) }),
        });
      } catch (err) {
        this.authOk = false;
        this.directToken = '';
        return { ok: false, status: 503,
          error: '直连鉴权失败：' + (err && err.message ? err.message : err), remaining: 0 };
      }
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (res.ok && data && data.ok && data.token) {
        this.directToken = String(data.token);
        this.authOk = true;
        this.authError = null;
        storePin(this.bridgeUrl, this.code, String(pin == null ? '' : pin));
        this._notifyState({ type: 'auth_ok', mode: 'direct' });
        return { ok: true, status: 200, error: '', remaining: 0, retry_after: 0,
          token: this.directToken };
      }
      this.authOk = false;
      this.directToken = '';
      const status = Number(res.status) || 401;
      const msg = (data && data.error) || ('PIN 校验失败（HTTP ' + status + '）');
      const err = new Error(msg);
      err.status = status;
      err.remaining = Number(data && data.remaining) || 0;
      this.authError = err;
      this._notifyState({ type: 'auth_failed', mode: 'direct', error: err });
      return {
        ok: false, status, error: msg,
        remaining: Number(data && data.remaining) || 0,
        retry_after: Number(data && data.retry_after) || 0,
      };
    }

    authenticate(pin) {
      if (this.mode === 'direct') return this.authenticateDirect(pin);
      if (this.mode === 'native') return this._authenticateNative(pin);
      return this._authenticateP2P(pin);
    }

    _authenticateP2P(pin) {
      return (async () => {
        if (!this.connected || !this.dc || this.dc.readyState !== 'open') {
          try { await this.waitOpen(15000); } catch (err) {
            return { ok: false, status: 503, error: 'P2P 通道未连接', remaining: 0 };
          }
        }
        const aid = 'a' + this._allocRid();
        return new Promise((resolve) => {
          const timer = setTimeout(() => {
            this._authWaiters.delete(aid);
            resolve({ ok: false, status: 408, error: 'PIN 校验超时', remaining: 0 });
          }, 8000);
          const finish = (msg) => {
            clearTimeout(timer);
            this._authWaiters.delete(aid);
            const ok = !!msg.ok;
            if (ok) {
              this.authOk = true;
              this.authError = null;
              storePin(this.bridgeUrl, this.code, String(pin == null ? '' : pin));
            } else {
              this.authOk = false;
              const err = new Error(msg.error || 'PIN 不正确');
              err.status = Number(msg.status) || 401;
              err.remaining = Number(msg.remaining) || 0;
              this.authError = err;
            }
            this._notifyState({ type: ok ? 'auth_ok' : 'auth_failed' });
            resolve({
              ok,
              status: Number(msg.status) || (ok ? 200 : 401),
              error: msg.error || '',
              remaining: Number(msg.remaining) || 0,
              retry_after: Number(msg.retry_after) || 0,
            });
          };
          this._authWaiters.set(aid, { resolve: finish });
          try {
            this.dc.send(JSON.stringify({
              t: 'auth', id: aid, pin: String(pin == null ? '' : pin),
            }));
          } catch (err) {
            clearTimeout(timer);
            this._authWaiters.delete(aid);
            resolve({ ok: false, status: 503, error: String(err && err.message || err), remaining: 0 });
          }
        });
      })();
    }

    _onMessage(data) {
      if (typeof data === 'string') {
        let msg = null;
        try { msg = JSON.parse(data); } catch (_) { return; }
        if (!msg || typeof msg !== 'object') return;
        const type = msg.t;
        if (type === 'auth_res') {
          const waiter = this._authWaiters.get(msg.id);
          if (waiter) waiter.resolve(msg);
          return;
        }
        if (type === 'hello') {
          // 宿主页重启后的新中转会话：已认证的客户端立即断开重连（用记住的 PIN 自动重认证）
          if (this.mode === 'relay' && this.connected && this.authOk && this.dc && this.dc.__relay) {
            try { this.dc.close(); } catch (_) {}
          }
          return;
        }
        if (type === 'pong') {
          this._lastRelayRx = Date.now();
          this._lastRelayPing = Date.now();
          return;
        }
        if (type === 'res') {
          const rid = Number(msg.id);
          const entry = this._pending.get(rid);
          if (!entry) return;
          entry.status = Number(msg.status) || 200;
          entry.headers = (msg.headers && typeof msg.headers === 'object') ? msg.headers : {};
          entry.started = true;
          return;
        }
        if (type === 'end') {
          const rid = Number(msg.id);
          const entry = this._pending.get(rid);
          if (!entry) return;
          this._pending.delete(rid);
          this._releaseSlot(rid);
          if (entry.streaming) {
            this._cleanupAbort(entry);
            const status = Number(entry.status) || 200;
            const headers = entry.headers || {};
            if (status >= 200 && status < 300) {
              entry.resolve({ status, headers, received: entry.received, streamed: true });
            } else {
              let text = '';
              try { text = new TextDecoder('utf-8').decode(new Blob(entry.chunks)); } catch (_) {}
              entry.resolve({ status, headers, received: entry.received, bodyText: text, streamed: true });
            }
            return;
          }
          entry.finish();
          return;
        }
        if (type === 'err') {
          const rid = Number(msg.id);
          const entry = this._pending.get(rid);
          if (!entry) return;
          this._pending.delete(rid);
          this._cleanupAbort(entry);
          this._releaseSlot(rid);
          const err = new Error(msg.error || 'P2P 请求失败');
          err.status = Number(msg.status) || 502;
          entry.reject(err);
        }
        return;
      }
      if (data instanceof ArrayBuffer) {
        if (data.byteLength < 4) return;
        const view = new DataView(data);
        const rid = view.getUint32(0, false);
        const entry = this._pending.get(rid);
        if (!entry) return;
        const chunk = new Uint8Array(data, 4);
        entry.received += chunk.length;
        this.stats.chunks += 1;
        this.stats.bytesReceived += chunk.length;
        const okStatus = entry.status >= 200 && entry.status < 300;
        if (entry.streaming && okStatus) {
          if (entry.onChunk) {
            try {
              entry.onChunk(chunk, entry.received);
            } catch (err) {
              this._pending.delete(rid);
              this._cleanupAbort(entry);
              this._sendCancel(rid);
              this._releaseSlot(rid);
              entry.reject(err);
              return;
            }
          }
          return;
        }
        entry.chunks.push(chunk);
        if (entry.onChunk) {
          try { entry.onChunk(chunk, entry.received); } catch (_) {}
        }
      }
    }

    _cleanupAbort(entry) {
      if (entry.onAbort && entry.signal) {
        try { entry.signal.removeEventListener('abort', entry.onAbort); } catch (_) {}
      }
      entry.onAbort = null;
    }

    _sendCancel(rid) {
      if (!this.dc || this.dc.readyState !== 'open') return;
      try {
        this.stats.cancels += 1;
        this.dc.send(JSON.stringify({ t: 'cancel', id: rid }));
      } catch (_) {}
    }

    _prioRank(priority) {
      if (priority === 'high' || priority === 0) return 0;
      if (priority === 'low' || priority === 2) return 2;
      return 1;
    }

    _enqueueSend(task) {
      // 点击查看（high）到来：让在途的普通/低优先级（批量缩略图等）立刻给快车道让路
      if (task.rank === 0) this._preemptLowForHigh();
      this._sendQueue.push(task);
      this._pumpSendQueue();
    }

    _preemptLowForHigh() {
      if (!this._inflightLowRids.size) return;
      const rids = Array.from(this._inflightLowRids);
      this._inflightLowRids.clear();
      for (const rid of rids) {
        const entry = this._pending.get(rid);
        if (!entry) continue;
        this._pending.delete(rid);
        this._cleanupAbort(entry);
        this._sendCancel(rid);
        if (this._inflight > 0) this._inflight -= 1;
        const err = new Error('preempted');
        err.preempted = true;
        try { entry.reject(err); } catch (_) {}
      }
    }

    _pumpSendQueue() {
      if (!this.dc || this.dc.readyState !== 'open') return;
      for (;;) {
        let best = -1;
        for (let i = 0; i < this._sendQueue.length; i += 1) {
          const t = this._sendQueue[i];
          if (t.cancelled) continue;
          if (best < 0) { best = i; continue; }
          const b = this._sendQueue[best];
          if (t.rank < b.rank || (t.rank === b.rank && t.seq < b.seq)) best = i;
        }
        if (best < 0) {
          this._sendQueue = this._sendQueue.filter((t) => !t.cancelled);
          return;
        }
        const next = this._sendQueue[best];
        const limit = next.rank === 0 ? this.MAX_INFLIGHT : this.LOW_INFLIGHT;
        if (this._inflight >= limit) return;
        this._sendQueue.splice(best, 1);
        if (next.cancelled) continue;
        this._inflight += 1;
        try {
          next.start();
        } catch (_) { /* start 内部已处理 promise；这里只保证槽位别泄漏 */ }
        if (next.failed) this._inflight = Math.max(0, this._inflight - 1);
      }
    }

    _releaseSlot(rid) {
      if (rid !== undefined) this._inflightLowRids.delete(rid);
      if (this._inflight > 0) this._inflight -= 1;
      this._pumpSendQueue();
    }

    rawRequest(path, opts = {}) {
      const method = String(opts.method || 'GET').toUpperCase();
      return (async () => {
        try {
          await this._waitStartup(opts.timeoutMs || 30000);
        } catch (_) { /* 超时也继续走原有通道错误提示 */ }
        if (this.mode === 'direct') {
          return this._directRequest(path, opts, method);
        }
        if (this.mode === 'native') {
          return this._nativeRequest(path, opts, method);
        }
        const cleanHeaders = {};
        let rawHeaders = opts.headers;
        if (rawHeaders) {
          if (typeof Headers !== 'undefined' && rawHeaders instanceof Headers) {
            rawHeaders.forEach((value, key) => {
              if (String(key).toLowerCase() === 'range') cleanHeaders.Range = String(value);
            });
          } else if (Array.isArray(rawHeaders)) {
            for (const pair of rawHeaders) {
              if (pair && String(pair[0]).toLowerCase() === 'range') cleanHeaders.Range = String(pair[1]);
            }
          } else if (typeof rawHeaders === 'object') {
            Object.keys(rawHeaders).forEach((key) => {
              if (String(key).toLowerCase() === 'range') cleanHeaders.Range = String(rawHeaders[key]);
            });
          }
        }
        let bodyB64 = '';
        if (opts.body !== undefined && opts.body !== null && method !== 'GET' && method !== 'HEAD') {
          if (typeof opts.body === 'string') bodyB64 = utf8ToBase64(opts.body);
          else if (opts.body instanceof Uint8Array || opts.body instanceof ArrayBuffer) {
            const u8 = opts.body instanceof Uint8Array ? opts.body : new Uint8Array(opts.body);
            bodyB64 = bytesToBase64(u8);
          } else {
            bodyB64 = utf8ToBase64(String(opts.body));
          }
        }
        const streaming = !!opts.streaming;
        try {
          await this.waitOpen(opts.timeoutMs || 30000);
          if (this._authGate) await this._authGate;
        } catch (err) {
          throw new Error('P2P 通道未连接：' + (err && err.message ? err.message : err));
        }
        if (this.mode === 'native') {
          return this._nativeRequest(path, opts, method);
        }
        return new Promise((resolve, reject) => {
          const rid = this._allocRid();
          // 单请求超时：链路抖动/通道假死时响应可能遥遥无期（SCTP 重传会一直挂着），
          // 没有超时就会永久占住 high/low 在途槽位，后面所有缩略图排队卡死（表现为一片图一直灰着）。
          // 超时后释放槽位并 reject（网络错误标记），媒体层会自动退避重试、批次会重发/换通道。
          const rankForTimeout = this._prioRank(opts.priority);
          const reqTimeoutMs = (opts.timeoutMs && opts.timeoutMs > 0)
            ? opts.timeoutMs
            : (streaming ? 0 : (rankForTimeout === 0 ? 30000 : 20000));
          const entry = {
            id: rid, status: 200, headers: {}, chunks: [], received: 0,
            started: false, resolve, reject, signal: opts.signal || null,
            streaming,
            onChunk: typeof opts.onChunk === 'function' ? opts.onChunk : null,
            onAbort: null,
            _sent: false, _task: null, _timer: null,
          };
          entry.finish = () => {
            if (entry._timer) { clearTimeout(entry._timer); entry._timer = null; }
            this._cleanupAbort(entry);
            const status = (entry.status >= 200 && entry.status <= 599) ? entry.status : 200;
            const headers = entry.headers || {};
            const ctype = headers['Content-Type'] || headers['content-type'] || 'application/octet-stream';
            const blob = new Blob(entry.chunks, { type: ctype });
            let response;
            try {
              response = new Response(blob, { status, headers });
            } catch (_) {
              response = new Response(blob, { status: 200, headers });
            }
            resolve(response);
          };
          this._pending.set(rid, entry);
          if (opts.signal) {
            const onAbort = () => {
              if (!this._pending.has(rid)) return;
              this._pending.delete(rid);
              if (entry._timer) { clearTimeout(entry._timer); entry._timer = null; }
              this._cleanupAbort(entry);
              if (entry._task) entry._task.cancelled = true;
              if (entry._sent) {
                this._sendCancel(rid);
                this._releaseSlot(rid);
              }
              try { reject(new DOMException('Aborted', 'AbortError')); } catch (_) {
                const err = new Error('Aborted'); err.name = 'AbortError'; reject(err);
              }
            };
            entry.onAbort = onAbort;
            if (opts.signal.aborted) {
              this._pending.delete(rid);
              this._cleanupAbort(entry);
              reject(new DOMException('Aborted', 'AbortError'));
              return;
            }
            opts.signal.addEventListener('abort', onAbort, { once: true });
          }
          if (!this.dc || this.dc.readyState !== 'open') {
            this._pending.delete(rid);
            this._cleanupAbort(entry);
            reject(new Error('p2p_channel_closed'));
            return;
          }
          const frame = {
            t: 'req', id: rid, method, path: String(path), headers: cleanHeaders,
          };
          if (bodyB64) frame.body_b64 = bodyB64;
          const rank = this._prioRank(opts.priority);
          const task = {
            rank, seq: this._sendSeq++, cancelled: false, failed: false,
            start: () => {
              if (task.cancelled) return;
              if (!this.dc || this.dc.readyState !== 'open') {
                task.failed = true;
                this._pending.delete(rid);
                this._cleanupAbort(entry);
                reject(new Error('p2p_channel_closed'));
                return;
              }
              entry._sent = true;
              this.dc.send(JSON.stringify(frame));
              if (rank > 0) this._inflightLowRids.add(rid);
              this.stats.requests += 1;
            },
          };
          entry._task = task;
          this._enqueueSend(task);
          if (reqTimeoutMs > 0) {
            entry._timer = setTimeout(() => {
              if (!this._pending.has(rid)) return;
              this._pending.delete(rid);
              this._cleanupAbort(entry);
              if (entry._task) entry._task.cancelled = true;
              if (entry._sent) { this._sendCancel(rid); this._releaseSlot(rid); }
              const terr = new Error('p2p_request_timeout');
              terr.timeout = true;
              terr.network = true;
              try { reject(terr); } catch (_) {}
            }, reqTimeoutMs);
          }
        });
      })();
    }

    async _directRequest(path, opts = {}, methodArg) {
      const method = String(methodArg || opts.method || 'GET').toUpperCase();
      const textPath = String(path || '');
      const pathOnly = textPath.split('?')[0];
      const allowedRead = (method === 'GET' || method === 'HEAD')
        && DIRECT_READONLY_PATHS.has(pathOnly);
      const allowedWrite = method === 'POST' && DIRECT_ALLOWED_WRITES.has(pathOnly);
      if (!allowedRead && !allowedWrite) {
        return jsonResponse({
          ok: false, error: READONLY_MODE,
          message: '直连浏览模式：只允许浏览/下载与安全移入回收站',
        }, 403);
      }
      if (!this.authOk || !this.directToken) {
        return jsonResponse({
          ok: false, error: 'auth_required', auth_required: true,
          message: '需要输入 6 位 PIN 解锁',
        }, 401);
      }
      if (!this.directBase) throw new Error('直连地址未就绪');
      const headers = {};
      const copyHeader = (key, value) => {
        const low = String(key).toLowerCase();
        if (low === 'range') headers['Range'] = String(value);
        else if (low === 'content-type') headers['Content-Type'] = String(value);
        else if (low === 'x-photosorter') headers['X-PhotoSorter'] = String(value);
      };
      const rawHeaders = opts.headers;
      if (rawHeaders) {
        if (typeof Headers !== 'undefined' && rawHeaders instanceof Headers) {
          rawHeaders.forEach((value, key) => copyHeader(key, value));
        } else if (Array.isArray(rawHeaders)) {
          for (const pair of rawHeaders) if (pair) copyHeader(pair[0], pair[1]);
        } else if (typeof rawHeaders === 'object') {
          Object.keys(rawHeaders).forEach((key) => copyHeader(key, rawHeaders[key]));
        }
      }
      headers['Authorization'] = 'Bearer ' + this.directToken;
      if (method === 'POST') {
        if (!headers['Content-Type']) headers['Content-Type'] = 'application/json';
        if (!headers['X-PhotoSorter']) headers['X-PhotoSorter'] = '1';
      }
      const fetchOpts = { method, headers, cache: 'no-store', credentials: 'omit' };
      if (opts.signal) fetchOpts.signal = opts.signal;
      if (opts.body !== undefined && opts.body !== null && method !== 'GET' && method !== 'HEAD') {
        if (typeof opts.body === 'string' || opts.body instanceof Uint8Array
            || opts.body instanceof ArrayBuffer) {
          fetchOpts.body = opts.body;
        } else {
          fetchOpts.body = String(opts.body);
        }
      }
      const targetUrl = this.directBase + (textPath.startsWith('/') ? textPath : ('/' + textPath));
      let res = null;
      try {
        res = await nativeFetch(targetUrl, fetchOpts);
      } catch (err) {
        if (err && err.name === 'AbortError') throw err;
        // 直连中途断了（典型：手机离开 Wi-Fi 切到 5G）：自动重新选路（LAN→IPv6→P2P）并重试本次请求一次
        if (!opts._retriedAfterReconnect) {
          const ok = await this.reconnect();
          if (ok) return this.rawRequest(path, Object.assign({}, opts, { _retriedAfterReconnect: true }));
        }
        throw new Error('直连请求失败：' + (err && err.message ? err.message : err));
      }
      this.stats.requests += 1;
      if (opts.streaming) {
        const metaHeaders = {};
        try { res.headers.forEach((value, key) => { metaHeaders[key] = value; }); } catch (_) {}
        if (!res.ok) {
          let bodyText = '';
          try { bodyText = await res.text(); } catch (_) {}
          return { status: res.status, headers: metaHeaders, received: 0, bodyText, streamed: true };
        }
        const reader = res.body ? res.body.getReader() : null;
        let received = 0;
        if (reader) {
          try {
            for (;;) {
              const { done, value } = await reader.read();
              if (done) break;
              if (value && value.length) {
                received += value.length;
                this.stats.bytesReceived += value.length;
                if (opts.onChunk) opts.onChunk(value, received);
              }
            }
          } finally {
            try { reader.releaseLock(); } catch (_) {}
          }
        }
        return { status: res.status, headers: metaHeaders, received, streamed: true };
      }
      const clen = Number(res.headers.get('content-length') || 0);
      if (clen > 0) this.stats.bytesReceived += clen;
      return res;
    }

    request(path, opts = {}) {
      return this.rawRequest(path, opts);
    }

    async downloadToDevice(path, filename, fallbackMime, opts = {}) {
      const safeName = sanitizeDownloadName(filename);
      const mime = fallbackMime || guessMimeFromName(safeName, opts.mediaType);
      const bridge = androidBridge();
      if (bridge) return this._downloadNative(bridge, path, safeName, mime, opts);
      const res = await this.rawRequest(path, { method: 'GET', signal: opts.signal });
      if (!res.ok) {
        let msg = '下载失败（HTTP ' + res.status + '）';
        try {
          const data = await res.clone().json();
          if (data && data.error) msg = '下载失败：' + data.error;
        } catch (_) {}
        throw new Error(msg);
      }
      const blob = await res.blob();
      triggerBrowserDownload(blob, safeName);
      return { ok: true, mode: 'browser', filename: safeName, size: blob.size };
    }

    async _downloadNative(bridge, path, filename, mime, opts = {}) {
      const begin = bridgeEnsureOk(bridge.beginSave(filename, mime), '无法创建下载文件');
      const token = begin.token;
      let finished = false;
      try {
        const result = await this.rawRequest(path, {
          method: 'GET', streaming: true, signal: opts.signal,
          onChunk: (chunk, received) => {
            const raw = bridge.appendSaveChunk(token, bytesToBase64(chunk));
            bridgeEnsureOk(raw, '写入下载分片失败');
            if (typeof opts.onProgress === 'function') {
              try { opts.onProgress(received); } catch (_) {}
            }
          },
        });
        if (!(result.status >= 200 && result.status < 300)) {
          let detail = '';
          try {
            const data = JSON.parse(result.bodyText || '{}');
            detail = data.error || '';
          } catch (_) {}
          throw new Error('下载失败（HTTP ' + result.status + '）' + (detail ? '：' + detail : ''));
        }
        const fin = bridgeEnsureOk(bridge.finishSave(token), '保存下载文件失败');
        finished = true;
        return {
          ok: true, mode: 'android', filename,
          savedPath: fin.path || fin.uri || ('Download/PhotoSorter/' + filename),
          uri: fin.uri || '', size: result.received || 0,
        };
      } catch (err) {
        if (!finished) {
          try { if (typeof bridge.cancelSave === 'function') bridge.cancelSave(token); } catch (_) {}
        }
        throw err;
      }
    }

    close() {
      this._stopPolling();
      this._stopRelay();
      try {
        const nb = nativeTunnelBridge();
        if (nb && typeof nb.nativeTunnelClose === 'function') nb.nativeTunnelClose();
      } catch (_) {}
      try { if (this.dc && this.dc.readyState === 'open') this.dc.close(); } catch (_) {}
      try { if (this.pc && this.pc.signalingState !== 'closed') this.pc.close(); } catch (_) {}
      this._handleClosed('client_closed');
    }
  }

  // 多连接并行聚合：额外的独立 WebRTC 连接数（总共 = 1 + POOL_EXTRA 条）
  P2PClientInstance.POOL_EXTRA = 2;

  // --------------------------------------------------------------- fetch 劫持
  function patchFetch() {
    if (fetchPatched) return;
    fetchPatched = true;
    window.fetch = function p2pFetch(input, init) {
      const rawUrl = typeof input === 'string' ? input : ((input && input.url) || '');
      const opts = Object.assign({}, init || {});
      if (!rawUrl) return nativeFetch(input, opts);
      let u = null;
      try { u = new URL(rawUrl, location.href); } catch (_) { u = null; }
      const sameOrigin = !!u && u.origin === location.origin;
      const isApi = sameOrigin && u.pathname.startsWith('/api/') && !u.pathname.startsWith('/api/p2p/');
      if (!isApi) return nativeFetch(input, opts);
      const inputMethod = (typeof Request !== 'undefined' && input instanceof Request)
        ? input.method : 'GET';
      const method = String(opts.method || inputMethod || 'GET').toUpperCase();
      const path = u.pathname + u.search;

      // 只读直连模式（?readonly=1 未走 P2P）：读请求与安全删除/登录照旧直连本机，其余写请求本地 403
      if (readonly && !current) {
        if (method === 'GET' || method === 'HEAD') return nativeFetch(input, opts);
        if (method === 'POST' && (u.pathname === '/api/lan/auth'
            || DIRECT_ALLOWED_WRITES.has(u.pathname))) return nativeFetch(input, opts);
        if (method === 'POST' && u.pathname === '/api/page/ping') {
          return Promise.resolve(jsonResponse({ ok: true, readonly: true, t: Date.now() / 1000 }, 200));
        }
        return Promise.resolve(jsonResponse({
          ok: false, error: READONLY_MODE,
          message: '只读浏览模式：已拒绝写/删/改操作',
        }, 403));
      }
      const client = current;
      if (!client) return nativeFetch(input, opts);

      if (method === 'POST' && u.pathname === '/api/page/ping') {
        return Promise.resolve(jsonResponse({ ok: true, p2p: true, t: Date.now() / 1000 }, 200));
      }
      if (method === 'POST' && u.pathname === '/api/lan/auth') {
        let payload = {};
        try { payload = JSON.parse(String(opts.body || '{}')); } catch (_) { payload = {}; }
        return client.authenticate(payload.pin).then((result) => {
          if (result.ok) {
            return jsonResponse({
              ok: true, token: result.token || 'session', expires_in: 3600, expires_at: 0,
              auth_required: false, mode: client.mode || 'p2p',
            }, 200);
          }
          const body = {
            ok: false, error: result.error || 'PIN 不正确',
            remaining: result.remaining || 0, auth_required: true,
          };
          if (result.retry_after) body.retry_after = result.retry_after;
          return jsonResponse(body, result.status || 401);
        }).catch((err) => jsonResponse({
          ok: false, error: 'PIN 校验失败：' + (err && err.message ? err.message : err),
        }, 503));
      }
      // 普通 API（state/browse/timeline/…）都是小 JSON 且是渲染的关键路径 → high 优先级（最多 6 并发，
      // 不被批量缩略图排队拖住；首页 8 张卡片预览并发拉 browse 不互相等）
      const apiPathOnly = String(path || '').split('?')[0];
      const isMediaPath = apiPathOnly === '/api/thumb' || apiPathOnly === '/api/thumbs' || apiPathOnly === '/api/file';
      return client.request(path, {
        method, headers: opts.headers, body: opts.body, signal: opts.signal,
        priority: isMediaPath ? 'normal' : 'high',
      }).catch((err) => {
        if (err && err.name === 'AbortError') throw err;
        return jsonResponse({
          ok: false, error: 'p2p_request_failed',
          message: String(err && err.message ? err.message : err),
        }, 503);
      });
    };
  }

  // --------------------------------------------------------------- 图片 / 视频 Blob URL 适配
  // 加载占位：1x1 透明 GIF。之前 blob 还没到时 getter 回逻辑 URL，appassets 源下会被浏览器当破图显示。
  const PENDING_MEDIA_PLACEHOLDER = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';

  function mediaStateFor(el) {
    let state = mediaStates.get(el);
    if (!state) {
      state = {
        src: { token: 0, ctrl: null, blobUrl: '', logical: '', error: null },
        poster: { token: 0, ctrl: null, blobUrl: '', logical: '', error: null },
      };
      mediaStates.set(el, state);
    }
    return state;
  }

  function cancelMediaState(st) {
    if (!st) return;
    st.token += 1;
    if (st.ctrl) {
      try { st.ctrl.abort(); } catch (_) {}
      st.ctrl = null;
    }
    if (st.blobUrl) {
      revokeTrackedBlobUrl(st.blobUrl);
      st.blobUrl = '';
    }
    st.logical = '';
    st.error = null;
  }

  function p2pLogicalMediaUrl(raw) {
    const text = String(raw == null ? '' : raw);
    if (!text) return '';
    let u = null;
    try { u = new URL(text, location.href); } catch (_) { return ''; }
    if (u.origin !== location.origin) return '';
    if (u.pathname !== '/api/thumb' && u.pathname !== '/api/file') return '';
    return u.pathname + u.search;
  }

  async function fetchBlobViaP2P(client, logical, signal, priority) {
    const reqOpts = { method: 'GET', signal };
    if (priority) reqOpts.priority = priority;
    const res = await client.rawRequest(logical, reqOpts);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const buf = await res.arrayBuffer();
    const type = res.headers.get('content-type') || 'application/octet-stream';
    return new Blob([buf], { type });
  }

  // --------------------------------------------------------------- 缩略图打包（每批最多 27 张）
  // 页面刷新/滚动到一片新区域时，把视口附近的 /api/thumb 请求攒成一批（≤27 张），一次
  // GET /api/thumbs?w=..&ids=a,b,c 取回（二进制包 PSB1），比 N 个独立请求省掉大量协议往返/control 帧。
  // 点击查看的原图 /api/file、预览海报（w>=500）不走批量，直接 high 优先级快车道。
  const THUMB_BATCH_MAX = 27;
  const THUMB_BATCH_DELAY_MS = 25;
  const thumbBatches = new Map();       // widthKey -> { items: [], timer: null }

  function parseThumbLogical(logical) {
    try {
      const u = new URL(logical, location.href);
      if (u.pathname !== '/api/thumb') return null;
      const id = u.searchParams.get('id') || '';
      if (!id) return null;
      return { id, w: u.searchParams.get('w') || '' };
    } catch (_) { return null; }
  }

  function parseThumbsBatchBuffer(buffer) {
    const out = new Map();
    try {
      const dv = new DataView(buffer);
      if (buffer.byteLength < 8) return out;
      const magic = String.fromCharCode(dv.getUint8(0), dv.getUint8(1), dv.getUint8(2), dv.getUint8(3));
      if (magic !== 'PSB1') return out;
      const count = dv.getUint32(4, false);
      const types = ['image/jpeg', 'image/svg+xml', 'image/png', 'image/webp', 'application/octet-stream'];
      let off = 8;
      for (let i = 0; i < count; i += 1) {
        if (off + 2 > buffer.byteLength) break;
        const idLen = dv.getUint16(off, false); off += 2;
        if (off + idLen + 9 > buffer.byteLength) break;
        const idBytes = new Uint8Array(buffer, off, idLen); off += idLen;
        let id = '';
        try { id = new TextDecoder('utf-8').decode(idBytes); } catch (_) { id = ''; }
        const status = dv.getUint32(off, false); off += 4;
        const typeCode = dv.getUint8(off); off += 1;
        const dataLen = dv.getUint32(off, false); off += 4;
        if (off + dataLen > buffer.byteLength) break;
        out.set(id, { status, type: types[typeCode] || types[4], data: new Uint8Array(buffer, off, dataLen) });
        off += dataLen;
      }
    } catch (_) {}
    return out;
  }

  async function flushThumbBatch(client, widthKey, q) {
    q.timer = null;
    const batch = q.items.splice(0, THUMB_BATCH_MAX);
    if (q.items.length && !q.timer) {
      q.timer = setTimeout(() => { flushThumbBatch(client, widthKey, q).catch(() => {}); }, THUMB_BATCH_DELAY_MS);
    }
    const waiters = batch.filter((it) => !it.aborted);
    if (!waiters.length) return;
    // 聚合通道正在建（主连接刚连上，2 条附加通道 ~4–6s 就绪）：先等它们一会，
    // 避免首屏所有批次都绑死在主连接上（原来通道就绪前发出去的批次不会再拆分）。
    if (client && client._poolStarting && !(client._poolReady && client._poolReady.length)
        && client._poolExtras && client._poolExtras.length) {
      const t0 = Date.now();
      while (Date.now() - t0 < 6000 && client._poolStarting
             && !(client._poolReady && client._poolReady.length)) {
        await new Promise((r) => setTimeout(r, 200));
      }
    }
    // 多连接并行聚合：池里有多条已连接通道时，把这一批拆开分别走不同连接同时下载
    const chans = [client, ...((client && client._poolReady) || [])]
      .filter((x) => x && x.connected && x.dc && x.dc.readyState === 'open');
    const groups = [];
    if (chans.length > 1 && waiters.length >= 4) {
      const n = Math.min(chans.length, waiters.length);
      for (let i = 0; i < n; i += 1) {
        groups.push({ ch: chans[i], items: waiters.filter((_, idx) => idx % n === i) });
      }
    } else {
      groups.push({ ch: client, items: waiters });
    }
    const results = await Promise.all(groups.map(async (g) => {
      if (!g.items.length) return null;
      const ids = g.items.map((it) => encodeURIComponent(it.id)).join(',');
      const url = '/api/thumbs?w=' + encodeURIComponent(widthKey) + '&ids=' + ids;
      try {
        // 指定通道直发原始实例（不走主实例的负载分流包装，保证真的分散到各连接）
        const res = (g.ch === client && typeof client._origRawRequest === 'function')
          ? await client._origRawRequest(url, { method: 'GET', priority: 'normal' })
          : await g.ch.rawRequest(url, { method: 'GET', priority: 'normal' });
        if (!res.ok) throw new Error('thumbs_batch_http_' + res.status);
        return { group: g, items: parseThumbsBatchBuffer(await res.arrayBuffer()) };
      } catch (err) {
        return { group: g, err };
      }
    }));
    const requeue = [];
    for (const r of results) {
      if (!r) continue;
      const g = r.group;
      if (r.err) {
        if (r.err && r.err.preempted) {
          for (const it of g.items) if (!it.aborted) requeue.push(it);
        } else {
          for (const it of g.items) if (!it.aborted) it.reject(r.err);
        }
        continue;
      }
      for (const it of g.items) {
        const found = r.items.get(it.id);
        if (found && found.status === 0 && found.data && found.data.length) {
          it.resolve(new Blob([found.data], { type: found.type }));
        } else {
          it.reject(new Error('thumb_missing'));
        }
      }
    }
    if (requeue.length) {
      // 被「点击查看」高优请求插队的：不报错，放回队列稍后重发
      for (let i = requeue.length - 1; i >= 0; i -= 1) q.items.unshift(requeue[i]);
      if (q.items.length && !q.timer) {
        q.timer = setTimeout(() => { flushThumbBatch(client, widthKey, q).catch(() => {}); }, THUMB_BATCH_DELAY_MS * 4);
      }
    }
  }

  function queueThumbFetch(client, logical, signal) {
    const parsed = parseThumbLogical(logical);
    if (!parsed || !client || typeof client.rawRequest !== 'function') return null;
    const widthKey = parsed.w || '';
    let q = thumbBatches.get(widthKey);
    if (!q) { q = { items: [], timer: null }; thumbBatches.set(widthKey, q); }
    return new Promise((resolve, reject) => {
      const item = { id: parsed.id, aborted: false, resolve, reject };
      if (signal) {
        if (signal.aborted) {
          try { reject(new DOMException('Aborted', 'AbortError')); } catch (_) { reject(new Error('Aborted')); }
          return;
        }
        signal.addEventListener('abort', () => {
          item.aborted = true;
          try { reject(new DOMException('Aborted', 'AbortError')); } catch (_) {}
        }, { once: true });
      }
      q.items.push(item);
      if (q.items.length >= THUMB_BATCH_MAX) {
        if (q.timer) { clearTimeout(q.timer); q.timer = null; }
        flushThumbBatch(client, widthKey, q).catch(() => {});
      } else if (!q.timer) {
        q.timer = setTimeout(() => { flushThumbBatch(client, widthKey, q).catch(() => {}); }, THUMB_BATCH_DELAY_MS);
      }
    });
  }

  async function fetchVideoByRanges(client, logical, signal, priority) {
    const CHUNK = 512 * 1024;
    let start = 0;
    let total = null;
    let firstType = '';
    const parts = [];
    for (let round = 0; round < 4096; round += 1) {
      if (signal && signal.aborted) throw new DOMException('Aborted', 'AbortError');
      if (total !== null && start >= total) break;
      const end = total === null ? CHUNK - 1 : Math.min(total - 1, start + CHUNK - 1);
      const rangeOpts = { method: 'GET', headers: { Range: `bytes=${start}-${end}` }, signal };
      if (priority) rangeOpts.priority = priority;
      const res = await client.rawRequest(logical, rangeOpts);
      if (res.status !== 206 && !res.ok) throw new Error('HTTP ' + res.status);
      if (!firstType) firstType = res.headers.get('content-type') || '';
      const buf = new Uint8Array(await res.arrayBuffer());
      if (!buf.length) break;
      parts.push(buf);
      if (res.status === 206) {
        const expected = end - start + 1;
        const cr = res.headers.get('content-range') || '';
        const m = /bytes\s+\d+-\d+\/(\d+)/i.exec(cr);
        if (m) total = parseInt(m[1], 10);
        start += buf.length;
        if (total !== null && start >= total) break;
        if (buf.length < expected) break;
      } else {
        break;
      }
    }
    return new Blob(parts, { type: firstType || 'video/mp4' });
  }

  // --------------------------------------------------------------- 懒加载/背压：只给「看得见」的媒体发请求
  // 之前每个 <img>.src=... 都会立刻经 P2P 发请求（一次渲染 200 张时间线 → 200+ 个请求同时塞进同一条
  // 有序 DataChannel，几秒就把通道堵死/让 SCTP 拥塞塌掉，表现为「没加载」）。
  // 现在用 IntersectionObserver：元素进入视口附近（±400px）才发请求；离开视图的旧元素请求直接 abort。
  const visibleMedia = new WeakSet();
  const mediaVisibilityWaiters = new Map();     // el -> [resolve, ...]
  const pendingMediaEls = new Set();            // 有在途媒体请求的元素
  let mediaObserver = null;

  function ensureMediaObserver() {
    if (mediaObserver || typeof IntersectionObserver === 'undefined') return mediaObserver;
    mediaObserver = new IntersectionObserver((entries) => {
      for (const en of entries) {
        if (!en.isIntersecting) continue;
        const el = en.target;
        visibleMedia.add(el);
        try { mediaObserver.unobserve(el); } catch (_) {}
        const list = mediaVisibilityWaiters.get(el);
        if (list) {
          mediaVisibilityWaiters.delete(el);
          for (const resolve of list) { try { resolve(); } catch (_) {} }
        }
      }
    }, { rootMargin: '400px 0px' });
    return mediaObserver;
  }

  function waitMediaVisible(el, signal) {
    return new Promise((resolve, reject) => {
      if (visibleMedia.has(el) || typeof IntersectionObserver === 'undefined'
          || !el || typeof el.nodeType !== 'number') { resolve(); return; }
      const obs = ensureMediaObserver();
      if (!obs) { resolve(); return; }
      let done = false;
      const onAbort = () => {
        if (done) return;
        done = true;
        reject(new DOMException('Aborted', 'AbortError'));
      };
      if (signal) {
        if (signal.aborted) { reject(new DOMException('Aborted', 'AbortError')); return; }
        signal.addEventListener('abort', onAbort, { once: true });
      }
      const list = mediaVisibilityWaiters.get(el) || [];
      list.push(() => {
        if (done) return;
        done = true;
        if (signal) { try { signal.removeEventListener('abort', onAbort); } catch (_) {} }
        resolve();
      });
      mediaVisibilityWaiters.set(el, list);
      try { obs.observe(el); } catch (_) { resolve(); }
    });
  }

  function cancelDetachedMedia() {
    for (const el of Array.from(pendingMediaEls)) {
      if (!el.isConnected) {
        const state = mediaStates.get(el);
        if (state) {
          cancelMediaState(state.src);
          cancelMediaState(state.poster);
        }
        pendingMediaEls.delete(el);
        visibleMedia.delete(el);
      }
    }
  }

  // --------------------------------------------------------------- 手机端缩略图/预览缓存（Cache API）
  // 已看过的图零请求秒出（回看、来回切分类、再次进页面都不再走 P2P 流量）。
  let thumbCachePromise = null;
  function thumbCache() {
    if (thumbCachePromise) return thumbCachePromise;
    if (typeof caches === 'undefined' || !caches.open) {
      thumbCachePromise = Promise.resolve(null);
      return thumbCachePromise;
    }
    thumbCachePromise = caches.open('ps-thumb-v3').catch(() => null);
    return thumbCachePromise;
  }
  async function cacheGetThumb(logical) {
    try {
      const c = await thumbCache();
      if (!c) return null;
      const res = await c.match(logical);
      if (!res) return null;
      return await res.blob();
    } catch (_) { return null; }
  }
  async function cachePutThumb(logical, blob) {
    try {
      const c = await thumbCache();
      if (!c || !blob) return;
      await c.put(logical, new Response(blob, {
        headers: { 'Content-Type': blob.type || 'image/webp' },
      }));
    } catch (_) {}
  }

  // 预取下一屏缩略图进缓存（页面渲染完 1.2s 后触发；滚到那里直接命中缓存秒出）
  async function prefetchThumbs(photos, width) {
    try {
      const client = current;
      if (!client || !client.connected) return;
      const w = width || 256;
      const tokenKey = Date.now();
      const jobs = [];
      for (const photo of (photos || [])) {
        if (!photo || !photo.id) continue;
        const logical = `/api/thumb?id=${encodeURIComponent(photo.id)}&w=${w}`;
        jobs.push((async () => {
          if (await cacheGetThumb(logical)) return;
          const batched = queueThumbFetch(client, logical, null);
          const blob = batched ? await batched : await fetchBlobViaP2P(client, logical, null, 'low');
          if (blob) await cachePutThumb(logical, blob);
        })().catch(() => {}));
      }
      await Promise.all(jobs);
      return tokenKey;
    } catch (_) { return 0; }
  }

  function proxyMediaLoad(el, kind, logical, descriptor, isVideoSrc) {
    const st = mediaStateFor(el)[kind];
    st.token += 1;
    const token = st.token;
    if (st.ctrl) { try { st.ctrl.abort(); } catch (_) {} }
    if (st.blobUrl) {
      revokeTrackedBlobUrl(st.blobUrl);
      st.blobUrl = '';
    }
    if (st.logical !== logical) st.retries = 0;
    st.logical = logical;
    st.error = null;
    st.ctrl = new AbortController();
    const ctrl = st.ctrl;
    pendingMediaEls.add(el);
    (async () => {
      try {
        const client = current;
        if (!client) throw new Error('p2p client unavailable');
        // 先等元素进入视口附近再发请求（避免整列表一次性打爆有序 DataChannel）
        await waitMediaVisible(el, ctrl.signal);
        if (st.token !== token || !el.isConnected) {
          if (st.token === token) { st.ctrl = null; st.logical = ''; }
          return;
        }
        await client.waitOpen(30000);
        // 发送优先级：点击查看的照片/视频（/api/file、预览海报 w>=500）走 high 直发快车道；
        // 网格/卡片缩略图（w<500）攒批 ≤27 张走 /api/thumbs 批量接口（normal 优先级，最多占 2 个在途槽）。
        let blob;
        if (isVideoSrc) {
          blob = await fetchVideoByRanges(client, logical, ctrl.signal, 'high');
        } else {
          const thumbInfo = parseThumbLogical(logical);
          const thumbW = thumbInfo ? (parseInt(thumbInfo.w, 10) || 0) : 0;
          if (thumbInfo && thumbW < 500) {
            // 先查手机端缓存：命中零请求秒出；未命中才走 27 张一批的批量接口并回填缓存
            let blobT = await cacheGetThumb(logical);
            if (!blobT) {
              const batched = queueThumbFetch(client, logical, ctrl.signal);
              blobT = batched ? await batched : await fetchBlobViaP2P(client, logical, ctrl.signal, 'normal');
              if (blobT) cachePutThumb(logical, blobT).catch(() => {});
            }
            blob = blobT;
          } else {
            let pathname = '';
            try { pathname = new URL(logical, location.href).pathname; } catch (_) {}
            if (pathname === '/api/file') {
              // 点击看原图：先秒发高优 640 缩略图占位（手机桥接链路只有几十 KB/s，原图体积大），
              // 原图继续 high 优先级下载，到了再无缝替换；期间不再显示破图图标。
              const idMatch = /[?&]id=([^&#]+)/.exec(logical);
              if (idMatch) {
                try {
                  const small = await fetchBlobViaP2P(
                    client, '/api/thumb?id=' + idMatch[1] + '&w=640', ctrl.signal, 'high');
                  const cur = mediaStates.get(el);
                  if (cur && cur[kind] === st && st.token === token) {
                    if (st.blobUrl) revokeTrackedBlobUrl(st.blobUrl);
                    const smallUrl = createTrackedBlobUrl(small);
                    st.blobUrl = smallUrl;
                    if (descriptor && typeof descriptor.set === 'function') descriptor.set.call(el, smallUrl);
                  }
                } catch (_) { /* 640 缩略图失败就直接下原图 */ }
              }
            }
            // 桥接（中转/ P2P）模式下预览图用 1216px 服务端缩图代替原图：手机屏宽 1216，画质足够，
            // 体积从几百 KB~几 MB 降到 ~60–90KB；下载原图仍走 /api/file 原文件。局域网直连则直接看原图。
            let finalLogical = logical;
            if (pathname === '/api/file' && current && current.mode && current.mode !== 'direct') {
              const m2 = /[?&]id=([^&#]+)/.exec(logical);
              if (m2) finalLogical = '/api/thumb?id=' + m2[1] + '&w=1216';
            }
            const high = pathname === '/api/file' || pathname === '/api/thumb';
            const isThumbFinal = finalLogical.indexOf('/api/thumb') === 0;
            const cachedFinal = isThumbFinal ? await cacheGetThumb(finalLogical) : null;
            if (cachedFinal) {
              blob = cachedFinal;
            } else {
              blob = await fetchBlobViaP2P(client, finalLogical, ctrl.signal, high ? 'high' : 'normal');
              if (isThumbFinal && blob) cachePutThumb(finalLogical, blob).catch(() => {});
            }
          }
        }
        const nowState = mediaStates.get(el);
        if (!nowState || nowState[kind] !== st || st.token !== token) return;
        if (st.blobUrl) revokeTrackedBlobUrl(st.blobUrl);
        const url = createTrackedBlobUrl(blob);
        st.blobUrl = url;
        st.ctrl = null;
        st.retries = 0;
        if (descriptor && typeof descriptor.set === 'function') descriptor.set.call(el, url);
        if (isVideoSrc) { try { el.load(); } catch (_) {} }
      } catch (err) {
        if (err && (err.name === 'AbortError' || String(err.message || '').includes('cancelled'))) return;
        const nowState = mediaStates.get(el);
        if (!nowState || nowState[kind] !== st || st.token !== token) return;
        st.ctrl = null;
        st.error = err;
        // 连接瞬断/切通道/多连接重建时在途的图会失败：原来失败一次就永久破图（要重进页面才好）。
        // 元素还在页面里且仍是这张图，就自动退避重试（最长间隔 15s，约 2 分钟内持续自愈），恢复后自动补图。
        st.retries = (st.retries || 0) + 1;
        if (st.retries <= 12 && el.isConnected) {
          const delay = Math.min(15000, Math.round(800 * Math.pow(1.6, st.retries - 1)));
          setTimeout(() => {
            const cur = mediaStates.get(el);
            if (!cur || cur[kind] !== st || st.token !== token || !el.isConnected || !st.logical) return;
            proxyMediaLoad(el, kind, st.logical, descriptor, isVideoSrc);
          }, delay);
        }
      } finally {
        if (!el.isConnected) {
          pendingMediaEls.delete(el);
          visibleMedia.delete(el);
        }
      }
    })();
  }

  function clearElementMedia(el, kind) {
    const state = mediaStates.get(el);
    if (!state) return;
    cancelMediaState(state[kind]);
  }

  function installMediaHooks() {
    if (mediaHooksInstalled) return;
    mediaHooksInstalled = true;
    const imgProto = window.HTMLImageElement && HTMLImageElement.prototype;
    const mediaProto = window.HTMLMediaElement && HTMLMediaElement.prototype;
    const videoProto = window.HTMLVideoElement && HTMLVideoElement.prototype;
    const imgSrcDesc = imgProto ? Object.getOwnPropertyDescriptor(imgProto, 'src') : null;
    const mediaSrcDesc = mediaProto ? Object.getOwnPropertyDescriptor(mediaProto, 'src') : null;
    const posterDesc = videoProto ? Object.getOwnPropertyDescriptor(videoProto, 'poster') : null;
    const origRemoveAttr = Element.prototype.removeAttribute;
    const origGetAttr = Element.prototype.getAttribute;
    const origSetAttr = Element.prototype.setAttribute;

    if (imgSrcDesc && imgSrcDesc.set && imgSrcDesc.get) {
      Object.defineProperty(imgProto, 'src', {
        configurable: true,
        enumerable: imgSrcDesc.enumerable,
        get() {
          const st = mediaStates.get(this);
          if (mediaProxyEnabled && st && st.src.logical) return st.src.blobUrl || PENDING_MEDIA_PLACEHOLDER;
          return imgSrcDesc.get.call(this);
        },
        set(value) {
          const logical = mediaProxyEnabled ? p2pLogicalMediaUrl(value) : '';
          if (logical) {
            clearElementMedia(this, 'src');
            origRemoveAttr.call(this, 'src');
            proxyMediaLoad(this, 'src', logical, imgSrcDesc, false);
            return;
          }
          clearElementMedia(this, 'src');
          imgSrcDesc.set.call(this, value);
        },
      });
    }
    if (mediaSrcDesc && mediaSrcDesc.set && mediaSrcDesc.get) {
      Object.defineProperty(mediaProto, 'src', {
        configurable: true,
        enumerable: mediaSrcDesc.enumerable,
        get() {
          const st = mediaStates.get(this);
          if (mediaProxyEnabled && st && st.src.logical) return st.src.blobUrl || st.src.logical;
          return mediaSrcDesc.get.call(this);
        },
        set(value) {
          const logical = mediaProxyEnabled ? p2pLogicalMediaUrl(value) : '';
          if (logical) {
            clearElementMedia(this, 'src');
            origRemoveAttr.call(this, 'src');
            proxyMediaLoad(this, 'src', logical, mediaSrcDesc, true);
            return;
          }
          clearElementMedia(this, 'src');
          mediaSrcDesc.set.call(this, value);
        },
      });
    }
    if (posterDesc && posterDesc.set && posterDesc.get) {
      Object.defineProperty(videoProto, 'poster', {
        configurable: true,
        enumerable: posterDesc.enumerable,
        get() {
          const st = mediaStates.get(this);
          if (mediaProxyEnabled && st && st.poster.logical) return st.poster.blobUrl || PENDING_MEDIA_PLACEHOLDER;
          return posterDesc.get.call(this);
        },
        set(value) {
          const logical = mediaProxyEnabled ? p2pLogicalMediaUrl(value) : '';
          if (logical) {
            clearElementMedia(this, 'poster');
            origRemoveAttr.call(this, 'poster');
            proxyMediaLoad(this, 'poster', logical, posterDesc, false);
            return;
          }
          clearElementMedia(this, 'poster');
          posterDesc.set.call(this, value);
        },
      });
    }

    Element.prototype.getAttribute = function getAttributePatched(name) {
      const lname = String(name || '').toLowerCase();
      if (lname === 'src' || lname === 'poster') {
        const st = mediaStates.get(this);
        if (st) {
          const slot = lname === 'poster' ? st.poster : st.src;
          if (slot && slot.logical) return slot.logical;
        }
      }
      return origGetAttr.call(this, name);
    };
    Element.prototype.removeAttribute = function removeAttributePatched(name) {
      const lname = String(name || '').toLowerCase();
      if (lname === 'src' || lname === 'poster') {
        clearElementMedia(this, lname === 'poster' ? 'poster' : 'src');
      }
      return origRemoveAttr.call(this, name);
    };
    Element.prototype.setAttribute = function setAttributePatched(name, value) {
      const lname = String(name || '').toLowerCase();
      if ((lname === 'src' || lname === 'poster') &&
          (this instanceof HTMLImageElement || this instanceof HTMLMediaElement)) {
        if (lname === 'poster' && this instanceof HTMLVideoElement) this.poster = String(value);
        else this.src = String(value);
        return;
      }
      return origSetAttr.call(this, name, value);
    };
  }

  // --------------------------------------------------------------- 对外 API
  function createClient(opts = {}) {
    const inst = new P2PClientInstance(opts);
    if (opts.readonly) enterReadonlyMode(opts.forceP2P ? 'p2p' : 'direct');
    if (opts.forceP2P) {
      mediaProxyEnabled = true;
      patchFetch();
      installMediaHooks();
    }
    if (opts.setCurrent) {
      current = inst;
      window.__p2pClient = inst;
      window.P2PClient.current = inst;
    }
    return inst;
  }

  async function connectP2P(opts = {}) {
    const inst = createClient(Object.assign({}, opts, { setCurrent: opts.setCurrent !== false }));
    return inst.connect(opts);
  }

  async function streamFetchToNative(bridge, path, filename, mime, opts = {}) {
    const begin = bridgeEnsureOk(bridge.beginSave(filename, mime), '无法创建下载文件');
    const token = begin.token;
    let finished = false;
    try {
      const res = await window.fetch(path, { cache: 'no-store', credentials: 'same-origin', signal: opts.signal });
      if (!res.ok) throw new Error('下载失败（HTTP ' + res.status + '）');
      const reader = res.body ? res.body.getReader() : null;
      let received = 0;
      if (reader) {
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          if (!value || !value.length) continue;
          bridgeEnsureOk(bridge.appendSaveChunk(token, bytesToBase64(value)), '写入下载分片失败');
          received += value.length;
          if (typeof opts.onProgress === 'function') {
            try { opts.onProgress(received); } catch (_) {}
          }
        }
      } else {
        const buf = new Uint8Array(await res.arrayBuffer());
        if (buf.length) {
          bridgeEnsureOk(bridge.appendSaveChunk(token, bytesToBase64(buf)), '写入下载分片失败');
          received = buf.length;
        }
      }
      const fin = bridgeEnsureOk(bridge.finishSave(token), '保存下载文件失败');
      finished = true;
      return { ok: true, mode: 'android', filename,
        savedPath: fin.path || fin.uri || ('Download/PhotoSorter/' + filename),
        uri: fin.uri || '', size: received };
    } catch (err) {
      if (!finished) {
        try { if (typeof bridge.cancelSave === 'function') bridge.cancelSave(token); } catch (_) {}
      }
      throw err;
    }
  }

  async function downloadMedia(photo, opts = {}) {
    const item = (photo && typeof photo === 'object') ? photo : {};
    if (!item.id) throw new Error('缺少要下载的媒体 id');
    const rawName = item.name || (item.rel ? String(item.rel).split('/').pop() : '') || ('media-' + item.id);
    const filename = sanitizeDownloadName(rawName);
    const mime = guessMimeFromName(filename, item.media_type);
    const path = '/api/file?id=' + encodeURIComponent(item.id);
    const bridge = androidBridge();
    if (current && (current.mode === 'p2p' || current.mode === 'direct'
        || current.mode === 'native')) {
      return current.downloadToDevice(path, filename, mime, Object.assign({}, opts, {
        mediaType: item.media_type,
      }));
    }
    if (bridge) return streamFetchToNative(bridge, path, filename, mime, opts);
    const res = await window.fetch(path, { cache: 'no-store', credentials: 'same-origin', signal: opts.signal });
    if (!res.ok) throw new Error('下载失败（HTTP ' + res.status + '）');
    const blob = await res.blob();
    triggerBrowserDownload(blob, filename);
    return { ok: true, mode: 'browser', filename, size: blob.size };
  }

  function inAndroidApp() {
    try { return String(location.origin || '') === 'https://appassets.androidplatform.net'; } catch (_) { return false; }
  }

  function updateBadgeFromState() {
    const info = connectionInfo();
    const inst = current;
    if (info.state === 'direct') {
      readonlyKind = 'direct';
      setBadgeState('direct', 'ready');
    } else if (info.state === 'native') {
      readonlyKind = 'p2p';
      setBadgeState('native', 'ready');
    } else if (info.state === 'p2p') {
      readonlyKind = 'p2p';
      setBadgeState('p2p', 'ready');
    } else if (info.state === 'auth_needed') {
      const authMode = inst && inst.mode === 'p2p' ? 'p2p'
        : (inst && inst.mode === 'native' ? 'native' : 'direct');
      setBadgeState(authMode, 'auth_needed');
    } else if (info.state === 'retrying') {
      setBadgeState('direct', 'retrying');
    } else if (info.state === 'reconnecting') {
      setBadgeState('direct', 'reconnecting');
    } else if (info.state === 'failed') {
      setBadgeState('direct', 'failed');
    } else {
      setBadgeState('direct', 'connecting');
    }
    try { dispatchConnectionEvent(); } catch (_) {}
  }

  function handleInvalidPairCode(inst) {
    // 配对码失效 / 房间不存在：提示重新登记，但保留已填的搭桥地址/配对码/PIN 输入框方便一键重连
    // （不再清空手机记住的旧码与 PIN；entry 页会把三项输入框都原样填好）。
    const bridgeUrl = normalizeBridge(inst.bridgeUrl || query.get('bridge') || '');
    const code = normalizePairCode(inst.code || query.get('code') || '');
    if (!inAndroidApp()) return false;
    try { sessionStorage.setItem('ps_apk_autoconnect_off', '1'); } catch (_) {}
    const target = 'entry.html?reason=pair_code'
      + (bridgeUrl ? ('&bridge=' + encodeURIComponent(bridgeUrl)) : '')
      + (code ? ('&code=' + encodeURIComponent(code)) : '');
    setTimeout(() => {
      try { location.replace(target); } catch (_) { location.href = target; }
    }, 900);
    return true;
  }

  function autoInit() {
    // 配对引导页 /connect 自己管理直接探测与 P2P 按钮，不做自动连接也不切受限 UI
    const pathName = String(location.pathname || '');
    if (document.body && document.body.classList.contains('connect-page')) return;
    if (pathName === '/connect' || pathName === '/connect/' || pathName.endsWith('/connect.html')) return;
    const wantP2P = query.get('p2p') === '1' || query.get('mode') === 'p2p';
    const bridgeUrl = normalizeBridge(query.get('bridge') || '');
    const code = normalizePairCode(query.get('code') || '');
    const hasBridgeParams = !!(bridgeUrl && code);
    const wantConnect = wantP2P || hasBridgeParams;
    const wantReadonly = query.get('readonly') === '1' || wantConnect;
    if (!wantConnect && !wantReadonly) return;   // 默认桌面/LAN 模式完全惰性
    const fragmentPin = wantConnect ? consumePinFromFragment() : '';   // 读取后立即清除 #pin=...
    if (wantReadonly) enterReadonlyMode(wantP2P ? 'p2p' : 'direct');
    patchFetch();
    if (!wantConnect) return;
    mediaProxyEnabled = true;
    installMediaHooks();
    const storedPin = loadStoredPin(bridgeUrl, code);
    const pin = storedPin || fragmentPin;
    const inst = new P2PClientInstance({
      bridgeUrl, code, pin: pin || undefined,
      forceP2P: wantP2P,          // 默认不强制 P2P：先探局域网 IPv4 → 全局 IPv6 直连，失败自动退回 P2P/TURN
      allowDirect: !wantP2P,
      clientId: query.get('client_id') || '',
      readonly: true,
      autoReconnect: true,
      onStateChange: () => { try { updateBadgeFromState(); } catch (_) {} },
    });
    current = inst;
    window.__p2pClient = inst;
    window.P2PClient.current = inst;
    setBadgeState(wantP2P ? 'p2p' : 'direct', 'connecting');
    dispatchConnectionEvent();
    inst.connect({ pin: pin || undefined, retryNetwork: true }).then((res) => {
      const mode = (res && res.mode) || inst.mode || (wantP2P ? 'p2p' : 'direct');
      readonlyKind = (mode === 'p2p' || mode === 'native') ? 'p2p' : 'direct';
      updateBadgeFromState();
      dispatchConnectionEvent();
      if (window.P2PClient.onready) { try { window.P2PClient.onready(inst); } catch (_) {} }
    }).catch((err) => {
      inst.authError = err;
      const mode = inst.mode || (wantP2P ? 'p2p' : 'direct');
      readonlyKind = (mode === 'p2p' || mode === 'native') ? 'p2p' : 'direct';
      if (err && (err.codeInvalid || err.status === 404)) {
        inst.failedReason = 'pair_code';
        handleInvalidPairCode(inst);
      }
      updateBadgeFromState();
      dispatchConnectionEvent();
      if (window.P2PClient.onerror) { try { window.P2PClient.onerror(err, inst); } catch (_) {} }
    });
  }

  // 原生加密直连断网/切网/失活监听：离线、上线或原生层状态回调失败时自动重走 3 级选路
  function triggerNativeReconnect(reason) {
    const inst = current;
    if (!inst || !inst.autoReconnect || inst._reconnecting) return;
    if (inst.mode !== 'native' || !inst.connected) return;
    if (reason) inst._nativeLastError = String(reason);
    try { inst.reconnect(); } catch (_) {}
  }
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('offline', () => { triggerNativeReconnect('network_offline'); });
    window.addEventListener('online', () => {
      const inst = current;
      if (!inst || !inst.autoReconnect) return;
      if (inst._reconnecting) return;   // 已有重连循环在退避重试，网络恢复后下一轮自动成功
      if (inst.mode === 'native' && inst.authOk) {
        try { inst.reconnect(); } catch (_) {}
      }
    });
    window.__psNativeTunnelState = function (state) {
      const st = String((state && state.state) || '');
      if (st === 'failed' || st === 'closed') {
        triggerNativeReconnect((state && state.error) || ('native_tunnel_' + st));
      }
    };
  }

  window.P2PClient = {
    version: 1,
    current: null,
    create: createClient,
    connect: connectP2P,
    P2PClientInstance,
    enterReadonlyMode,
    isReadonly: () => readonly,
    readonlyKind: () => readonlyKind,
    isMobileWhitelistContext,
    patchFetch,
    installMediaHooks,
    storePin,
    loadStoredPin,
    clearStoredPin,
    downloadMedia,
    downloadPhoto: downloadMedia,
    androidBridge,
    androidPrefs,
    probeDirectUrl,
    probeDirectCandidates,
    cancelDetachedMedia,
    rankCandidates,
    candidateKind,
    candidateUrl,
    normalizeBridge,
    normalizePairCode,
    formatPairCode,
    maskPairCode,
    connectionInfo,
    prefetchThumbs,
    connectionLabel: () => connectionInfo(),
    directKindOf,
    isAndroidApp: inAndroidApp,
    nativeTunnelAvailable: () => !!nativeTunnelBridge(),
    getState: () => ({
      readonly,
      readonlyKind,
      mode: current ? current.mode : '',
      connected: !!(current && current.connected),
      authOk: !!(current && current.authOk),
      clientId: current ? current.clientId : '',
      directUrl: current ? current.directUrl : '',
      directInPlace: !!(current && current.directInPlace),
      nativeProxyBase: current ? current.nativeProxyBase : '',
      nativeProxyPort: current ? current.nativeProxyPort : 0,
      nativeLastError: current ? current._nativeLastError : '',
      stats: current ? Object.assign({}, current.stats) : null,
      mediaProxyEnabled,
    }),
  };

  autoInit();
})();
