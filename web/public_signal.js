/* 照片筛选器 · 公共免费信令（手机端/浏览器 JS 版）
 *
 * 与 public_signal.py、PublicSignalClient.java 完全互通的线协议：
 *   topic = "photosorter/v1/" + sha256("ps-topic:" + CODE).hex()[:24]
 *   key   = HKDF-SHA256(ikm=CODE.upper(), salt="photosorter-signal-v1", info="e2e-key", len=32)
 *   wire  = {"v":1,"id":hex,"n":b64(nonce12),"c":b64(AES-256-GCM(key, nonce, json, aad=topic))}
 * 传输：公共免费 MQTT Broker over WebSocket（wss，无需账号/零私钥，多节点自动切换）。
 *
 * 对 p2p_client.js 暴露一个 bridgeUrl="public" 的桥接传输层：把原来发往 bridge_server 的
 * /bridge/resolve、/bridge/signal、/bridge/signal/ack 请求在本地用 MQTT+端到端加密实现，
 * 调用方（P2PClientInstance 等）无需关心底层。
 */
(() => {
  'use strict';

  const TOPIC_PREFIX = 'photosorter/v1/';
  const SALT = 'photosorter-signal-v1';
  const INFO = 'e2e-key';
  const DEFAULT_BROKERS = [
    'wss://broker.emqx.io:8084/mqtt',
    'wss://broker.hivemq.com:8884/mqtt',
  ];
  const te = new TextEncoder();
  const td = new TextDecoder();
  const inflightSessions = new Map();

  function utf8(s) { return te.encode(String(s)); }
  function b64(bytes) {
    let bin = '';
    const arr = new Uint8Array(bytes);
    for (let i = 0; i < arr.length; i += 1) bin += String.fromCharCode(arr[i]);
    return btoa(bin);
  }
  function unb64(text) {
    const bin = atob(String(text || ''));
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) out[i] = bin.charCodeAt(i);
    return out;
  }
  function hex(bytes) {
    let out = '';
    const arr = new Uint8Array(bytes);
    for (let i = 0; i < arr.length; i += 1) out += arr[i].toString(16).padStart(2, '0');
    return out;
  }
  function randomBytes(n) {
    const out = new Uint8Array(n);
    if (window.crypto && crypto.getRandomValues) crypto.getRandomValues(out);
    else for (let i = 0; i < n; i += 1) out[i] = Math.floor(Math.random() * 256);
    return out;
  }
  function normCode(raw) { return String(raw || '').trim().toUpperCase(); }
  function isPublicBridge(url) {
    const text = String(url || '').trim().toLowerCase();
    return text === 'public' || text === 'public:' || text === 'public://' || text === 'public-signal';
  }

  async function sha256Hex(text) {
    const buf = await crypto.subtle.digest('SHA-256', utf8(text));
    return hex(buf);
  }

  async function signalTopic(code) {
    return TOPIC_PREFIX + (await sha256Hex('ps-topic:' + normCode(code))).slice(0, 24);
  }

  async function deriveKey(code) {
    if (!window.crypto || !crypto.subtle) throw new Error('当前环境不支持 WebCrypto（需要安全上下文）');
    const base = await crypto.subtle.importKey('raw', utf8(normCode(code)), 'HKDF', false, ['deriveKey']);
    return crypto.subtle.deriveKey(
      { name: 'HKDF', hash: 'SHA-256', salt: utf8(SALT), info: utf8(INFO) },
      base, { name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt']);
  }

  async function sealSignal(code, topic, obj) {
    const key = await deriveKey(code);
    const nonce = randomBytes(12);
    const pt = utf8(JSON.stringify(obj));
    const ctBuf = await crypto.subtle.encrypt(
      { name: 'AES-GCM', iv: nonce, additionalData: utf8(topic), tagLength: 128 }, key, pt);
    return JSON.stringify({ v: 1, id: hex(randomBytes(8)), n: b64(nonce), c: b64(ctBuf) });
  }

  async function openSignal(code, topic, wireText) {
    try {
      const wire = JSON.parse(typeof wireText === 'string' ? wireText : td.decode(wireText));
      if (!wire || Number(wire.v) !== 1) return null;
      const nonce = unb64(wire.n);
      const ct = unb64(wire.c);
      if (nonce.length !== 12 || ct.length < 16) return null;
      const key = await deriveKey(code);
      const ptBuf = await crypto.subtle.decrypt(
        { name: 'AES-GCM', iv: nonce, additionalData: utf8(topic), tagLength: 128 }, key, ct);
      const obj = JSON.parse(td.decode(ptBuf));
      return obj && typeof obj === 'object' ? obj : null;
    } catch (_) { return null; }
  }

  // ------------------------------------------------------------------ MQTT 3.1.1 over WebSocket
  function mqttRemaining(n) {
    const out = [];
    let x = n;
    do {
      let byte = x % 128;
      x = Math.floor(x / 128);
      if (x > 0) byte |= 0x80;
      out.push(byte);
    } while (x > 0);
    return new Uint8Array(out);
  }
  function mqttUtf8(text) {
    const raw = utf8(text);
    const out = new Uint8Array(2 + raw.length);
    out[0] = (raw.length >> 8) & 0xff;
    out[1] = raw.length & 0xff;
    out.set(raw, 2);
    return out;
  }
  function concatBytes(parts) {
    let len = 0;
    for (const p of parts) len += p.length;
    const out = new Uint8Array(len);
    let off = 0;
    for (const p of parts) { out.set(p, off); off += p.length; }
    return out;
  }
  function mqttPacket(typeFlags, body) {
    return concatBytes([new Uint8Array([typeFlags]), mqttRemaining(body.length), body]);
  }

  class WsMqtt {
    constructor(opts) {
      this.brokers = (opts && opts.brokers) || DEFAULT_BROKERS.slice();
      this.clientId = (opts && opts.clientId) || ('ps-' + hex(randomBytes(8)));
      this.handlers = new Map();          // topic -> Set(fn(text))
      this.connected = false;
      this.ws = null;
      this.brokerIndex = 0;
      this.currentBroker = '';
      this._stopped = false;
      this._pendingPubs = [];
      this._pingTimer = null;
      this._retryTimer = null;
      this._connectWaiters = [];
      this.onState = (opts && opts.onState) || null;
    }
    start() {
      if (this._stopped) return;
      this._connectNext();
      return this;
    }
    stop() {
      this._stopped = true;
      clearInterval(this._pingTimer);
      clearTimeout(this._retryTimer);
      this._closeSocket();
    }
    _closeSocket() {
      try { if (this.ws) this.ws.close(); } catch (_) {}
      this.ws = null;
      this.connected = false;
    }
    whenConnected(timeoutMs) {
      if (this.connected) return Promise.resolve(true);
      return new Promise((resolve) => {
        let done = false;
        const finish = (ok) => { if (!done) { done = true; resolve(ok); } };
        this._connectWaiters.push(finish);
        setTimeout(() => finish(this.connected), Math.max(500, timeoutMs || 5000));
      });
    }
    _notifyConnect(ok) {
      const list = this._connectWaiters.splice(0);
      for (const fn of list) { try { fn(ok); } catch (_) {} }
    }
    _connectNext() {
      if (this._stopped) return;
      if (typeof WebSocket === 'undefined') { this._retryLater(); return; }
      const url = this.brokers[this.brokerIndex % this.brokers.length];
      const idx = this.brokerIndex;
      let opened = false;
      let ws;
      try { ws = new WebSocket(url, ['mqtt']); ws.binaryType = 'arraybuffer'; } catch (_) {
        this.brokerIndex += 1; this._retryLater(); return;
      }
      this.ws = ws;
      const timer = setTimeout(() => { try { if (!opened) ws.close(); } catch (_) {} }, 8000);
      ws.onopen = () => {
        opened = true; clearTimeout(timer);
        const cid = mqttUtf8(this.clientId);
        const body = concatBytes([mqttUtf8('MQTT'), new Uint8Array([4, 0x02, 0, 50]), cid]);
        try { ws.send(mqttPacket(0x10, body)); } catch (_) { this._closeSocket(); this._retryLater(); }
      };
      ws.onmessage = (ev) => {
        const buf = ev.data instanceof ArrayBuffer ? new Uint8Array(ev.data)
          : (typeof ev.data === 'string' ? utf8(ev.data) : new Uint8Array(ev.data));
        this._feed(buf);
      };
      ws.onerror = () => {};
      ws.onclose = () => {
        clearTimeout(timer);
        if (this.ws !== ws) return;
        const wasConnected = this.connected;
        this.ws = null;
        this.connected = false;
        if (wasConnected) this._notifyConnect(false);
        if (!this._stopped) {
          this.brokerIndex = idx + 1;
          this._retryLater(wasConnected ? 400 : 150);
        }
      };
    }
    _retryLater(ms) {
      clearTimeout(this._retryTimer);
      this._retryTimer = setTimeout(() => this._connectNext(), ms || 1200);
    }
    _feed(data) {
      this._recvBuf = this._recvBuf ? concatBytes([this._recvBuf, data]) : data;
      for (;;) {
        const buf = this._recvBuf;
        if (buf.length < 2) return;
        let mult = 1; let len = 0; let pos = 1; let ok = false;
        for (;;) {
          if (pos >= buf.length) return;
          const byte = buf[pos]; pos += 1;
          len += (byte & 0x7f) * mult;
          if (!(byte & 0x80)) { ok = true; break; }
          mult *= 128;
          if (mult > 128 * 128 * 128) return;
        }
        if (!ok || buf.length < pos + len) return;
        const first = buf[0];
        const body = buf.slice(pos, pos + len);
        this._recvBuf = buf.slice(pos + len);
        this._handlePacket(first, body);
      }
    }
    _handlePacket(first, body) {
      const kind = first >> 4;
      if (kind === 2) {                       // CONNACK
        const rc = body.length >= 2 ? body[1] : 1;
        if (rc !== 0) { this._closeSocket(); this.brokerIndex += 1; this._retryLater(500); return; }
        this.connected = true;
        this.currentBroker = this.brokers[this.brokerIndex % this.brokers.length] || '';
        this._sendSubscribeAll();
        const pending = this._pendingPubs.splice(0);
        for (const p of pending) this._sendPublish(p.topic, p.payload);
        clearInterval(this._pingTimer);
        this._pingTimer = setInterval(() => {
          if (this.connected && this.ws) { try { this.ws.send(new Uint8Array([0xc0, 0x00])); } catch (_) {} }
        }, 25000);
        this._notifyConnect(true);
        if (this.onState) { try { this.onState(true, this.currentBroker); } catch (_) {} }
      } else if (kind === 3) {                // PUBLISH
        try {
          const tlen = (body[0] << 8) | body[1];
          const topic = td.decode(body.slice(2, 2 + tlen));
          const qos = (first & 0x06) >> 1;
          let off = 2 + tlen;
          if (qos > 0) off += 2;
          const text = td.decode(body.slice(off));
          const set = this.handlers.get(topic);
          if (set) for (const fn of Array.from(set)) { try { fn(text); } catch (_) {} }
        } catch (_) {}
      }
    }
    _sendSubscribeAll() {
      let pid = 1;
      for (const topic of this.handlers.keys()) {
        const body = concatBytes([new Uint8Array([0, pid & 0xff]), mqttUtf8(topic), new Uint8Array([0])]);
        try { this.ws.send(mqttPacket(0x82, body)); } catch (_) {}
        pid += 1;
      }
    }
    _sendPublish(topic, text) {
      if (!this.connected || !this.ws) return false;
      try {
        const payload = utf8(text);
        const body = concatBytes([mqttUtf8(topic), payload]);
        this.ws.send(mqttPacket(0x30, body));
        return true;
      } catch (_) { return false; }
    }
    subscribe(topic, fn) {
      let set = this.handlers.get(topic);
      const fresh = !set;
      if (!set) { set = new Set(); this.handlers.set(topic, set); }
      set.add(fn);
      if (fresh && this.connected) this._sendSubscribeAll();
    }
    publish(topic, text) {
      if (this._sendPublish(topic, text)) return true;
      if (this._pendingPubs.length < 200) this._pendingPubs.push({ topic, text });
      return false;
    }
  }

  // ------------------------------------------------------------------ 公共信令会话（按配对码共享）
  class PublicSignalSession {
    constructor(code, opts) {
      this.code = normCode(code);
      this.opts = opts || {};
      this.topicPromise = signalTopic(this.code);
      this.topic = '';
      this.keyPromise = deriveKey(this.code);
      this.seq = 0;                                   // 全局收到的 host→client 信令序号
      this.hostMsgs = [];                             // {id, client_id:'host', from_role:'host', to_client, payload, ts}
      this.resolveWaiters = new Map();                // rid -> {resolve, timer}
      this.mqtt = new WsMqtt({ brokers: this.opts.brokers, onState: (ok, b) => {
        this.connected = ok; this.broker = b || '';
      }});
      this.started = false;
      this.startedPromise = null;
    }
    start() {
      if (this.startedPromise) return this.startedPromise;
      this.startedPromise = (async () => {
        this.topic = await this.topicPromise;
        this.mqtt.subscribe(this.topic, (text) => this._onMessage(text));
        this.mqtt.start();
        this.started = true;
        return this;
      })();
      return this.startedPromise;
    }
    _onMessage(text) {
      // 解密是异步的：串行队列保证同一会话内消息顺序
      this._chain = (this._chain || Promise.resolve()).then(() => this._handleWire(text)).catch(() => {});
    }
    async _handleWire(text) {
      let wireObj = null;
      try { wireObj = JSON.parse(text); } catch (_) { return; }
      if (!wireObj || Number(wireObj.v) !== 1) return;
      const plain = await openSignal(this.code, this.topic, text);
      if (!plain) return;
      const kind = String(plain.t || '').toLowerCase();
      if (kind === 'resolve_ok') {
        const rid = String(plain.rid || '');
        const waiter = this.resolveWaiters.get(rid);
        if (waiter) {
          clearTimeout(waiter.timer);
          this.resolveWaiters.delete(rid);
          waiter.resolve(plain);
        }
        return;
      }
      if (kind !== 'sig') return;
      if (String(plain.from || '') !== 'host') return;
      const payload = plain.payload && typeof plain.payload === 'object' ? plain.payload : null;
      if (!payload) return;
      this.seq += 1;
      this.hostMsgs.push({
        id: this.seq, from: 'host', from_role: 'host', to: 'client', to_role: 'client',
        client_id: 'host', to_client: String(plain.to_client || ''),
        payload, ts: Date.now() / 1000,
      });
      if (this.hostMsgs.length > 400) this.hostMsgs.splice(0, this.hostMsgs.length - 400);
    }
    async publishEnvelope(obj) {
      if (!this.topic) this.topic = await this.topicPromise;
      const wire = await sealSignal(this.code, this.topic, obj);
      this.mqtt.publish(this.topic, wire);
      return true;
    }
    async resolve(timeoutMs, signal) {
      await this.start();
      const ok = await this.mqtt.whenConnected(4000);
      if (!ok && !this.mqtt.connected) { /* 仍发一次：断线时排队（最多 4s） */ }
      const rid = hex(randomBytes(8));
      const reply = await new Promise((resolve) => {
        const timer = setTimeout(() => {
          this.resolveWaiters.delete(rid);
          resolve(null);
        }, Math.max(1500, timeoutMs || 6000));
        const onAbort = () => {
          clearTimeout(timer); this.resolveWaiters.delete(rid);
          const err = new Error('Aborted'); err.name = 'AbortError'; resolve({ __aborted: true, err });
        };
        if (signal) {
          if (signal.aborted) { onAbort(); return; }
          signal.addEventListener('abort', onAbort, { once: true });
        }
        this.resolveWaiters.set(rid, { resolve, timer: setTimeout(() => {}, 0) });
        this.publishEnvelope({ t: 'resolve', rid }).catch(() => {});
      });
      return reply;
    }
    pollClient(clientId, after) {
      const msgs = [];
      for (const m of this.hostMsgs) {
        if (m.id <= after) continue;
        if (m.to_client && m.to_client !== clientId) continue;
        msgs.push(m);
      }
      return {
        ok: true, code: this.code, messages: msgs,
        next: msgs.length ? msgs[msgs.length - 1].id : after,
        latest_id: this.seq, expires_in: 0,
      };
    }
    ackClient(clientId, upTo) {
      const before = this.hostMsgs.length;
      this.hostMsgs = this.hostMsgs.filter((m) => !(
        m.id <= upTo && (!m.to_client || m.to_client === clientId)));
      return { ok: true, code: this.code, removed: before - this.hostMsgs.length,
               queued: this.hostMsgs.length };
    }
  }

  function getSession(code, opts) {
    const key = normCode(code);
    let sess = inflightSessions.get(key);
    if (!sess) {
      sess = new PublicSignalSession(key, opts);
      inflightSessions.set(key, sess);
    }
    return sess;
  }

  function jsonResponse(status, obj) {
    const text = JSON.stringify(obj);
    return {
      ok: status >= 200 && status < 300,
      status,
      json: async () => obj,
      text: async () => text,
    };
  }

  /** 解析 bridgeUrl="public" 下的请求，全部走公共 MQTT + 端到端加密。 */
  async function request(inst, url, init) {
    const opts = init || {};
    const method = String(opts.method || 'GET').toUpperCase();
    let pathname = '';
    let query = new URLSearchParams();
    try {
      const raw = String(url || '');
      const cut = raw.indexOf('/bridge/');
      const pathAndQuery = cut >= 0 ? raw.slice(cut) : raw.replace(/^public:?\/?/, '/');
      const parsed = new URL(pathAndQuery, location.href);
      pathname = parsed.pathname;
      query = parsed.searchParams;
    } catch (_) { return jsonResponse(400, { ok: false, error: '公共信令请求地址非法' }); }
    const code = String(inst && inst.code ? inst.code : (query.get('code') || '')).trim().toUpperCase();
    if (inst && isPublicBridge(inst.bridgeUrl)) {
      // 已在公共模式：继续
    }
    if (!code) return jsonResponse(400, { ok: false, error: '缺少配对码' });
    const sess = getSession(code);
    if (method === 'GET' && pathname === '/bridge/resolve') {
      for (let attempt = 0; attempt < 2; attempt += 1) {
        const reply = await sess.resolve(6000, opts.signal);
        if (reply && reply.__aborted) throw reply.err;
        if (reply && reply.ok) {
          const out = Object.assign({}, reply);
          delete out.t; delete out.rid;
          return jsonResponse(200, out);
        }
        if (reply && reply.ok === false) {
          return jsonResponse(404, { ok: false, error: reply.error || '配对码不存在或已过期' });
        }
        if (opts.signal && opts.signal.aborted) {
          const err = new Error('Aborted'); err.name = 'AbortError'; throw err;
        }
      }
      return jsonResponse(504, { ok: false, error: '公共信令超时（未找到主机或网络不可达）' });
    }
    if (method === 'POST' && pathname === '/bridge/signal') {
      let body = {};
      try { body = JSON.parse(opts.body || '{}'); } catch (_) { body = {}; }
      const from = String(body.from || body.role || 'client').toLowerCase();
      const payload = body.payload && typeof body.payload === 'object' ? body.payload : {};
      await sess.start();
      sess.mqtt.whenConnected(3500);
      if (from === 'client') {
        const cid = String(body.client_id || (inst && inst.clientId) || '');
        if (!cid) return jsonResponse(400, { ok: false, error: '缺少 client_id' });
        try {
          await sess.publishEnvelope({ t: 'sig', from: 'client', client_id: cid,
                                       to_client: 'host', payload });
        } catch (e) {
          return jsonResponse(503, { ok: false, error: String(e && e.message || e) });
        }
        return jsonResponse(200, { ok: true, id: 0, queued: 1, via: 'public-mqtt' });
      }
      return jsonResponse(403, { ok: false, error: '公共模式下客户端不能以 host 身份发信令' });
    }
    if (method === 'GET' && pathname === '/bridge/signal') {
      const role = String(query.get('role') || '').toLowerCase();
      const after = Math.max(0, parseInt(query.get('after') || '0', 10) || 0);
      if (role !== 'client') {
        return jsonResponse(200, { ok: true, code, messages: [], next: after, latest_id: after, expires_in: 0 });
      }
      await sess.start();
      sess.mqtt.whenConnected(1500);
      const clientId = String(query.get('client_id') || (inst && inst.clientId) || '');
      return jsonResponse(200, sess.pollClient(clientId, after));
    }
    if (method === 'POST' && pathname === '/bridge/signal/ack') {
      let body = {};
      try { body = JSON.parse(opts.body || '{}'); } catch (_) { body = {}; }
      const sess2 = getSession(code);
      const clientId = String(body.client_id || (inst && inst.clientId) || '');
      const upTo = Number(body.up_to !== undefined ? body.up_to : body.after) || 0;
      return jsonResponse(200, sess2.ackClient(clientId, upTo));
    }
    return jsonResponse(404, { ok: false, error: '公共信令不支持的接口：' + pathname });
  }

  window.PublicSignal = {
    version: 1,
    DEFAULT_BROKERS,
    isPublicBridge,
    signalTopic,
    deriveKey,
    sealSignal,
    openSignal,
    getSession,
    request,
    _hex: hex,
  };
})();
