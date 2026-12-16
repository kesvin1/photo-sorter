# -*- coding: utf-8 -*-
r"""HTTP 层集成测试：API 全流程 / 路径穿越 / 跨站写保护 / 回收站与撤回。


全部在临时目录里跑，服务绑 127.0.0.1 的随机端口；不碰用户真实图库与
%LOCALAPPDATA%\\PhotoSorter。
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config as config_mod  # noqa: E402
import library            # noqa: E402
import paths              # noqa: E402
import server             # noqa: E402


def when(y, m, d, hh=12):
    return datetime(y, m, d, hh).timestamp()


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-http-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        paths.ensure_app_dirs(self.home)
        self._photo("a.jpg", when(2026, 5, 1))
        self._photo("b.png", when(2026, 5, 2))
        self._photo("c.webp", when(2026, 5, 3))
        self._photo("人物/keep.jpg", when(2026, 5, 4))
        self.state = server.AppState(paths.config_file(self.home), self.home,
                                     log=lambda m: None, load_last=False)
        self.state.open_library(str(self.lib))
        # 用户要求默认 0 个预设分类；这些用例测的是「已有分类」的常规流程，
        # 所以显式建 9 个（1~9 号槽位，0 号留空给「添加分类」）。
        self.state.save_categories([
            {"name": n} for n in ("人物", "风景", "美食", "截图", "文档",
                                  "宠物", "旅行", "收藏", "其他")])

        self.httpd = server.make_server(self.state, port=paths.free_port(0))
        self.port = self.httpd.server_address[1]
        self._conn = None
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.1},
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            if self._conn is not None:
                self._conn.close()
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=5)
            shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------ 工具
    def _photo(self, rel, ts, root=None, size=24):
        p = Path(root or self.lib) / Path(*rel.split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"p" * size)
        os.utime(p, (ts, ts))
        return p

    def _real_photo(self, rel, ts, root=None, color=(10, 20, 30)):
        from PIL import Image
        p = Path(root or self.lib) / Path(*rel.split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 24), color).save(str(p), "PNG")
        os.utime(p, (ts, ts))
        return p

    def req(self, method, path, body=None, headers=None):
        h = dict(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        last = None
        for attempt in range(3):
            if self._conn is None:
                self._conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                self._conn.request(method, path, body=body, headers=h)
                resp = self._conn.getresponse()
                raw = resp.read()
                hs = {k.lower(): v for k, v in resp.getheaders()}
                return resp.status, hs, raw
            except OSError as e:      # 本机偶发 10048/10061：换一条连接重试
                last = e
                try:
                    self._conn.close()
                except Exception:                           # noqa: BLE001
                    pass
                self._conn = None
                time.sleep(0.15 * (attempt + 1))
        raise last

    def get(self, path, **params):
        if params:
            from urllib.parse import urlencode
            path += "?" + urlencode(params)
        return self.req("GET", path)

    def post(self, path, body=None, auth=True, headers=None):
        h = dict(headers or {})
        if auth:
            h["X-PhotoSorter"] = "1"
        return self.req("POST", path, body if body is not None else {}, h)

    def jget(self, path, **params):
        status, hs, raw = self.get(path, **params)
        return status, json.loads(raw.decode("utf-8") or "{}")

    def jpost(self, path, body=None, auth=True, headers=None):
        status, hs, raw = self.post(path, body, auth=auth, headers=headers)
        return status, json.loads(raw.decode("utf-8") or "{}")

    def photo_id(self, rel):
        return library.photo_id(rel)

    def photo_ids(self):
        _, data = self.jget("/api/unclassified")
        return [p["id"] for p in data["photos"]]

    def trash_index(self):
        path = self.lib / library.DEFAULT_TRASH_DIR / "index.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def age_trash(self, seconds):
        path = self.lib / library.DEFAULT_TRASH_DIR / "index.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for it in data["items"]:
            it["deleted_at"] = time.time() - seconds
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    # ------------------------------------------------------------ 基础
    def test_health_and_state(self):
        status, hs, raw = self.get("/api/health")
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertEqual(data["service"], "photo-sorter")
        _, st = self.jget("/api/state")
        self.assertEqual(st["root"], str(self.lib.resolve()))
        self.assertEqual(st["counts"]["total"], 4)
        self.assertEqual(st["counts"]["unclassified"], 3)
        self.assertEqual(st["counts"]["favorites"], 0)
        self.assertEqual(st["counts"]["trash"], 0)
        self.assertEqual(st["trash_expired"], 0)
        self.assertEqual(len(st["counts"]["categories"]), 9)
        self.assertEqual(st["counts"]["categories"][0]["count"], 1)
        self.assertTrue(all(c.get("id") for c in st["counts"]["categories"]))
        self.assertTrue(st["paths"]["config"].startswith(str(self.home)))
        self.assertEqual(st["undo_depth"], 0)

    def test_sponsor_qr_static_served_as_png(self):
        """支持作者赞赏码静态资源：静态服务必须返回 200 + image/png 且字节与文件一致。"""
        status, hs, raw = self.get("/sponsor_qr.png")
        self.assertEqual(status, 200)
        self.assertEqual(hs.get("content-type"), "image/png")
        expected = (ROOT / "web" / "sponsor_qr.png").read_bytes()
        self.assertGreater(len(expected), 1000)
        self.assertEqual(raw, expected)

    def test_page_ping_reaches_health(self):
        status, _ = self.jpost("/api/page/ping")
        self.assertEqual(status, 200)
        _, data = self.jget("/api/health")
        self.assertGreater(data["page_last_ping"], 0)

    def test_timeline_api(self):
        status, data = self.jget("/api/timeline", limit=2)
        self.assertEqual(status, 200)
        self.assertTrue(data["has_more"])
        self.assertEqual(data["total"], 4)
        self.assertEqual(data["groups"][0]["date"], "2026-05-04")
        status, data2 = self.jget("/api/timeline", offset=2, limit=2)
        self.assertEqual(len(data2["groups"]), 2)
        self.assertFalse(data2["has_more"])

    def test_unclassified_api(self):
        status, data = self.jget("/api/unclassified")
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 3)
        self.assertEqual([p["name"] for p in data["photos"]], ["c.webp", "b.png", "a.jpg"])
        self.assertEqual(len(data["categories"]), 9, "/api/unclassified 只回启用的分类")

    def test_category_page(self):
        status, data = self.jget("/api/category", hotkey="1")
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["groups"][0]["photos"][0]["name"], "keep.jpg")
        status, _ = self.jget("/api/category", hotkey="0")
        self.assertEqual(status, 404)

    def test_categories_endpoint(self):
        status, data = self.jget("/api/categories")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["categories"]), 9)
        self.assertEqual(data["counts"][0]["count"], 1)

    def test_fresh_config_has_zero_preset_categories(self):
        home2 = self.tmp / "home-fresh"
        lib2 = self.tmp / "lib-fresh"
        lib2.mkdir()
        self._photo("only.jpg", when(2026, 1, 1), root=lib2)
        st = server.AppState(paths.config_file(home2), home2, log=lambda m: None, load_last=False)
        st.open_library(str(lib2))
        payload = st.state_payload()
        self.assertTrue(all(not c["enabled"] and c["name"] == ""
                            for c in payload["counts"]["categories"]),
                        "用户要求新图库/首次打开 0 个预设分类")
        self.assertEqual(payload["counts"]["unclassified"], 1)
        result = st.add_category("人物")
        self.assertEqual(result["category"]["hotkey"], "1",
                         "0 预设起步时第一个分类占 1 号槽位")

    # ------------------------------------------------------------ 删除分类
    def test_category_delete_empty_is_direct(self):
        status, data = self.jpost("/api/category/delete", {"hotkey": "2"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["deleted"]["category"]["name"], "风景")
        self.assertNotIn("风景", [c["name"] for c in data["state"]["counts"]["categories"]])
        self.assertEqual(len(data["state"]["counts"]["categories"]), 8)
        self.assertFalse((self.lib / "风景").exists())

    def test_category_delete_nonempty_requires_mode_and_409_has_count(self):
        status, data = self.jpost("/api/category/delete", {"hotkey": "1"})
        self.assertEqual(status, 409, data)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["dirs"], 0)
        self.assertTrue((self.lib / "人物" / "keep.jpg").exists(), "没选模式前绝不动文件")
        status, data = self.jpost("/api/category/delete", {"hotkey": "1", "mode": "hard"})
        self.assertEqual(status, 400)
        self.assertTrue((self.lib / "人物" / "keep.jpg").exists())

    def test_category_delete_unclassified_moves_photos_back(self):
        status, data = self.jpost("/api/category/delete", {"hotkey": "1", "mode": "unclassified"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["moved_count"], 1)
        self.assertTrue((self.lib / "未分类" / "keep.jpg").exists(),
                        "照片移进保留的「未分类」文件夹")
        self.assertFalse((self.lib / "人物").exists(), "空分类目录要移除")
        state = self.jget("/api/state")[1]
        self.assertNotIn("人物", [c["name"] for c in state["counts"]["categories"]])
        self.assertEqual(state["counts"]["unclassified"], 4)

    def test_category_delete_unclassified_never_overwrites(self):
        self._photo("未分类/keep.jpg", when(2026, 7, 1), size=77)
        status, data = self.jpost("/api/category/delete", {"hotkey": "1", "mode": "unclassified"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "未分类" / "keep (2).jpg").exists())
        self.assertEqual((self.lib / "未分类" / "keep.jpg").stat().st_size, 8 + 77,
                         "未分类里同名文件不能被覆盖")

    def test_category_delete_trash_mode_soft_deletes(self):
        self._photo("风景/a.jpg", when(2026, 7, 2))
        self.jpost("/api/refresh")
        status, data = self.jpost("/api/category/delete", {"hotkey": "2", "mode": "trash"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["trashed_count"], 1)
        self.assertFalse((self.lib / "风景").exists())
        self.assertEqual(self.jget("/api/state")[1]["counts"]["trash"], 1)
        items = self.jget("/api/trash")[1]["items"]
        self.assertEqual(items[0]["original_rel"], "a.jpg",
                         "分类删除后回收站还原目标改到图库根")
        status, restored = self.jpost("/api/trash/restore", {"ids": [items[0]["id"]]})
        self.assertEqual(status, 200, restored)
        self.assertEqual(restored["restored"][0]["restored_rel"], "a (2).jpg")
        self.assertFalse((self.lib / "风景").exists(), "还原不能把已删除的分类目录复活")

    def test_category_delete_trash_rejects_non_media_files(self):
        (self.lib / "人物" / "说明.txt").write_text("别丢", encoding="utf-8")
        (self.lib / "人物" / "草稿.psd").write_bytes(b"psd")
        self.jpost("/api/refresh")
        before_trash = self.jget("/api/state")[1]["counts"]["trash"]
        status, data = self.jpost("/api/category/delete", {"hotkey": "1", "mode": "trash"})
        self.assertEqual(status, 409, data)
        self.assertIn("非照片/视频", data["error"])
        self.assertIn("说明.txt", data["error"])
        self.assertIn("草稿.psd", data["error"])
        self.assertEqual(data["non_media_count"], 2)
        self.assertTrue((self.lib / "人物" / "keep.jpg").exists(), "拒绝时照片也不能动")
        self.assertTrue((self.lib / "人物" / "说明.txt").exists())
        self.assertTrue((self.lib / "人物" / "草稿.psd").exists())
        self.assertEqual(self.jget("/api/state")[1]["counts"]["trash"], before_trash)
        self.assertIn("人物", [c["name"] for c in self.jget("/api/state")[1]["counts"]["categories"]])

        # 同一目录改用「移回未分类」：非媒体文件跟着平铺进未分类，不会丢
        status, data = self.jpost("/api/category/delete", {"hotkey": "1", "mode": "unclassified"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "未分类" / "keep.jpg").exists())
        self.assertTrue((self.lib / "未分类" / "说明.txt").exists())
        self.assertTrue((self.lib / "未分类" / "草稿.psd").exists())
        self.assertFalse((self.lib / "人物").exists())

    def test_category_delete_trash_non_media_error_lists_first_few(self):
        for i in range(7):
            (self.lib / "人物" / ("文件%d.txt" % i)).write_text("x", encoding="utf-8")
        status, data = self.jpost("/api/category/delete", {"hotkey": "1", "mode": "trash"})
        self.assertEqual(status, 409, data)
        self.assertEqual(data["non_media_count"], 7)
        self.assertIn("等 7 个", data["error"])
        self.assertIn("文件0.txt", data["error"])
        self.assertTrue((self.lib / "人物" / "keep.jpg").exists())
        self.assertTrue((self.lib / "人物" / "文件6.txt").exists())

    def test_category_delete_drops_stale_undo_and_keeps_stack_usable(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        self.jpost("/api/classify", {"id": target["id"], "hotkey": "1"})
        other = [p for p in self.jget("/api/unclassified")[1]["photos"]
                 if p["name"] == "b.png"][0]
        self.jpost("/api/classify", {"id": other["id"], "hotkey": "2"})
        status, data = self.jpost("/api/category/delete", {"hotkey": "1", "mode": "unclassified"})
        self.assertEqual(status, 200, data)
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "b.png").exists(), "另一个分类的撤回不受影响")
        self.assertFalse((self.lib / "风景" / "b.png").exists())

    def test_category_delete_rejects_unset_slots_and_specials(self):
        for hotkey in ("0", "timeline", "未分类", "回收站", ""):
            status, data = self.jpost("/api/category/delete", {"hotkey": hotkey})
            self.assertEqual(status, 404, "%s -> %s" % (hotkey, data))
        self.assertTrue((self.lib / "人物" / "keep.jpg").exists())

    def test_category_delete_requires_write_guard(self):
        status, data = self.jpost("/api/category/delete", {"hotkey": "2"}, auth=False)
        self.assertEqual(status, 403)
        status, data = self.jpost("/api/category/delete", {"hotkey": "2"},
                                  headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        status, _, raw = self.req("POST", "/api/category/delete", body={"hotkey": "2"},
                                  headers={"Host": "evil.com", "Origin": "http://evil.com",
                                           "X-PhotoSorter": "1"})
        self.assertEqual(status, 403, "删除分类也必须过 Host 白名单（防 DNS 重绑定）")
        self.assertIn("Host", raw.decode("utf-8"))
        self.assertEqual(self.jget("/api/state")[1]["counts"]["categories"][1]["name"], "风景")

    def test_category_delete_existing_empty_dir_removed(self):
        (self.lib / "美食").mkdir()
        status, data = self.jpost("/api/category/delete", {"hotkey": "3"})
        self.assertEqual(status, 200, data)
        self.assertFalse((self.lib / "美食").exists())
        self.assertTrue(data["deleted"]["removed_dirs"])

    # ------------------------------------------------------------ 10 键 / 添加分类
    def test_add_category_and_classify_with_zero_key(self):
        status, data = self.jpost("/api/category/add", {"name": "库10"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["category"]["hotkey"], "0")
        self.assertEqual(len(data["categories"]), 10)
        self.assertEqual(data["state"]["counts"]["categories"][9]["name"], "库10")

        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, moved = self.jpost("/api/classify", {"id": target["id"], "hotkey": "0"})
        self.assertEqual(status, 200, moved)
        self.assertEqual(moved["moved"]["dest_rel"], "库10/a.jpg")
        self.assertTrue((self.lib / "库10" / "a.jpg").exists())

        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "a.jpg").exists(), "0 号槽位的移动也要能撤回")

    def test_add_category_rejects_duplicate_and_invalid(self):
        status, data = self.jpost("/api/category/add", {"name": "人物"})
        self.assertEqual(status, 400, data)
        status, data = self.jpost("/api/category/add", {"name": "a/b"})
        self.assertEqual(status, 400, data)
        status, data = self.jpost("/api/category/add", {"name": "库10"})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/category/add", {"name": "库10"})
        self.assertEqual(status, 400, data)

    def test_rename_category_moves_folder_and_rejects_conflicts(self):
        status, data = self.jpost("/api/category/rename", {"hotkey": "1", "name": "人像"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["changed"]["folder_changed"])
        self.assertTrue((self.lib / "人像" / "keep.jpg").exists())
        self.assertFalse((self.lib / "人物").exists())
        state = self.jget("/api/state")[1]
        self.assertEqual(state["counts"]["categories"][0]["name"], "人像")
        self.assertEqual(state["counts"]["categories"][0]["count"], 1)

        status, browse = self.jget("/api/browse", dir="人像")
        self.assertEqual(status, 200)
        self.assertEqual([p["name"] for p in browse["photos"]], ["keep.jpg"])

        status, data = self.jpost("/api/category/rename", {"hotkey": "2", "name": "人像"})
        self.assertEqual(status, 400, data)
        status, data = self.jpost("/api/category/rename", {"hotkey": "1", "name": "../逃逸"})
        self.assertEqual(status, 400, data)
        status, data = self.jpost("/api/category/rename", {"hotkey": "0", "name": "库10"})
        self.assertEqual(status, 400, msg="未设置的 0 号槽位不能重命名（%s）" % data)

    def test_rename_category_remaps_undo_move_paths(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/classify", {"id": target["id"], "hotkey": "1"})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/category/rename", {"hotkey": "1", "name": "人像"})
        self.assertEqual(status, 200, data)
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "a.jpg").exists(), "改分类后 Backspace 仍能撤回旧路径")
        self.assertFalse((self.lib / "人像" / "a.jpg").exists())

    def test_rename_category_remaps_trash_original_rel(self):
        token = library.photo_id("人物/keep.jpg")
        status, data = self.jpost("/api/trash", {"ids": [token]})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/category/rename", {"hotkey": "1", "name": "人像"})
        self.assertEqual(status, 200, data)
        items = self.jget("/api/trash")[1]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["original_rel"], "人像/keep.jpg",
                         "分类改名后回收站索引必须同步")
        status, restored = self.jpost("/api/trash/restore", {"ids": [items[0]["id"]]})
        self.assertEqual(status, 200, restored)
        self.assertEqual(restored["restored"][0]["restored_rel"], "人像/keep.jpg")
        self.assertTrue((self.lib / "人像" / "keep.jpg").exists())
        self.assertFalse((self.lib / "人物" / "keep.jpg").exists(), "不能复活旧目录")

    def test_rename_photo_remaps_undo_move_path(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/classify", {"id": target["id"], "hotkey": "1"})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/photo/rename", {
            "id": library.photo_id("人物/a.jpg"), "name": "b"})
        self.assertEqual(status, 200, data)
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "a.jpg").exists(), "照片改名后 Backspace 仍能撤回")
        self.assertFalse((self.lib / "人物" / "b.jpg").exists())

    def test_photo_rename_api_and_no_overwrite(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/photo/rename", {"id": target["id"], "name": "新名字"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["renamed"]["rel"], "新名字.jpg")
        self.assertTrue((self.lib / "新名字.jpg").exists())
        self.assertFalse((self.lib / "a.jpg").exists())

        self._photo("占位.jpg", when(2026, 8, 1))
        status, data = self.jpost("/api/photo/rename", {
            "id": library.photo_id("新名字.jpg"), "name": "占位.jpg"})
        self.assertEqual(status, 400, data)
        self.assertTrue((self.lib / "新名字.jpg").exists())
        self.assertTrue((self.lib / "占位.jpg").exists())

        status, data = self.jpost("/api/photo/rename", {
            "id": library.photo_id("新名字.jpg"), "name": "x.png"})
        self.assertEqual(status, 400, data)
        self.assertIn("扩展名", data["error"])

        status, data = self.jpost("/api/photo/rename", {
            "id": library.photo_id("人物/keep.jpg"), "name": "合影"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "人物" / "合影.jpg").exists())

    def test_photo_rename_blocks_trash_and_traversal(self):
        self._photo("secret.jpg", when(2026, 9, 1), root=self.tmp)
        status, data = self.jpost("/api/photo/rename", {
            "id": library.photo_id("../secret.jpg"), "name": "x"})
        self.assertEqual(status, 403, data)

        files = self.lib / library.DEFAULT_TRASH_DIR / "files"
        files.mkdir(parents=True, exist_ok=True)
        (files / "inside.jpg").write_bytes(b"x")
        status, data = self.jpost("/api/photo/rename", {
            "id": library.photo_id(".photo-sorter-trash/files/inside.jpg"), "name": "x"})
        self.assertEqual(status, 409, data)
        self.assertIn("回收站", data["error"])

    # ------------------------------------------------------------ 目录层级浏览
    def test_browse_api(self):
        status, data = self.jget("/api/browse")
        self.assertEqual(status, 200, data)
        self.assertTrue(data["is_root"])
        self.assertEqual([d["name"] for d in data["dirs"]],
                         ["人物", library.FAVORITES_DIR, library.UNCLASSIFIED_DIR])
        self.assertEqual(data["dirs"][0]["count"], 1)
        self.assertEqual([p["name"] for p in data["photos"]], ["c.webp", "b.png", "a.jpg"])
        self.assertEqual(data["total"], 3)
        self.assertTrue(".photo-sorter-trash" not in [d["name"] for d in data["dirs"]])

        status, data = self.jget("/api/browse", dir="人物")
        self.assertEqual(status, 200)
        self.assertEqual([p["name"] for p in data["photos"]], ["keep.jpg"])
        self.assertEqual(data["total"], 1)

        status, page = self.jget("/api/browse", limit=1)
        self.assertEqual(len(page["photos"]), 1)
        self.assertTrue(page["has_more"])
        status, page2 = self.jget("/api/browse", offset=1, limit=2)
        self.assertEqual(len(page2["photos"]), 2)
        self.assertFalse(page2["has_more"])

        for bad in ("..", "../x", "人物/../..", ".photo-sorter-trash", "C:/Windows", "/abs"):
            status, data = self.jget("/api/browse", dir=bad)
            self.assertEqual(status, 403, "%s -> %s" % (bad, data))

        # NUL 不能让 Path/os.scandir 抛 ValueError 冒成 500，必须是可展示的 400。
        status, data = self.jget("/api/browse", dir="a\x00b")
        self.assertEqual(status, 400, data)
        self.assertIn("NUL", data["error"])

    def test_browse_nested_subfolder(self):
        self._photo("人物/2026/聚会.jpg", when(2026, 6, 1))
        self.jpost("/api/refresh")
        status, data = self.jget("/api/browse", dir="人物")
        self.assertEqual(status, 200)
        self.assertEqual([d["name"] for d in data["dirs"]], ["2026"])
        self.assertEqual(data["dirs"][0]["count"], 1)
        status, data = self.jget("/api/browse", dir="人物/2026")
        self.assertEqual(status, 200)
        self.assertEqual([p["name"] for p in data["photos"]], ["聚会.jpg"])

    def test_batch_trash_and_multi_undo(self):
        photos = self.jget("/api/unclassified")[1]["photos"]
        ids = [p["id"] for p in photos if p["name"] in ("b.png", "c.webp")]
        self.assertEqual(len(ids), 2)
        status, data = self.jpost("/api/trash", {"ids": ids})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["trashed"]), 2)
        self.assertEqual(data["counts"]["trash"], 2)
        self.assertFalse((self.lib / "b.png").exists())
        self.assertFalse((self.lib / "c.webp").exists())

        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "trash")
        self.assertEqual(len(undo["restored"]), 2)
        self.assertTrue((self.lib / "b.png").exists())
        self.assertTrue((self.lib / "c.webp").exists())

    # ------------------------------------------------------------ 分拣
    def test_classify_moves_file(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"] if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/classify", {"id": target["id"], "hotkey": "1"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["moved"]["dest_rel"], "人物/a.jpg")
        self.assertEqual(data["counts"]["categories"][0]["count"], 2)
        self.assertEqual(data["counts"]["unclassified"], 2)
        self.assertEqual(data["undo_depth"], 1)
        self.assertTrue((self.lib / "人物" / "a.jpg").exists())
        self.assertFalse((self.lib / "a.jpg").exists())

    def test_classify_collision_renames_not_overwrites(self):
        self._photo("人物/a.jpg", when(2026, 5, 5), size=99)
        target = [p for p in self.jget("/api/unclassified")[1]["photos"] if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/classify", {"id": target["id"], "hotkey": "1"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["moved"]["renamed"])
        self.assertEqual(data["moved"]["dest_name"], "a (2).jpg")
        self.assertEqual((self.lib / "人物" / "a.jpg").stat().st_size, 8 + 99)
        self.assertEqual((self.lib / "人物" / "a (2).jpg").stat().st_size, 8 + 24)

    def test_classify_unknown_hotkey(self):
        target = self.jget("/api/unclassified")[1]["photos"][0]
        status, data = self.jpost("/api/classify", {"id": target["id"], "hotkey": "0"})
        self.assertEqual(status, 409)
        self.assertIn("还没有设置分类", data["error"])

    def test_classify_traversal_id_blocked(self):
        self._photo("secret.jpg", when(2026, 5, 5), root=self.tmp)
        token = library.photo_id("../secret.jpg")
        status, data = self.jpost("/api/classify", {"id": token, "hotkey": "1"})
        self.assertEqual(status, 403, data)

    # ------------------------------------------------------------ 批量归类（左键拉框多选）
    def test_batch_classify_moves_all_and_undoes_in_one_step(self):
        photos = self.jget("/api/unclassified")[1]["photos"]
        ids = [p["id"] for p in photos if p["name"] in ("a.jpg", "b.png", "c.webp")]
        self.assertEqual(len(ids), 3)
        status, data = self.jpost("/api/classify/batch", {"ids": ids, "hotkey": "3"})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["moved"]), 3)
        self.assertEqual(data["errors"], [])
        self.assertEqual(data["counts"]["categories"][2]["count"], 3)
        self.assertEqual(data["counts"]["unclassified"], 0)
        self.assertEqual(data["undo_depth"], 1, "一次批量归类只占一条撤回记录")
        for name in ("a.jpg", "b.png", "c.webp"):
            self.assertTrue((self.lib / "美食" / name).exists())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "move_batch")
        self.assertEqual(len(undo["restored"]), 3)
        self.assertEqual(undo["counts"]["unclassified"], 3)
        for name in ("a.jpg", "b.png", "c.webp"):
            self.assertTrue((self.lib / name).exists())
            self.assertFalse((self.lib / "美食" / name).exists())

    def test_batch_classify_collision_renames_not_overwrites(self):
        self._photo("美食/a.jpg", when(2026, 5, 5), size=99)
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/classify/batch",
                                  {"ids": [target["id"]], "hotkey": "3"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["moved"][0]["renamed"])
        self.assertEqual(data["moved"][0]["dest_name"], "a (2).jpg")
        self.assertEqual((self.lib / "美食" / "a.jpg").stat().st_size, 8 + 99)
        self.assertEqual((self.lib / "美食" / "a (2).jpg").stat().st_size, 8 + 24)

    def test_batch_classify_rejects_bad_input(self):
        ids = [p["id"] for p in self.jget("/api/unclassified")[1]["photos"]]
        status, data = self.jpost("/api/classify/batch", {"ids": [], "hotkey": "1"})
        self.assertEqual(status, 400)
        status, data = self.jpost("/api/classify/batch", {"ids": ids, "hotkey": "0"})
        self.assertEqual(status, 409)
        self.assertTrue((self.lib / "a.jpg").exists(), "没设置的 0 号键不能动照片")
        status, data = self.jpost("/api/classify/batch", {"ids": ids * 100, "hotkey": "1"})
        self.assertEqual(status, 400)
        self.assertIn("200", data["error"])

    def test_batch_classify_keeps_partial_success_and_reports_errors(self):
        photos = self.jget("/api/unclassified")[1]["photos"]
        good = [p for p in photos if p["name"] == "a.jpg"][0]
        files = self.lib / library.DEFAULT_TRASH_DIR / "files"
        files.mkdir(parents=True, exist_ok=True)
        (files / "inside.jpg").write_bytes(b"x")
        bad = library.photo_id(".photo-sorter-trash/files/inside.jpg")
        status, data = self.jpost("/api/classify/batch",
                                  {"ids": [good["id"], bad], "hotkey": "1"})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["moved"]), 1)
        self.assertEqual(len(data["errors"]), 1)
        self.assertTrue((self.lib / "人物" / "a.jpg").exists())
        self.assertEqual(data["undo_depth"], 1)

    def test_batch_classify_undo_survives_category_rename(self):
        photos = self.jget("/api/unclassified")[1]["photos"]
        ids = [p["id"] for p in photos if p["name"] in ("a.jpg", "b.png")]
        status, data = self.jpost("/api/classify/batch", {"ids": ids, "hotkey": "1"})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/category/rename", {"hotkey": "1", "name": "人像"})
        self.assertEqual(status, 200, data)
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "a.jpg").exists())
        self.assertTrue((self.lib / "b.png").exists())
        self.assertFalse((self.lib / "人像" / "a.jpg").exists())

    def test_batch_classify_entries_remapped_after_category_delete(self):
        photos = self.jget("/api/unclassified")[1]["photos"]
        ids = [p["id"] for p in photos if p["name"] in ("a.jpg", "b.png")]
        self.jpost("/api/classify/batch", {"ids": ids, "hotkey": "1"})
        status, data = self.jpost("/api/category/delete",
                                  {"hotkey": "1", "mode": "unclassified"})
        self.assertEqual(status, 200, data)
        # 分类删除时照片被移进「未分类」；撤回栈同步到新位置，撤回仍然安全有效
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "a.jpg").exists())
        self.assertTrue((self.lib / "b.png").exists())
        self.assertFalse((self.lib / "人物").exists())

    # ------------------------------------------------------------ 收藏夹 / 复制
    def test_favorite_copies_and_undo_only_deletes_copy(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/favorite", {"ids": [target["id"]]})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["copied"]), 1)
        self.assertTrue((self.lib / "a.jpg").exists(), "收藏是复制，原照片必须还在")
        self.assertTrue((self.lib / "收藏夹" / "a.jpg").exists())
        self.assertEqual(data["counts"]["favorites"], 1)
        self.assertEqual(data["undo_depth"], 1)
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "copy_batch")
        self.assertFalse((self.lib / "收藏夹" / "a.jpg").exists(), "撤回只删副本")
        self.assertTrue((self.lib / "a.jpg").exists(), "撤回复制绝不能删原文件")

    def test_favorite_collision_and_duplicate(self):
        self._photo("收藏夹/a.jpg", when(2026, 7, 1), size=77)
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/favorite", {"ids": [target["id"]]})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "收藏夹" / "a.jpg").exists())
        self.assertTrue((self.lib / "收藏夹" / "a (2).jpg").exists())
        self.assertEqual((self.lib / "收藏夹" / "a.jpg").stat().st_size, 8 + 77)
        self.assertTrue((self.lib / "a.jpg").exists())
        status, data = self.jpost("/api/favorite", {
            "ids": [library.photo_id("收藏夹/a (2).jpg")]})
        self.assertEqual(status, 400, "已经在收藏夹里的照片不能再次收藏")
        self.assertIn("已经在收藏夹", data["error"])

    def test_favorite_same_photo_twice_is_idempotent_no_copy2(self):
        """Item 113：同一张照片重复收藏（重复上滑/App 重启后再次上滑）不再生成 xxx (2).jpg 副本。"""
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/favorite", {"ids": [target["id"]]})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["copied"]), 1)
        self.assertEqual(len(data.get("already") or []), 0)
        self.assertEqual(data["undo_depth"], 1)
        status, again = self.jpost("/api/favorite", {"ids": [target["id"]]})
        self.assertEqual(status, 200, again)
        self.assertEqual(len(again["copied"]), 0, "第二次收藏不应再复制")
        self.assertEqual(len(again["already"]), 1)
        self.assertEqual(again["already"][0]["dest_rel"], "收藏夹/a.jpg")
        self.assertTrue(again["already"][0]["already"])
        self.assertEqual(again["undo_depth"], 1, "幂等收藏不应再压一条撤回记录")
        self.assertEqual(sorted(p.name for p in (self.lib / "收藏夹").iterdir()),
                         ["a.jpg"], "不得生成 a (2).jpg 重复副本")
        status, st = self.jget("/api/state")
        self.assertEqual(st["counts"]["favorites"], 1)
        # 撤回仍只删那一份真实复制出来的副本
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((self.lib / "收藏夹" / "a.jpg").exists())
        self.assertTrue((self.lib / "a.jpg").exists())
        # __action:favorite 动作分类（/api/classify target=__action:favorite）同样幂等且不会压一条会误删旧副本的撤回
        status, act1 = self.jpost("/api/classify", {
            "id": target["id"], "target": "__action:favorite", "mode": "copy"})
        self.assertEqual(status, 200, act1)
        self.assertEqual(len(act1["copied"]), 1, act1)
        self.assertEqual(act1["undo_depth"], 1, act1)
        status, act2 = self.jpost("/api/classify", {
            "id": target["id"], "target": "__action:favorite", "mode": "copy"})
        self.assertEqual(status, 200, act2)
        self.assertEqual(len(act2["copied"]), 0, act2)
        self.assertEqual(len(act2["already"]), 1, act2)
        self.assertEqual(act2["undo_depth"], 1, act2)
        self.assertEqual(sorted(p.name for p in (self.lib / "收藏夹").iterdir()),
                         ["a.jpg"])
        status, undo2 = self.jpost("/api/undo")
        self.assertTrue(undo2["ok"], undo2)
        self.assertFalse((self.lib / "收藏夹" / "a.jpg").exists())

    def test_favorites_page(self):
        photos = self.jget("/api/unclassified")[1]["photos"]
        ids = [p["id"] for p in photos if p["name"] in ("a.jpg", "b.png")]
        status, data = self.jpost("/api/favorite", {"ids": ids})
        self.assertEqual(status, 200, data)
        status, page = self.jget("/api/favorites", limit=1)
        self.assertEqual(status, 200)
        self.assertEqual(page["total"], 2)
        self.assertEqual(len(page["photos"]), 1)
        self.assertTrue(page["has_more"])
        self.assertEqual(page["folder"], library.FAVORITES_DIR)
        status, st = self.jget("/api/state")
        self.assertEqual(st["counts"]["favorites"], 2)
        self.assertEqual(st["counts"]["unclassified"], 3,
                         "收藏夹副本不能算进未分类，原照片仍留在未分类")

    def test_classify_copy_mode_keeps_original_and_undo_deletes_copy(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/classify", {
            "id": target["id"], "hotkey": "3", "mode": "copy"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["moved"]["mode"], "copy")
        self.assertTrue((self.lib / "a.jpg").exists(), "时间库复制不能抽空原位置")
        self.assertTrue((self.lib / "美食" / "a.jpg").exists())
        self.assertEqual(data["counts"]["total"], 5)
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "copy_batch")
        self.assertFalse((self.lib / "美食" / "a.jpg").exists())
        self.assertTrue((self.lib / "a.jpg").exists())

    def test_copy_undo_survives_category_rename(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/classify", {
            "id": target["id"], "hotkey": "3", "mode": "copy"})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/category/rename",
                                  {"hotkey": "3", "name": "美食2"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "美食2" / "a.jpg").exists())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((self.lib / "美食2" / "a.jpg").exists())
        self.assertTrue((self.lib / "a.jpg").exists(), "撤回复制只删副本")

    def test_copy_undo_refuses_to_delete_original_path(self):
        # 安全闸：即使撤回栈里出现 dest==src（理论上不该有），也绝不删原文件
        self.state.undo.push({"kind": "copy_batch", "category": "收藏夹",
                              "items": [{"src_rel": "a.jpg", "dest_rel": "a.jpg"}]})
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409, data)
        self.assertIn("拒绝删除原文件", data["error"])
        self.assertTrue((self.lib / "a.jpg").exists())
        self.assertEqual(self.jget("/api/state")[1]["counts"]["total"], 4)

    def test_classify_invalid_mode_rejected(self):
        target = self.jget("/api/unclassified")[1]["photos"][0]
        status, data = self.jpost("/api/classify", {
            "id": target["id"], "hotkey": "1", "mode": "hardlink"})
        self.assertEqual(status, 400)
        status, data = self.jpost("/api/classify/batch", {
            "ids": [target["id"]], "hotkey": "1", "mode": "hardlink"})
        self.assertEqual(status, 400)
        self.assertTrue((self.lib / target["rel"]).exists())

    def test_batch_classify_copy_mode_keeps_originals(self):
        photos = self.jget("/api/unclassified")[1]["photos"]
        ids = [p["id"] for p in photos if p["name"] in ("a.jpg", "b.png")]
        status, data = self.jpost("/api/classify/batch", {
            "ids": ids, "hotkey": "3", "mode": "copy"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["mode"], "copy")
        self.assertEqual(len(data["moved"]), 2)
        for name in ("a.jpg", "b.png"):
            self.assertTrue((self.lib / name).exists(), "复制模式原照片必须保留")
            self.assertTrue((self.lib / "美食" / name).exists())
        self.assertEqual(data["counts"]["categories"][2]["count"], 2)
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        for name in ("a.jpg", "b.png"):
            self.assertTrue((self.lib / name).exists())
            self.assertFalse((self.lib / "美食" / name).exists())

    def test_copy_to_same_category_reports_error(self):
        status, data = self.jpost("/api/classify", {
            "id": library.photo_id("人物/keep.jpg"), "hotkey": "1", "mode": "copy"})
        self.assertEqual(status, 400, data)
        self.assertTrue((self.lib / "人物" / "keep.jpg").exists())
        self.assertEqual(self.jget("/api/state")[1]["counts"]["total"], 4)

    def test_favorites_name_cannot_be_a_category(self):
        status, data = self.jpost("/api/category/add", {"name": "收藏夹"})
        self.assertEqual(status, 400, data)
        self.assertIn("收藏夹", data["error"])

    def test_favorite_requires_write_guard(self):
        target = self.jget("/api/unclassified")[1]["photos"][0]["id"]
        status, _ = self.jpost("/api/favorite", {"ids": [target]}, auth=False)
        self.assertEqual(status, 403)
        status, _ = self.jpost("/api/favorite", {"ids": [target]},
                               headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertTrue((self.lib / "收藏夹").is_dir(), "收藏夹实体目录打开图库即创建")
        self.assertEqual(list((self.lib / "收藏夹").iterdir()), [],
                         "被写保护拦下后没有复制任何文件")

    # ------------------------------------------------------------ 回收站 / 撤回
    def test_delete_moves_to_trash_and_undo_restores(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"] if p["name"] == "b.png"][0]
        status, data = self.jpost("/api/trash", {"ids": [target["id"]]})
        self.assertEqual(status, 200, data)
        self.assertFalse((self.lib / "b.png").exists())
        self.assertEqual(data["counts"]["trash"], 1)
        self.assertEqual(data["counts"]["total"], 3)
        index = self.trash_index()
        self.assertEqual(index["items"][0]["original_rel"], "b.png")

        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "trash")
        self.assertTrue((self.lib / "b.png").exists())
        self.assertEqual(undo["counts"]["trash"], 0)
        self.assertEqual(undo["counts"]["unclassified"], 3)

    def test_multi_step_undo_all_three_kinds(self):
        photos = self.jget("/api/unclassified")[1]["photos"]
        by_name = {p["name"]: p["id"] for p in photos}
        self.jpost("/api/classify", {"id": by_name["a.jpg"], "hotkey": "2"})
        self.jpost("/api/classify", {"id": by_name["b.png"], "hotkey": "3"})
        self.jpost("/api/trash", {"ids": [by_name["c.webp"]]})
        self.assertTrue((self.lib / "风景" / "a.jpg").exists())
        self.assertTrue((self.lib / "美食" / "b.png").exists())
        self.assertFalse((self.lib / "c.webp").exists())

        r1 = self.jpost("/api/undo")[1]
        self.assertEqual(r1["undone"], "trash")
        self.assertTrue((self.lib / "c.webp").exists())
        r2 = self.jpost("/api/undo")[1]
        self.assertEqual(r2["undone"], "move")
        self.assertTrue((self.lib / "b.png").exists())
        self.assertFalse((self.lib / "美食" / "b.png").exists())
        r3 = self.jpost("/api/undo")[1]
        self.assertEqual(r3["undone"], "move")
        self.assertTrue((self.lib / "a.jpg").exists())
        self.assertFalse((self.lib / "风景" / "a.jpg").exists())
        status, _ = self.jpost("/api/undo")
        self.assertEqual(status, 409)

    def test_trash_list_and_restore_api(self):
        target = self.jget("/api/unclassified")[1]["photos"][0]
        self.jpost("/api/trash", {"ids": [target["id"]]})
        status, data = self.jget("/api/trash")
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 1)
        item = data["items"][0]
        self.assertEqual(item["original_rel"], target["rel"])
        self.assertIn("deleted_label", item)
        self.assertFalse(item["expired"])
        status, restored = self.jpost("/api/trash/restore", {"ids": [item["id"]]})
        self.assertEqual(status, 200)
        self.assertEqual(restored["restored"][0]["restored_rel"], target["rel"])
        self.assertTrue((self.lib / target["rel"]).exists())
        self.assertEqual(self.jget("/api/state")[1]["counts"]["trash"], 0)

    def test_trash_thumb_endpoint(self):
        target = self.jget("/api/unclassified")[1]["photos"][0]
        self.jpost("/api/trash", {"ids": [target["id"]]})
        items = self.jget("/api/trash")[1]["items"]
        status, hs, raw = self.get("/api/trash/thumb", id=items[0]["id"], w=120)
        self.assertEqual(status, 200, raw[:200])
        self.assertTrue(hs["content-type"].startswith("image/"))
        self.assertIn(hs.get("x-photosorter-thumb"), ("generated", "cache", "fallback"))
        status, _, _ = self.get("/api/trash/thumb", id="nope")
        self.assertEqual(status, 404)

    def test_empty_trash_requires_confirm(self):
        self.jpost("/api/trash", {"ids": [self.photo_ids()[0]]})
        status, data = self.jpost("/api/trash/empty", {})
        self.assertEqual(status, 409)
        self.assertIn("二次确认", data["error"])
        self.assertEqual(self.jget("/api/state")[1]["counts"]["trash"], 1)
        status, data = self.jpost("/api/trash/empty", {"confirm": True})
        self.assertEqual(status, 200)
        self.assertEqual(data["removed"], 1)
        self.assertEqual(self.jget("/api/state")[1]["counts"]["trash"], 0)

    def test_retention_change_does_not_purge_without_confirm(self):
        photos = self.photo_ids()
        self.jpost("/api/trash", {"ids": photos[:2]})
        self.age_trash(10 * 86400)
        status, data = self.jpost("/api/settings", {"retention_days": 7})
        self.assertEqual(status, 200, data)
        self.assertIsNone(data["cleanup"])
        self.assertEqual(data["expired"], 2)
        state = self.jget("/api/state")[1]
        self.assertEqual(state["counts"]["trash"], 2)
        self.assertEqual(state["trash_expired"], 2)
        stored = list((self.lib / library.DEFAULT_TRASH_DIR / "files").iterdir())
        self.assertEqual(len(stored), 2, "改小保留天数绝不能自动删照片")

        status, pv = self.jpost("/api/settings/preview", {"retention_days": 7})
        self.assertEqual(status, 200)
        self.assertEqual(pv["expired"], 2)
        status, pv = self.jpost("/api/settings/preview", {"retention_days": 30})
        self.assertEqual(pv["expired"], 0)

        # 用户确认后才真正清理
        status, data = self.jpost("/api/settings", {"retention_days": 7, "cleanup": True})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["cleanup"]["removed"]), 2)
        self.assertEqual(self.jget("/api/state")[1]["counts"]["trash"], 0)

    def test_open_library_reports_expired_without_purge(self):
        self.jpost("/api/trash", {"ids": [self.photo_ids()[0]]})
        self.age_trash(30 * 86400)
        status, data = self.jpost("/api/library", {"path": str(self.lib)})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["expired"], 1)
        self.assertEqual(len(list((self.lib / library.DEFAULT_TRASH_DIR / "files").iterdir())), 1)
        state = self.jget("/api/state")[1]
        self.assertEqual(state["counts"]["trash"], 1)
        self.assertEqual(state["trash_expired"], 1)

    def test_cleanup_endpoint_requires_confirm(self):
        self.jpost("/api/trash", {"ids": [self.photo_ids()[0]]})
        self.age_trash(30 * 86400)
        status, data = self.jpost("/api/trash/cleanup", {})
        self.assertEqual(status, 409)
        self.assertIn("二次确认", data["error"])
        self.assertEqual(len(list((self.lib / library.DEFAULT_TRASH_DIR / "files").iterdir())), 1)
        status, data = self.jpost("/api/trash/cleanup", {"confirm": True})
        self.assertEqual(status, 200)
        self.assertEqual(len(data["cleanup"]["removed"]), 1)

    def test_retention_zero_keeps_expired(self):
        self.jpost("/api/trash", {"ids": [self.photo_ids()[0]]})
        self.age_trash(100 * 86400)
        status, data = self.jpost("/api/settings", {"retention_days": 0})
        self.assertEqual(status, 200, data)
        self.assertIsNone(data["cleanup"])
        items = self.jget("/api/trash")[1]["items"]
        self.assertEqual(len(items), 1)
        self.assertFalse(items[0]["expired"])
        self.assertEqual(items[0]["expires_label"], "永不自动清理")
        status, data = self.jpost("/api/trash/cleanup", {"confirm": True})
        self.assertEqual(data["cleanup"]["removed"], [])
        self.assertEqual(self.jget("/api/state")[1]["counts"]["trash"], 1)

    def test_settings_preview_rejects_bad_days(self):
        status, data = self.jpost("/api/settings/preview", {"retention_days": -1})
        self.assertEqual(status, 400)
        self.assertIn("0~3650", data["error"])
        status, data = self.jpost("/api/settings/preview", {"retention_days": "abc"})
        self.assertEqual(status, 400)

    def test_trash_pagination_covers_all_entries(self):
        for i in range(5):
            self._photo("t%d.jpg" % i, when(2026, 4, i + 1))
        self.jpost("/api/refresh")
        ids = [p["id"] for p in self.jget("/api/unclassified")[1]["photos"]
               if p["name"].startswith("t")]
        self.assertEqual(len(ids), 5)
        self.jpost("/api/trash", {"ids": ids})

        status, page1 = self.jget("/api/trash", offset=0, limit=2)
        self.assertEqual(status, 200)
        self.assertEqual(page1["total"], 5)
        self.assertEqual(len(page1["items"]), 2)
        self.assertTrue(page1["has_more"])
        status, page2 = self.jget("/api/trash", offset=2, limit=2)
        self.assertEqual(len(page2["items"]), 2)
        self.assertTrue(page2["has_more"])
        status, page3 = self.jget("/api/trash", offset=4, limit=2)
        self.assertEqual(len(page3["items"]), 1)
        self.assertFalse(page3["has_more"])

    def test_trash_reconcile_orphan_visible_and_restorable(self):
        files = self.lib / library.DEFAULT_TRASH_DIR / "files"
        files.mkdir(parents=True, exist_ok=True)
        orphan = files / "20200101-000000-7777.png"
        orphan.write_bytes(b"\x89PNG\r\n\x1a\n" + b"o" * 8)
        status, data = self.jget("/api/trash")
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 1)
        item = data["items"][0]
        self.assertTrue(item["orphan"])
        self.assertEqual(item["original_rel"], "")
        status, restored = self.jpost("/api/trash/restore", {"ids": [item["id"]]})
        self.assertEqual(status, 200, restored)
        self.assertTrue((self.lib / restored["restored"][0]["restored_rel"]).exists())
        self.assertFalse(orphan.exists())

    def test_undo_failure_keeps_stack(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"] if p["name"] == "a.jpg"][0]
        self.jpost("/api/classify", {"id": target["id"], "hotkey": "1"})
        moved = self.lib / "人物" / "a.jpg"
        content = moved.read_bytes()
        moved.unlink()
        moved.mkdir()               # 目标被外部替换成目录：真实失败（不是失效），栈顶必须保留
        status, data = self.jpost("/api/undo")
        self.assertGreaterEqual(status, 400)
        self.assertEqual(self.jget("/api/state")[1]["undo_depth"], 1,
                         "撤回失败不能把栈顶吞掉")
        moved.rmdir()
        moved.write_bytes(content)
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "a.jpg").exists())

    def test_trash_cleanup_endpoint_after_aging(self):
        self.jpost("/api/trash", {"ids": [self.photo_ids()[0]]})
        self.jpost("/api/settings", {"retention_days": 7})      # 此时没有到期项
        self.age_trash(30 * 86400)                              # 人为把删除时间改老
        status, data = self.jpost("/api/trash/cleanup", {"confirm": True})
        self.assertEqual(status, 200)
        self.assertEqual(len(data["cleanup"]["removed"]), 1)
        self.assertEqual(self.jget("/api/state")[1]["counts"]["trash"], 0)

    def test_undo_when_stack_empty(self):
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409)
        self.assertIn("撤回", data["error"])

    # ------------------------------------------------------------ P2：手动还原后撤回栈卡死
    def test_manual_trash_restore_clears_undo_entry_then_backspace_works(self):
        """P2 回归：删除 A → 分类 B → 回收站手动还原 A → Backspace 必须还能撤回 B。

        旧行为：手动还原后撤回栈里那条 trash 记录还在，之后每次 Backspace 都撞
        409「撤回失败：回收站里没有这条记录」，这条过期记录永远不移除，后面所有
        有效操作全都撤不回来。
        """
        photos = {p["name"]: p["id"] for p in self.jget("/api/unclassified")[1]["photos"]}
        status, data = self.jpost("/api/trash", {"ids": [photos["a.jpg"]]})
        self.assertEqual(status, 200, data)
        item = self.jget("/api/trash")[1]["items"][0]
        status, data = self.jpost("/api/classify", {"id": photos["b.png"], "hotkey": "2"})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.state.undo.depth(), 2)

        status, data = self.jpost("/api/trash/restore", {"ids": [item["id"]]})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["undo_cleaned"], 1, "手动还原的那条删除记录已从撤回栈剔除")
        self.assertEqual(self.state.undo.depth(), 1)

        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "move", "顺延撤回上一条有效操作（分类 B）")
        self.assertFalse((self.lib / "风景" / "b.png").exists())
        self.assertTrue((self.lib / "b.png").exists())
        self.assertTrue((self.lib / "a.jpg").exists(), "手动还原的 a.jpg 保持还原状态")
        self.assertEqual(self.jget("/api/state")[1]["counts"]["trash"], 0)

    def test_undo_skips_stale_trash_entry_left_in_stack(self):
        """并发/历史残留：撤回栈里的 trash 记录已不在回收站索引里 → 跳过它继续撤上一条。"""
        photos = {p["name"]: p["id"] for p in self.jget("/api/unclassified")[1]["photos"]}
        status, data = self.jpost("/api/classify", {"id": photos["b.png"], "hotkey": "2"})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/trash", {"ids": [photos["a.jpg"]]})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.state.undo.depth(), 2)
        # 绕过 AppState 直接清空回收站索引，模拟「老版本残留 / 另一个进程清过」的失效栈顶
        self.state.trash().empty()

        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "move")
        self.assertIn("跳过", undo["detail"])
        self.assertEqual(self.state.undo.depth(), 0, "失效的删除记录已被清掉")
        self.assertTrue((self.lib / "b.png").exists())

    def test_undo_with_only_stale_trash_entries_reports_clearly(self):
        """栈里只剩失效删除记录：明确提示并清空，不再反复 409 卡在同一处。"""
        status, data = self.jpost("/api/trash", {"ids": self.photo_ids()[:1]})
        self.assertEqual(status, 200, data)
        self.state.trash().empty()
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409, data)
        self.assertIn("手动还原", data["error"])
        self.assertEqual(self.state.undo.depth(), 0, "失效记录已清掉，下次不会继续卡")
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409)
        self.assertIn("空的", data["error"])

    def test_empty_trash_clears_undo_entries(self):
        """清空回收站后，撤回栈里指向那些条目的删除记录一起清掉。"""
        self.jpost("/api/trash", {"ids": self.photo_ids()[:2]})
        self.assertEqual(self.state.undo.depth(), 1)
        status, data = self.jpost("/api/trash/empty", {"confirm": True})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["removed"], 2)
        self.assertEqual(self.state.undo.depth(), 0)
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409)
        self.assertIn("空的", data["error"])

    def test_cleanup_expired_trash_clears_undo_entries(self):
        """到期清理删掉的回收站条目，也要从撤回栈里剔掉（否则同样会卡 409）。"""
        self.jpost("/api/trash", {"ids": self.photo_ids()[:1]})
        self.age_trash(30 * 86400)
        status, data = self.jpost("/api/trash/cleanup", {"confirm": True})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["cleanup"]["removed"]), 1)
        self.assertEqual(self.state.undo.depth(), 0)

    # ------------------------------------------------------------ Item 74：复制撤回身份校验 + 撤回栈健壮性
    def test_copy_undo_rejects_modified_copy_and_keeps_entry(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/classify", {
            "id": target["id"], "hotkey": "3", "mode": "copy"})
        self.assertEqual(status, 200, data)
        copy_path = self.lib / "美食" / "a.jpg"
        copy_path.write_bytes(copy_path.read_bytes() + b"CHANGED")
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409, data)
        self.assertIn("副本已被外部修改/替换，为防误删跳过", data["error"])
        self.assertTrue(copy_path.exists(), "被改动的副本必须拒绝删除并保留")
        self.assertTrue((self.lib / "a.jpg").exists())
        self.assertEqual(self.state.undo.depth(), 1, "拒绝误删的记录保留在栈顶")
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409, data)
        self.assertIn("副本已被外部修改/替换，为防误删跳过", data["error"])
        self.assertTrue(copy_path.exists())

    def test_copy_undo_rejects_directory_replacement(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        self.jpost("/api/classify", {"id": target["id"], "hotkey": "3", "mode": "copy"})
        copy_path = self.lib / "美食" / "a.jpg"
        copy_path.unlink()
        copy_path.mkdir()
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409, data)
        self.assertIn("副本已被外部修改/替换，为防误删跳过", data["error"])
        self.assertTrue(copy_path.is_dir(), "变成目录的目标绝不删除")
        self.assertTrue((self.lib / "a.jpg").exists())

    def test_copy_batch_partial_failure_keeps_failed_item_on_top(self):
        photos = {p["name"]: p["id"] for p in self.jget("/api/unclassified")[1]["photos"]}
        status, data = self.jpost("/api/favorite", {
            "ids": [photos["a.jpg"], photos["b.png"]]})
        self.assertEqual(status, 200, data)
        copy_a = self.lib / "收藏夹" / "a.jpg"
        copy_b = self.lib / "收藏夹" / "b.png"
        self.assertTrue(copy_a.exists() and copy_b.exists())
        copy_a.write_bytes(copy_a.read_bytes() + b"MODIFIED")
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["removed"], ["收藏夹/b.png"])
        self.assertTrue(any("副本已被外部修改/替换，为防误删跳过" in e
                            for e in undo["errors"]), undo["errors"])
        self.assertIn("副本已被外部修改/替换，为防误删跳过", undo["detail"])
        self.assertFalse(copy_b.exists(), "未改动的副本正常删除")
        self.assertTrue(copy_a.exists(), "被修改的副本保留")
        self.assertEqual(self.state.undo.depth(), 1)
        top = self.state.undo.peek()
        self.assertEqual(top["kind"], "copy_batch")
        self.assertEqual([it["dest_rel"] for it in top["items"]], ["收藏夹/a.jpg"])
        self.assertTrue((self.lib / "a.jpg").exists() and (self.lib / "b.png").exists())
        self.assertEqual(undo["counts"]["total"], 5, "原照片一张不少")
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409, data)
        self.assertIn("副本已被外部修改/替换，为防误删跳过", data["error"])
        self.assertTrue(copy_a.exists())

    def test_stale_copy_entry_is_skipped_and_previous_undo_runs(self):
        photos = {p["name"]: p["id"] for p in self.jget("/api/unclassified")[1]["photos"]}
        self.jpost("/api/classify", {"id": photos["a.jpg"], "hotkey": "1"})
        self.jpost("/api/favorite", {"ids": [photos["b.png"]]})
        copy_b = self.lib / "收藏夹" / "b.png"
        self.assertTrue(copy_b.exists())
        copy_b.unlink()                     # 副本被外部移走/删除 → 该记录已失效
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "move", "跳过失效副本记录，顺延撤回上一条")
        self.assertIn("跳过", undo["detail"])
        self.assertEqual(self.state.undo.depth(), 0)
        self.assertTrue((self.lib / "a.jpg").exists(), "上一条移动已撤回")
        self.assertFalse((self.lib / "人物" / "a.jpg").exists())
        self.assertTrue((self.lib / "b.png").exists(), "原照片未动")

    def test_stale_move_entry_is_skipped_and_cleared(self):
        target = [p for p in self.jget("/api/unclassified")[1]["photos"]
                  if p["name"] == "a.jpg"][0]
        self.jpost("/api/classify", {"id": target["id"], "hotkey": "1"})
        (self.lib / "人物" / "a.jpg").unlink()   # 目标被外部删除
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409, data)
        self.assertIn("失效", data["error"])
        self.assertEqual(self.state.undo.depth(), 0, "失效记录已自动清理")
        status, data = self.jpost("/api/undo")
        self.assertEqual(status, 409, data)
        self.assertIn("空的", data["error"])

    def test_stale_dir_copy_entry_is_skipped_then_previous_undo_runs(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/category/add", {"name": "归档"})
        self._photo("写真/a.jpg", when(2026, 12, 1))
        self.jpost("/api/refresh")
        photos = {p["name"]: p["id"] for p in self.jget("/api/unclassified")[1]["photos"]}
        self.jpost("/api/classify", {"id": photos["b.png"], "hotkey": "1"})
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["写真"], "target": "归档", "mode": "copy"})
        self.assertEqual(status, 200, data)
        dest = self.lib / "归档" / "写真"
        self.assertTrue((dest / "a.jpg").exists())
        shutil.rmtree(dest)                 # 整个目录副本被外部删除
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "move")
        self.assertIn("跳过", undo["detail"])
        self.assertEqual(self.state.undo.depth(), 0)
        self.assertTrue((self.lib / "b.png").exists())
        self.assertTrue((self.lib / "写真" / "a.jpg").exists())

    def test_dir_copy_undo_identity_preserves_modified_and_new_files(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/category/add", {"name": "归档"})
        self._photo("写真/a.jpg", when(2026, 12, 1), size=30)
        self._photo("写真/sub/b.png", when(2026, 12, 2), size=40)
        self.jpost("/api/refresh")
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["写真"], "target": "归档", "mode": "copy"})
        self.assertEqual(status, 200, data)
        dest_rel = data["results"][0]["dest_rel"]
        self.assertEqual(dest_rel, "归档/写真")
        dest = self.lib / dest_rel
        copy_a = dest / "a.jpg"
        copy_a.write_bytes(copy_a.read_bytes() + b"MODIFIED")
        new_root = dest / "新增.txt"
        new_root.write_text("new file", encoding="utf-8")
        new_sub = dest / "sub" / "新加2.txt"
        new_sub.write_text("new sub file", encoding="utf-8")
        self.assertEqual(self.state.undo.depth(), 1)

        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue(any("副本已被外部修改/替换，为防误删跳过" in e
                            for e in undo["errors"]), undo["errors"])
        self.assertIn("新增文件", undo["detail"])
        self.assertIn("已完整保留", undo["detail"])
        self.assertFalse((dest / "sub" / "b.png").exists(), "未改动的副本文件已删除")
        self.assertTrue(copy_a.exists(), "被修改的副本必须保留")
        self.assertTrue(copy_a.read_bytes().endswith(b"MODIFIED"))
        self.assertTrue(new_root.exists() and new_sub.exists(), "新增文件必须完整保留")
        self.assertTrue((self.lib / "写真" / "a.jpg").exists(), "原图库不动")
        self.assertTrue((self.lib / "写真" / "sub" / "b.png").exists())
        self.assertEqual(self.state.undo.depth(), 1, "未成功的子项保留在栈顶")
        top = self.state.undo.peek()
        self.assertEqual(top["kind"], "dir_copy_batch")
        self.assertEqual([it["dest_rel"] for it in top["items"]], [dest_rel])
        self.assertEqual([m["rel"] for m in top["items"][0]["manifest"]], ["a.jpg"])

        # 外部删掉被拒绝的副本后重试：剩下新增文件仍完整保留，条目正常出栈
        copy_a.unlink()
        status, undo2 = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo2)
        self.assertTrue(new_root.exists() and new_sub.exists())
        self.assertEqual(self.state.undo.depth(), 0)
        self.assertTrue((self.lib / "写真" / "a.jpg").exists())

    def test_dir_copy_undo_preserves_new_files_and_allows_clean_undo(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/category/add", {"name": "归档"})
        self._photo("写真/a.jpg", when(2026, 12, 3))
        self.jpost("/api/refresh")
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["写真"], "target": "归档", "mode": "copy"})
        self.assertEqual(status, 200, data)
        dest_rel = data["results"][0]["dest_rel"]
        dest = self.lib / dest_rel
        new_file = dest / "用户新放.txt"
        new_file.write_text("keep", encoding="utf-8")
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((dest / "a.jpg").exists(), "未改动的副本文件已删除")
        self.assertTrue(new_file.exists(), "新放入的文件必须保留")
        self.assertIn("新增文件", undo["detail"])
        self.assertEqual(self.state.undo.depth(), 0, "复制副本已处理完，记录正常出栈")
        self.assertTrue((self.lib / "写真" / "a.jpg").exists())

    def test_move_batch_partial_failure_keeps_remaining_item(self):
        photos = {p["name"]: p["id"] for p in self.jget("/api/unclassified")[1]["photos"]}
        status, data = self.jpost("/api/classify/batch", {
            "ids": [photos["a.jpg"], photos["b.png"]], "hotkey": "2"})
        self.assertEqual(status, 200, data)
        moved_a = self.lib / "风景" / "a.jpg"
        content = moved_a.read_bytes()
        moved_a.unlink()
        moved_a.mkdir()                     # a 的真实撤回失败；b 应成功
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(len(undo["restored"]), 1)
        self.assertEqual(len(undo["errors"]), 1)
        self.assertTrue((self.lib / "b.png").exists(), "成功的子项已撤回")
        self.assertFalse((self.lib / "风景" / "b.png").exists())
        self.assertEqual(self.state.undo.depth(), 1)
        top = self.state.undo.peek()
        self.assertEqual(top["kind"], "move_batch")
        self.assertEqual([it["dest_rel"] for it in top["items"]], ["风景/a.jpg"])
        moved_a.rmdir()
        moved_a.write_bytes(content)
        status, undo2 = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo2)
        self.assertTrue((self.lib / "a.jpg").exists())
        self.assertEqual(self.state.undo.depth(), 0)

    def test_trash_batch_partial_failure_keeps_failed_item(self):
        photos = {p["name"]: p["id"] for p in self.jget("/api/unclassified")[1]["photos"]}
        status, data = self.jpost("/api/trash", {
            "ids": [photos["a.jpg"], photos["b.png"]]})
        self.assertEqual(status, 200, data)
        items = self.jget("/api/trash")[1]["items"]
        item_a = [it for it in items if it["original_rel"] == "a.jpg"][0]
        stored = self.lib / library.DEFAULT_TRASH_DIR / "files" / item_a["stored_name"]
        backup = self.tmp / "stored-a.bak"
        shutil.move(str(stored), str(backup))   # 模拟 a 的回收站文件丢失
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(len(undo["restored"]), 1)
        self.assertTrue((self.lib / "b.png").exists(), "b 正常还原")
        self.assertFalse((self.lib / "a.jpg").exists())
        self.assertEqual(len(undo["errors"]), 1)
        self.assertEqual(self.state.undo.depth(), 1)
        top = self.state.undo.peek()
        self.assertEqual(top["kind"], "trash")
        self.assertEqual([it["id"] for it in top["items"]], [item_a["id"]])
        shutil.move(str(backup), str(stored))
        status, undo2 = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo2)
        self.assertTrue((self.lib / "a.jpg").exists(), "失败子项保留后可重试成功")
        self.assertEqual(self.state.undo.depth(), 0)

    def test_categories_save_accepts_empty_list(self):
        status, data = self.jpost("/api/categories", {"categories": []})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["categories"], [])
        self.assertEqual(self.jget("/api/categories")[1]["categories"], [])

    # ------------------------------------------------------------ 静态资源与路径安全
    def test_index_served(self):
        status, hs, raw = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", hs["content-type"])
        self.assertIn("照片筛选器", raw.decode("utf-8"))
        status, _, _ = self.get("/style.css")
        self.assertEqual(status, 200)
        status, _, _ = self.get("/missing-asset.js")
        self.assertEqual(status, 404)

    def test_static_traversal_blocked(self):
        for path in ("/../server.py", "/..%2fserver.py", "/%2e%2e/%2e%2e/server.py",
                     "/web/../../server.py", "/%2e%2e%5cserver.py"):
            status, _, raw = self.get(path)
            self.assertEqual(status, 403, "%s -> %s %s" % (path, status, raw[:80]))

    def test_file_and_thumb_served(self):
        pid = self.photo_id("a.jpg")
        status, hs, raw = self.get("/api/file", id=pid)
        self.assertEqual(status, 200)
        self.assertTrue(hs["content-type"].startswith("image/"))
        self.assertEqual(raw, (self.lib / "a.jpg").read_bytes())
        status, hs, raw = self.get("/api/thumb", id=pid, w=200)
        self.assertEqual(status, 200)
        self.assertTrue(hs["content-type"].startswith("image/"))
        self.assertIn(hs.get("x-photosorter-thumb"), ("generated", "cache", "fallback"))
        status, hs2, raw2 = self.get("/api/thumb", id=pid, w=200)
        self.assertEqual(status, 200)
        if hs.get("x-photosorter-thumb") == "generated":
            self.assertEqual(hs2.get("x-photosorter-thumb"), "cache")
        self.assertEqual(raw, raw2)

    def test_file_traversal_blocked(self):
        self._photo("secret.jpg", when(2026, 1, 1), root=self.tmp)
        for token in (library.photo_id("../secret.jpg"),
                      library.photo_id("C:/Windows/win.ini"),
                      "../secret.jpg", "not base64 !", ""):
            status, _, _ = self.get("/api/file", id=token)
            self.assertEqual(status, 403, token)

    def test_file_missing_rejected(self):
        status, _, _ = self.get("/api/file", id=library.photo_id("gone.jpg"))
        self.assertEqual(status, 403)

    # ------------------------------------------------------------ 写保护
    def test_post_requires_custom_header(self):
        status, data = self.jpost("/api/refresh", {}, auth=False)
        self.assertEqual(status, 403)
        self.assertIn("X-PhotoSorter", data["error"])

    def test_cross_origin_rejected(self):
        status, data = self.jpost("/api/refresh", {}, headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertIn("跨站", data["error"])
        status, data = self.jpost("/api/refresh", {}, headers={
            "Origin": "http://127.0.0.1:%d" % self.port})
        self.assertEqual(status, 200, data)

    def test_host_header_whitelist(self):
        status, _, raw = self.req("GET", "/api/health", headers={"Host": "evil.com"})
        self.assertEqual(status, 403)
        self.assertIn("Host", raw.decode("utf-8"))
        for host in ("127.0.0.1:%d" % self.port, "localhost:%d" % self.port,
                     "127.0.0.1", "localhost"):
            status, _, _ = self.req("GET", "/api/health", headers={"Host": host})
            self.assertEqual(status, 200, host)
        # DNS 重绑定组合：evil Host + evil Origin + 带写操作头，也必须 403
        status, _, raw = self.req("POST", "/api/refresh", body={}, headers={
            "Host": "evil.com", "Origin": "http://evil.com", "X-PhotoSorter": "1"})
        self.assertEqual(status, 403)
        self.assertIn("Host", raw.decode("utf-8"))

    def test_unknown_api_404(self):
        status, _, _ = self.get("/api/nope")
        self.assertEqual(status, 404)
        status, data = self.jpost("/api/nope", {})
        self.assertEqual(status, 404)
        self.assertIn("未知接口", data["error"])

    def test_put_delete_rejected(self):
        status, _, _ = self.req("PUT", "/api/state")
        self.assertEqual(status, 404)
        status, _, _ = self.req("DELETE", "/api/trash")
        self.assertEqual(status, 404)

    def test_host_must_be_loopback(self):
        with self.assertRaises(ValueError):
            server.make_server(self.state, host="0.0.0.0")

    # ------------------------------------------------------------ 图库 / 类目持久化
    def test_open_missing_library_409(self):
        status, data = self.jpost("/api/library", {"path": str(self.tmp / "nope")})
        self.assertEqual(status, 409)
        self.assertFalse(data["ok"])

    def test_appstate_can_skip_last_library(self):
        cfg = config_mod.Config.load(paths.config_file(self.home))
        cfg.set_last_library(self.lib)
        st = server.AppState(paths.config_file(self.home), self.home,
                             log=lambda m: None, load_last=False)
        self.assertIsNone(st.root, "命令行已给 --library 时不该先扫上次图库")
        st.open_library(str(self.lib))
        self.assertEqual(st.root, self.lib.resolve())

    def test_categories_saved_per_library_without_blind_inheritance(self):
        status, data = self.jpost("/api/categories", {"categories": [
            {"name": "甲"}, {"name": "乙"}]})
        self.assertEqual(status, 200, data)
        self.assertEqual([c["name"] for c in data["categories"][:2]], ["甲", "乙"])

        lib2 = self.tmp / "lib2"
        lib2.mkdir()
        self._photo("x.jpg", when(2026, 1, 1), root=lib2)
        status, data = self.jpost("/api/library", {"path": str(lib2)})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["state"]["counts"]["categories"], [],
                         "没配过类目的新图库不能沿用上一个图库的分类")
        self.assertEqual(self.jget("/api/categories")[1]["categories"], [])

        self.jpost("/api/categories", {"categories": [{"name": "丙"}]})
        status, data = self.jpost("/api/library", {"path": str(self.lib)})
        self.assertEqual([c["name"] for c in data["state"]["counts"]["categories"][:2]],
                         ["甲", "乙"])
        status, data = self.jpost("/api/library", {"path": str(lib2)})
        self.assertEqual([c["name"] for c in self.jget("/api/categories")[1]["categories"]],
                         ["丙"])

    def test_folder_sync_open_refresh_recursive_and_no_cross_library_inheritance(self):
        """Item 109：打开/切换/重扫图库自动把根目录一级子文件夹补齐为分类；
        多级子文件夹递归透传 targets/browse；未分类不重复计入；新图库不沿用旧图库分类。"""
        lib_a = self.tmp / "lib-folder-sync-a"
        lib_a.mkdir()
        self._photo("root.jpg", when(2026, 1, 1), root=lib_a)
        self._photo("A/B/C/inside.jpg", when(2026, 1, 2), root=lib_a)
        self._photo("A/B/C/D/deep.jpg", when(2026, 1, 3), root=lib_a)
        self._photo("A/top.jpg", when(2026, 1, 4), root=lib_a)
        self._photo("未分类/todo.jpg", when(2026, 1, 5), root=lib_a)
        self._photo("收藏夹/fav.jpg", when(2026, 1, 6), root=lib_a)
        (lib_a / library.DEFAULT_TRASH_DIR).mkdir()
        status, data = self.jpost("/api/library", {"path": str(lib_a)})
        self.assertEqual(status, 200, data)
        cats = self.jget("/api/state")[1]["categories"]
        self.assertEqual([c["name"] for c in cats], ["A"],
                         "只自动登记真实一级文件夹 A（跳过未分类/收藏夹/回收站），不恢复 9 预设")
        auto = cats[0]
        self.assertEqual((auto["name"], auto["folder"], auto["hotkey"], auto["enabled"]),
                         ("A", "A", "", True))
        self.assertTrue(auto["id"])
        persisted = config_mod.Config.load(paths.config_file(self.home)).categories_for(lib_a)
        self.assertEqual([(c["name"], c["folder"], c["hotkey"], c["enabled"]) for c in persisted],
                         [("A", "A", "", True)], "自动发现的分类必须落盘到该图库专属配置")

        # 递归：targets 返回 A / A/B / A/B/C / A/B/C/D，browse 逐级进入并带父级路径
        targets = {t["path"]: t for t in self.jget("/api/targets")[1]["targets"]}
        for path, depth, is_top in (("A", 1, True), ("A/B", 2, False),
                                    ("A/B/C", 3, False), ("A/B/C/D", 4, False)):
            self.assertIn(path, targets)
            self.assertEqual(targets[path]["depth"], depth, path)
            self.assertEqual(targets[path]["is_top"], is_top, path)
        self.assertEqual(targets["A"]["slot_id"], auto["id"])
        self.assertEqual(targets["A"]["count"], 3, "A 计数含整棵子树")
        self.assertEqual(targets["A/B/C/D"]["count"], 1)
        status, page = self.jget("/api/browse", dir="A")
        self.assertEqual(status, 200)
        self.assertEqual([d["name"] for d in page["dirs"]], ["B"])
        self.assertEqual([p["name"] for p in page["photos"]], ["top.jpg"])
        status, page = self.jget("/api/browse", dir="A/B/C")
        self.assertEqual(status, 200)
        self.assertEqual([d["name"] for d in page["dirs"]], ["D"])
        self.assertEqual([p["name"] for p in page["photos"]], ["inside.jpg"])
        self.assertEqual(page["parent"], "A/B")
        status, page = self.jget("/api/browse", dir="A/B/C/D")
        self.assertEqual(status, 200)
        self.assertEqual([p["name"] for p in page["photos"]], ["deep.jpg"])

        # unclassified 不重复计入 A 内照片；未分类文件夹仍算未分类；收藏夹不算
        status, unc = self.jget("/api/unclassified", limit=50)
        self.assertEqual(status, 200)
        self.assertEqual(sorted(p["name"] for p in unc["photos"]), ["root.jpg", "todo.jpg"])
        self.assertEqual(unc["all_total"], 2)
        counts = self.jget("/api/state")[1]["counts"]
        self.assertEqual(counts["unclassified"], 2)
        self.assertEqual(counts["categories"][0]["count"], 3)

        # 切换到无子目录的新图库：不沿用 A，保持 0 个分类
        lib_empty = self.tmp / "lib-folder-sync-empty"
        lib_empty.mkdir()
        self._photo("only.jpg", when(2026, 2, 1), root=lib_empty)
        status, data = self.jpost("/api/library", {"path": str(lib_empty)})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.jget("/api/state")[1]["categories"], [],
                         "全新空图库保持 0 个分类，不沿用上一个图库的 A")
        self.assertEqual(self.jget("/api/unclassified")[1]["all_total"], 1)

        # 外部新建目录 → refresh（rescan）自动补齐
        self._photo("Zext/Sub/x.jpg", when(2026, 2, 2), root=lib_empty)
        status, data = self.jpost("/api/refresh")
        self.assertEqual(status, 200, data)
        cats = self.jget("/api/categories")[1]["categories"]
        self.assertEqual([(c["name"], c["folder"], c["hotkey"], c["enabled"]) for c in cats],
                         [("Zext", "Zext", "", True)])
        self.assertEqual(self.jget("/api/unclassified")[1]["all_total"], 1,
                         "自动登记 Zext 后其照片不再算未分类")
        tmap = {t["path"]: t for t in self.jget("/api/targets")[1]["targets"]}
        self.assertIn("Zext/Sub", tmap)
        self.assertEqual(tmap["Zext/Sub"]["depth"], 2)
        self.assertTrue((lib_empty / "Zext" / "Sub" / "x.jpg").is_file(), "不移动任何文件")

        # 已有分类顺序/快捷键/启用状态/动作槽位全部保留，只把新目录追加到末尾
        saved = self.jpost("/api/categories", {"categories": [
            {"name": "已有槽", "folder": "已有槽", "hotkey": "Q", "enabled": True},
            {"name": "停用槽", "folder": "停用槽", "hotkey": "W", "enabled": False},
            {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "E"},
            {"name": "不分类", "folder": config_mod.ACTION_SKIP, "hotkey": "R"},
        ]})[1]["categories"]
        # Item 115：__action:skip 已恢复为合法动作目标，保存时原样保留
        self.assertEqual([c["folder"] for c in saved],
                         ["已有槽", "停用槽", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP])
        before_existing = [(c["id"], c["folder"], c["name"], c["hotkey"], c["enabled"])
                           for c in saved]
        self._photo("Aext/y.jpg", when(2026, 2, 3), root=lib_empty)
        status, data = self.jpost("/api/refresh")
        self.assertEqual(status, 200, data)
        cats = self.jget("/api/categories")[1]["categories"]
        self.assertEqual([c["folder"] for c in cats],
                         ["已有槽", "停用槽", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP,
                          "Aext", "Zext"],
                         "保留原顺序与动作槽位，新文件夹按稳定顺序追加到末尾")
        self.assertEqual([(c["id"], c["folder"], c["name"], c["hotkey"], c["enabled"])
                          for c in cats[:4]], before_existing,
                         "已有槽位的 id/快捷键/启用状态/顺序一个都不变")
        for c, folder in ((cats[4], "Aext"), (cats[5], "Zext")):
            self.assertEqual((c["name"], c["folder"], c["hotkey"], c["enabled"]),
                             (folder, folder, "", True))
            self.assertTrue(c["id"])
        self.assertTrue((lib_empty / "Zext" / "Sub" / "x.jpg").is_file())
        self.assertTrue((lib_empty / "Aext" / "y.jpg").is_file())
        self.assertEqual(self.jget("/api/unclassified")[1]["all_total"], 1)
        reloaded = config_mod.Config.load(paths.config_file(self.home)).categories_for(lib_empty)
        self.assertEqual([c["folder"] for c in reloaded],
                         ["已有槽", "停用槽", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP,
                          "Aext", "Zext"])

        # 切回 lib_a：仍从它自己的专属配置恢复 A（不受 lib_empty 影响）
        status, data = self.jpost("/api/library", {"path": str(lib_a)})
        self.assertEqual(status, 200, data)
        self.assertEqual([c["folder"] for c in self.jget("/api/categories")[1]["categories"]],
                         ["A"])
        # 再切回 lib_empty：保留下来的顺序/动作槽位/自动目录仍在
        status, data = self.jpost("/api/library", {"path": str(lib_empty)})
        self.assertEqual(status, 200, data)
        self.assertEqual([c["folder"] for c in self.jget("/api/categories")[1]["categories"]],
                         ["已有槽", "停用槽", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP,
                          "Aext", "Zext"])

    def test_folder_sync_on_open_preserves_existing_order_hotkeys_enabled_actions(self):
        """open_library 同步时保留已有分类的名字/顺序/快捷键/启用状态与动作槽位。"""
        lib = self.tmp / "lib-sync-open-preserve"
        lib.mkdir()
        self._photo("已有/a.jpg", when(2026, 3, 1), root=lib)
        self._photo("新目录/b.jpg", when(2026, 3, 2), root=lib)
        self._photo("未分类/c.jpg", when(2026, 3, 3), root=lib)
        self.state.config.set_categories(lib, config_mod.normalize_categories([
            {"name": "改名后的已有", "folder": "已有", "hotkey": "1", "enabled": True},
            {"name": "停用分类", "folder": "停用分类", "hotkey": "2", "enabled": False},
            {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "3"},
            {"name": "不分类", "folder": config_mod.ACTION_SKIP, "hotkey": "4"},
        ], self.state.config.trash_dir_name))
        status, data = self.jpost("/api/library", {"path": str(lib)})
        self.assertEqual(status, 200, data)
        cats = self.jget("/api/categories")[1]["categories"]
        self.assertEqual([c["folder"] for c in cats],
                         ["已有", "停用分类", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP, "新目录"])
        self.assertEqual((cats[0]["name"], cats[0]["hotkey"], cats[0]["enabled"]),
                         ("改名后的已有", "1", True))
        self.assertEqual((cats[1]["name"], cats[1]["hotkey"], cats[1]["enabled"]),
                         ("停用分类", "2", False))
        self.assertEqual((cats[2]["folder"], cats[2]["name"], cats[2]["hotkey"]),
                         (config_mod.ACTION_TRASH, "删除", "3"))
        self.assertEqual((cats[3]["folder"], cats[3]["name"], cats[3]["hotkey"]),
                         (config_mod.ACTION_SKIP, "不分类", "4"))
        self.assertEqual((cats[4]["name"], cats[4]["folder"], cats[4]["hotkey"],
                          cats[4]["enabled"]), ("新目录", "新目录", "", True))
        self.assertTrue(cats[3]["id"])
        # 不移动文件；未分类/收藏夹不会变成分类
        self.assertTrue((lib / "已有" / "a.jpg").is_file())
        self.assertTrue((lib / "新目录" / "b.jpg").is_file())
        self.assertTrue((lib / "未分类" / "c.jpg").is_file())
        self.assertNotIn("未分类", [c["folder"] for c in cats])
        reloaded = config_mod.Config.load(paths.config_file(self.home)).categories_for(lib)
        self.assertEqual([c["folder"] for c in reloaded],
                         ["已有", "停用分类", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP, "新目录"])
        self.assertEqual([c["id"] for c in reloaded], [c["id"] for c in cats])
        self.assertEqual(reloaded[0]["name"], "改名后的已有")
        self.assertFalse(reloaded[1]["enabled"])

    def test_settings_persist_to_disk(self):
        status, data = self.jpost("/api/settings", {"page_size": 120, "retention_days": 30})
        self.assertEqual(status, 200)
        cfg = config_mod.Config.load(paths.config_file(self.home))
        self.assertEqual(cfg.page_size, 120)
        self.assertEqual(cfg.retention_days, 30)

    def test_invalid_settings_rejected(self):
        status, data = self.jpost("/api/settings", {"page_size": 1})
        self.assertEqual(status, 400)
        self.assertIn("每页张数", data["error"])
        status, data = self.jpost("/api/settings", {"retention_days": -5})
        self.assertEqual(status, 400)

    def test_refresh_picks_up_external_changes(self):
        (self.lib / "a.jpg").unlink()
        status, data = self.jpost("/api/refresh")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["state"]["counts"]["unclassified"], 2)

    # ------------------------------------------------------------ 默认图库 / 投喂 / 子图库
    def test_default_library_created_in_isolated_path(self):
        old = os.environ.get("PHOTO_SORTER_DEFAULT_LIBRARY")
        try:
            target = self.tmp / "图库"
            os.environ["PHOTO_SORTER_DEFAULT_LIBRARY"] = str(target)
            home2 = self.tmp / "home-default"
            st = server.AppState(paths.config_file(home2), home2,
                                 log=lambda m: None, load_last=True)
            self.assertEqual(st.root, target.resolve())
            self.assertTrue(target.is_dir(), "默认图库不存在要安全创建")
            self.assertEqual(st.config.get("last_library"), str(target.resolve()))
            self.assertEqual(st.counts()["total"], 0)
        finally:
            if old is None:
                os.environ.pop("PHOTO_SORTER_DEFAULT_LIBRARY", None)
            else:
                os.environ["PHOTO_SORTER_DEFAULT_LIBRARY"] = old

    def test_feed_endpoint_copies_folder_into_unclassified(self):
        src = self.tmp / "feed-src"
        one = self._real_photo("feed-src/one.jpg", when(2026, 3, 1), root=self.tmp)
        self._real_photo("feed-src/sub/two.png", when(2026, 3, 2),
                         color=(1, 2, 3), root=self.tmp)
        (src / "sub" / "note.txt").write_text("x", encoding="utf-8")
        (src / "bad.jpg").write_bytes(b"broken image")
        status, data = self.jpost("/api/feed", {"paths": [str(src)], "keep_structure": False})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["archived_count"], 2)
        self.assertEqual(data["skipped_count"], 2)
        self.assertTrue((self.lib / "未分类" / "one.jpg").exists())
        self.assertTrue((self.lib / "未分类" / "two.png").exists())
        self.assertAlmostEqual((self.lib / "未分类" / "one.jpg").stat().st_mtime,
                               when(2026, 3, 1), delta=2, msg="投喂保留原 mtime")
        self.assertEqual(data["counts"]["total"], 6)
        self.assertEqual(data["counts"]["unclassified"], 5)
        timeline = self.jget("/api/timeline")[1]
        self.assertEqual(timeline["total"], 6, "投喂后自动重扫，时间分类立即可见")

    def test_feed_rejects_relative_and_requires_write_guard(self):
        status, data = self.jpost("/api/feed", {"paths": ["..\\secret\\x.jpg"]})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["archived_count"], 0, "相对路径/穿越路径绝不能复制")
        self.assertEqual(data["skipped_count"], 1)
        status, _ = self.jpost("/api/feed", {"paths": [str(self.tmp)]}, auth=False)
        self.assertEqual(status, 403)
        self.assertTrue((self.lib / "未分类").is_dir(), "未分类实体目录打开图库即创建")
        self.assertEqual(list((self.lib / "未分类").iterdir()), [],
                         "被拒绝的投喂不写入任何文件")

    def test_feed_upload_raw_bytes_preserves_name_and_mtime(self):
        src = self._real_photo("upload-src.png", when(2026, 4, 1), root=self.tmp)
        raw = src.read_bytes()
        from urllib.parse import urlencode
        qs = urlencode({"name": "上传 照片.png", "mtime": str(int(when(2026, 4, 1) * 1000)),
                        "refresh": "0"})
        status, _, body = self.req("POST", "/api/feed/upload?" + qs, body=raw,
                                   headers={"X-PhotoSorter": "1"})
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(status, 200, data)
        self.assertEqual(data["dest_rel"], "未分类/上传 照片.png")
        self.assertTrue((self.lib / "未分类" / "上传 照片.png").exists())
        status, _, body = self.req("POST", "/api/feed/upload?name=bad.jpg",
                                   body=b"not an image",
                                   headers={"X-PhotoSorter": "1"})
        self.assertEqual(status, 400, body.decode("utf-8"))
        self.assertFalse((self.lib / "未分类" / "bad.jpg").exists())

    def test_subalbum_add_targets_rename_and_undo_remap(self):
        status, data = self.jpost("/api/category/add", {"name": "写真"})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/subalbum/add", {"parent": "写真", "name": "2026-12 套图A"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["rel"], "写真/2026-12 套图A")
        targets = self.jget("/api/targets")[1]["targets"]
        self.assertIn("写真/2026-12 套图A", [t["path"] for t in targets])

        photo = [p for p in self.jget("/api/unclassified")[1]["photos"]
                 if p["name"] == "a.jpg"][0]
        status, data = self.jpost("/api/classify", {
            "id": photo["id"], "target": "写真/2026-12 套图A", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["moved"]["dest_rel"], "写真/2026-12 套图A/a.jpg")

        status, data = self.jpost("/api/subalbum/rename", {
            "rel": "写真/2026-12 套图A", "name": "套图B"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "写真" / "套图B" / "a.jpg").exists())
        self.assertFalse((self.lib / "写真" / "2026-12 套图A").exists())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "a.jpg").exists(), "子图库改名后撤回仍回到原位置")
        self.assertFalse((self.lib / "写真" / "套图B" / "a.jpg").exists())

        status, data = self.jpost("/api/subalbum/delete", {"rel": "写真/套图B"})
        self.assertEqual(status, 200, data)
        self.assertFalse((self.lib / "写真" / "套图B").exists())

    def test_classify_move_copy_multilevel_subalbum_targets(self):
        """POST /api/classify、/api/classify-batch 支持 mode=move|copy 与多级子图库 target；
        /api/categories/add 支持多级 parent；/api/targets 返回多级 depth/path。"""
        # 多级子图库：/api/categories/add 带 parent 连续建两级（第二级 parent 用反斜杠验证归一化）
        status, data = self.jpost("/api/categories/add", {"name": "家人", "parent": "人物"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["category"]["folder"], "人物/家人")
        self.assertTrue((self.lib / "人物" / "家人").is_dir())
        self.assertEqual(len(data["categories"]), 9, "子图库不写入一级分类槽位")
        status, data = self.jpost("/api/categories/add",
                                  {"name": "小孩", "parent": "人物\\家人"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["category"]["folder"], "人物/家人/小孩")
        self.assertTrue((self.lib / "人物" / "家人" / "小孩").is_dir())
        # 同名子图库拒绝，不覆盖
        status, data = self.jpost("/api/categories/add", {"name": "小孩", "parent": "人物/家人"})
        self.assertEqual(status, 400, data)

        # /api/targets 列出多级子图库（path/depth/is_top/name）
        status, data = self.jget("/api/targets")
        self.assertEqual(status, 200, data)
        tmap = {t["path"]: t for t in data["targets"]}
        for path, depth, name in (
                ("人物", 1, "人物"),
                ("人物/家人", 2, "家人"),
                ("人物/家人/小孩", 3, "小孩")):
            self.assertIn(path, tmap)
            self.assertEqual(tmap[path]["depth"], depth, path)
            self.assertEqual(tmap[path]["is_top"], depth == 1, path)
            self.assertEqual(tmap[path]["name"], name, path)

        def unclassified():
            return {p["name"]: p["id"] for p in self.jget("/api/unclassified")[1]["photos"]}

        ids = unclassified()
        target = "人物/家人/小孩"
        # 单张 copy：原图保留，副本进多级子图库；撤回只删副本
        status, data = self.jpost("/api/classify", {
            "id": ids["a.jpg"], "target": target, "mode": "copy"})
        self.assertEqual(status, 200, data)
        moved = data["moved"]
        self.assertEqual(moved["mode"], "copy")
        self.assertEqual(moved["target"], target)
        self.assertEqual(moved["category"], "小孩")
        self.assertEqual(moved["dest_rel"], target + "/a.jpg")
        self.assertTrue((self.lib / "a.jpg").is_file())
        self.assertTrue((self.lib / "人物" / "家人" / "小孩" / "a.jpg").is_file())
        self.assertEqual(self.jget("/api/state")[1]["counts"]["total"], 5)
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "copy_batch")
        self.assertFalse((self.lib / "人物" / "家人" / "小孩" / "a.jpg").exists())
        self.assertTrue((self.lib / "a.jpg").is_file())
        self.assertEqual(self.jget("/api/state")[1]["counts"]["total"], 4)

        # 单张 move：target 用反斜杠也正常归一到多级路径；撤回回到原位
        status, data = self.jpost("/api/classify", {
            "id": ids["b.png"], "target": "人物\\家人\\小孩", "mode": "move"})
        self.assertEqual(status, 200, data)
        moved = data["moved"]
        self.assertEqual(moved["mode"], "move")
        self.assertEqual(moved["target"], target)
        self.assertEqual(moved["dest_rel"], target + "/b.png")
        self.assertFalse((self.lib / "b.png").exists())
        self.assertTrue((self.lib / "人物" / "家人" / "小孩" / "b.png").is_file())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "b.png").is_file())
        self.assertFalse((self.lib / "人物" / "家人" / "小孩" / "b.png").exists())

        # 批量 copy（新路径 /api/classify-batch）：两张都保留原图 + 副本，一次撤整批
        batch_ids = [unclassified()["a.jpg"], unclassified()["c.webp"]]
        status, data = self.jpost("/api/classify-batch", {
            "ids": batch_ids, "target": target, "mode": "copy"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["mode"], "copy")
        self.assertEqual(data["errors"], [])
        self.assertEqual(len(data["moved"]), 2)
        self.assertTrue(all(m.get("mode") == "copy" for m in data["moved"]))
        for name in ("a.jpg", "c.webp"):
            self.assertTrue((self.lib / name).is_file())
            self.assertTrue((self.lib / "人物" / "家人" / "小孩" / name).is_file())
        self.assertEqual(self.jget("/api/state")[1]["counts"]["total"], 6)
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "copy_batch")
        for name in ("a.jpg", "c.webp"):
            self.assertTrue((self.lib / name).is_file())
            self.assertFalse((self.lib / "人物" / "家人" / "小孩" / name).exists())
        self.assertEqual(self.jget("/api/state")[1]["counts"]["total"], 4)

        # 批量 move（旧别名 /api/classify/batch）：两张移入多级子图库，一次撤回还原
        status, data = self.jpost("/api/classify/batch", {
            "ids": batch_ids, "target": target, "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["mode"], "move")
        self.assertEqual(len(data["moved"]), 2)
        for name in ("a.jpg", "c.webp"):
            self.assertFalse((self.lib / name).exists())
            self.assertTrue((self.lib / "人物" / "家人" / "小孩" / name).is_file())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "move_batch")
        for name in ("a.jpg", "c.webp"):
            self.assertTrue((self.lib / name).is_file())
            self.assertFalse((self.lib / "人物" / "家人" / "小孩" / name).exists())

        # 非法 mode / 不存在的顶级分类：400 / 404，且不改动文件
        status, data = self.jpost("/api/classify", {
            "id": unclassified()["a.jpg"], "target": target, "mode": "hardlink"})
        self.assertEqual(status, 400, data)
        status, data = self.jpost("/api/classify-batch", {
            "ids": batch_ids, "target": target, "mode": "hardlink"})
        self.assertEqual(status, 400, data)
        status, data = self.jpost("/api/classify", {
            "id": unclassified()["a.jpg"], "target": "不存在/深层", "mode": "move"})
        self.assertEqual(status, 404, data)
        self.assertTrue((self.lib / "a.jpg").is_file())
        self.assertFalse((self.lib / "不存在").exists())

    def test_subalbum_delete_nonempty_requires_mode_and_moves_to_unclassified(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/subalbum/add", {"parent": "写真", "name": "套图A"})
        self._photo("写真/套图A/p.jpg", when(2026, 6, 1))
        self.jpost("/api/refresh")
        status, data = self.jpost("/api/subalbum/delete", {"rel": "写真/套图A"})
        self.assertEqual(status, 409, data)
        self.assertEqual(data["count"], 1)
        self.assertTrue((self.lib / "写真" / "套图A" / "p.jpg").exists())
        status, data = self.jpost("/api/subalbum/delete",
                                  {"rel": "写真/套图A", "mode": "unclassified"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["moved_count"], 1)
        self.assertTrue((self.lib / "未分类" / "p.jpg").exists())
        self.assertFalse((self.lib / "写真" / "套图A").exists())

    def test_subalbum_delete_trash_rejects_non_media_files(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/subalbum/add", {"parent": "写真", "name": "套图A"})
        self._photo("写真/套图A/p.jpg", when(2026, 6, 1))
        (self.lib / "写真" / "套图A" / "备注.txt").write_text("备注", encoding="utf-8")
        self.jpost("/api/refresh")
        status, data = self.jpost("/api/subalbum/delete",
                                  {"rel": "写真/套图A", "mode": "trash"})
        self.assertEqual(status, 409, data)
        self.assertIn("备注.txt", data["error"])
        self.assertIn("非照片/视频", data["error"])
        self.assertTrue((self.lib / "写真" / "套图A" / "p.jpg").exists())
        self.assertTrue((self.lib / "写真" / "套图A" / "备注.txt").exists())
        self.assertEqual(self.jget("/api/state")[1]["counts"]["trash"], 0)

    def test_subalbum_rename_remaps_trash_original_path(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/subalbum/add", {"parent": "写真", "name": "套图A"})
        self._photo("写真/套图A/p.jpg", when(2026, 7, 1))
        self.jpost("/api/refresh")
        token = library.photo_id("写真/套图A/p.jpg")
        status, data = self.jpost("/api/trash", {"ids": [token]})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/subalbum/rename", {
            "rel": "写真/套图A", "name": "套图B"})
        self.assertEqual(status, 200, data)
        items = self.jget("/api/trash")[1]["items"]
        self.assertEqual(items[0]["original_rel"], "写真/套图B/p.jpg",
                         "子图库改名后回收站还原目标同步到新路径")
        status, data = self.jpost("/api/trash/restore", {"ids": [items[0]["id"]]})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "写真" / "套图B" / "p.jpg").exists())
        self.assertFalse((self.lib / "写真" / "套图A").exists())

    def test_delete_subalbum_drops_its_shortcut_slot(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/subalbum/add", {"parent": "写真", "name": "套图A"})
        status, data = self.jpost("/api/categories", {"categories": [
            {"name": "写真", "folder": "写真", "hotkey": "Ctrl+9"},
            {"name": "套图A", "folder": "写真/套图A", "hotkey": "Q"},
        ]})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/subalbum/delete", {"rel": "写真/套图A"})
        self.assertEqual(status, 200, data)
        names = [c["name"] for c in data["categories"]]
        self.assertNotIn("套图A", names)
        self.assertIn("写真", names)

    def test_dir_move_subalbum_syncs_slots_trash_and_undo(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/category/add", {"name": "归档"})
        self.jpost("/api/subalbum/add", {"parent": "写真", "name": "套图A"})
        status, data = self.jpost("/api/categories", {"categories": [
            {"name": "写真", "folder": "写真", "hotkey": "Ctrl+9"},
            {"name": "归档", "folder": "归档", "hotkey": "Ctrl+8"},
            {"name": "套图A", "folder": "写真/套图A", "hotkey": "Q"},
        ]})
        self.assertEqual(status, 200, data)
        self._photo("写真/套图A/p.jpg", when(2026, 8, 1))
        self.jpost("/api/refresh")
        token = library.photo_id("写真/套图A/p.jpg")
        status, data = self.jpost("/api/trash", {"ids": [token]})
        self.assertEqual(status, 200, data)

        status, data = self.jpost("/api/dir/classify", {
            "rels": ["写真/套图A"], "target": "归档", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["results"][0]["new_rel"], "归档/套图A")
        self.assertTrue((self.lib / "归档" / "套图A").is_dir())
        self.assertFalse((self.lib / "写真" / "套图A").exists())
        folders = [c["folder"] for c in data["categories"]]
        self.assertIn("归档/套图A", folders, "移动后快捷槽目标路径同步")
        trash_items = self.jget("/api/trash")[1]["items"]
        self.assertEqual(trash_items[0]["original_rel"], "归档/套图A/p.jpg",
                         "移动后回收站 original_rel 同步")

        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "写真" / "套图A").is_dir())
        self.assertFalse((self.lib / "归档" / "套图A").exists())
        folders = [c["folder"] for c in self.jget("/api/categories")[1]["categories"]]
        self.assertIn("写真/套图A", folders, "撤回后快捷槽路径还原")

    def test_dir_move_top_category_and_undo(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/category/add", {"name": "归档"})
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["写真"], "target": "归档", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "归档" / "写真").is_dir())
        folders = [c["folder"] for c in data["categories"]]
        self.assertIn("归档/写真", folders)
        top_folders = [c["folder"] for c in data["state"]["counts"]["categories"] if c["is_top"]]
        self.assertIn("归档", top_folders)
        self.assertNotIn("写真", top_folders,
                         "移动后原一级分类变成目标下的子图库")
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "写真").is_dir())
        self.assertFalse((self.lib / "归档" / "写真").exists())

    def test_dir_move_rejects_self_and_descendant(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/subalbum/add", {"parent": "写真", "name": "套图A"})
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["写真"], "target": "写真", "mode": "move"})
        self.assertEqual(status, 400, data)
        self.assertTrue((self.lib / "写真" / "套图A").is_dir())
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["写真"], "target": "写真/套图A", "mode": "move"})
        self.assertEqual(status, 400, data)
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["写真"], "target": "写真/套图A", "mode": "copy"})
        self.assertEqual(status, 400, data)
        self.assertFalse((self.lib / "写真" / "套图A" / "写真").exists())

    def test_dir_copy_never_overwrites_and_undo_removes_copy(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/category/add", {"name": "归档"})
        self._photo("写真/a.jpg", when(2026, 9, 1))
        self.jpost("/api/refresh")
        (self.lib / "归档" / "写真").mkdir(parents=True)
        (self.lib / "归档" / "写真" / "existing.txt").write_text("keep", encoding="utf-8")
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["写真"], "target": "归档", "mode": "copy"})
        self.assertEqual(status, 200, data)
        new_rel = data["results"][0]["dest_rel"]
        self.assertEqual(new_rel, "归档/写真 (2)")
        self.assertTrue((self.lib / "归档" / "写真 (2)" / "a.jpg").exists())
        self.assertTrue((self.lib / "归档" / "写真" / "existing.txt").exists())
        self.assertTrue((self.lib / "写真" / "a.jpg").exists(), "复制时原图库不动")
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((self.lib / "归档" / "写真 (2)").exists())
        self.assertTrue((self.lib / "归档" / "写真" / "existing.txt").exists())
        self.assertTrue((self.lib / "写真" / "a.jpg").exists())

    def test_dir_favorite_copies_tree_and_undo(self):
        self.jpost("/api/category/add", {"name": "写真"})
        self.jpost("/api/subalbum/add", {"parent": "写真", "name": "套图A"})
        self._photo("写真/套图A/p.jpg", when(2026, 10, 1))
        self.jpost("/api/refresh")
        status, data = self.jpost("/api/dir/favorite", {"rels": ["写真"]})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "收藏夹" / "写真" / "套图A" / "p.jpg").exists())
        self.assertTrue((self.lib / "写真" / "套图A" / "p.jpg").exists(),
                        "收藏目录只复制，原图库不动")
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((self.lib / "收藏夹" / "写真").exists())
        self.assertTrue((self.lib / "写真" / "套图A" / "p.jpg").exists())

    def test_dir_ensure_creates_missing_category_folder(self):
        """点分类卡片时磁盘上还没建目录：只补建配置里的分类，绝不乱建。"""
        self.jpost("/api/category/add", {"name": "归档"})
        shutil.rmtree(self.lib / "归档")
        status, data = self.jget("/api/browse", dir="归档")
        self.assertEqual(status, 403, "目录不存在时 /api/browse 仍是 403：%s" % data)

        status, data = self.jpost("/api/dir/ensure", {"rel": "归档"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["created"])
        self.assertTrue((self.lib / "归档").is_dir(), "缺失分类目录已安全补建")
        status, page = self.jget("/api/browse", dir="归档")
        self.assertEqual(status, 200, page)
        self.assertEqual(page["total"], 0)
        self.assertEqual(page["dirs"], [])

        status, data = self.jpost("/api/dir/ensure", {"rel": "归档"})
        self.assertEqual(status, 200, data)
        self.assertFalse(data["created"], "已存在的目录不重复建")

        # 不在配置里的名字不建目录；穿越路径拒绝；写操作必须带 X-PhotoSorter。
        status, data = self.jpost("/api/dir/ensure", {"rel": "不存在"})
        self.assertEqual(status, 409, data)
        self.assertFalse((self.lib / "不存在").exists())
        status, data = self.jpost("/api/dir/ensure", {"rel": "../evil"})
        self.assertEqual(status, 403, data)
        status, data = self.jpost("/api/dir/ensure", {"rel": "归档"}, auth=False)
        self.assertEqual(status, 403, data)

    def test_dir_ensure_rejects_paths_not_in_config(self):
        """只允许配置里已有的分类/子图库完整路径：分类下随口编的子路径一律不建。"""
        self.jpost("/api/category/add", {"name": "归档"})
        status, data = self.jpost("/api/dir/ensure", {"rel": "归档/随手编"})
        self.assertEqual(status, 409, data)
        self.assertIn("配置", data["error"])
        self.assertFalse((self.lib / "归档" / "随手编").exists())

        # 在配置里登记成子图库快捷槽之后，才允许 /api/dir/ensure 补建这个路径
        cats = [c for c in self.jget("/api/categories")[1]["categories"] if c.get("name")]
        cats.append({"name": "2026 套图", "hotkey": "Z",
                     "folder": "归档/2026 套图", "enabled": True})
        status, data = self.jpost("/api/categories", {"categories": cats})
        self.assertEqual(status, 200, data)
        status, data = self.jpost("/api/dir/ensure", {"rel": "归档/2026 套图"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["created"])
        self.assertTrue((self.lib / "归档" / "2026 套图").is_dir())
        status, data = self.jpost("/api/dir/ensure", {"rel": "归档/2026 套图"})
        self.assertEqual(status, 200, data)
        self.assertFalse(data["created"], "已存在的目录不算新建")

    def test_dir_ensure_idempotent_under_concurrent_requests(self):
        """双击并发：目录刚被别人建好也要 200 + created=False，不再弹 403。"""
        self.jpost("/api/category/add", {"name": "归档"})
        shutil.rmtree(self.lib / "归档")
        # 库层：并发建目录时第二次只是「已存在」，不抛 FileExistsError
        self.assertTrue(library._mkdir_existing_ok(self.lib / "并发目录"))
        self.assertFalse(library._mkdir_existing_ok(self.lib / "并发目录"))
        report = {}
        path = library.resolve_target_dir(self.lib, "归档", create=True, report=report)
        self.assertTrue(path.is_dir())
        self.assertTrue(report["created"])
        report2 = {}
        library.resolve_target_dir(self.lib, "归档", create=True, report=report2)
        self.assertFalse(report2["created"], "已存在目录 created=False")

        # HTTP 层：6 个并发请求全部 200，且只有一次算真正创建
        shutil.rmtree(self.lib / "归档")
        results = []

        def hit():
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                conn.request("POST", "/api/dir/ensure",
                             body=json.dumps({"rel": "归档"}).encode("utf-8"),
                             headers={"Content-Type": "application/json",
                                      "X-PhotoSorter": "1"})
                resp = conn.getresponse()
                results.append((resp.status, json.loads(resp.read().decode("utf-8") or "{}")))
            finally:
                conn.close()

        threads = [threading.Thread(target=hit) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 6)
        self.assertTrue(all(status == 200 for status, _ in results), results)
        self.assertTrue((self.lib / "归档").is_dir())
        self.assertEqual(sum(1 for _, d in results if d.get("created")), 1,
                         "并发双击只算一次真正创建")

    def test_dir_batch_classify_is_single_undo_step(self):
        """多选图库/子图库批量移动：整批只入一条撤回记录，Backspace 一次撤完。"""
        self.jpost("/api/category/add", {"name": "甲"})
        self.jpost("/api/category/add", {"name": "乙"})
        self.jpost("/api/category/add", {"name": "归档"})
        self._photo("甲/a.jpg", when(2026, 11, 1))
        self._photo("乙/b.jpg", when(2026, 11, 2))
        self.jpost("/api/refresh")
        depth = self.state.undo.depth()
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["甲", "乙"], "target": "归档", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["results"]), 2)
        self.assertEqual(self.state.undo.depth(), depth + 1,
                         "整批只入栈一条撤回记录（不是每个目录一条）")
        self.assertTrue((self.lib / "归档" / "甲" / "a.jpg").exists())
        self.assertTrue((self.lib / "归档" / "乙" / "b.jpg").exists())

        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(self.state.undo.depth(), depth)
        self.assertTrue((self.lib / "甲" / "a.jpg").exists())
        self.assertTrue((self.lib / "乙" / "b.jpg").exists())
        self.assertFalse((self.lib / "归档" / "甲").exists())
        self.assertFalse((self.lib / "归档" / "乙").exists())
        folders = [c["folder"] for c in self.jget("/api/categories")[1]["categories"]]
        self.assertIn("甲", folders)
        self.assertIn("乙", folders)

    def test_dir_batch_favorite_is_single_undo_step(self):
        self.jpost("/api/category/add", {"name": "甲"})
        self.jpost("/api/category/add", {"name": "乙"})
        self._photo("甲/a.jpg", when(2026, 12, 1))
        self._photo("乙/b.jpg", when(2026, 12, 2))
        self.jpost("/api/refresh")
        depth = self.state.undo.depth()
        status, data = self.jpost("/api/dir/favorite", {"rels": ["甲", "乙"]})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.state.undo.depth(), depth + 1)
        self.assertTrue((self.lib / "收藏夹" / "甲" / "a.jpg").exists())
        self.assertTrue((self.lib / "收藏夹" / "乙" / "b.jpg").exists())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(self.state.undo.depth(), depth)
        self.assertFalse((self.lib / "收藏夹" / "甲").exists())
        self.assertFalse((self.lib / "收藏夹" / "乙").exists())
        self.assertTrue((self.lib / "甲" / "a.jpg").exists())
        self.assertTrue((self.lib / "乙" / "b.jpg").exists())

    def test_dir_batch_undo_follows_category_rename(self):
        """目录批量移动后目标分类改名：撤回仍能按新路径移回。"""
        self.jpost("/api/category/add", {"name": "甲"})
        self.jpost("/api/category/add", {"name": "归档"})
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["甲"], "target": "归档", "mode": "move"})
        self.assertEqual(status, 200, data)
        cats = self.jget("/api/categories")[1]["categories"]
        slot = [c for c in cats if c["folder"] == "归档"][0]["id"]
        status, data = self.jpost("/api/category/rename", {"slot": slot, "name": "相册"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "相册" / "甲").is_dir())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "甲").is_dir())
        self.assertFalse((self.lib / "相册" / "甲").exists())

    def test_dir_batch_move_then_rename_moved_dir_and_undo(self):
        """整批移动目录后把「移过去的目录」改名，再往回撤：路径不能错乱/报错。"""
        self.jpost("/api/category/add", {"name": "甲"})
        self.jpost("/api/category/add", {"name": "乙"})
        self.jpost("/api/category/add", {"name": "归档"})
        self._photo("甲/a.jpg", when(2026, 11, 1))
        self._photo("乙/b.jpg", when(2026, 11, 2))
        self.jpost("/api/refresh")
        depth = self.state.undo.depth()
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["甲", "乙"], "target": "归档", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "归档" / "甲" / "a.jpg").exists())

        # 移动后再把移过去的「甲」改名（子图库改名会同步撤回栈与快捷槽）
        status, data = self.jpost("/api/subalbum/rename", {"rel": "归档/甲", "name": "甲二"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "归档" / "甲二" / "a.jpg").exists())
        self.assertFalse((self.lib / "归档" / "甲").exists())

        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "dir_move_batch")
        self.assertEqual(len(undo["restored"]), 2)
        self.assertEqual(undo["errors"], [])
        self.assertTrue((self.lib / "甲" / "a.jpg").exists(), "撤回按改名后的真实路径移回原位")
        self.assertTrue((self.lib / "乙" / "b.jpg").exists())
        self.assertFalse((self.lib / "归档" / "甲二").exists())
        self.assertFalse((self.lib / "归档" / "乙").exists())
        folders = [c["folder"] for c in self.jget("/api/categories")[1]["categories"]]
        self.assertIn("甲", folders, "快捷槽目标也同步回原位")
        self.assertNotIn("归档/甲二", folders)
        self.assertEqual(self.state.undo.depth(), depth)

    def test_dir_batch_move_undo_when_original_path_reoccupied(self):
        """撤回时原位又被同名目录占了：自动加序号，绝不覆盖也绝不报错。"""
        self.jpost("/api/category/add", {"name": "甲"})
        self.jpost("/api/category/add", {"name": "归档"})
        self._photo("甲/a.jpg", when(2026, 11, 3))
        self.jpost("/api/refresh")
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["甲"], "target": "归档", "mode": "move"})
        self.assertEqual(status, 200, data)
        # 原位重新建一个同名目录（用户手动建的），撤回不能覆盖它
        (self.lib / "甲").mkdir()
        (self.lib / "甲" / "手工.txt").write_text("keep", encoding="utf-8")
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        restored_rel = undo["restored"][0]["restored_rel"]
        self.assertEqual(restored_rel, "甲 (2)")
        self.assertTrue((self.lib / "甲" / "手工.txt").exists(), "原位的手工目录绝不被覆盖")
        self.assertTrue((self.lib / "甲 (2)" / "a.jpg").exists())

    def test_dir_batch_copy_undo_follows_category_rename(self):
        """目录批量复制后目标分类改名：撤回仍能删掉改名后的副本（原目录不动）。"""
        self.jpost("/api/category/add", {"name": "甲"})
        self.jpost("/api/category/add", {"name": "归档"})
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["甲"], "target": "归档", "mode": "copy"})
        self.assertEqual(status, 200, data)
        cats = self.jget("/api/categories")[1]["categories"]
        slot = [c for c in cats if c["folder"] == "归档"][0]["id"]
        status, data = self.jpost("/api/category/rename", {"slot": slot, "name": "相册"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "相册" / "甲").is_dir())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((self.lib / "相册" / "甲").exists())
        self.assertTrue((self.lib / "甲").is_dir(), "复制撤回只删副本，原目录不动")

    def test_dir_batch_move_entry_purged_on_category_delete(self):
        """目标分类被删除后，整批目录移动的撤回条目要一起清掉（不能复活旧目录）。"""
        self.jpost("/api/category/add", {"name": "甲"})
        self.jpost("/api/category/add", {"name": "归档"})
        status, data = self.jpost("/api/dir/classify", {
            "rels": ["甲"], "target": "归档", "mode": "move"})
        self.assertEqual(status, 200, data)
        depth = self.state.undo.depth()
        cats = self.jget("/api/categories")[1]["categories"]
        slot = [c for c in cats if c["folder"] == "归档"][0]["id"]
        status, data = self.jpost("/api/category/delete", {"slot": slot, "mode": "unclassified"})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.state.undo.depth(), depth - 1,
                         "撤回栈里的目录批量移动条目已随分类删除清掉")

    def test_categories_save_rejects_hotkey_conflicts_and_reserved_names(self):
        status, data = self.jpost("/api/categories", {"categories": [
            {"name": "甲", "hotkey": "Q"},
            {"name": "乙", "hotkey": "q"},
        ]})
        self.assertEqual(status, 400, data)
        self.assertIn("快捷键", data["error"])
        status, data = self.jpost("/api/category/add", {"name": "未分类"})
        self.assertEqual(status, 400, data)

    def test_unlimited_categories_via_api(self):
        cats = self.state.categories
        for i in range(5):
            status, data = self.jpost("/api/category/add", {"name": "追加%d" % i})
            self.assertEqual(status, 200, data)
        self.assertEqual(len(self.state.categories), 14)
        hotkeys = [c["hotkey"] for c in self.state.categories]
        self.assertEqual(len(set(h.lower() for h in hotkeys)), 14)

    # ------------------------------------------------------------ Item 65：图库与快捷键解耦
    def _cats_payload(self, clear_for=()):
        cats = self.jget("/api/categories")[1]["categories"]
        payload = []
        for c in cats:
            payload.append({
                "id": c["id"], "hotkey": "" if c["name"] in clear_for else c["hotkey"],
                "name": c["name"], "folder": c["folder"], "enabled": c["enabled"],
            })
        return payload

    def test_unbound_category_stays_fully_usable(self):
        """分类可以不绑快捷键：卡片/计数/目标/浏览照常，重命名/删文件夹照常。"""
        self.jpost("/api/category/add", {"name": "归档"})
        self._photo("归档/x.jpg", when(2026, 12, 5))
        self.jpost("/api/refresh")
        slot = [c for c in self.jget("/api/categories")[1]["categories"]
                if c["name"] == "归档"][0]["id"]

        status, data = self.jpost("/api/categories",
                                  {"categories": self._cats_payload(clear_for=("归档",))})
        self.assertEqual(status, 200, data)
        saved = [c for c in data["categories"] if c["name"] == "归档"][0]
        self.assertEqual(saved["hotkey"], "", "显式空快捷键保存后仍然是空的（不自动补键）")

        st = self.jget("/api/state")[1]
        cat = [c for c in st["counts"]["categories"] if c["name"] == "归档"][0]
        self.assertTrue(cat["enabled"], "没绑快捷键也必须保持启用（主画布卡片照常显示）")
        self.assertEqual(cat["hotkey"], "")
        self.assertEqual(cat["count"], 1)
        self.assertEqual(st["counts"]["total"], 5, "照片一张没少")

        targets = {t["path"]: t for t in self.jget("/api/targets")[1]["targets"]}
        self.assertIn("归档", targets, "右键「分类 ▸」/批量弹窗照常列出")
        self.assertEqual(targets["归档"]["hotkey"], "")

        status, page = self.jget("/api/browse", dir="归档")
        self.assertEqual(status, 200, page)
        self.assertEqual(page["total"], 1, "点开照常进文件夹浏览")

        status, data = self.jpost("/api/category/rename", {"slot": slot, "name": "归档2"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "归档2" / "x.jpg").exists(), "没快捷键也能按 id 重命名文件夹")
        self.assertFalse((self.lib / "归档").exists())

        status, data = self.jpost("/api/category/delete", {"slot": slot})
        self.assertEqual(status, 409, "非空分类仍要先选处理方式，绝不硬删：%s" % data)
        status, data = self.jpost("/api/category/delete", {"slot": slot, "mode": "unclassified"})
        self.assertEqual(status, 200, data)
        self.assertFalse((self.lib / "归档2").exists())
        self.assertTrue((self.lib / "未分类" / "x.jpg").exists(), "照片移回未分类，不是物理删除")

    def test_hotkey_unbind_never_touches_folders_or_photos(self):
        """把已绑定分类的快捷键清空 = 只解绑：目录、照片、计数、目标列表全保留。"""
        self.jpost("/api/category/add", {"name": "甲"})
        self.jpost("/api/category/add", {"name": "乙"})
        self._photo("甲/a.jpg", when(2026, 12, 6))
        self.jpost("/api/refresh")
        before = self.jget("/api/state")[1]["counts"]

        status, data = self.jpost("/api/categories",
                                  {"categories": self._cats_payload(clear_for=("甲", "乙"))})
        self.assertEqual(status, 200, data)
        cleared = [c for c in data["categories"] if c["name"] in ("甲", "乙")]
        self.assertEqual([c["hotkey"] for c in cleared], ["", ""], "多个空绑定可以共存")

        after = self.jget("/api/state")[1]["counts"]
        self.assertEqual(after["total"], before["total"], "清快捷键不动照片")
        self.assertTrue((self.lib / "甲" / "a.jpg").exists())
        self.assertTrue((self.lib / "甲").is_dir() and (self.lib / "乙").is_dir())
        self.assertEqual(len([c for c in after["categories"] if c["enabled"]]),
                         len([c for c in before["categories"] if c["enabled"]]),
                         "解绑后分类一个不少")
        targets = {t["path"]: t for t in self.jget("/api/targets")[1]["targets"]}
        self.assertIn("甲", targets)
        self.assertIn("乙", targets)

        # 没绑快捷键也能按目录归类（右键分类 ▸ / 批量弹窗都走 target）
        photos = {p["name"]: p["id"] for p in self.jget("/api/unclassified")[1]["photos"]}
        status, data = self.jpost("/api/classify", {
            "id": photos["b.png"], "target": "乙", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "乙" / "b.png").exists())

    def test_categories_save_accepts_multiple_empty_hotkeys(self):
        status, data = self.jpost("/api/categories", {"categories": [
            {"name": "甲", "hotkey": ""},
            {"name": "乙", "hotkey": ""},
            {"name": "丙", "hotkey": "Q"},
        ]})
        self.assertEqual(status, 200, data)
        self.assertEqual([c["hotkey"] for c in data["categories"]], ["", "", "Q"])
        self.assertTrue(all(c["enabled"] for c in data["categories"]))

    def test_browse_recursive_returns_deep_subalbum_photos(self):
        """P3-1：主画布分类卡片拼贴预览用 /api/browse?recursive=1 拿整棵子树的前几张图。"""
        self.jpost("/api/category/add", {"name": "乙"})
        self._photo("乙/顶.jpg", when(2026, 12, 8))
        self._photo("乙/深/更深/x.jpg", when(2026, 12, 9))
        self.jpost("/api/category/add", {"name": "丙"})
        self._photo("丙/深/页/y.jpg", when(2026, 12, 10))
        self.jpost("/api/refresh")

        # 默认（非递归）只列本目录直属照片
        status, page = self.jget("/api/browse", dir="乙")
        self.assertEqual(status, 200, page)
        self.assertEqual([p["name"] for p in page["photos"]], ["顶.jpg"])
        self.assertEqual(page["total"], 1)
        self.assertFalse(page["recursive"])

        # recursive=1：整棵子树，按 mtime 倒序分页
        status, page = self.jget("/api/browse", dir="乙", recursive=1, limit=3)
        self.assertEqual(status, 200, page)
        self.assertEqual([p["name"] for p in page["photos"]], ["x.jpg", "顶.jpg"])
        self.assertEqual(page["total"], 2)
        self.assertTrue(page["recursive"])

        # 照片全在深层子图库、直属照片为 0 的分类：非递归空，递归有图（卡片预览就靠它）
        status, page = self.jget("/api/browse", dir="丙")
        self.assertEqual(status, 200, page)
        self.assertEqual(page["photos"], [])
        status, page = self.jget("/api/browse", dir="丙", recursive=1, limit=3)
        self.assertEqual(status, 200, page)
        self.assertEqual([p["name"] for p in page["photos"]], ["y.jpg"])

        # 目录不存在仍然 403；没选图库仍然 409
        status, _ = self.jget("/api/browse", dir="不存在目录")
        self.assertEqual(status, 403)


    # ------------------------------------------------------------ Item 116：图库卡片封面
    def test_category_cover_default_latest_manual_persistence_and_fallback(self):
        # 新增深层子图库最新照片：默认封面应取含子图库内最新修改的一张
        self._photo("人物/子/最新.jpg", when(2026, 6, 1))
        self._photo("人物/子/搬走.jpg", when(2026, 5, 20))
        status, data = self.jpost("/api/refresh")
        self.assertEqual(status, 200, data)
        status, state = self.jget("/api/state")
        self.assertEqual(status, 200)
        cats = {c["folder"]: c for c in state["counts"]["categories"]}
        cover = cats["人物"]["cover"]
        self.assertEqual(cover["rel"], "人物/子/最新.jpg")
        self.assertEqual(cover["id"], self.photo_id("人物/子/最新.jpg"))
        self.assertFalse(cover["manual"])
        self.assertEqual(cover["source"], "latest")
        self.assertEqual(cover["mtime"], when(2026, 6, 1))

        # 右键设为封面 → 持久化到配置并立即在 /api/state 生效
        status, data = self.jpost("/api/category/cover",
                                  {"category": "人物", "rel": "人物/子/搬走.jpg"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["cover"]["rel"], "人物/子/搬走.jpg")
        self.assertTrue(data["cover"]["manual"])
        status, state = self.jget("/api/state")
        cover = {c["folder"]: c for c in state["counts"]["categories"]}["人物"]["cover"]
        self.assertEqual(cover["rel"], "人物/子/搬走.jpg")
        self.assertTrue(cover["manual"])
        saved = json.loads(paths.config_file(self.home).read_text(encoding="utf-8"))
        self.assertTrue(any(book.get("人物") == "人物/子/搬走.jpg"
                            for book in (saved.get("category_covers") or {}).values()))
        reloaded = config_mod.Config.load(paths.config_file(self.home))
        self.assertEqual(reloaded.category_covers_for(self.lib).get("人物"), "人物/子/搬走.jpg")

        # 人工指定封面被移走 → 自动回退到最新一张
        moved_dest = self.lib / "风景" / "搬走.jpg"
        moved_dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(self.lib / "人物" / "子" / "搬走.jpg", moved_dest)
        status, data = self.jpost("/api/refresh")
        self.assertEqual(status, 200, data)
        status, state = self.jget("/api/state")
        cover = {c["folder"]: c for c in state["counts"]["categories"]}["人物"]["cover"]
        self.assertEqual(cover["rel"], "人物/子/最新.jpg")
        self.assertFalse(cover["manual"])
        self.assertEqual(cover["source"], "latest")

        # 支持用照片 id 指定子图库内照片作为封面
        status, data = self.jpost("/api/category/cover",
                                  {"folder": "人物", "id": self.photo_id("人物/子/最新.jpg")})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["cover"]["manual"])
        self.assertEqual(data["cover"]["rel"], "人物/子/最新.jpg")

        # 边界：跨图库照片 / 不存在的分类 / 无写保护头 / 非图库照片均拒绝
        status, data = self.jpost("/api/category/cover",
                                  {"category": "风景", "rel": "人物/子/最新.jpg"})
        self.assertEqual(status, 400, data)
        status, data = self.jpost("/api/category/cover",
                                  {"category": "不存在", "rel": "人物/子/最新.jpg"})
        self.assertEqual(status, 404, data)
        status, data = self.jpost("/api/category/cover",
                                  {"category": "人物", "rel": "人物/子/最新.jpg"}, auth=False)
        self.assertEqual(status, 403, data)
        status, data = self.jpost("/api/category/cover",
                                  {"category": "人物", "rel": "../逃逸.jpg"})
        self.assertEqual(status, 400, data)

    def test_open_and_rescan_ensure_system_dirs_on_disk(self):
        fresh_home = self.tmp / "sysdirs-home"
        fresh = self.tmp / "sysdirs-lib"
        paths.ensure_app_dirs(fresh_home)
        fresh.mkdir()
        st = server.AppState(paths.config_file(fresh_home), fresh_home,
                             log=lambda _m: None, load_last=False)
        st.open_library(str(fresh))
        for name in (library.UNCLASSIFIED_DIR, library.FAVORITES_DIR,
                     library.DEFAULT_TRASH_DIR):
            self.assertTrue((fresh / name).is_dir(), "打开新图库应立即创建：%s" % name)
        # 三个系统实体目录不进入自建分类列表，仍由 discover_top_categories 排除
        self.assertEqual(st.categories, [])
        self.assertEqual(library.discover_top_categories(fresh, library.DEFAULT_TRASH_DIR), [])
        # 手动删掉后重扫（/api/refresh 走的 _rescan）立即补建
        for name in (library.UNCLASSIFIED_DIR, library.FAVORITES_DIR,
                     library.DEFAULT_TRASH_DIR):
            shutil.rmtree(fresh / name)
        st._rescan()
        for name in (library.UNCLASSIFIED_DIR, library.FAVORITES_DIR,
                     library.DEFAULT_TRASH_DIR):
            self.assertTrue((fresh / name).is_dir(), "重扫应立即补建：%s" % name)
        # 再次删掉后重新 open_library 也补建
        for name in (library.UNCLASSIFIED_DIR, library.FAVORITES_DIR,
                     library.DEFAULT_TRASH_DIR):
            shutil.rmtree(fresh / name)
        st.open_library(str(fresh))
        for name in (library.UNCLASSIFIED_DIR, library.FAVORITES_DIR,
                     library.DEFAULT_TRASH_DIR):
            self.assertTrue((fresh / name).is_dir(), "重新打开应立即补建：%s" % name)
        # 自定义 trash_dir_name：创建当前回收站名而不是默认名
        custom_home = self.tmp / "sysdirs-custom-home"
        custom = self.tmp / "sysdirs-custom-lib"
        paths.ensure_app_dirs(custom_home)
        custom.mkdir()
        cfg = config_mod.Config(paths.config_file(custom_home))
        cfg.data["trash_dir_name"] = "回收站"
        cfg.save()
        st2 = server.AppState(paths.config_file(custom_home), custom_home,
                              log=lambda _m: None, load_last=False)
        st2.open_library(str(custom))
        self.assertTrue((custom / library.UNCLASSIFIED_DIR).is_dir())
        self.assertTrue((custom / library.FAVORITES_DIR).is_dir())
        self.assertTrue((custom / "回收站").is_dir())
        self.assertFalse((custom / library.DEFAULT_TRASH_DIR).exists())
        self.assertEqual(library.discover_top_categories(custom, "回收站"), [])


    def test_photo_reveal_loopback_write_guard_and_path_validation(self):
        called = []

        def fake_reveal(path):
            called.append(Path(path))

        with mock.patch.object(server, "reveal_in_explorer", side_effect=fake_reveal):
            status, data = self.jpost("/api/photo/reveal", {"id": self.photo_id("a.jpg")})
            self.assertEqual(status, 200, data)
            self.assertTrue(data.get("ok"))
            self.assertEqual(data.get("rel"), "a.jpg")
            self.assertEqual(called, [(self.lib / "a.jpg").resolve()])

            status, data = self.jpost("/api/photo/reveal",
                                      {"id": self.photo_id("a.jpg")}, auth=False)
            self.assertEqual(status, 403, data)
            status, data = self.jpost("/api/photo/reveal",
                                      {"id": self.photo_id("a.jpg")},
                                      headers={"Origin": "http://evil.example"})
            self.assertEqual(status, 403, data)
            with mock.patch.object(server.lan_access, "is_loopback_ip", return_value=False):
                status, data = self.jpost("/api/photo/reveal", {"id": self.photo_id("a.jpg")})
                self.assertEqual(status, 403, data)

            for bad in ("", "../escape.jpg", "a/b", "C:/Windows/win.ini"):
                status, data = self.jpost("/api/photo/reveal", {"id": bad})
                self.assertIn(status, (400, 403), (bad, data))
            status, data = self.jpost("/api/photo/reveal",
                                      {"id": library.photo_id("不存在.jpg")})
            self.assertEqual(status, 404, data)
            trash_files = self.lib / library.DEFAULT_TRASH_DIR / "files"
            trash_files.mkdir(parents=True, exist_ok=True)
            (trash_files / "x.jpg").write_bytes(b"x")
            status, data = self.jpost(
                "/api/photo/reveal",
                {"id": library.photo_id(library.DEFAULT_TRASH_DIR + "/files/x.jpg")})
            self.assertIn(status, (403, 409), data)
            self.assertEqual(len(called), 1,
                             "被拒绝的请求绝不能触发资源管理器")

        status, hs, raw = self.get("/api/file", id=self.photo_id("a.jpg"), download=1)
        self.assertEqual(status, 200)
        disp = str(hs.get("content-disposition") or "")
        self.assertIn("attachment", disp.lower())
        self.assertIn("a.jpg", disp)
        self.assertEqual(raw, (self.lib / "a.jpg").read_bytes())


    def test_feed_split_unclassified_gallery_import_and_direct_target(self):
        # 1) 🗂️ 导入文件夹成图库：保留 相册/京都 层级、不打散进未分类、形成一级/多级图库
        trip = self.tmp / "gallery-src" / "相册"
        self._real_photo("gallery-src/相册/京都/古寺.jpg", when(2026, 8, 1),
                         root=self.tmp, color=(11, 22, 33))
        self._real_photo("gallery-src/相册/大阪/街景.jpg", when(2026, 8, 2),
                         root=self.tmp, color=(44, 55, 66))
        (trip / "说明.txt").write_text("not media", encoding="utf-8")
        before_total = self.jget("/api/state")[1]["counts"]["total"]
        status, data = self.jpost("/api/feed", {"paths": [str(trip)], "mode": "gallery"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["mode"], "gallery")
        self.assertEqual(data["archived_count"], 2, data)
        self.assertEqual(data["skipped_count"], 1, data)
        self.assertEqual(sorted(a["dest_rel"] for a in data["archived"]),
                         ["相册/京都/古寺.jpg", "相册/大阪/街景.jpg"])
        self.assertTrue((self.lib / "相册" / "京都" / "古寺.jpg").is_file())
        self.assertTrue((self.lib / "相册" / "大阪" / "街景.jpg").is_file())
        self.assertFalse((self.lib / "未分类" / "古寺.jpg").exists())
        self.assertFalse((self.lib / "未分类" / "相册").exists())
        cats = {c["folder"] for c in data["state"]["counts"]["categories"]}
        self.assertIn("相册", cats)
        self.assertIn("相册", data.get("categories_added", []))
        tpaths = {t["path"] for t in self.jget("/api/targets")[1]["targets"]}
        self.assertIn("相册", tpaths)
        self.assertIn("相册/京都", tpaths)
        self.assertIn("相册/大阪", tpaths)
        info = self.jget("/api/photo/info", id=self.photo_id("相册/京都/古寺.jpg"))[1]
        self.assertEqual(len(info["photo"]["sha256"]), 64,
                         "导入成图库后元数据账本应记录 SHA-256")
        self.assertEqual(data["counts"]["total"], before_total + 2)
        # 重复导入同一文件夹：SHA-256 去重，不再复制副本
        status, dup = self.jpost("/api/feed", {"paths": [str(trip)], "mode": "gallery"})
        self.assertEqual(status, 200, dup)
        self.assertEqual(dup["archived_count"], 0, dup)
        self.assertEqual(dup["deduped_count"], 2, dup)
        self.assertEqual(dup["counts"]["total"], before_total + 2)
        self.assertFalse(list((self.lib / "相册").rglob("* (2).*")))

        # 2) 📥 投喂进未分类：仍统一进 未分类，SHA-256 去重 + 元数据入账
        loose = self.tmp / "loose-src"
        self._real_photo("loose-src/零散.jpg", when(2026, 8, 3),
                         root=self.tmp, color=(77, 88, 99))
        status, und = self.jpost("/api/feed", {"paths": [str(loose)]})
        self.assertEqual(status, 200, und)
        self.assertEqual(und["mode"], "unclassified")
        self.assertEqual(und["archived_count"], 1, und)
        self.assertEqual(und["archived"][0]["dest_rel"], "未分类/零散.jpg")
        self.assertTrue((self.lib / "未分类" / "零散.jpg").is_file())
        self.assertFalse((self.lib / "相册" / "零散.jpg").exists())
        und_info = self.jget("/api/photo/info", id=self.photo_id("未分类/零散.jpg"))[1]
        self.assertEqual(len(und_info["photo"]["sha256"]), 64)
        status, und2 = self.jpost("/api/feed", {"paths": [str(loose)]})
        self.assertEqual(status, 200, und2)
        self.assertEqual(und2["archived_count"], 0, und2)
        self.assertEqual(und2["deduped_count"], 1, und2)
        self.assertFalse((self.lib / "未分类" / "零散 (2).jpg").exists())

        # 3) 直接拖拽上传到指定图库（target=人物）：直落指定目录 + SHA-256 去重
        from urllib.parse import urlencode
        up_src = self._real_photo("upload-src/直投.jpg", when(2026, 8, 4),
                                  root=self.tmp, color=(9, 8, 7))
        raw = up_src.read_bytes()
        qs = urlencode({"name": "直投.jpg", "rel": "", "refresh": "1", "target": "人物",
                        "mtime": str(int(when(2026, 8, 4) * 1000))})
        status, _hs, body = self.req(
            "POST", "/api/feed/upload?" + qs, body=raw,
            headers={"X-PhotoSorter": "1", "Content-Type": "application/octet-stream"})
        direct = json.loads(body.decode("utf-8"))
        self.assertEqual(status, 200, direct)
        self.assertFalse(direct.get("duplicate"))
        self.assertEqual(direct["dest_rel"], "人物/直投.jpg")
        self.assertTrue((self.lib / "人物" / "直投.jpg").is_file())
        self.assertFalse((self.lib / "未分类" / "直投.jpg").exists())
        d_info = self.jget("/api/photo/info", id=self.photo_id("人物/直投.jpg"))[1]
        self.assertEqual(len(d_info["photo"]["sha256"]), 64)
        qs2 = urlencode({"name": "直投副本.jpg", "rel": "", "refresh": "1", "target": "人物",
                         "mtime": str(int(when(2026, 8, 4) * 1000))})
        status, _hs, body = self.req(
            "POST", "/api/feed/upload?" + qs2, body=raw,
            headers={"X-PhotoSorter": "1", "Content-Type": "application/octet-stream"})
        direct2 = json.loads(body.decode("utf-8"))
        self.assertEqual(status, 200, direct2)
        self.assertTrue(direct2.get("duplicate"))
        self.assertTrue(direct2.get("skipped"))
        self.assertFalse((self.lib / "人物" / "直投副本.jpg").exists())


class VideoServerTests(unittest.TestCase):
    """Item 68：视频 MIME / Range 206/416 / 视频缩略图与降级 / 媒体过滤 / 投喂与全链路 API。"""

    PAYLOAD = bytes(range(64))

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-video-http-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        paths.ensure_app_dirs(self.home)
        self._real_photo("a.jpg", when(2026, 5, 1), color=(10, 20, 30))
        self._real_photo("b.png", when(2026, 5, 2), color=(40, 50, 60))
        self._write("clip.mp4", self.PAYLOAD, ts=when(2026, 5, 3))
        self._fixture("real.webm", ts=when(2026, 5, 4))
        self._write("合集/v1.mov", b"MOV-VIDEO-BYTES" * 4, ts=when(2026, 5, 5))
        self._write("合集/v2.mp4", b"MP4-VIDEO-BYTES" * 4, ts=when(2026, 5, 6))
        self._write("合集/v3.mkv", b"MKV-VIDEO-BYTES" * 4, ts=when(2026, 5, 7))
        self._write("合集/v4.avi", b"AVI-VIDEO-BYTES" * 4, ts=when(2026, 5, 8))
        self._fixture("合集/v5.webm", ts=when(2026, 5, 9))
        self._write("合集/v6.m4v", b"M4V-VIDEO-BYTES" * 4, ts=when(2026, 5, 10))
        self._real_photo("合集/pic.jpg", when(2026, 5, 11), color=(200, 100, 50))
        self._write("收藏夹/fav.webm", b"FAV-VIDEO-BYTES" * 3, ts=when(2026, 5, 12))
        self.state = server.AppState(paths.config_file(self.home), self.home,
                                     log=lambda m: None, load_last=False)
        self.state.open_library(str(self.lib))
        self.state.save_categories([{"name": "视频类"}, {"name": "图片类"}, {"name": "合集"}])
        self.httpd = server.make_server(self.state, port=paths.free_port(0))
        self.port = self.httpd.server_address[1]
        self._conn = None
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            if self._conn is not None:
                self._conn.close()
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=5)
            shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------ 工具
    def _write(self, rel, data, ts=None):
        p = self.lib / Path(*rel.split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        if ts is not None:
            os.utime(p, (ts, ts))
        return p

    def _fixture(self, rel, ts=None, name="sample.webm"):
        src = ROOT / "tests" / "fixtures" / name
        p = self.lib / Path(*rel.split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, p)
        if ts is not None:
            os.utime(p, (ts, ts))
        return p

    def _real_photo(self, rel, ts, root=None, color=(10, 20, 30)):
        from PIL import Image
        p = Path(root or self.lib) / Path(*rel.split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 24), color).save(str(p), "PNG")
        os.utime(p, (ts, ts))
        return p

    def req(self, method, path, body=None, headers=None):
        h = dict(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        last = None
        for attempt in range(3):
            if self._conn is None:
                self._conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                self._conn.request(method, path, body=body, headers=h)
                resp = self._conn.getresponse()
                raw = resp.read()
                hs = {k.lower(): v for k, v in resp.getheaders()}
                return resp.status, hs, raw
            except OSError as e:
                last = e
                try:
                    self._conn.close()
                except Exception:                           # noqa: BLE001
                    pass
                self._conn = None
                time.sleep(0.15 * (attempt + 1))
        raise last

    def get(self, path, **params):
        if params:
            from urllib.parse import urlencode
            path += "?" + urlencode(params)
        return self.req("GET", path)

    def post(self, path, body=None, auth=True, headers=None):
        h = dict(headers or {})
        if auth:
            h["X-PhotoSorter"] = "1"
        return self.req("POST", path, body if body is not None else {}, h)

    def jget(self, path, **params):
        status, hs, raw = self.get(path, **params)
        return status, json.loads(raw.decode("utf-8") or "{}")

    def jpost(self, path, body=None):
        status, hs, raw = self.post(path, body)
        return status, json.loads(raw.decode("utf-8") or "{}")

    def cat_id(self, name):
        cats = self.jget("/api/categories")[1]["categories"]
        return next(c for c in cats if c["name"] == name)["id"]

    # ------------------------------------------------------------ 状态 / 列表字段
    def test_state_media_counts_and_media_type_fields(self):
        status, st = self.jget("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(st["media_counts"], {"images": 3, "videos": 9})
        self.assertEqual(st["counts"]["total"], 12)
        self.assertTrue(st["video_thumbnails"])
        status, data = self.jget("/api/unclassified", media="video")
        self.assertEqual(status, 200)
        self.assertEqual({p["name"] for p in data["photos"]}, {"clip.mp4", "real.webm"})
        self.assertTrue(all(p["media_type"] == "video" for p in data["photos"]))
        status, data = self.jget("/api/browse", dir="合集")
        self.assertEqual(status, 200)
        self.assertTrue(all(p.get("media_type") in ("image", "video") for p in data["photos"]))
        self.assertEqual(data["total"], 7)

    # ------------------------------------------------------------ 文件 / Range
    def test_video_mime_types_and_full_file(self):
        expected = {
            ".mp4": "video/mp4", ".m4v": "video/x-m4v", ".webm": "video/webm",
            ".mov": "video/quicktime", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
        }
        for suffix, mime in expected.items():
            self.assertEqual(server.content_type_for("x" + suffix), mime)
        status, hs, raw = self.get("/api/file", id=library.photo_id("clip.mp4"))
        self.assertEqual(status, 200)
        self.assertEqual(hs["content-type"], "video/mp4")
        self.assertEqual(hs["accept-ranges"], "bytes")
        self.assertEqual(int(hs["content-length"]), 64)
        self.assertEqual(raw, self.PAYLOAD)
        # 每个视频扩展名都能通过 /api/file 正确取到对应 MIME
        for name, mime in (("v1.mov", "video/quicktime"), ("v2.mp4", "video/mp4"),
                           ("v3.mkv", "video/x-matroska"), ("v4.avi", "video/x-msvideo"),
                           ("v5.webm", "video/webm"), ("v6.m4v", "video/x-m4v")):
            status, hs, raw = self.get("/api/file", id=library.photo_id("合集/" + name))
            self.assertEqual(status, 200, name)
            self.assertEqual(hs["content-type"], mime, name)
        # 视频 id 路径穿越/不支持扩展名照旧拒绝
        status, _, _ = self.get("/api/file", id=library.photo_id("../secret.mp4"))
        self.assertEqual(status, 403)
        status, _, _ = self.get("/api/file", id=library.photo_id("readme.txt"))
        self.assertEqual(status, 403)

    def test_range_single_open_suffix_and_head(self):
        base = "/api/file?id=" + library.photo_id("clip.mp4")
        # 单段 2-5
        status, hs, raw = self.req("GET", base, headers={"Range": "bytes=2-5"})
        self.assertEqual(status, 206)
        self.assertEqual(hs["content-range"], "bytes 2-5/64")
        self.assertEqual(hs["content-length"], "4")
        self.assertEqual(hs["accept-ranges"], "bytes")
        self.assertEqual(raw, self.PAYLOAD[2:6])
        # 开区间 60-
        status, hs, raw = self.req("GET", base, headers={"Range": "bytes=60-"})
        self.assertEqual(status, 206)
        self.assertEqual(hs["content-range"], "bytes 60-63/64")
        self.assertEqual(raw, self.PAYLOAD[60:])
        # 尾段 -5
        status, hs, raw = self.req("GET", base, headers={"Range": "bytes=-5"})
        self.assertEqual(status, 206)
        self.assertEqual(hs["content-range"], "bytes 59-63/64")
        self.assertEqual(raw, self.PAYLOAD[-5:])
        # 尾段超过文件长度：返回整个文件 206
        status, hs, raw = self.req("GET", base, headers={"Range": "bytes=-999"})
        self.assertEqual(status, 206)
        self.assertEqual(hs["content-range"], "bytes 0-63/64")
        self.assertEqual(raw, self.PAYLOAD)
        # 终点超界：截到文件末尾
        status, hs, raw = self.req("GET", base, headers={"Range": "bytes=60-999"})
        self.assertEqual(status, 206)
        self.assertEqual(hs["content-range"], "bytes 60-63/64")
        self.assertEqual(raw, self.PAYLOAD[60:])
        # HEAD + Range 只回头不回 body
        status, hs, raw = self.req("HEAD", base, headers={"Range": "bytes=0-3"})
        self.assertEqual(status, 206)
        self.assertEqual(hs["content-range"], "bytes 0-3/64")
        self.assertEqual(hs["content-length"], "4")
        self.assertEqual(raw, b"")
        # 多段 Range：忽略 Range，回 200 全文件（不假装支持 multipart）
        status, hs, raw = self.req("GET", base, headers={"Range": "bytes=0-1,4-5"})
        self.assertEqual(status, 200)
        self.assertEqual(raw, self.PAYLOAD)

    def test_range_416_out_of_bounds_and_invalid(self):
        base = "/api/file?id=" + library.photo_id("clip.mp4")
        for rng in ("bytes=64-70", "bytes=999-", "bytes=10-5", "bytes=abc", "bytes=-0"):
            status, hs, raw = self.req("GET", base, headers={"Range": rng})
            self.assertEqual(status, 416, rng)
            self.assertEqual(hs.get("content-range"), "bytes */64", rng)
            self.assertEqual(hs.get("accept-ranges"), "bytes", rng)
            self.assertIn(b"Range", raw)

    def test_client_abort_during_range_does_not_break_server(self):
        import socket
        self._write("big.mp4", b"Z" * (2 * 1024 * 1024), ts=when(2026, 5, 13))
        self.state.refresh()
        token = library.photo_id("big.mp4")
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        req = ("GET /api/file?id=%s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n"
               "Range: bytes=0-2000000\r\n\r\n" % (token, self.port))
        s.sendall(req.encode("ascii"))
        s.recv(512)                       # 读一点就跑，模拟拖动进度条/关窗断开
        s.close()
        time.sleep(0.4)
        status, data = self.jget("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(any("请求处理异常" in w for w in self.state.warnings),
                         "断开连接不能变成服务端异常刷屏：%s" % self.state.warnings)
        status, hs, raw = self.get("/api/file", id=token)
        self.assertEqual(status, 200)
        self.assertEqual(len(raw), 2 * 1024 * 1024)

    # ------------------------------------------------------------ 缩略图
    def test_video_thumb_shell_extract_and_cache(self):
        from PIL import Image as PilImage
        import io
        token = library.photo_id("real.webm")
        status, hs, raw = self.get("/api/thumb", id=token, w=200)
        self.assertEqual(status, 200)
        self.assertIn(hs["x-photosorter-thumb"], ("generated", "cache", "fallback"))
        if hs["x-photosorter-thumb"] == "fallback":
            # 无桌面会话/解码器的环境（如 CI runner）可能拿不到 Shell 缩略图，
            # 服务端应干净回退到 SVG 占位而不是 500。
            self.assertTrue(hs["content-type"].startswith("image/svg+xml"))
            self.assertIn(b"<svg", raw)
        else:
            if os.name == "nt" and server.PIL_AVAILABLE:
                self.assertEqual(hs["content-type"], "image/webp")
                self.assertTrue(raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
            else:
                self.assertTrue(hs["content-type"].startswith("image/"))
            with PilImage.open(io.BytesIO(raw)) as im:
                self.assertLessEqual(max(im.size), 400)
            status2, hs2, raw2 = self.get("/api/thumb", id=token, w=200)
            self.assertEqual(status2, 200)
            self.assertEqual(hs2["x-photosorter-thumb"], "cache")
            self.assertEqual(raw2, raw)

    def test_video_thumb_broken_falls_back_svg_not_500(self):
        token = library.photo_id("clip.mp4")       # 内容不是真视频：Shell 提取会失败
        for _ in range(2):
            status, hs, raw = self.get("/api/thumb", id=token, w=240)
            self.assertEqual(status, 200)
            self.assertEqual(hs["x-photosorter-thumb"], "fallback")
            self.assertTrue(hs["content-type"].startswith("image/svg+xml"))
            self.assertIn(b"<svg", raw)
            self.assertIn("视频缩略图暂不可用".encode("utf-8"), raw)
            self.assertLess(len(raw), 4096)

    def test_trash_thumb_video_returns_thumbnail_or_placeholder(self):
        status, data = self.jpost("/api/trash", {"ids": [library.photo_id("real.webm")]})
        self.assertEqual(status, 200, data)
        item = data["trashed"][0]
        self.assertEqual(item["media_type"], "video")
        status, hs, raw = self.get("/api/trash/thumb", id=item["id"], w=180)
        self.assertEqual(status, 200)
        self.assertIn(hs["x-photosorter-thumb"], ("generated", "cache", "fallback"))
        if hs["x-photosorter-thumb"] == "fallback":
            self.assertTrue(hs["content-type"].startswith("image/svg+xml"))
            self.assertIn(b"<svg", raw)
        else:
            if os.name == "nt" and server.PIL_AVAILABLE:
                self.assertEqual(hs["content-type"], "image/webp")
            else:
                self.assertIn(hs["content-type"], ("image/jpeg", "image/webp"))

    # ------------------------------------------------------------ 媒体过滤
    def test_media_filters_browse_unclassified_favorites_category_timeline(self):
        status, page = self.jget("/api/browse", dir="合集", media="video")
        self.assertEqual(status, 200)
        self.assertEqual(page["media"], "video")
        self.assertEqual(page["total"], 6)
        self.assertEqual(len(page["photos"]), 6)
        self.assertTrue(all(p["media_type"] == "video" for p in page["photos"]))
        self.assertEqual(page["all_total"], 7)
        self.assertEqual(page["all_images"], 1)
        self.assertEqual(page["all_videos"], 6)
        status, page = self.jget("/api/browse", dir="合集", media="image")
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["photos"][0]["name"], "pic.jpg")
        status, page = self.jget("/api/browse", dir="合集")
        self.assertEqual(page["total"], 7)
        self.assertEqual(page["media"], "all")
        # 根目录直属
        status, page = self.jget("/api/browse", dir="", media="video")
        self.assertEqual(page["total"], 2)
        self.assertEqual({p["name"] for p in page["photos"]}, {"clip.mp4", "real.webm"})
        self.assertEqual(page["all_total"], 4)

        status, data = self.jget("/api/unclassified", media="video")
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["all_total"], 4)
        self.assertTrue(all(p["media_type"] == "video" for p in data["photos"]))
        status, data = self.jget("/api/unclassified", media="image")
        self.assertEqual(data["total"], 2)
        self.assertEqual({p["name"] for p in data["photos"]}, {"a.jpg", "b.png"})

        status, data = self.jget("/api/favorites", media="video")
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["photos"][0]["name"], "fav.webm")
        self.assertEqual(data["all_total"], 1)
        status, data = self.jget("/api/favorites", media="image")
        self.assertEqual(data["total"], 0)

        hotkey = self.jget("/api/categories")[1]["categories"][2]["hotkey"]
        status, data = self.jget("/api/category", hotkey=hotkey, media="video")
        self.assertEqual(data["total"], 6)
        self.assertEqual(data["all_total"], 7)
        status, data = self.jget("/api/category", hotkey=hotkey, media="image")
        self.assertEqual(data["total"], 1)

        status, data = self.jget("/api/timeline", media="video", limit=100)
        self.assertEqual(data["total"], 9)
        self.assertEqual(data["all_total"], 12)
        names = [p["name"] for g in data["groups"] for p in g["photos"]]
        self.assertNotIn("a.jpg", names)
        status, data = self.jget("/api/timeline", media="image", limit=100)
        self.assertEqual(data["total"], 3)
        # 未知参数按全部处理，不报错
        status, data = self.jget("/api/unclassified", media="bogus")
        self.assertEqual(status, 200)
        self.assertEqual(data["media"], "all")
        self.assertEqual(data["total"], 4)

    # ------------------------------------------------------------ 投喂
    def test_feed_video_by_path_and_upload(self):
        src_dir = self.tmp / "external"
        src_dir.mkdir()
        v = src_dir / "新片.mp4"
        v.write_bytes(b"NEW-VIDEO-BYTES" * 5)
        ts = when(2026, 4, 1, 10)
        os.utime(v, (ts, ts))
        p = src_dir / "截图.png"
        from PIL import Image
        Image.new("RGB", (16, 16), (1, 2, 3)).save(str(p), "PNG")
        os.utime(p, (ts + 10, ts + 10))
        (src_dir / "readme.txt").write_text("not media", encoding="utf-8")
        before = self.jget("/api/state")[1]["counts"]["total"]
        status, data = self.jpost("/api/feed", {"paths": [str(src_dir)], "keep_structure": False})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["archived_count"], 2, data)
        self.assertEqual(data["skipped_count"], 1, data)
        dest = self.lib / "未分类" / "新片.mp4"
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.read_bytes(), b"NEW-VIDEO-BYTES" * 5)
        self.assertAlmostEqual(dest.stat().st_mtime, ts, delta=2)
        self.assertEqual(data["total"], before + 2)

        # 浏览器上传（原始字节）：真实 webm，保留文件名/mtime
        fixture = (ROOT / "tests" / "fixtures" / "sample.webm").read_bytes() + b"\nunique-feed-upload-test"
        upload_ts = 1710000000000
        from urllib.parse import urlencode
        up_path = "/api/feed/upload?" + urlencode({
            "name": "上传视频.webm", "rel": "", "mtime": str(upload_ts), "refresh": "1"})
        status, hs, raw = self.post(
            up_path, fixture, headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200, raw[:300])
        up = json.loads(raw.decode("utf-8"))
        self.assertEqual(up["name"], "上传视频.webm")
        self.assertEqual(up["dest_rel"], "未分类/上传视频.webm")
        uploaded = self.lib / "未分类" / "上传视频.webm"
        self.assertEqual(uploaded.read_bytes(), fixture)
        self.assertAlmostEqual(uploaded.stat().st_mtime, upload_ts / 1000.0, delta=3)
        self.assertEqual(up["total"], before + 3)
        # 上传非媒体仍拒绝
        status, hs, raw = self.post("/api/feed/upload?name=x.txt&refresh=0",
                                    fixture, headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 400)
        self.assertIn("图片或视频", json.loads(raw.decode("utf-8"))["error"])

    # ------------------------------------------------------------ 全链路分类/收藏/删除/撤回
    def test_video_classify_favorite_trash_rename_and_undo_end_to_end(self):
        vid = library.photo_id("clip.mp4")
        # 移动归类 + 撤回
        status, data = self.jpost("/api/classify", {
            "id": vid, "target": "视频类", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["moved"]["dest_rel"], "视频类/clip.mp4")
        self.assertTrue((self.lib / "视频类" / "clip.mp4").is_file())
        self.assertFalse((self.lib / "clip.mp4").exists())
        status, page = self.jget("/api/browse", dir="视频类")
        self.assertEqual(page["photos"][0]["media_type"], "video")
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "clip.mp4").is_file())
        # 批量移动（图片+视频混排）→ 一次撤回
        img_id = library.photo_id("a.jpg")
        status, data = self.jpost("/api/classify/batch", {
            "ids": [img_id, vid], "target": "图片类", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["moved"]), 2)
        self.assertTrue((self.lib / "图片类" / "a.jpg").is_file())
        self.assertTrue((self.lib / "图片类" / "clip.mp4").is_file())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "a.jpg").is_file())
        self.assertTrue((self.lib / "clip.mp4").is_file())
        # 复制到分类 + 撤回复制只删副本
        status, data = self.jpost("/api/classify", {
            "id": library.photo_id("real.webm"),
            "target": "视频类", "mode": "copy"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "视频类" / "real.webm").is_file())
        self.assertTrue((self.lib / "real.webm").is_file())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((self.lib / "视频类" / "real.webm").exists())
        self.assertTrue((self.lib / "real.webm").is_file())
        # 收藏 = 复制，撤回只删副本
        fav_before = self.jget("/api/state")[1]["counts"]["favorites"]
        status, data = self.jpost("/api/favorite", {"ids": [vid]})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.jget("/api/state")[1]["counts"]["favorites"], fav_before + 1)
        self.assertTrue((self.lib / "收藏夹" / "clip.mp4").is_file())
        status, undo = self.jpost("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((self.lib / "收藏夹" / "clip.mp4").exists())
        # 删除进回收站 → 还原
        status, data = self.jpost("/api/trash", {"ids": [vid]})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["trashed"][0]["media_type"], "video")
        self.assertFalse((self.lib / "clip.mp4").exists())
        trash_id = data["trashed"][0]["id"]
        status, data = self.jpost("/api/trash/restore", {"ids": [trash_id]})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "clip.mp4").is_file())
        self.assertEqual(self.jget("/api/unclassified", media="video")[1]["total"], 2)
        # 重命名视频保留原扩展名
        status, data = self.jpost("/api/photo/rename", {"id": vid, "name": "新名字"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "新名字.mp4").is_file())
        status, data = self.jpost("/api/photo/rename", {
            "id": library.photo_id("新名字.mp4"), "name": "错扩展名.jpg"})
        self.assertEqual(status, 400, data)


class ActionTargetAndQuickButtonsTests(unittest.TestCase):
    """Item 113+114：内置动作快捷键（删除/复制到收藏夹，旧「不分类」已移除）+ 手机快捷按钮接口。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-action-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        paths.ensure_app_dirs(self.home)
        for name in ("a.jpg", "b.png", "c.webp"):
            (self.lib / name).write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode() * 3)
        self.state = server.AppState(paths.config_file(self.home), self.home,
                                     log=lambda m: None, load_last=False)
        self.state.open_library(str(self.lib))
        self.httpd = server.make_server(self.state, port=paths.free_port(0))
        self.port = self.httpd.server_address[1]
        self._conn = None
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            if self._conn is not None:
                self._conn.close()
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=5)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, method, path, body=None, headers=None):
        h = dict(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        last = None
        for attempt in range(3):
            if self._conn is None:
                self._conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                self._conn.request(method, path, body=body, headers=h)
                resp = self._conn.getresponse()
                raw = resp.read()
                hs = {k.lower(): v for k, v in resp.getheaders()}
                return resp.status, hs, raw
            except OSError as e:
                last = e
                try:
                    self._conn.close()
                except Exception:                           # noqa: BLE001
                    pass
                self._conn = None
                time.sleep(0.1 * (attempt + 1))
        raise last

    def post(self, path, body=None, headers=None):
        h = {"X-PhotoSorter": "1"}
        h.update(headers or {})
        status, _hs, raw = self.req("POST", path, {} if body is None else body, h)
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:                                   # noqa: BLE001
            data = {}
        return status, data

    def get(self, path):
        status, _hs, raw = self.req("GET", path)
        return status, json.loads(raw.decode("utf-8") or "{}")

    def test_mobile_quick_buttons_state_persist_and_validation(self):
        status, st = self.get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(st["mobile_quick_buttons"], [])
        buttons = [
            {"target": "人物", "label": "人物"},
            {"target": "人物/家人", "label": "家人"},
            {"target": config_mod.ACTION_TRASH, "label": "删除"},
            {"target": config_mod.ACTION_SKIP, "label": "跳过"},
            {"target": "风景"},
        ]
        status, data = self.post("/api/mobile/quick-buttons",
                                 {"mobile_quick_buttons": buttons})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        # Item 115：恢复「跳过」(__action:skip) 快捷按钮，5 个全部保留
        self.assertEqual(len(data["mobile_quick_buttons"]), 5)
        self.assertEqual(data["mobile_quick_buttons"][2]["target"],
                         config_mod.ACTION_TRASH)
        self.assertEqual(data["mobile_quick_buttons"][3],
                         {"target": config_mod.ACTION_SKIP, "label": "跳过"})
        self.assertEqual(data["mobile_quick_buttons"][4],
                         {"target": "风景", "label": "风景"})
        self.assertIn(config_mod.ACTION_SKIP,
                      [b["target"] for b in data["mobile_quick_buttons"]])
        on_disk = json.loads(paths.config_file(self.home).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["mobile_quick_buttons"], data["mobile_quick_buttons"])
        status, st = self.get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(st["mobile_quick_buttons"], data["mobile_quick_buttons"])
        reloaded = config_mod.Config.load(paths.config_file(self.home))
        self.assertEqual(reloaded.mobile_quick_buttons, data["mobile_quick_buttons"])
        # 兼容 buttons 字段别名；__action:skip 作为合法动作目标保存
        status, data2 = self.post(
            "/api/mobile/quick-buttons",
            {"buttons": [{"target": config_mod.ACTION_SKIP, "label": "跳过"}]})
        self.assertEqual(status, 200, data2)
        self.assertEqual(data2["mobile_quick_buttons"],
                         [{"target": config_mod.ACTION_SKIP, "label": "跳过"}])
        before = data2["mobile_quick_buttons"]
        invalid_payloads = [
            {},
            {"mobile_quick_buttons": "not-list"},
            {"mobile_quick_buttons": [{"target": "人物", "label": "x"}] * 6},
            {"mobile_quick_buttons": ["人物"]},
            {"mobile_quick_buttons": [{"label": "缺目标"}]},
            {"mobile_quick_buttons": [{"target": "", "label": "空"}]},
            {"mobile_quick_buttons": [{"target": "__action:evil", "label": "坏"}]},
            {"mobile_quick_buttons": [{"target": "../escape", "label": "坏"}]},
            {"mobile_quick_buttons": [{"target": "C:/abs", "label": "坏"}]},
            {"mobile_quick_buttons": [{"target": "人物", "label": 123}]},
            {"mobile_quick_buttons": [{"target": "人物", "label": "x" * 65}]},
        ]
        for payload in invalid_payloads:
            status, data = self.post("/api/mobile/quick-buttons", payload)
            self.assertEqual(status, 400, (payload, data))
            self.assertFalse(data["ok"], payload)
        self.assertEqual(self.state.config.mobile_quick_buttons, before)
        # 前端契约格式：{buttons:[{key:"1".."5", target}]}，空 target 表示未绑定占位，回显保留 key
        status, data = self.post("/api/mobile/quick-buttons", {"buttons": [
            {"key": "1", "target": "人物"},
            {"key": "2", "target": ""},
            {"key": "3", "target": config_mod.ACTION_SKIP},
            {"key": "4", "target": ""},
            {"key": "5", "target": "风景"},
        ]})
        self.assertEqual(status, 200, data)
        self.assertEqual([b["key"] for b in data["mobile_quick_buttons"]],
                         ["1", "2", "3", "4", "5"])
        self.assertEqual(data["mobile_quick_buttons"][1],
                         {"key": "2", "target": "", "label": ""})
        self.assertEqual(data["mobile_quick_buttons"][2],
                         {"key": "3", "target": config_mod.ACTION_SKIP, "label": "跳过"},
                         "Item 115：__action:skip 键位合法保留")
        self.assertEqual(data["mobile_quick_buttons"][0]["target"], "人物")
        self.assertEqual(data["mobile_quick_buttons"][4]["target"], "风景")
        status, st = self.get("/api/state")
        self.assertEqual(st["mobile_quick_buttons"], data["mobile_quick_buttons"])
        # 清空允许
        status, data = self.post("/api/mobile/quick-buttons",
                                 {"mobile_quick_buttons": []})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["mobile_quick_buttons"], [])

    def test_action_shortcut_targets_classify_batch_undo_and_category_ops(self):
        status, data = self.post("/api/categories", {"categories": [
            {"name": "人物", "folder": "人物", "hotkey": "1"},
            {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "2"},
            {"name": "不分类", "folder": config_mod.ACTION_SKIP, "hotkey": "3"},
        ]})
        self.assertEqual(status, 200, data)
        self.assertEqual([c["folder"] for c in data["categories"]],
                         ["人物", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP])
        self.assertEqual(len(data["state"]["counts"]["categories"]), 1,
                         "动作槽位不是分类目录，不计入分类统计")
        status, st = self.get("/api/state")
        self.assertEqual(status, 200)
        # /api/state 必须回显完整 categories（含动作槽位），前端设置页/分拣页据此读回动作键绑定
        self.assertEqual([c["folder"] for c in st["categories"]],
                         ["人物", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP])
        self.assertEqual(len(st["counts"]["categories"]), 1)
        status, targets = self.get("/api/targets")
        self.assertEqual(status, 200)
        target_paths = [t["path"] for t in targets["targets"]]
        # Item 115：三大系统库（未分类/收藏夹/回收站）+ 跳过置顶，自建图库接在其后
        self.assertEqual(target_paths[:4],
                         ["未分类", "收藏夹", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP])
        for t in targets["targets"][:4]:
            self.assertTrue(t.get("pinned") and t.get("system"))
        self.assertIn("人物", target_paths)
        by_path = {t["path"]: t for t in targets["targets"]}
        self.assertEqual(by_path[config_mod.ACTION_TRASH]["hotkey"], "2")
        self.assertTrue(by_path[config_mod.ACTION_TRASH]["action"])
        self.assertEqual(by_path[config_mod.ACTION_SKIP]["hotkey"], "3")
        self.assertTrue(by_path[config_mod.ACTION_SKIP]["action"])
        actions_by_path = {a["path"]: a for a in targets["actions"]}
        self.assertEqual(actions_by_path[config_mod.ACTION_TRASH]["hotkey"], "2")
        self.assertEqual(actions_by_path[config_mod.ACTION_SKIP]["hotkey"], "3")

        id_a = library.photo_id("a.jpg")
        id_b = library.photo_id("b.png")
        id_c = library.photo_id("c.webp")

        # Item 115：__action:skip 只跳到下一张，不移动文件/不压撤回栈，并记录分类断点
        status, data = self.post("/api/classify", {"id": id_a, "hotkey": "3"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["action"], config_mod.ACTION_SKIP)
        self.assertEqual(len(data["skipped"]), 1)
        status, data = self.post("/api/classify",
                                 {"id": id_b, "target": config_mod.ACTION_SKIP})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["action"], config_mod.ACTION_SKIP)
        status, data = self.post("/api/classify-batch",
                                 {"ids": [id_a, id_b], "target": config_mod.ACTION_SKIP})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["action"], config_mod.ACTION_SKIP)
        self.assertEqual(len(data["skipped"]), 2)
        self.assertEqual(self.state.undo.depth(), 0)
        self.assertTrue((self.lib / "a.jpg").is_file() and (self.lib / "b.png").is_file())
        self.assertEqual(self.state.config.get_breakpoint(self.lib), {"rel": "b.png"})
        # 断点续分：state 暴露 classify_resume，/api/unclassified 返回 resume.index；可重置
        status, st = self.get("/api/state")
        self.assertEqual(st["classify_resume"].get("rel"), "b.png")
        status, page = self.get("/api/unclassified?media=all&limit=10")
        self.assertEqual(page["resume"]["rel"], "b.png")
        self.assertGreaterEqual(page["resume"]["index"], 0)
        status, data = self.post("/api/classify/progress", {"id": id_a})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["classify_resume"]["rel"], "a.jpg")
        status, data = self.post("/api/classify/progress", {"reset": True})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["classify_resume"], {})
        self.assertEqual(data["state"]["classify_resume"], {})

        # __action:trash（快捷键）：移入内置回收站，可 /api/undo 撤回
        status, data = self.post("/api/classify", {"id": id_a, "hotkey": "2"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["action"], config_mod.ACTION_TRASH)
        self.assertEqual(len(data["trashed"]), 1)
        self.assertFalse((self.lib / "a.jpg").exists())
        self.assertTrue((self.lib / ".photo-sorter-trash" / "index.json").is_file())
        self.assertEqual(data["undo_depth"], 1)
        status, undo = self.post("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "trash")
        self.assertTrue((self.lib / "a.jpg").is_file())
        self.assertEqual(self.state.undo.depth(), 0)

        # __action:trash（显式 target 批量）：整批一条撤回记录 + 一次撤回
        status, data = self.post("/api/classify/batch",
                                 {"ids": [id_a, id_c], "target": config_mod.ACTION_TRASH})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["action"], config_mod.ACTION_TRASH)
        self.assertEqual(len(data["trashed"]), 2)
        self.assertFalse((self.lib / "a.jpg").exists())
        self.assertFalse((self.lib / "c.webp").exists())
        self.assertEqual(self.state.undo.depth(), 1)
        status, undo = self.post("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertEqual(undo["undone"], "trash")
        self.assertEqual(len(undo["restored"]), 2)
        self.assertTrue((self.lib / "a.jpg").is_file())
        self.assertTrue((self.lib / "c.webp").is_file())

        # 普通归类 / 批量别名仍正常
        status, data = self.post("/api/classify",
                                 {"id": id_b, "hotkey": "1", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "人物" / "b.png").is_file())
        status, undo = self.post("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "b.png").is_file())
        status, data = self.post("/api/classify-batch",
                                 {"ids": [id_b], "hotkey": "1", "mode": "move"})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["moved"]), 1)
        status, undo = self.post("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertTrue((self.lib / "b.png").is_file())

        # 新增分类（/api/categories/add 别名）：保留动作槽位，自动快捷键不撞动作键
        status, data = self.post("/api/categories/add", {"name": "风景"})
        self.assertEqual(status, 200, data)
        names = [c["name"] for c in data["categories"]]
        self.assertEqual(names, ["人物", "删除", "不分类", "风景"])
        self.assertNotIn(data["category"]["hotkey"], ("1", "2", "3"))
        # 手机端新建子分类：/api/categories/add 带 parent 时建子图库目录，不再静默建成一级分类
        status, data = self.post("/api/categories/add", {"name": "家人", "parent": "人物"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["category"]["folder"], "人物/家人")
        self.assertTrue((self.lib / "人物" / "家人").is_dir())
        self.assertNotIn("家人", [c["name"] for c in data["categories"]])
        # 重命名普通分类：动作槽位位置/目标不变
        status, data = self.post("/api/category/rename", {"slot": "1", "name": "人像"})
        self.assertEqual(status, 200, data)
        self.assertEqual([c["folder"] for c in data["categories"]],
                         ["人像", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP, "风景"])
        # 重命名动作槽位：只改显示名，folder 不变
        action_id = [c for c in self.state.categories
                     if c["folder"] == config_mod.ACTION_TRASH][0]["id"]
        status, data = self.post("/api/category/rename",
                                 {"slot": action_id, "name": "移到回收站"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["category"]["folder"], config_mod.ACTION_TRASH)
        self.assertEqual(data["category"]["name"], "移到回收站")
        # Item 115：系统动作/系统图库不可删除（只能解绑快捷键）——只允许通过 /api/categories 保存解绑
        status, data = self.post("/api/category/delete", {"slot": action_id})
        self.assertEqual(status, 403, data)
        self.assertIn(config_mod.ACTION_TRASH,
                      [c["folder"] for c in self.state.categories])
        self.assertTrue((self.lib / "人像").is_dir())
        status, data = self.post("/api/category/delete", {"slot": "3"})
        self.assertEqual(status, 403, data)
        self.assertIn(config_mod.ACTION_SKIP,
                      [c["folder"] for c in self.state.categories])
        # 系统实体图库目录不可删除（未分类/收藏夹/回收站）
        for rel in ("未分类", "收藏夹", ".photo-sorter-trash"):
            status, data = self.post("/api/dir/delete", {"rel": rel})
            self.assertEqual(status, 403, (rel, data))
        # 普通槽位删除仍允许（只删快捷槽，不动目录与文件）
        status, data = self.post("/api/mobile/quick-buttons", {"buttons": []})
        self.assertEqual(status, 200, data)

        # 非法动作目标 / 冲突快捷键：400 且不改动现有配置
        before = [c["folder"] for c in self.state.categories]
        status, data = self.post("/api/classify",
                                 {"id": id_a, "target": "__action:evil"})
        self.assertEqual(status, 400, data)
        status, data = self.post("/api/categories", {"categories": [
            {"name": "坏", "folder": "__action:evil", "hotkey": "9"}]})
        self.assertEqual(status, 400, data)
        status, data = self.post("/api/categories", {"categories": [
            {"name": "甲", "folder": "甲", "hotkey": "5"},
            {"name": "坏", "folder": "__action:trash", "hotkey": "5"}]})
        self.assertEqual(status, 400, data)
        self.assertEqual([c["folder"] for c in self.state.categories], before)

    def test_favorite_action_persisted_in_categories_and_mobile_quick_buttons(self):
        """Item 112：__action:favorite 正式在后端配置/动作/快捷按钮中持久化并回显。"""
        status, data = self.post("/api/categories", {"categories": [
            {"name": "人物", "folder": "人物", "hotkey": "1"},
            {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "2"},
            {"name": "不分类", "folder": config_mod.ACTION_SKIP, "hotkey": "3"},
            {"name": "复制到收藏夹", "folder": config_mod.ACTION_FAVORITE, "hotkey": "4"},
        ]})
        self.assertEqual(status, 200, data)
        self.assertEqual([c["folder"] for c in data["categories"]],
                         ["人物", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP,
                          config_mod.ACTION_FAVORITE])
        self.assertEqual(data["categories"][3]["hotkey"], "4")
        self.assertIn(config_mod.ACTION_SKIP,
                      [c["folder"] for c in data["categories"]])
        # /api/state 回显含 __action:favorite 的完整动作槽位；categories 统计仍只算真实分类
        status, st = self.get("/api/state")
        self.assertEqual(status, 200)
        by_folder = {c["folder"]: c for c in st["categories"]}
        self.assertEqual(by_folder[config_mod.ACTION_FAVORITE]["hotkey"], "4")
        self.assertEqual(by_folder[config_mod.ACTION_FAVORITE]["name"], "复制到收藏夹")
        self.assertEqual(len(st["counts"]["categories"]), 1)
        # 配置文件落盘并回读
        on_disk = json.loads(paths.config_file(self.home).read_text(encoding="utf-8"))
        disk_actions = {c["folder"]: c for c in on_disk.get("categories", [])
                        if str(c.get("folder") or "").startswith("__action:")}
        self.assertEqual(disk_actions[config_mod.ACTION_FAVORITE]["hotkey"], "4")
        reloaded = config_mod.Config.load(paths.config_file(self.home))
        self.assertIn(config_mod.ACTION_FAVORITE,
                      [c["folder"] for c in reloaded.categories_for(self.lib)])
        # /api/targets 置顶系统项 + actions 带出动作槽位
        status, targets = self.get("/api/targets")
        self.assertEqual(status, 200)
        amap = {a["path"]: a for a in targets["actions"]}
        self.assertIn(config_mod.ACTION_FAVORITE, amap)
        self.assertTrue(amap[config_mod.ACTION_FAVORITE]["action"])
        self.assertEqual(amap[config_mod.ACTION_FAVORITE]["hotkey"], "4")
        tmap = {t["path"]: t for t in targets["targets"]}
        self.assertEqual([t["path"] for t in targets["targets"][:4]],
                         ["未分类", "收藏夹", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP])
        # 手机 5 按钮绑定 __action:favorite 持久化并回显
        status, qb = self.post("/api/mobile/quick-buttons", {"buttons": [
            {"key": "1", "target": "人物"},
            {"key": "2", "target": config_mod.ACTION_FAVORITE},
            {"key": "3", "target": ""},
            {"key": "4", "target": ""},
            {"key": "5", "target": ""},
        ]})
        self.assertEqual(status, 200, qb)
        self.assertEqual(qb["mobile_quick_buttons"][1]["target"], config_mod.ACTION_FAVORITE)
        self.assertEqual(qb["mobile_quick_buttons"][1]["label"], "复制到收藏夹")
        status, st = self.get("/api/state")
        self.assertEqual(st["mobile_quick_buttons"][1]["target"], config_mod.ACTION_FAVORITE)
        # 快捷动作触发：/api/classify hotkey=4 把 a.jpg 复制进收藏夹，原文件保留，可 /api/undo 撤回
        id_a = library.photo_id("a.jpg")
        id_b = library.photo_id("b.png")
        status, data = self.post("/api/classify", {"id": id_a, "hotkey": "4"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data.get("action"), config_mod.ACTION_FAVORITE)
        self.assertEqual(len(data.get("copied") or []), 1)
        self.assertTrue((self.lib / "a.jpg").is_file())
        self.assertTrue((self.lib / "收藏夹" / "a.jpg").is_file())
        self.assertEqual(data["undo_depth"], 1)
        status, undo = self.post("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((self.lib / "收藏夹" / "a.jpg").exists())
        self.assertTrue((self.lib / "a.jpg").is_file())
        # 显式 target 批量收藏：整批一条撤回记录
        status, data = self.post("/api/classify-batch",
                                 {"ids": [id_a, id_b], "target": config_mod.ACTION_FAVORITE})
        self.assertEqual(status, 200, data)
        self.assertEqual(data.get("action"), config_mod.ACTION_FAVORITE)
        self.assertEqual(len(data.get("copied") or []), 2)
        self.assertTrue((self.lib / "收藏夹" / "a.jpg").is_file())
        self.assertTrue((self.lib / "收藏夹" / "b.png").is_file())
        status, undo = self.post("/api/undo")
        self.assertEqual(status, 200, undo)
        self.assertFalse((self.lib / "收藏夹" / "a.jpg").exists())
        self.assertFalse((self.lib / "收藏夹" / "b.png").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
