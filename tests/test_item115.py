# -*- coding: utf-8 -*-
"""Item 115/116 后端专项测试：断点续分、系统实体库互通/置顶/不可删、目标直投去重入账、
照片信息/重命名账本同步、开机自启/后台静默设置、公共免费 ntfy 信标适配。"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import autostart
import config as config_mod
import lan_access
import library
import p2p_host
import paths
import public_beacon
import server


def make_png(path: Path, color=(10, 120, 200), size=(320, 240)):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(str(path), "PNG")
    return path


class ServerHarness:
    def __init__(self, startup_manager=None):
        self.tmp = Path(tempfile.mkdtemp(prefix="ps-item115-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        paths.ensure_app_dirs(self.home)
        self.state = server.AppState(
            paths.config_file(self.home), self.home, log=lambda _m: None,
            load_last=False, startup_manager=startup_manager)
        self.state.open_library(str(self.lib))
        self.httpd = server.make_server(self.state, port=0)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self._conn = None

    def close(self):
        try:
            if self._conn is not None:
                self._conn.close()
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=5)
            import shutil
            shutil.rmtree(self.tmp, ignore_errors=True)

    def request(self, method, path, body=None, headers=None):
        h = dict(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            conn.request(method, path, body=body, headers=h)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, raw
        finally:
            conn.close()

    def jget(self, path):
        status, raw = self.request("GET", path)
        return status, json.loads(raw.decode("utf-8") or "{}")

    def jpost(self, path, payload=None):
        status, raw = self.request(
            "POST", path, {} if payload is None else payload,
            headers={"X-PhotoSorter": "1"})
        return status, json.loads(raw.decode("utf-8") or "{}")

    def upload_feed(self, path: Path, name=None, target=None, source=None, raw=None):
        data = raw if raw is not None else path.read_bytes()
        q = {"name": name or path.name, "mtime": str(int(path.stat().st_mtime * 1000)),
             "refresh": "1"}
        if target is not None:
            q["target"] = target
        if source is not None:
            q["source"] = source
        qs = urllib.parse.urlencode(q)
        status, body = self.request(
            "POST", "/api/feed/upload?" + qs, data,
            headers={"X-PhotoSorter": "1", "Content-Type": "application/octet-stream"})
        return status, json.loads(body.decode("utf-8") or "{}")


class SystemLibraryInteropTests(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()
        self.lib = self.h.lib
        make_png(self.lib / "人物" / "甲.png", (200, 30, 30))
        make_png(self.lib / "人物" / "乙.png", (30, 200, 30))
        self.h.state.refresh()
        self.h.state.save_categories([
            {"name": "人物", "folder": "人物", "hotkey": "1"}])

    def tearDown(self):
        self.h.close()

    def test_targets_pinned_order_and_system_folders_move_copy_undo(self):
        status, data = self.h.jget("/api/targets")
        self.assertEqual(status, 200)
        paths_order = [t["path"] for t in data["targets"]]
        self.assertEqual(paths_order[:4], ["未分类", "收藏夹", "__action:trash", "__action:skip"])
        kinds = [t.get("kind") for t in data["targets"][:4]]
        self.assertEqual(kinds, ["unclassified", "favorites", "trash", "skip"])
        for t in data["targets"][:4]:
            self.assertTrue(t["pinned"] and t["system"])
        self.assertIn("人物", paths_order)
        self.assertIsInstance(data.get("actions"), list)
        # 配置了动作槽位时 actions 带出 __action:* 及其热键
        self.h.state.save_categories([
            {"name": "人物", "folder": "人物", "hotkey": "1"},
            {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "2"},
        ])
        status, data2 = self.h.jget("/api/targets")
        self.assertEqual(status, 200)
        self.assertEqual(data2["actions"][0]["path"], config_mod.ACTION_TRASH)
        self.assertEqual(data2["actions"][0]["hotkey"], "2")

        id_a = library.photo_id("人物/甲.png")
        # 人物 → 未分类（move）→ 在 未分类 文件夹里，可撤回
        status, data = self.h.jpost("/api/classify", {
            "id": id_a, "target": "未分类", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "未分类" / "甲.png").is_file())
        self.assertFalse((self.lib / "人物" / "甲.png").exists())
        status, undo = self.h.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "人物" / "甲.png").is_file())

        # 人物 → 收藏夹 实体目标：move 会把文件移动进 收藏夹（区别于 __action:favorite 复制）
        status, data = self.h.jpost("/api/classify", {
            "id": id_a, "target": "收藏夹", "mode": "copy"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "人物" / "甲.png").is_file())
        self.assertTrue((self.lib / "收藏夹" / "甲.png").is_file())
        status, undo = self.h.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((self.lib / "收藏夹" / "甲.png").exists())

        # 收藏夹 → 人物 move：系统实体库彼此可以互相归类移动
        status, data = self.h.jpost("/api/classify", {
            "id": id_a, "target": "收藏夹", "mode": "copy"})
        self.assertEqual(status, 200, data)
        fav_id = library.photo_id("收藏夹/甲.png")
        status, data = self.h.jpost("/api/classify", {
            "id": fav_id, "target": "人物", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertFalse((self.lib / "收藏夹" / "甲.png").exists())
        self.assertTrue((self.lib / "人物" / "甲 (2).png").is_file())

        # 分类到回收站（__action:trash）后再从回收站还原，仍属原有链路
        id_b = library.photo_id("人物/乙.png")
        status, data = self.h.jpost("/api/classify", {
            "id": id_b, "target": "__action:trash", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data.get("action"), "__action:trash")
        self.assertFalse((self.lib / "人物" / "乙.png").exists())
        status, undo = self.h.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "人物" / "乙.png").is_file())

    def test_system_libraries_cannot_be_deleted(self):
        # 配置里强行绑定系统动作槽位，删除接口必须 403 且保留
        self.h.state.save_categories([
            {"name": "人物", "folder": "人物", "hotkey": "1"},
            {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "2"},
            {"name": "跳过", "folder": config_mod.ACTION_SKIP, "hotkey": "3"},
        ])
        action_ids = [c["id"] for c in self.h.state.categories
                      if str(c.get("folder") or "").startswith("__action:")]
        self.assertEqual(len(action_ids), 2)
        for key in action_ids + ["2", "3"]:
            status, data = self.h.jpost("/api/category/delete", {"slot": key})
            self.assertEqual(status, 403, (key, data))
        status, data = self.h.jpost("/api/slot/remove", {"slot": action_ids[0]})
        self.assertEqual(status, 403, data)
        self.assertIn(config_mod.ACTION_TRASH,
                      [c["folder"] for c in self.h.state.categories])
        for rel in ("未分类", "收藏夹", ".photo-sorter-trash", " 未分类 "):
            status, data = self.h.jpost("/api/dir/delete", {"rel": rel})
            self.assertEqual(status, 403, (rel, data))
        status, data = self.h.jpost("/api/subalbum/delete", {"rel": "未分类/x"})
        self.assertEqual(status, 403, data)
        self.assertTrue((self.lib / "人物" / "甲.png").is_file())

    def test_rename_syncs_category_cover_and_classify_breakpoint(self):
        # Item 116 P3-4：重命名后同步 category_covers 与 classify_breakpoints 的旧 rel，其余条目不动
        self.h.state.config.set_category_cover(self.lib, "人物", "人物/甲.png")
        self.h.state.config.set_category_cover(self.lib, "其它", "人物/乙.png")
        self.h.state.config.set_breakpoint(self.lib, "人物/甲.png")
        status, data = self.h.jpost("/api/photo/rename", {
            "id": library.photo_id("人物/甲.png"), "name": "甲改.png"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "人物" / "甲改.png").is_file())
        reloaded = config_mod.Config.load(paths.config_file(self.h.home))
        covers = reloaded.category_covers_for(self.lib)
        self.assertEqual(covers.get("人物"), "人物/甲改.png")
        self.assertEqual(covers.get("其它"), "人物/乙.png")
        self.assertEqual((reloaded.get_breakpoint(self.lib) or {}).get("rel"),
                         "人物/甲改.png")
        # 再重命名回旧名：封面与断点同样跟随，验证 remap 可重复生效
        status, data = self.h.jpost("/api/photo/rename", {
            "id": library.photo_id("人物/甲改.png"), "name": "甲.png"})
        self.assertEqual(status, 200, data)
        reloaded2 = config_mod.Config.load(paths.config_file(self.h.home))
        self.assertEqual(reloaded2.category_covers_for(self.lib).get("人物"), "人物/甲.png")
        self.assertEqual((reloaded2.get_breakpoint(self.lib) or {}).get("rel"), "人物/甲.png")


class FeedImportAndInfoTests(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()
        self.lib = self.h.lib
        self.h.state.save_categories([
            {"name": "人物", "folder": "人物", "hotkey": "1"}])
        self.src = self.h.tmp / "src.png"
        make_png(self.src, (90, 180, 30), size=(640, 480))

    def tearDown(self):
        self.h.close()

    def test_direct_target_upload_dedupe_and_ledger(self):
        # 直投指定图库（多级子路径自动创建）→ 落盘到该目录 + 账本入账
        status, data = self.h.upload_feed(self.src, name="直投.png", target="人物/旅行",
                                          source="手机导入")
        self.assertEqual(status, 200, data)
        self.assertFalse(data["duplicate"])
        self.assertEqual(data["rel"], "人物/旅行/直投.png")
        self.assertEqual(data["target"], "人物/旅行")
        self.assertTrue((self.lib / "人物" / "旅行" / "直投.png").is_file())
        sha = hashlib.sha256(self.src.read_bytes()).hexdigest()
        self.assertEqual(data["sha256"], sha)
        led = self.h.state.ledger()
        row = led.get(sha)
        self.assertEqual(row["rel_path"], "人物/旅行/直投.png")
        self.assertEqual(row["source"], "手机导入")
        # 相同内容再次直投其它目标 → SHA-256 严格去重跳过，不新增文件
        status, dup = self.h.upload_feed(self.src, name="副本.png", target="未分类")
        self.assertEqual(status, 200, dup)
        self.assertTrue(dup["duplicate"] and dup["skipped"])
        self.assertEqual(dup["rel"], "人物/旅行/直投.png")
        self.assertFalse((self.lib / "未分类" / "副本.png").exists())
        # 非法/不存在的目标图库拒绝
        status, bad = self.h.upload_feed(self.src, name="x.png", target="不存在/子")
        self.assertEqual(status, 404, bad)
        # 普通投喂（不带 target）仍进 未分类 且允许同名不同内容递增
        src2 = self.h.tmp / "src2.png"
        make_png(src2, (200, 100, 20), size=(100, 100))
        status, d2 = self.h.upload_feed(src2, name="普通.png")
        self.assertEqual(status, 200, d2)
        self.assertEqual(d2["rel"], "未分类/普通.png")
        self.assertTrue((self.lib / "未分类" / "普通.png").is_file())

    def test_photo_info_rename_updates_ledger_and_index(self):
        status, up = self.h.upload_feed(self.src, name="旧名.png", target="未分类",
                                        source="相机导入")
        self.assertEqual(status, 200, up)
        old_rel = "未分类/旧名.png"
        photo_id = library.photo_id(old_rel)
        status, info = self.h.jget("/api/photo/info?id=" + urllib.parse.quote(photo_id))
        self.assertEqual(status, 200, info)
        p = info["photo"]
        self.assertEqual(p["name"], "旧名.png")
        self.assertEqual(p["rel"], old_rel)
        self.assertEqual(p["width"], 640)
        self.assertEqual(p["height"], 480)
        self.assertEqual(p["resolution"], "640 × 480")
        self.assertTrue(p["path"].endswith("旧名.png"))
        self.assertIn("size", p)
        self.assertEqual(p["camera"], library.META_DEFAULT_CAMERA)
        self.assertEqual(p["location"], library.META_DEFAULT_LOCATION)
        self.assertEqual(p["source"], "相机导入")
        self.assertTrue(p["taken_at"])
        self.assertTrue(p["modified_at"])
        # 重命名：扩展名保留、索引/账本/缓存同步更新，旧路径消失
        status, ren = self.h.jpost("/api/photo/rename", {"id": photo_id, "name": "新名"})
        self.assertEqual(status, 200, ren)
        self.assertEqual(ren["renamed"]["name"], "新名.png")
        self.assertEqual(ren["renamed"]["rel"], "未分类/新名.png")
        self.assertTrue((self.lib / "未分类" / "新名.png").is_file())
        self.assertFalse((self.lib / "未分类" / "旧名.png").exists())
        sha = hashlib.sha256(self.src.read_bytes()).hexdigest()
        led = self.h.state.ledger()
        row = led.get(sha)
        self.assertEqual(row["rel_path"], "未分类/新名.png")
        self.assertEqual(row["file_name"], "新名.png")
        row2 = led.get_by_rel("未分类/新名.png")
        self.assertIsNotNone(row2)
        self.assertEqual(row2["sha256"], sha)
        self.assertIsNone(led.get_by_rel(old_rel))
        # 重名/非法扩展名/路径穿越拒绝
        status, bad = self.h.jpost("/api/photo/rename", {"id": library.photo_id("未分类/新名.png"),
                                                         "name": "../逃逸.png"})
        self.assertEqual(status, 400, bad)
        status, bad2 = self.h.jpost("/api/photo/rename", {"id": library.photo_id("未分类/新名.png"),
                                                          "name": "坏.jpg"})
        self.assertEqual(status, 400, bad2)
        status, ok2 = self.h.jpost("/api/photo/rename", {"id": library.photo_id("未分类/新名.png"),
                                                         "name": "新版本"})
        self.assertEqual(status, 200, ok2)
        self.assertEqual(ok2["renamed"]["name"], "新版本.png")
        # 无账本记录的照片也能拿具体信息（兜底值）
        raw = self.lib / "散图.png"
        make_png(raw, (5, 5, 5), size=(120, 90))
        self.h.state.refresh()
        status, info2 = self.h.jget("/api/photo/info?id=" + urllib.parse.quote(
            library.photo_id("散图.png")))
        self.assertEqual(status, 200, info2)
        self.assertEqual(info2["photo"]["resolution"], "120 × 90")
        self.assertTrue(info2["photo"]["source"])
        self.assertEqual(info2["photo"]["camera"], library.META_DEFAULT_CAMERA)
        self.assertEqual(info2["photo"]["location"], library.META_DEFAULT_LOCATION)


class StartupSettingsTests(unittest.TestCase):
    def test_startup_toggle_and_background_command(self):
        mgr = autostart.memory_startup()
        h = ServerHarness(startup_manager=mgr)
        try:
            status, st = h.jget("/api/state")
            self.assertEqual(status, 200)
            self.assertFalse(st["startup"]["enabled"])
            self.assertEqual(st["startup"]["value_name"], autostart.VALUE_NAME)
            status, data = h.jpost("/api/settings", {
                "autostart": True, "background_startup": False})
            self.assertEqual(status, 200, data)
            self.assertTrue(data["settings"]["autostart"])
            self.assertTrue(data["startup"]["enabled"])
            self.assertIn("launch.vbs", data["startup"]["current_command"])
            self.assertNotIn("--background", data["startup"]["current_command"])
            # 开启后台静默启动 → 启动项命令追加 --background
            status, data = h.jpost("/api/settings", {"background_startup": True})
            self.assertEqual(status, 200, data)
            self.assertTrue(data["startup"]["enabled"])
            self.assertIn("--background", data["startup"]["current_command"])
            # 关闭开机自启 → 移除启动项但保留后台静默偏好
            status, data = h.jpost("/api/settings", {"autostart": False})
            self.assertEqual(status, 200, data)
            self.assertFalse(data["startup"]["enabled"])
            self.assertEqual(data["startup"]["current_command"], "")
            self.assertTrue(data["settings"]["background_startup"])
            # 异常兜底：写启动项失败 → 400，配置与启动项保持原样
            mgr._backend.fail = "write"
            status, data = h.jpost("/api/settings", {"autostart": True})
            self.assertEqual(status, 400, data)
            self.assertFalse(data["ok"])
            self.assertFalse(h.state.config.settings()["autostart"])
            self.assertFalse(h.state.startup_status()["enabled"])
            mgr._backend.fail = ""
        finally:
            h.close()


# --------------------------------------------------------------------------- 假 ntfy 公共信标服务器
class FakeNtfy:
    def __init__(self):
        self.messages = {}   # topic -> list of {id,time,message}
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _cors(self):
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

            def do_OPTIONS(self):
                self.send_response(204)
                self._cors()
                self.end_headers()

            def _send(self, status, body_bytes, ctype="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body_bytes)))
                self._cors()
                self.end_headers()
                self.wfile.write(body_bytes)

            def do_POST(self):
                parsed = urllib.parse.urlsplit(self.path)
                topic = parsed.path.strip("/")
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n).decode("utf-8") if n else ""
                with outer.lock:
                    seq = len(outer.messages.get(topic, [])) + 1
                    item = {
                        "id": "fakeid-%d" % seq,
                        "time": int(time.time()),
                        "event": "message",
                        "topic": topic,
                        "message": raw,
                    }
                    outer.messages.setdefault(topic, []).append(item)
                self._send(200, json.dumps(item).encode("utf-8"))

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                if not path.endswith("/json"):
                    self._send(404, b'{"error":"not_found"}')
                    return
                topic = path[:-5].strip("/")
                query = urllib.parse.parse_qs(parsed.query)
                since = (query.get("since") or ["all"])[0]
                with outer.lock:
                    items = list(outer.messages.get(topic, []))
                if since != "all":
                    try:
                        cutoff = int(since)
                        items = [it for it in items if int(it["time"]) >= cutoff - 2]
                    except ValueError:
                        pass
                lines = "\n".join(json.dumps(it, ensure_ascii=False) for it in items)
                self._send(200, lines.encode("utf-8"), "application/x-ndjson")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def base_url(self):
        return "ntfy://127.0.0.1:%d/photosorter-test" % self.port

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class PublicBeaconTests(unittest.TestCase):
    def setUp(self):
        self.ntfy = FakeNtfy()
        self.base = self.ntfy.base_url()

    def tearDown(self):
        self.ntfy.close()

    def test_default_beacon_is_public_and_topic_derivation(self):
        self.assertEqual(public_beacon.DEFAULT_BEACON_URL, "https://ntfy.sh/photosorter-v1")
        self.assertTrue(public_beacon.is_beacon_url("https://ntfy.sh/photosorter-v1"))
        self.assertTrue(public_beacon.is_beacon_url("ntfy://127.0.0.1:1234/test"))
        self.assertFalse(public_beacon.is_beacon_url("https://your-bridge.example.com:8799"))
        t1 = public_beacon.beacon_topic("https://ntfy.sh/photosorter-v1", "abcd-1234")
        t2 = public_beacon.beacon_topic("https://ntfy.sh/photosorter-v1", "ABCD1234")
        self.assertEqual(t1, t2)
        self.assertTrue(t1.startswith("photosorter-v1-"))
        self.assertLessEqual(len(t1), 64)
        self.assertNotEqual(t1, public_beacon.beacon_topic("https://ntfy.sh/photosorter-v1", "OTHER"))
        # Python 话题名与 JS 纯散列实现一致（测试 JS 用 Playwright 另行覆盖，这里校验固定向量）
        expect = "photosorter-v1-" + hashlib.sha256(b"photosorter-v1:ABCD1234").hexdigest()[:20]
        self.assertEqual(t1, expect)

    def test_beacon_proxy_register_resolve_signal_roundtrip(self):
        proxy = public_beacon.BeaconBridgeProxy(self.base)
        base_http = proxy.start()
        try:
            code = "ABCD1234EFGH5678IJ90"
            secret = "deadbeef" * 4
            status, data = p2p_host._http_json(
                "POST", base_http + "/bridge/register",
                {"code": code, "candidates": ["http://192.168.1.5:8795/"],
                 "secret": secret, "ttl": 300})
            self.assertEqual(status, 200, data)
            self.assertEqual(data["code"], code)
            self.assertEqual(data["host_secret"], secret)
            # 解析：候选地址与公共 STUN 正常返回
            status, res = p2p_host._http_json(
                "GET", base_http + "/bridge/resolve?code=" + urllib.parse.quote(code))
            self.assertEqual(status, 200, res)
            self.assertEqual(res["candidates"], ["http://192.168.1.5:8795/"])
            self.assertTrue(res["ice_servers"])
            status, miss = p2p_host._http_json(
                "GET", base_http + "/bridge/resolve?code=NOPE9999")
            self.assertEqual(status, 404, miss)
            # 错误 secret 冲突 409；正确 secret 续期
            status, conflict = p2p_host._http_json(
                "POST", base_http + "/bridge/register",
                {"code": code, "candidates": ["http://192.168.1.6:8795/"],
                 "secret": "other", "ttl": 300})
            self.assertEqual(status, 409, conflict)
            status, ref = p2p_host._http_json(
                "POST", base_http + "/bridge/refresh",
                {"code": code, "ttl": 120,
                 "candidates": ["http://192.168.1.7:8795/"]},
                headers={"Authorization": "Bearer " + secret})
            self.assertEqual(status, 200, ref)
            # 客户端上行信令 → 宿主轮询收到；宿主下行信令 → 客户端轮询收到
            status, sent = p2p_host._http_json(
                "POST", base_http + "/bridge/signal",
                {"code": code, "from": "client", "to": "host",
                 "client_id": "c-1", "payload": {"type": "udp_offer", "x": 1}})
            self.assertEqual(status, 200, sent)
            status, got = p2p_host._http_json(
                "GET", base_http + "/bridge/signal?code=%s&role=host&after=0" % code,
                headers={"Authorization": "Bearer " + secret})
            self.assertEqual(status, 200, got)
            self.assertEqual(len(got["messages"]), 1)
            self.assertEqual(got["messages"][0]["payload"]["type"], "udp_offer")
            self.assertEqual(got["messages"][0]["client_id"], "c-1")
            self.assertGreater(got["latest_id"], 0)
            status, got2 = p2p_host._http_json(
                "GET", base_http + "/bridge/signal?code=%s&role=host&after=%d"
                % (code, got["latest_id"]),
                headers={"Authorization": "Bearer " + secret})
            self.assertEqual(status, 200, got2)
            self.assertEqual(got2["messages"], [])
            status, sent_host = p2p_host._http_json(
                "POST", base_http + "/bridge/signal",
                {"code": code, "from": "host", "to": "client",
                 "client_id": "c-1", "payload": {"type": "udp_answer", "y": 2}},
                headers={"Authorization": "Bearer " + secret})
            self.assertEqual(status, 200, sent_host)
            status, cq = p2p_host._http_json(
                "GET", base_http + "/bridge/signal?code=%s&role=client&client_id=c-1&after=0" % code)
            self.assertEqual(status, 200, cq)
            self.assertEqual(len(cq["messages"]), 1)
            self.assertEqual(cq["messages"][0]["payload"]["type"], "udp_answer")
            self.assertGreater(cq["messages"][0]["id"], 0)
            # 同步游标（after=999999999）返回空消息但带 latest_id
            status, sync = p2p_host._http_json(
                "GET", base_http + "/bridge/signal?code=%s&role=client&client_id=c-1&after=999999999" % code)
            self.assertEqual(status, 200, sync)
            self.assertEqual(sync["messages"], [])
            self.assertGreaterEqual(sync["latest_id"], cq["messages"][0]["id"])
            # ack 与反注册
            status, ack = p2p_host._http_json(
                "POST", base_http + "/bridge/signal/ack",
                {"code": code, "role": "client", "client_id": "c-1",
                 "up_to": sync["latest_id"]})
            self.assertEqual(status, 200, ack)
            status, un = p2p_host._http_json(
                "POST", base_http + "/bridge/unregister", {"code": code},
                headers={"Authorization": "Bearer " + secret})
            self.assertEqual(status, 200, un)
            status, gone = p2p_host._http_json(
                "GET", base_http + "/bridge/resolve?code=" + code)
            self.assertEqual(status, 404, gone)
        finally:
            proxy.stop()

    def test_p2p_host_and_lan_register_use_beacon_proxy_without_private_ip(self):
        host = p2p_host.P2PHost(8795, self.base, launch_browser=False, candidates=[
            "http://127.0.0.1:8795/"], heartbeat_interval=60)
        try:
            data = host.register(code="ABCD1234EFGH5678IJ90")
            self.assertTrue(data.get("registered") or host.registered or host.code)
            status = host.status_payload()
            # 对外展示的仍是公共信标地址，内部才是本机代理（绝不泄露私人 IP）
            self.assertEqual(status["bridge_url"], self.base)
            self.assertEqual(status["bridge_mode"], "ntfy-public")
            cfg = host.host_config_payload()
            self.assertTrue(cfg["bridge_url"].startswith("http://127.0.0.1:"))
            self.assertEqual(cfg["public_bridge_url"], self.base)
            self.assertTrue(host.is_public_beacon)
        finally:
            host.stop()
        # lan_access.register_bridge 走公共信标：返回 photosorter://pair 链接而非私网 /connect
        lan = lan_access.LanAccess(enabled=True, pin="246810",
                                   candidate_ips=["192.168.1.10"], loopback_trusted=True)
        res = lan.register_bridge(bridge_url=self.base, ttl=120, code="ABCD1234EFGH5678IJ90",
                                  secret="secret123")
        self.assertTrue(res["ok"])
        self.assertEqual(res["bridge_url"], self.base)
        self.assertTrue(res["connect_url"].startswith("photosorter://pair?"))
        st = lan.bridge_status_payload()
        self.assertEqual(st["mode"], "ntfy-public")
        self.assertEqual(st["url"], self.base)


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)
