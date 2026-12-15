/* =============================================================================
 * 照片筛选器 · PC 端无窗 WebRTC P2P 只读宿主页（msedge --headless 加载）
 *
 * 边界：
 *   - 信令只走搭桥服务器（offer / answer / ice），照片/视频数据只走 DataChannel；
 *   - DataChannel 收到的 auth / req / cancel 控制帧全部转给本机 Python
 *     /api/p2p/auth、/api/p2p/proxy（那里强制连接密码校验 + 只读白名单）；
 *   - 回传大文件时按 16KB 分片，读取 res.body 流并按 dc.bufferedAmount 背压；
 *   - 收到 cancel 立即 abort 本地代理请求，及时释放本地文件/网络连接。
 * ========================================================================== */
(() => {
  'use strict';

  // 8KB/片 + 16KB 高水位：实测 128KB 大分片会让 SCTP 一口气突发约 100 个 UDP 包，家宽路由器 IPv6
  // 状态洞/蜂窝入向 UDP 对这种突发丢包极重（重传 60%+，直连被压到 ~10KB/s）；降到 8KB/16KB 平滑发包后
  // 同一条 IPv6 打洞直连实测 27 张缩略图 224KB 用 0.41–0.53s（412–532KB/s），重传基本消失。
  const CHUNK_SIZE = 8 * 1024;
  const HIGH_WATER = 16 * 1024;
  const LOW_WATER = 8 * 1024;
  const MAX_SESSIONS = 8;          // 同时活跃的 WebRTC P2P 会话上限
  const MAX_PENDING_ICE_CLIENTS = 32;
  const MAX_PENDING_ICE_PER_CLIENT = 64;
  const MAX_SEEN_OFFERS = 512;
  const nativeFetch = window.fetch.bind(window);
  const statusEl = document.getElementById('host-status');

  let config = null;
  let configKey = '';
  let cursor = 0;
  let stopped = false;
  const sessions = new Map();       // client_id -> session
  const pendingIce = new Map();     // client_id -> [candidate]
  const seenOffers = new Set();

  function setStatus(text) {
    if (statusEl) statusEl.textContent = String(text || '');
  }

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async function jsonFetch(url, opts) {
    const res = await nativeFetch(url, opts || {});
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    return { status: res.status, ok: res.ok, data: data || {} };
  }

  function notifyEvent(event, clientId, extra) {
    const payload = Object.assign({ event, client_id: clientId || '' }, extra || {});
    nativeFetch('/api/p2p/host-event', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
      body: JSON.stringify(payload),
      cache: 'no-store',
    }).catch(() => {});
  }

  function b64ToUtf8(b64) {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
    return new TextDecoder('utf-8').decode(bytes);
  }

  function randomHex(n) {
    const bytes = new Uint8Array(n);
    try { crypto.getRandomValues(bytes); } catch (_) {
      for (let i = 0; i < n; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    }
    return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  }

  // --------------------------------------------------------------- 配置 + 搭桥信令轮询
  async function loadConfig() {
    try {
      const { status, data } = await jsonFetch('/api/p2p/host-config', { cache: 'no-store' });
      if (status === 200 && data && data.ok) {
        const key = [data.bridge_url, data.code, data.host_secret].join('|');
        if (key !== configKey) {
          configKey = key;
          cursor = 0;
          relayCursor = 0;
          // 房间换了：旧的 WebRTC/中转会话一并收尾
          for (const [sid, sess] of Array.from(sessions.entries())) closeSession(sid, sess);
          setStatus(`已就绪 · 配对码 ${data.code} · 桥接 ${data.bridge_url}`);
        }
        // 同一房间续期后临时 TURN 凭据会刷新：每次都用最新 host-config 覆盖 ice_servers
        config = data;
        return true;
      }
    } catch (_) { /* 本机服务重启中：继续重试 */ }
    return false;
  }

  async function pollSignals() {
    if (!config || stopped) return;
    try {
      const url = `${config.bridge_url}/bridge/signal?code=${encodeURIComponent(config.code)}&role=host&after=${cursor}`;
      const res = await nativeFetch(url, {
        cache: 'no-store',
        headers: { Authorization: 'Bearer ' + config.host_secret },
      });
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (!res.ok || !data || !data.ok) return;
      const messages = Array.isArray(data.messages) ? data.messages : [];
      for (const msg of messages) {
        try { await handleSignal(msg); } catch (err) {
          notifyEvent('error', '', { message: '信令处理失败：' + (err && err.message ? err.message : err) });
        }
      }
      const latest = Number(data.latest_id) || 0;
      if (latest > cursor) cursor = latest;
      if (messages.length > 0 && cursor > 0) {
        // 消费后及时 ack 清掉 host 信箱里已处理的信令，避免队列长期占用
        nativeFetch(`${config.bridge_url}/bridge/signal/ack`, {
          method: 'POST', cache: 'no-store',
          headers: {
            'Content-Type': 'application/json',
            Authorization: 'Bearer ' + config.host_secret,
          },
          body: JSON.stringify({ code: config.code, role: 'host', up_to: cursor }),
        }).catch(() => {});
      }
    } catch (_) { /* 网络抖动：下个周期重试 */ }
  }

  async function postSignal(clientId, payload) {
    if (!config) return;
    try {
      await nativeFetch(`${config.bridge_url}/bridge/signal`, {
        method: 'POST',
        cache: 'no-store',
        headers: {
          'Content-Type': 'application/json',
          Authorization: 'Bearer ' + config.host_secret,
        },
        body: JSON.stringify({
          code: config.code,
          from: 'host',
          to: 'client',
          client_id: clientId,
          payload,
        }),
      });
    } catch (_) { /* 下一条 ICE 会继续带地址 */ }
  }

  // --------------------------------------------------------------- RTC 会话管理
  function closeSession(clientId, session) {
    if (!session) return;
    try { if (session.pc && session.pc.signalingState !== 'closed') session.pc.close(); } catch (_) {}
    for (const ctrl of session.aborts.values()) {
      try { ctrl.abort(); } catch (_) {}
    }
    session.aborts.clear();
    try { if (session.dc && session.dc.readyState === 'open') session.dc.close(); } catch (_) {}
    if (sessions.get(clientId) === session) {
      sessions.delete(clientId);
      notifyEvent('close', clientId);
    }
  }

  function relayCandidateIsIpv6(str) {
    const m = /candidate:\S+ \d+ \w+ \d+ (\S+)/.exec(String(str || ''));
    return !!(m && m[1].includes(':'));
  }

  function stripIpv6CandidatesSdp(sdp) {
    return String(sdp || '').split('\r\n').filter((line) => {
      if (!line.startsWith('a=candidate:')) return true;
      return !relayCandidateIsIpv6(line.slice(2));
    }).join('\r\n');
  }

  async function handleOffer(clientId, sdp, msgId, icePolicy) {
    if (msgId !== undefined && seenOffers.has(msgId)) return;
    if (msgId !== undefined) {
      seenOffers.add(msgId);
      while (seenOffers.size > MAX_SEEN_OFFERS) {
        seenOffers.delete(seenOffers.values().next().value);
      }
    }
    const old = sessions.get(clientId);
    if (old) closeSession(clientId, old);
    while (sessions.size >= MAX_SESSIONS) {
      const oldestKey = sessions.keys().next().value;
      closeSession(oldestKey, sessions.get(oldestKey));
    }
    const queuedIce = pendingIce.get(clientId) || [];
    pendingIce.delete(clientId);
    const pc = new RTCPeerConnection({ iceServers: Array.isArray(config.ice_servers) ? config.ice_servers : [] });
    const session = {
      clientId, authKey: 'h.' + randomHex(10), pc, dc: null, remoteReady: false,
      iceQueue: queuedIce.slice(), aborts: new Map(), cancelled: new Set(),
      icePolicy: icePolicy === 'ipv4' ? 'ipv4' : 'all',
    };
    sessions.set(clientId, session);
    pc.onicecandidate = (ev) => {
      if (!ev || !ev.candidate) return;
      // 客户端要求 IPv4 打洞优先：别把 IPv6 候选发回去（否则 ICE 会去走 IPv6 host 直连）
      if (session.icePolicy === 'ipv4' && relayCandidateIsIpv6(ev.candidate.candidate)) return;
      postSignal(clientId, { type: 'ice', candidate: ev.candidate.toJSON() });
    };
    pc.onconnectionstatechange = () => {
      const st = pc.connectionState;
      if (st === 'failed' || st === 'closed') {
        if (sessions.get(clientId) === session) closeSession(clientId, session);
      }
    };
    pc.ondatachannel = (ev) => attachChannel(session, ev.channel);
    try {
      await pc.setRemoteDescription({ type: 'offer', sdp });
      session.remoteReady = true;
      for (const ice of session.iceQueue.splice(0)) {
        try { await pc.addIceCandidate(ice); } catch (_) {}
      }
      const answer = await pc.createAnswer();
      await pc.setLocalDescription(answer);
      let answerSdp = pc.localDescription ? pc.localDescription.sdp : answer.sdp;
      if (session.icePolicy === 'ipv4') answerSdp = stripIpv6CandidatesSdp(answerSdp);
      await postSignal(clientId, {
        type: 'answer',
        sdp: answerSdp,
      });
    } catch (err) {
      notifyEvent('error', clientId, { message: '应答 Offer 失败：' + (err && err.message ? err.message : err) });
      closeSession(clientId, session);
    }
  }

  async function handleSignal(msg) {
    if (!msg || typeof msg !== 'object') return;
    const payload = msg.payload;
    if (!payload || typeof payload !== 'object') return;
    const type = String(payload.type || '').toLowerCase();
    const clientId = String(msg.client_id || msg.from || '').trim() || 'default';
    if (type === 'offer') {
      if (payload.sdp) await handleOffer(clientId, String(payload.sdp), msg.id, payload.ice_policy);
      return;
    }
    if (type === 'ice') {
      const ice = payload.candidate;
      if (!ice) return;
      const session = sessions.get(clientId);
      if (session && session.remoteReady) {
        try { await session.pc.addIceCandidate(ice); } catch (_) {}
      } else if (session) {
        session.iceQueue.push(ice);
      } else {
        if (!pendingIce.has(clientId)) {
          pendingIce.set(clientId, []);
          while (pendingIce.size > MAX_PENDING_ICE_CLIENTS) {
            pendingIce.delete(pendingIce.keys().next().value);
          }
        }
        const list = pendingIce.get(clientId);
        if (list.length < MAX_PENDING_ICE_PER_CLIENT) list.push(ice);
      }
    }
  }

  // --------------------------------------------------------------- DataChannel 分片协议
  function sendControl(dc, obj) {
    if (!dc || dc.readyState !== 'open') return false;
    try { dc.send(JSON.stringify(obj)); return true; } catch (_) { return false; }
  }

  function sendBinaryFrame(dc, rid, chunk) {
    const buf = new ArrayBuffer(4 + chunk.length);
    const view = new DataView(buf);
    view.setUint32(0, rid >>> 0, false);
    new Uint8Array(buf, 4).set(chunk);
    dc.send(buf);
  }

  function waitForBuffer(dc) {
    return new Promise((resolve, reject) => {
      if (!dc || dc.readyState !== 'open') { reject(new Error('channel_closed')); return; }
      // 中转通道允许 512KB 在途（并发 4 条 POST），WebRTC 通道保持 64KB 低水位让交互请求低延迟
      const highWater = (dc && dc.__relay) ? 512 * 1024 : HIGH_WATER;
      if (dc.bufferedAmount <= highWater) { resolve(); return; }
      let finished = false;
      let timer = null;
      const cleanup = () => {
        if (timer) clearInterval(timer);
        try { dc.removeEventListener('bufferedamountlow', onLow); } catch (_) {}
      };
      const finish = (err) => {
        if (finished) return;
        finished = true;
        cleanup();
        if (err) reject(err); else resolve();
      };
      const lowWater = (dc && dc.__relay) ? highWater - 128 * 1024 : LOW_WATER;
      const onLow = () => { if (dc.bufferedAmount <= lowWater) finish(null); };
      try {
        dc.bufferedAmountLowThreshold = lowWater;
        dc.addEventListener('bufferedamountlow', onLow);
      } catch (_) {}
      timer = setInterval(() => {
        if (dc.readyState !== 'open') finish(new Error('channel_closed'));
        else if (dc.bufferedAmount <= highWater) finish(null);
      }, 10);
    });
  }

  function attachChannel(session, dc) {
    session.dc = dc;
    dc.binaryType = 'arraybuffer';
    dc.onopen = () => notifyEvent('open', session.clientId);
    dc.onclose = () => {
      if (sessions.get(session.clientId) === session) {
        notifyEvent('close', session.clientId);
        sessions.delete(session.clientId);
      }
    };
    dc.onerror = () => { /* 连接切换/关闭时的正常收尾，由 onclose / connectionState 处理 */ };
    dc.onmessage = (ev) => {
      handleChannelMessage(session, ev.data).catch((err) => {
        notifyEvent('error', session.clientId,
          { message: '处理 DataChannel 消息失败：' + (err && err.message ? err.message : err) });
      });
    };
  }

  async function handleAuth(session, msg) {
    const dc = session.dc;
    try {
      const { data } = await jsonFetch('/api/p2p/auth', {
        method: 'POST',
        cache: 'no-store',
        headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
        body: JSON.stringify({ client_id: session.authKey, pin: String(msg.pin || '') }),
      });
      sendControl(dc, {
        t: 'auth_res',
        id: msg.id,
        ok: !!data.ok,
        status: Number(data.status) || (data.ok ? 200 : 401),
        error: data.error || '',
        remaining: Number(data.remaining) || 0,
        retry_after: data.retry_after ? Number(data.retry_after) : 0,
      });
    } catch (err) {
      sendControl(dc, {
        t: 'auth_res', id: msg.id, ok: false, status: 503,
        error: '本机 P2P 鉴权服务不可达：' + (err && err.message ? err.message : err), remaining: 0,
      });
    }
  }

  async function handleRequest(session, msg) {
    const dc = session.dc;
    const rid = Number(msg.id);
    if (!Number.isFinite(rid) || rid < 0 || rid > 0xFFFFFFFF) return;
    if (!dc || dc.readyState !== 'open') return;
    if (session.aborts.has(rid)) return;
    const controller = new AbortController();
    session.aborts.set(rid, controller);
    const method = String(msg.method || 'GET').toUpperCase();
    const reqPath = String(msg.path || '');
    const headers = (msg.headers && typeof msg.headers === 'object') ? msg.headers : {};
    let sentRes = false;
    try {
      const res = await nativeFetch('/api/p2p/proxy', {
        method: 'POST',
        cache: 'no-store',
        signal: controller.signal,
        headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
        body: JSON.stringify({
          client_id: session.authKey, method, path: reqPath, headers,
          body_b64: (typeof msg.body_b64 === 'string') ? msg.body_b64 : '',
        }),
      });
      const metaB64 = res.headers.get('X-P2P-Meta') || '';
      let meta = { status: res.status, headers: {}, denied: false };
      if (metaB64) {
        try { meta = JSON.parse(b64ToUtf8(metaB64)); } catch (_) { /* 用默认 */ }
      }
      const status = Number(meta.status) || res.status || 502;
      const outHeaders = (meta.headers && typeof meta.headers === 'object') ? meta.headers : {};
      if (!dc || dc.readyState !== 'open') return;
      sendControl(dc, { t: 'res', id: rid, status, headers: outHeaders, denied: !!meta.denied });
      sentRes = true;
      if (!res.body) {
        sendControl(dc, { t: 'end', id: rid });
        return;
      }
      const reader = res.body.getReader();
      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          if (!value || !value.length) continue;
          for (let off = 0; off < value.length; off += CHUNK_SIZE) {
            if (session.cancelled.has(rid) || dc.readyState !== 'open') throw new Error('cancelled');
            await waitForBuffer(dc);
            const part = value.subarray(off, Math.min(value.length, off + CHUNK_SIZE));
            sendBinaryFrame(dc, rid, part);
          }
        }
      } finally {
        try { reader.releaseLock(); } catch (_) {}
      }
      if (!session.cancelled.has(rid) && dc.readyState === 'open') {
        sendControl(dc, { t: 'end', id: rid });
      }
    } catch (err) {
      if (session.cancelled.has(rid)) {
        // 手机端已取消：安静收尾，不再回错误帧
      } else if (!sentRes && dc && dc.readyState === 'open') {
        sendControl(dc, {
          t: 'err', id: rid, status: 502,
          error: '代理请求失败：' + (err && err.message ? err.message : err),
        });
      } else if (dc && dc.readyState === 'open') {
        sendControl(dc, { t: 'end', id: rid, aborted: true });
      }
    } finally {
      session.aborts.delete(rid);
      session.cancelled.delete(rid);
    }
  }

  async function handleChannelMessage(session, data) {
    if (typeof data !== 'string') return;      // 手机端只发文本控制帧
    let msg = null;
    try { msg = JSON.parse(data); } catch (_) { return; }
    if (!msg || typeof msg !== 'object') return;
    const type = String(msg.t || msg.type || '').toLowerCase();
    if (type === 'auth') {
      await handleAuth(session, msg);
    } else if (type === 'req') {
      handleRequest(session, msg).catch((err) => {
        notifyEvent('error', session.clientId,
          { message: '请求代理失败：' + (err && err.message ? err.message : err) });
      });
    } else if (type === 'cancel') {
      const rid = Number(msg.id);
      const controller = session.aborts.get(rid);
      if (controller) {
        session.cancelled.add(rid);
        try { controller.abort(); } catch (_) {}
      }
    } else if (type === 'relay_reset') {
      // 手机端重新连上中转：把本会话 host→client 的 seq 归零并重新发 hello（带新序号基准）
      if (session.dc && typeof session.dc.__resetSeq === 'function') session.dc.__resetSeq();
      sendControl(session.dc, { t: 'hello', relay: true, reset: true });
    } else if (type === 'ping') {
      sendControl(session.dc, { t: 'pong', id: msg.id });
    }
  }

  // --------------------------------------------------------------- 数据中转（TCP 8799 加速通道）
  // 蜂窝 IPv6 直连丢包严重时，手机端会改用 bridge 中转：用虚拟 DataChannel（接口同 RTCDataChannel）
  // 走 /bridge/relay/send + 长轮询 /bridge/relay/recv，复用全部 req/res/分片/cancel 逻辑。
  let relayCursor = 0;

  function bytesToB64(u8) {
    let bin = '';
    const step = 0x8000;
    for (let i = 0; i < u8.length; i += step) {
      bin += String.fromCharCode.apply(null, u8.subarray(i, i + step));
    }
    return btoa(bin);
  }

  function b64ToBytes(b64) {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) out[i] = bin.charCodeAt(i);
    return out;
  }

  function createRelayDc(clientId) {
    const queue = [];
    const listeners = new Map();
    let seq = 0;                       // 本会话 host→client 消息序号：POST 可并发，手机端按 seq 重排
    const dc = {
      __relay: true,
      readyState: 'open',
      binaryType: 'arraybuffer',
      bufferedAmountLowThreshold: 0,
      __buffered: 0,
      __inflight: 0,
      get bufferedAmount() { return dc.__buffered || 0; },
      addEventListener(type, fn) {
        if (typeof fn !== 'function') return;
        const arr = listeners.get(type) || [];
        arr.push(fn);
        listeners.set(type, arr);
      },
      removeEventListener(type, fn) {
        const arr = listeners.get(type);
        if (!arr) return;
        const i = arr.indexOf(fn);
        if (i >= 0) arr.splice(i, 1);
      },
      dispatchEvent(ev) {
        const arr = listeners.get(ev && ev.type) || [];
        for (const fn of arr.slice()) { try { fn(ev); } catch (_) {} }
        return true;
      },
      __resetSeq() { seq = 0; },
      send(data) {
        if (dc.readyState !== 'open') throw new Error('channel_closed');
        let item;
        if (typeof data === 'string') {
          item = { kind: 'txt', data, size: data.length };
        } else {
          const u8 = data instanceof ArrayBuffer
            ? new Uint8Array(data)
            : new Uint8Array(data.buffer || data, data.byteOffset || 0, data.byteLength || 0);
          item = { kind: 'bin', data: bytesToB64(u8), size: u8.length };
        }
        seq += 1;
        item.seq = seq;
        queue.push(item);
        dc.__buffered += item.size;
        pumpRelaySend(dc, clientId, queue);
      },
      close() {
        if (dc.readyState === 'closed') return;
        dc.readyState = 'closed';
        queue.length = 0;
        dc.__buffered = 0;
        try { if (typeof dc.onclose === 'function') dc.onclose({}); } catch (_) {}
      },
      __deliver(kind, data) {
        if (dc.readyState !== 'open') return;
        if (typeof dc.onmessage !== 'function') return;
        const payload = kind === 'bin' ? b64ToBytes(String(data || '')).buffer : String(data || '');
        try { dc.onmessage({ data: payload }); } catch (err) {
          notifyEvent('error', clientId, { message: '中转消息处理失败：' + (err && err.message ? err.message : err) });
        }
      },
    };
    return dc;
  }

  // 并发 POST（≤4 条在途，带 seq 供手机端重排）：串行时每条要等一次 host→Tokyo 往返（~430ms/128KB），
  // 并发后能跑满 PC 上行（~430KB/s）。
  function pumpRelaySend(dc, clientId, queue) {
    if (dc.readyState !== 'open' || !config) return;
    const MAX_PARALLEL = 4;
    while (queue.length && dc.__inflight < MAX_PARALLEL && dc.readyState === 'open') {
      const item = queue.shift();
      dc.__inflight += 1;
      (async () => {
        try {
          // 走本机 Python 转发（直连自建信标服务，绕开系统代理）：宿主页 Edge 的系统代理(Clash)会把直连 HTTP 拖慢好几倍
          const res = await nativeFetch('/api/p2p/relay/send', {
            method: 'POST',
            cache: 'no-store',
            headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
            body: JSON.stringify({
              client_id: clientId, kind: item.kind, data: item.data, seq: item.seq,
            }),
          });
          let j = null;
          try { j = await res.json(); } catch (_) { j = null; }
          if (!res.ok || !j || !j.ok) throw new Error('relay_send_failed_' + res.status);
        } catch (err) {
          // 中转发送失败 → 该会话断开（客户端会自动重连；然后重新选路）
          try { dc.close(); } catch (_) {}
        } finally {
          dc.__inflight = Math.max(0, dc.__inflight - 1);
          dc.__buffered = Math.max(0, (dc.__buffered || 0) - item.size);
          try { dc.dispatchEvent({ type: 'bufferedamountlow' }); } catch (_) {}
          if (queue.length && dc.readyState === 'open') pumpRelaySend(dc, clientId, queue);
        }
      })();
    }
  }

  function relaySessionFor(clientId) {
    let s = sessions.get(clientId);
    if (s && s.dc && s.dc.readyState === 'open' && s.relay) return s;
    if (s) closeSession(clientId, s);
    while (sessions.size >= MAX_SESSIONS) {
      const oldestKey = sessions.keys().next().value;
      closeSession(oldestKey, sessions.get(oldestKey));
    }
    const dc = createRelayDc(clientId);
    const session = {
      clientId, authKey: 'r.' + randomHex(10), pc: null, dc, remoteReady: true,
      iceQueue: [], aborts: new Map(), cancelled: new Set(), relay: true,
    };
    attachChannel(session, dc);
    sessions.set(clientId, session);
    notifyEvent('open', clientId);
    // 告诉手机端「这是宿主页重启后的全新中转会话」：已认证的客户端收到后会主动重连重认证
    try { dc.send(JSON.stringify({ t: 'hello', relay: true })); } catch (_) {}
    return session;
  }

  async function relayPollLoop() {
    while (!stopped) {
      if (!config || !config.bridge_url || !config.code || !config.host_secret) {
        await sleep(300);
        continue;
      }
      try {
        const url = `/api/p2p/relay/recv?after=${relayCursor}&wait=15`;
        const res = await nativeFetch(url, {
          cache: 'no-store',
          headers: { 'X-PhotoSorter': '1' },
        });
        let data = null;
        try { data = await res.json(); } catch (_) { data = null; }
        if (!res.ok || !data || !data.ok) {
          if (data && data.status === 404) {
            // 房间没了（bridge 重启/过期）：立刻催本机重新登记，几分钟内恢复房间
            await nativeFetch('/api/p2p/refresh', {
              method: 'POST', cache: 'no-store',
              headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
              body: '{}',
            }).catch(() => {});
            await sleep(700);
            continue;
          }
          await sleep(500);
          continue;
        }
        const messages = Array.isArray(data.messages) ? data.messages : [];
        for (const msg of messages) {
          const sid = String(msg.from || '').trim();
          if (!sid || sid === 'host') continue;
          const session = relaySessionFor(sid);
          if (msg.kind === 'bin') session.dc.__deliver('bin', msg.data);
          else session.dc.__deliver('txt', msg.data);
        }
        const cur = Number(data.cursor) || 0;
        if (cur > relayCursor) relayCursor = cur;
        if (!messages.length) await sleep(30);
      } catch (_) {
        await sleep(500);
      }
    }
  }

  async function main() {
    notifyEvent('ready');
    for (let i = 0; i < 30; i += 1) {
      if (await loadConfig()) break;
      await sleep(500);
    }
    await pollSignals();
  }

  setInterval(() => { loadConfig().catch(() => {}); }, 1000);
  setInterval(() => { pollSignals().catch(() => {}); }, 220);
  setInterval(() => {
    const ids = [];
    for (const session of sessions.values()) {
      if (session.dc && session.dc.readyState === 'open') ids.push(session.clientId);
    }
    notifyEvent('sync', '', { client_ids: ids });
  }, 2000);
  window.addEventListener('beforeunload', () => { stopped = true; });

  window.__webrtcHost = {
    get config() { return config; },
    get sessions() { return sessions; },
    get cursor() { return cursor; },
  };

  main().catch((err) => setStatus('宿主页启动异常：' + (err && err.message ? err.message : err)));
})();
