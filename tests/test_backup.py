# -*- coding: utf-8 -*-
r"""Item 107：手机相册备份 / SHA-256 去重账本 / EXIF 元数据与虚拟图库 API 测试。


覆盖：
  1. EXIF 解析（相机/拍摄时间/GPS）与缺省兜底（mtime/默认地点/设备/来源文件夹名）；
  2. SQLite 账本存于 app_home（不污染照片目录），已有图库照片惰性补扫元数据；
  3. /api/backup/check、/api/backup/upload（raw + multipart）、服务端重算 sha256、
     二次上传绝不重复落盘、同名绝不覆盖、header 说谎仍以真实哈希为准；
  4. /api/meta/facets 与 /api/meta/photos 虚拟图库查询（兼容原照片卡片字段）；
  5. 目录穿越 / 非法文件名 / 超大文件 / 损坏图片防护与高危接口 403；
  6. P2P 白名单：新只读/写接口放行，高危接口仍 403 readonly_mode。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import lan_access  # noqa: E402
import library     # noqa: E402
import paths       # noqa: E402
import p2p_host    # noqa: E402
import server      # noqa: E402


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_jpeg(path: Path, color=(10, 20, 30), exif_data=None) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (24, 18), color)
    exif = None
    if exif_data:
        exif = Image.Exif()
        if exif_data.get("make") is not None:
            exif[271] = exif_data["make"]
        if exif_data.get("model") is not None:
            exif[272] = exif_data["model"]
        if exif_data.get("datetime"):
            exif[0x9003] = exif_data["datetime"]
        if exif_data.get("lat") is not None and exif_data.get("lon") is not None:
            lat = exif_data["lat"]
            lon = exif_data["lon"]
            lat_ref, lon_ref = ("N" if lat >= 0 else "S"), ("E" if lon >= 0 else "W")
            lat_abs, lon_abs = abs(lat), abs(lon)
            lat_d = int(lat_abs)
            lat_m = int((lat_abs - lat_d) * 60)
            lat_s = ((lat_abs - lat_d) * 60 - lat_m) * 60
            lon_d = int(lon_abs)
            lon_m = int((lon_abs - lon_d) * 60)
            lon_s = ((lon_abs - lon_d) * 60 - lon_m) * 60
            gps = exif.get_ifd(0x8825)
            gps[1] = lat_ref
            gps[2] = (float(lat_d), float(lat_m), float(lat_s))
            gps[3] = lon_ref
            gps[4] = (float(lon_d), float(lon_m), float(lon_s))
    im.save(str(path), "JPEG", exif=exif)
    return path.read_bytes()


def make_png(path: Path, color=(40, 50, 60)) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (20, 16), color).save(str(path), "PNG")
    return path.read_bytes()


def make_multipart(fields, file_field, filename, content: bytes, ctype="image/jpeg",
                   boundary="----psBoundary7MA4YWxkTrZu0gW"):
    out = []
    for key, value in fields.items():
        out.append(("--%s\r\n" % boundary).encode("utf-8"))
        out.append(('Content-Disposition: form-data; name="%s"\r\n\r\n' % key).encode("utf-8"))
        out.append(str(value).encode("utf-8"))
        out.append(b"\r\n")
    out.append(("--%s\r\n" % boundary).encode("utf-8"))
    out.append(('Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
                % (file_field, filename)).encode("utf-8"))
    out.append(("Content-Type: %s\r\n\r\n" % ctype).encode("utf-8"))
    out.append(content)
    out.append(b"\r\n")
    out.append(("--%s--\r\n" % boundary).encode("utf-8"))
    return b"".join(out), boundary


class BackupLedgerUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ps-backup-unit-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_exif_datetime_gps_and_camera_extracted(self):
        p = self.tmp / "exif.jpg"
        make_jpeg(p, exif_data={"make": "Apple", "model": "iPhone 13",
                                "datetime": "2024:05:01 10:20:30",
                                "lat": 31.228333, "lon": 121.47})
        ts = time.mktime(time.strptime("2024-05-01 10:20:30", "%Y-%m-%d %H:%M:%S"))
        meta = library.build_photo_metadata(
            p, file_name=p.name, file_size=p.stat().st_size, mtime=ts + 999,
            source_hint="Camera", device_model="Phone")
        self.assertEqual(meta["taken_at"], "2024-05-01 10:20:30")
        self.assertAlmostEqual(meta["taken_at_ts"], ts, places=3)
        self.assertEqual(meta["camera"], "Apple iPhone 13")
        self.assertEqual(meta["source"], "相机")
        self.assertIn("31.228333", meta["location"])
        self.assertIn("121.470000", meta["location"])
        self.assertIn("°N", meta["location"])
        self.assertIn("°E", meta["location"])
        # 纯 Python JPEG EXIF 兜底解析与 Pillow 结果一致
        basic = library._extract_exif_jpeg_basic(p)
        self.assertEqual(basic.get("camera"), "Apple iPhone 13")
        self.assertEqual(library._parse_exif_datetime_ts(basic.get("datetime_raw")), ts)

    def test_missing_exif_falls_back_to_mtime_device_and_folder(self):
        p = self.tmp / "手机相册" / "plain.png"
        make_png(p)
        mtime = time.mktime(time.strptime("2023-08-09 07:06:05", "%Y-%m-%d %H:%M:%S"))
        meta = library.build_photo_metadata(
            p, file_name=p.name, file_size=p.stat().st_size, mtime=mtime,
            source_fallback="手机相册", device_model="Xiaomi 14")
        self.assertEqual(meta["taken_at"], "2023-08-09 07:06:05")
        self.assertAlmostEqual(meta["taken_at_ts"], mtime, places=3)
        self.assertEqual(meta["location"], library.META_DEFAULT_LOCATION)
        self.assertEqual(meta["camera"], "Xiaomi 14")
        self.assertEqual(meta["source"], "手机相册")
        # 没设备也没来源 → 未知设备 / 未知来源
        meta2 = library.build_photo_metadata(
            p, file_name=p.name, file_size=p.stat().st_size, mtime=mtime)
        self.assertEqual(meta2["camera"], library.META_DEFAULT_CAMERA)
        self.assertEqual(meta2["location"], library.META_DEFAULT_LOCATION)
        self.assertEqual(meta2["source"], library.META_DEFAULT_SOURCE)

    def test_source_aliases_and_safe_names(self):
        self.assertEqual(library.normalize_source_label("Camera"), "相机")
        self.assertEqual(library.normalize_source_label("WeChat"), "微信")
        self.assertEqual(library.normalize_source_label("Screenshots"), "截图")
        self.assertEqual(library.normalize_source_label("qq"), "QQ")
        self.assertEqual(library.normalize_source_label("", fallback="相册A"), "相册A")
        # 安全文件夹名：穿越路径被压平成单段，保留目录不撞车
        seg = library.safe_folder_segment("../../逃逸")
        self.assertNotIn("/", seg)
        self.assertNotIn("\\", seg)
        self.assertNotIn("..", seg)
        self.assertNotEqual(library.safe_folder_segment("未分类"), "未分类")
        # 非法上传文件名 / 路径穿越一律拒绝
        for bad in ("../evil.jpg", "..\\evil.jpg", "a/b.jpg", "x.exe", "", "..", "a\x00b.jpg"):
            with self.assertRaises(library.PhotoSorterError, msg=bad):
                library.safe_upload_filename(bad)
        self.assertEqual(library.safe_upload_filename("IMG 1.JPG"), "IMG 1.JPG")


class BackupHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ps-backup-http-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        paths.ensure_app_dirs(self.home)
        # 已有图库：一张带 EXIF 的相机照片、一张无 EXIF 的普通照片
        self.exif_ts = time.mktime(time.strptime("2024-05-01 10:20:30", "%Y-%m-%d %H:%M:%S"))
        self.old_bytes = make_jpeg(
            self.lib / "相机" / "OLD_001.jpg",
            exif_data={"make": "Apple", "model": "iPhone 13",
                       "datetime": "2024:05:01 10:20:30",
                       "lat": 31.228333, "lon": 121.47})
        os.utime(self.lib / "相机" / "OLD_001.jpg", (self.exif_ts, self.exif_ts))
        self.plain_mtime = time.mktime(time.strptime("2023-01-02 03:04:05", "%Y-%m-%d %H:%M:%S"))
        self.plain_bytes = make_png(self.lib / "人物" / "plain.png")
        os.utime(self.lib / "人物" / "plain.png", (self.plain_mtime, self.plain_mtime))

        self.state = server.AppState(paths.config_file(self.home), self.home,
                                     log=lambda m: None, load_last=False)
        self.state.open_library(str(self.lib))
        self.httpd = server.make_server(self.state, port=0)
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
            body = json.dumps(body).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        last = None
        for attempt in range(3):
            if self._conn is None:
                self._conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
            try:
                self._conn.request(method, path, body=body, headers=h)
                resp = self._conn.getresponse()
                raw = resp.read()
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
            except OSError as e:
                last = e
                try:
                    self._conn.close()
                except Exception:                               # noqa: BLE001
                    pass
                self._conn = None
                time.sleep(0.1 * (attempt + 1))
        raise last

    def get(self, path, **params):
        if params:
            path += "?" + urllib.parse.urlencode(params)
        return self.req("GET", path)

    def jget(self, path, **params):
        status, _hs, raw = self.get(path, **params)
        return status, json.loads(raw.decode("utf-8") or "{}")

    def post_json(self, path, payload, headers=None, auth=True):
        h = dict(headers or {})
        if auth:
            h.setdefault("X-PhotoSorter", "1")
        status, _hs, raw = self.req("POST", path, payload, h)
        return status, json.loads(raw.decode("utf-8") or "{}")

    def upload_raw(self, data, filename="new.jpg", source="", device="", mtime="",
                   sha="", headers=None, auth=True):
        h = {"Content-Type": "application/octet-stream"}
        if auth:
            h["X-PhotoSorter"] = "1"

        def wire(value):
            # 与 Android 桥一致：非 ASCII 头值用 UTF-8 百分号编码（HTTP 头只能 latin-1）
            text = str(value)
            if all(ord(ch) < 128 for ch in text):
                return text
            return urllib.parse.quote(text, safe="")

        if filename:
            h["X-PS-Filename"] = wire(filename)
        if source:
            h["X-PS-Source"] = wire(source)
        if device:
            h["X-PS-Device"] = wire(device)
        if mtime:
            h["X-PS-Mtime"] = str(mtime)
        if sha:
            h["X-PS-Sha256"] = sha
        h.update(headers or {})
        status, _hs, raw = self.req("POST", "/api/backup/upload", data, h)
        return status, json.loads(raw.decode("utf-8") or "{}")

    # ------------------------------------------------------------ check + 去重
    def test_check_validates_and_backfills_existing_library(self):
        status, data = self.post_json("/api/backup/check", {"items": []})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["existing_hashes"], [])
        self.assertEqual(data["need_hashes"], [])

        old_hash = sha256_bytes(self.old_bytes)
        new_hash = sha256_bytes(b"not-yet-uploaded")
        status, data = self.post_json("/api/backup/check", {"items": [
            {"sha256": old_hash, "name": "OLD_001.jpg", "size": len(self.old_bytes)},
            {"sha256": old_hash.upper(), "name": "dup.jpg"},
            {"sha256": new_hash, "name": "new.jpg", "size": 15},
        ]})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["existing_hashes"], [old_hash])
        self.assertEqual(data["need_hashes"], [new_hash])
        # 账本 SQLite 在 app_home，绝不污染图库目录
        self.assertTrue((self.home / "backup_ledger.db").is_file())
        self.assertFalse((self.lib / "backup_ledger.db").exists())

        # 非法输入校验
        for bad in ({}, {"items": "x"}, {"items": [{}]},
                    {"items": [{"sha256": "xyz"}]}, {"items": [1]},
                    {"items": [{"sha256": new_hash, "size": -1}]}):
            status, data = self.post_json("/api/backup/check", bad)
            self.assertEqual(status, 400, (bad, data))
            self.assertFalse(data["ok"])
        # 数量上限
        old_limit = server.MAX_BACKUP_CHECK_ITEMS
        try:
            server.MAX_BACKUP_CHECK_ITEMS = 2
            status, data = self.post_json("/api/backup/check", {"items": [
                {"sha256": "0" * 64}, {"sha256": "1" * 64}, {"sha256": "2" * 64}]})
            self.assertEqual(status, 413, data)
        finally:
            server.MAX_BACKUP_CHECK_ITEMS = old_limit

    def test_second_upload_same_sha_is_skipped_without_disk_write(self):
        content = make_jpeg(self.tmp / "src.jpg", color=(71, 22, 9),
                            exif_data={"make": "Xiaomi", "model": "14",
                                       "datetime": "2024:06:07 08:09:10"})
        files_before = sorted(str(p.relative_to(self.lib)) for p in self.lib.rglob("*") if p.is_file())
        status, data = self.upload_raw(content, filename="第一张.jpg", source="相机",
                                       device="Xiaomi 14", mtime=int(self.exif_ts * 1000))
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertFalse(data["duplicate"])
        self.assertEqual(data["sha256"], sha256_bytes(content))
        self.assertEqual(data["rel"], "未分类/相机/第一张.jpg")
        self.assertIn("taken_at", data)
        target = self.lib / Path(*data["rel"].split("/"))
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), content)
        files_after_first = sorted(str(p.relative_to(self.lib)) for p in self.lib.rglob("*") if p.is_file())
        self.assertEqual(len(files_after_first), len(files_before) + 1)

        # 第二次换名上传同内容：直接跳过，不落盘、不新增文件
        status, dup = self.upload_raw(content, filename="另一个名字.jpg", source="微信")
        self.assertEqual(status, 200, dup)
        self.assertTrue(dup["ok"])
        self.assertTrue(dup["duplicate"])
        self.assertTrue(dup["skipped"])
        self.assertEqual(dup["sha256"], sha256_bytes(content))
        files_after_second = sorted(str(p.relative_to(self.lib)) for p in self.lib.rglob("*") if p.is_file())
        self.assertEqual(files_after_second, files_after_first)
        self.assertFalse((self.lib / "未分类" / "微信" / "另一个名字.jpg").exists())
        # check 也应报告已存在
        status, checked = self.post_json("/api/backup/check", {"items": [
            {"sha256": sha256_bytes(content)}]})
        self.assertEqual(checked["existing_hashes"], [sha256_bytes(content)])
        self.assertEqual(checked["need_hashes"], [])

    def test_upload_existing_library_photo_is_duplicate(self):
        status, data = self.upload_raw(self.old_bytes, filename="OLD_001_copy.jpg",
                                       source="相机", sha=sha256_bytes(self.old_bytes))
        self.assertEqual(status, 200, data)
        self.assertTrue(data["duplicate"])
        self.assertTrue(data["skipped"])
        self.assertEqual(data["sha256"], sha256_bytes(self.old_bytes))
        self.assertTrue((self.lib / "未分类").is_dir(), "未分类实体目录打开图库即创建")
        self.assertEqual(list((self.lib / "未分类").iterdir()), [],
                         "重复上传跳过不落盘")

    def test_new_upload_metadata_and_timeline_unclassified_inclusion(self):
        status, data = self.upload_raw(
            self.old_bytes, filename="new_from_phone.jpg", source="Camera",
            device="ignored-device", mtime=int((self.exif_ts + 5000) * 1000),
            sha=sha256_bytes(self.old_bytes))
        # 内容与图库已有照片相同 → 这里测的是新建元数据，所以换一份新内容
        self.assertTrue(data["duplicate"])
        fresh = make_jpeg(self.tmp / "fresh.jpg", color=(5, 200, 33),
                          exif_data={"make": "Huawei", "model": "P60",
                                     "datetime": "2024:07:08 09:10:11",
                                     "lat": 22.543096, "lon": 114.057865})
        status, data = self.upload_raw(
            fresh, filename="fresh.jpg", source="Camera", device="Huawei P60",
            mtime=int(time.mktime(time.strptime("2024-07-08 09:10:11", "%Y-%m-%d %H:%M:%S")) * 1000))
        self.assertEqual(status, 200, data)
        self.assertFalse(data["duplicate"])
        self.assertEqual(data["sha256"], sha256_bytes(fresh))
        self.assertEqual(data["source"], "相机")
        self.assertEqual(data["camera"], "Huawei P60")
        self.assertEqual(data["taken_at"], "2024-07-08 09:10:11")
        self.assertIn("22.543096", data["location"])
        self.assertIn("114.057865", data["location"])
        # 新图库照片自动进时间线与未分类
        _st, tl = self.jget("/api/timeline", limit=50)
        names = [p["name"] for grp in tl["groups"] for p in grp["photos"]]
        self.assertIn("fresh.jpg", names)
        _st, unc = self.jget("/api/unclassified", limit=50)
        self.assertIn("fresh.jpg", [p["name"] for p in unc["photos"]])
        # 账本里元数据字段齐全
        row = self.state.ledger().get(sha256_bytes(fresh))
        self.assertIsNotNone(row)
        for key in ("sha256", "rel_path", "file_name", "file_size", "taken_at",
                    "location", "camera", "source", "created_at"):
            self.assertIn(key, row)
        self.assertEqual(row["rel_path"], data["rel"])
        self.assertGreater(row["created_at"], 0)

    def test_fallback_metadata_mtime_device_source_and_no_overwrite(self):
        content = make_png(self.tmp / "plain2.png", color=(1, 2, 3))
        mtime = time.mktime(time.strptime("2022-11-12 13:14:15", "%Y-%m-%d %H:%M:%S"))
        status, data = self.upload_raw(content, filename="same_name.png", device="Pixel 8",
                                       mtime=int(mtime))
        self.assertEqual(status, 200, data)
        self.assertEqual(data["taken_at"], "2022-11-12 13:14:15")
        self.assertEqual(data["camera"], "Pixel 8")
        self.assertEqual(data["location"], "默认地点")
        self.assertEqual(data["source"], "未知来源")
        self.assertEqual(data["rel"], "未分类/未知来源/same_name.png")
        self.assertEqual(data["photo"]["date"], "2022-11-12")
        self.assertEqual(data["photo"]["taken_at"], "2022-11-12 13:14:15")
        # mtime 也保留到文件系统（时间线顺序不乱）
        target = self.lib / Path(*data["rel"].split("/"))
        self.assertAlmostEqual(target.stat().st_mtime, mtime, delta=2.0)

        # 同名不同内容绝不覆盖：自动 (2)
        content2 = make_png(self.tmp / "plain3.png", color=(9, 8, 7))
        status, data2 = self.upload_raw(content2, filename="same_name.png", device="Pixel 8",
                                        mtime=int(mtime))
        self.assertEqual(status, 200, data2)
        self.assertFalse(data2["duplicate"])
        self.assertEqual(data2["name"], "same_name (2).png")
        self.assertEqual(data2["rel"], "未分类/未知来源/same_name (2).png")
        self.assertEqual(target.read_bytes(), content)
        self.assertEqual((self.lib / Path(*data2["rel"].split("/"))).read_bytes(), content2)

    def test_lying_header_still_uses_recomputed_real_sha256(self):
        old_hash = sha256_bytes(self.old_bytes)
        fresh = make_png(self.tmp / "lie.png", color=(88, 99, 11))
        status, data = self.upload_raw(fresh, filename="lie.png", source="QQ",
                                       sha=old_hash, mtime=1700000000)
        self.assertEqual(status, 200, data)
        self.assertFalse(data["duplicate"])
        self.assertFalse(data["skipped"])
        self.assertEqual(data["sha256"], sha256_bytes(fresh))
        self.assertNotEqual(data["sha256"], old_hash)
        self.assertTrue(data.get("claimed_sha256_mismatch"))
        self.assertTrue((self.lib / Path(*data["rel"].split("/"))).is_file())
        # 再传一次真实内容 → 命中真实 hash
        status, dup = self.upload_raw(fresh, filename="lie2.png", source="QQ")
        self.assertEqual(status, 200, dup)
        self.assertTrue(dup["duplicate"])

    # ------------------------------------------------------------ multipart / 编码
    def test_multipart_upload_fields_and_chinese_filename(self):
        content = make_jpeg(self.tmp / "mp.jpg", color=(33, 44, 55),
                            exif_data={"make": "OPPO", "model": "Find X7",
                                       "datetime": "2024:03:04 05:06:07"})
        body, boundary = make_multipart(
            {"source": "微信", "device": "OPPO Find X7", "mtime": "1709530000"},
            "file", "多选照片.jpg", content)
        status, _hs, raw = self.req("POST", "/api/backup/upload", body, {
            "X-PhotoSorter": "1",
            "Content-Type": "multipart/form-data; boundary=%s" % boundary,
        })
        data = json.loads(raw.decode("utf-8") or "{}")
        self.assertEqual(status, 200, data)
        self.assertFalse(data["duplicate"])
        self.assertEqual(data["sha256"], sha256_bytes(content))
        self.assertEqual(data["name"], "多选照片.jpg")
        self.assertEqual(data["source"], "微信")
        self.assertEqual(data["rel"], "未分类/微信/多选照片.jpg")
        self.assertEqual(data["camera"], "OPPO Find X7")
        self.assertEqual(data["taken_at"], "2024-03-04 05:06:07")
        self.assertTrue((self.lib / "未分类" / "微信" / "多选照片.jpg").is_file())
        # multipart 第二次上传同内容 → duplicate skip
        body2, boundary2 = make_multipart(
            {"source": "微信", "device": "OPPO Find X7"}, "file", "另一张.jpg", content)
        status, _hs, raw = self.req("POST", "/api/backup/upload", body2, {
            "X-PhotoSorter": "1",
            "Content-Type": "multipart/form-data; boundary=%s" % boundary2,
        })
        dup = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 200, dup)
        self.assertTrue(dup["duplicate"])
        self.assertTrue(dup["skipped"])
        self.assertFalse((self.lib / "未分类" / "微信" / "另一张.jpg").exists())
        # 非法 multipart（缺 boundary）→ 400
        status, _hs, raw = self.req("POST", "/api/backup/upload", b"abc", {
            "X-PhotoSorter": "1", "Content-Type": "multipart/form-data"})
        self.assertEqual(status, 400, raw)

    def test_percent_encoded_utf8_headers_decoded(self):
        content = make_png(self.tmp / "pct.png", color=(3, 33, 83))
        fname = urllib.parse.quote("手机照片.png")
        source = urllib.parse.quote("微信")
        device = urllib.parse.quote("华为 Mate 60")
        status, data = self.upload_raw(content, filename=fname, source=source,
                                       device=device, mtime="1700000123")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["name"], "手机照片.png")
        self.assertEqual(data["source"], "微信")
        self.assertEqual(data["camera"], "华为 Mate 60")
        self.assertEqual(data["rel"], "未分类/微信/手机照片.png")

    def test_multipart_file_first_and_json_base64_compat(self):
        import base64 as _b64
        # 浏览器 FormData 常见顺序：文件分段在前、文本字段在后
        content = make_jpeg(self.tmp / "browser.jpg", color=(55, 66, 77),
                            exif_data={"make": "vivo", "model": "X100",
                                       "datetime": "2024:02:03 04:05:06"})
        boundary = "----WebKitFormBoundaryABC123"
        body = b"".join([
            ("--%s\r\n" % boundary).encode(),
            ('Content-Disposition: form-data; name="file"; filename="browser.jpg"\r\n'
             'Content-Type: image/jpeg\r\n\r\n').encode(),
            content, b"\r\n",
            ("--%s\r\n" % boundary).encode(),
            b'Content-Disposition: form-data; name="name"\r\n\r\nbrowser.jpg\r\n',
            ("--%s\r\n" % boundary).encode(),
            b'Content-Disposition: form-data; name="album"\r\n\r\nQQ\r\n',
            ("--%s\r\n" % boundary).encode(),
            ('Content-Disposition: form-data; name="sha256"\r\n\r\n%s\r\n'
             % sha256_bytes(content)).encode(),
            ("--%s--\r\n" % boundary).encode(),
        ])
        status, _hs, raw = self.req("POST", "/api/backup/upload", body, {
            "X-PhotoSorter": "1",
            "Content-Type": "multipart/form-data; boundary=%s" % boundary})
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 200, data)
        self.assertEqual(data["name"], "browser.jpg")
        self.assertEqual(data["source"], "QQ")
        self.assertEqual(data["taken_at"], "2024-02-03 04:05:06")
        self.assertTrue((self.lib / "未分类" / "QQ" / "browser.jpg").is_file())

        # 前端当前降级路径：JSON base64 上传（{name, sha256, album, data}）
        jpg = make_png(self.tmp / "json_upload.png", color=(123, 45, 67))
        payload = {"name": "json_upload.png", "sha256": sha256_bytes(jpg),
                   "album": "Manual", "data": _b64.b64encode(jpg).decode("ascii")}
        status, data = self.post_json("/api/backup/upload", payload)
        self.assertEqual(status, 200, data)
        self.assertFalse(data["duplicate"])
        self.assertEqual(data["sha256"], sha256_bytes(jpg))
        self.assertEqual(data["source"], "手动选择")
        self.assertEqual(data["rel"], "未分类/手动选择/json_upload.png")
        # 再走 JSON 同内容 → duplicate skip
        status, dup = self.post_json("/api/backup/upload", payload)
        self.assertEqual(status, 200, dup)
        self.assertTrue(dup["duplicate"])
        self.assertTrue(dup["skipped"])
        # 非法 JSON 上传
        status, err = self.post_json("/api/backup/upload", {
            "name": "x.png", "data": "!!!not-base64!!!"})
        self.assertEqual(status, 400, err)
        self.assertFalse(err["ok"])

    # ------------------------------------------------------------ facets / 虚拟图库
    def test_meta_facets_and_meta_photos_virtual_library(self):
        # 新传一张微信来源 / OPPO / 有 GPS 的图
        wx = make_jpeg(self.tmp / "wx.jpg", color=(12, 34, 56),
                       exif_data={"make": "OPPO", "model": "Find X7",
                                  "datetime": "2024:04:05 06:07:08",
                                  "lat": 30.2741, "lon": 120.1551})
        status, up = self.upload_raw(wx, filename="wx.jpg", source="WeChat",
                                     device="OPPO Find X7")
        self.assertEqual(status, 200, up)
        # 再传一张无 EXIF、无 GPS 的 QQ 来源图 → 默认地点 2 张，用于分页验证
        qq = make_png(self.tmp / "qq.png", color=(9, 99, 199))
        status, up_qq = self.upload_raw(qq, filename="qq.png", source="QQ",
                                        device="iPad", mtime=1700000200)
        self.assertEqual(status, 200, up_qq)
        # 库内已有：相机/OLD_001.jpg（EXIF Apple/iPhone 13/GPS）、人物/plain.png（无 EXIF）
        status, facets = self.jget("/api/meta/facets")
        self.assertEqual(status, 200, facets)
        for key in ("ok", "sources", "cameras", "locations"):
            self.assertIn(key, facets)
        self.assertTrue(facets["ok"])
        # 兼容别名与契约字段内容一致
        self.assertEqual(facets["source"], facets["sources"])
        self.assertEqual(facets["camera"], facets["cameras"])
        self.assertEqual(facets["location"], facets["locations"])

        def as_map(items):
            return {it["value"]: it["count"] for it in items}

        sources = as_map(facets["sources"])
        self.assertEqual(sources.get("相机"), 1)
        self.assertEqual(sources.get("人物"), 1)
        self.assertEqual(sources.get("微信"), 1)
        self.assertEqual(sources.get("QQ"), 1)
        cameras = as_map(facets["cameras"])
        self.assertEqual(cameras.get("Apple iPhone 13"), 1)
        self.assertEqual(cameras.get("OPPO Find X7"), 1)
        self.assertEqual(cameras.get("iPad"), 1)
        self.assertEqual(cameras.get(library.META_DEFAULT_CAMERA), 1)
        locations = as_map(facets["locations"])
        self.assertEqual(locations.get(library.META_DEFAULT_LOCATION), 2)
        self.assertEqual(sum(locations.values()), 4)

        # facet=source&value=微信 → 兼容原照片卡片结构 + 元数据字段
        status, page = self.jget("/api/meta/photos", facet="source", value="微信")
        self.assertEqual(status, 200, page)
        self.assertTrue(page["ok"])
        self.assertEqual(page["facet"], "source")
        self.assertEqual(page["value"], "微信")
        self.assertEqual(page["total"], 1)
        self.assertEqual(len(page["photos"]), 1)
        photo = page["photos"][0]
        for key in ("id", "rel", "name", "mtime", "size", "date", "media_type"):
            self.assertIn(key, photo)
        for key in ("sha256", "taken_at", "location", "camera", "source"):
            self.assertIn(key, photo)
        self.assertEqual(photo["name"], "wx.jpg")
        self.assertEqual(photo["source"], "微信")
        self.assertEqual(photo["camera"], "OPPO Find X7")
        self.assertIn("30.274100", photo["location"])
        self.assertEqual(photo["taken_at"], "2024-04-05 06:07:08")
        self.assertEqual(photo["sha256"], sha256_bytes(wx))

        # facet=camera&value=Apple iPhone 13 → 已有图库照片也被惰性补扫进虚拟图库
        status, page = self.jget("/api/meta/photos", facet="camera", value="Apple iPhone 13")
        self.assertEqual(status, 200, page)
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["photos"][0]["name"], "OLD_001.jpg")
        self.assertIn("31.228333", page["photos"][0]["location"])

        # facet=location&value=默认地点（多张）+ 分页
        status, page = self.jget("/api/meta/photos", facet="location",
                                 value=library.META_DEFAULT_LOCATION, limit=1)
        self.assertEqual(status, 200, page)
        self.assertEqual(page["total"], 2)
        self.assertEqual(len(page["photos"]), 1)
        self.assertTrue(page["has_more"])
        status, page2 = self.jget("/api/meta/photos", facet="location",
                                  value=library.META_DEFAULT_LOCATION, offset=1, limit=1)
        self.assertFalse(page2["has_more"])
        names = {page["photos"][0]["name"], page2["photos"][0]["name"]}
        self.assertEqual(names, {"plain.png", "qq.png"})

        # 不存在值 / 非法 facet / 缺 value → 空结果或 400
        status, empty = self.jget("/api/meta/photos", facet="source", value="不存在的来源")
        self.assertEqual(status, 200, empty)
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["photos"], [])
        for params in ({"facet": "title", "value": "x"}, {"facet": "source"},
                       {"value": "x"}):
            status, err = self.jget("/api/meta/photos", **params)
            self.assertEqual(status, 400, (params, err))
            self.assertFalse(err["ok"])
        # 媒体过滤 image/video
        status, vid = self.jget("/api/meta/photos", facet="source", value="微信", media="video")
        self.assertEqual(status, 200, vid)
        self.assertEqual(vid["total"], 0)

    # ------------------------------------------------------------ 安全防护
    def test_traversal_unsupported_oversize_corrupt_and_auth(self):
        content = make_png(self.tmp / "safe.png", color=(7, 7, 7))
        # 路径穿越文件名（原始 / 百分号编码）一律 400，不落盘
        for bad_name in ("../../evil.png", "..\\..\\evil.png", "sub/evil.png",
                         urllib.parse.quote("../../evil.png")):
            status, data = self.upload_raw(content, filename=bad_name, source="相机")
            self.assertEqual(status, 400, (bad_name, data))
            self.assertFalse(data["ok"])
        self.assertFalse((self.tmp / "evil.png").exists())
        self.assertFalse((self.lib / "evil.png").exists())
        # 来源目录穿越被压平在 未分类/<单段>/ 下
        status, data = self.upload_raw(content, filename="ok.png", source="../../逃逸")
        self.assertEqual(status, 200, data)
        self.assertTrue(data["rel"].startswith("未分类/"))
        rel_parts = data["rel"].split("/")
        self.assertEqual(len(rel_parts), 3, data["rel"])
        self.assertNotIn("..", rel_parts)
        saved = (self.lib / Path(*rel_parts)).resolve()
        self.assertTrue(str(saved).startswith(str(self.lib.resolve())))
        self.assertFalse((self.tmp / "逃逸").exists())
        # 不支持的扩展名
        status, data = self.upload_raw(b"MZ...", filename="evil.exe")
        self.assertEqual(status, 400, data)
        # 损坏图片（Pillow 校验失败）
        status, data = self.upload_raw(b"\x89PNG\r\n\x1a\nbroken", filename="broken.png")
        self.assertEqual(status, 400, data)
        # 超大文件（临时调小上限，验证 Content-Length 与流式读取两条路径都 413）
        old_limit = server.MAX_BACKUP_UPLOAD
        try:
            server.MAX_BACKUP_UPLOAD = 128
            big = b"\x89PNG\r\n\x1a\n" + b"x" * 512
            status, data = self.upload_raw(big, filename="big.png")
            self.assertEqual(status, 413, data)
            body, boundary = make_multipart({"source": "相机"}, "file", "big.png",
                                            make_png(self.tmp / "mid.png"))
            self.assertGreater(len(body), 128)
            status, _hs, raw = self.req("POST", "/api/backup/upload", body, {
                "X-PhotoSorter": "1",
                "Content-Type": "multipart/form-data; boundary=%s" % boundary})
            self.assertEqual(status, 413, raw[:200])
        finally:
            server.MAX_BACKUP_UPLOAD = old_limit
        # 临时目录不得残留半截文件
        tmp_dir = self.home / "tmp-backup"
        leftovers = [p.name for p in tmp_dir.iterdir()] if tmp_dir.is_dir() else []
        self.assertEqual(leftovers, [])
        # 写操作鉴权：缺 X-PhotoSorter / 跨站 Origin 一律 403
        status, _hs, raw = self.req("POST", "/api/backup/upload", content, {
            "X-PS-Filename": "noauth.png", "Content-Type": "application/octet-stream"})
        self.assertEqual(status, 403, raw)
        status, _hs, raw = self.req("POST", "/api/backup/upload", content, {
            "X-PhotoSorter": "1", "X-PS-Filename": "cross.png",
            "Origin": "http://evil.example"})
        self.assertEqual(status, 403, raw)
        status, _hs, raw = self.req("POST", "/api/backup/check", {"items": []}, {
            "Origin": "http://evil.example", "Content-Type": "application/json"})
        self.assertEqual(status, 403, raw)

    def test_classify_move_does_not_resurrect_duplicate(self):
        content = make_png(self.tmp / "move.png", color=(111, 22, 33))
        status, data = self.upload_raw(content, filename="move.png", source="截图")
        self.assertEqual(status, 200, data)
        self.state.add_category("手机分类")
        photo_id = data["photo"]["id"]
        self.state.classify(photo_id, "1", mode="move")
        self.assertTrue((self.lib / "手机分类" / "move.png").is_file())
        # 移动后再次上传同内容仍按账本去重，不新增副本
        status, dup = self.upload_raw(content, filename="move_again.png", source="截图")
        self.assertEqual(status, 200, dup)
        self.assertTrue(dup["duplicate"])
        self.assertFalse((self.lib / "未分类" / "截图" / "move_again.png").exists())


class BackupLanApkAuthTests(unittest.TestCase):
    """LAN 模式：备份/元数据接口需连接密码（Bearer）鉴权；APK 跨源写白名单放行；高危仍 403。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ps-backup-lan-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        paths.ensure_app_dirs(self.home)
        make_png(self.lib / "a.png")
        self.state = server.AppState(paths.config_file(self.home), self.home,
                                     log=lambda m: None, load_last=False)
        self.state.open_library(str(self.lib))
        self.lan = lan_access.LanAccess(enabled=True, pin="135790",
                                        loopback_trusted=False)
        self.httpd = server.make_server(self.state, port=0, lan=self.lan)
        self.port = int(self.httpd.server_address[1])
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

    def request(self, method, path, body=None, headers=None):
        h = dict(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        last = None
        for _attempt in range(3):
            if self._conn is None:
                self._conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                self._conn.request(method, path, body=body, headers=h)
                resp = self._conn.getresponse()
                raw = resp.read()
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
            except OSError as e:
                last = e
                try:
                    self._conn.close()
                except Exception:                               # noqa: BLE001
                    pass
                self._conn = None
                time.sleep(0.1)
        raise last

    def test_apk_bearer_backup_and_meta_auth(self):
        apk = lan_access.APK_ORIGIN
        # 未带 token：GET 元数据 401；APK 跨源 POST 无 Bearer 403（跨站写闸门）
        status, _hs, raw = self.request("GET", "/api/meta/facets", headers={"Origin": apk})
        self.assertEqual(status, 401, raw)
        status, _hs, raw = self.request(
            "POST", "/api/backup/check", {"items": []},
            headers={"Origin": apk, "Content-Type": "application/json"})
        self.assertEqual(status, 403, raw)
        # 同源（无 Origin）未鉴权 POST /api/backup/upload → 401
        status, _hs, raw = self.request(
            "POST", "/api/backup/upload", b"x",
            headers={"X-PhotoSorter": "1", "X-PS-Filename": "x.png",
                     "Content-Type": "application/octet-stream"})
        self.assertEqual(status, 401, raw)
        # PIN 换 Bearer token
        status, _hs, raw = self.request(
            "POST", "/api/lan/auth", {"pin": "135790"},
            headers={"Origin": apk, "Content-Type": "application/json"})
        self.assertEqual(status, 200, raw)
        token = json.loads(raw.decode("utf-8"))["token"]
        auth = {"Origin": apk, "Authorization": "Bearer " + token}
        # GET 元数据带 Bearer → 200
        status, hs, raw = self.request("GET", "/api/meta/facets", headers=auth)
        self.assertEqual(status, 200, raw)
        self.assertEqual(hs.get("access-control-allow-origin"), apk)
        # POST /api/backup/check 带 Bearer（无需 X-PhotoSorter）→ 200
        status, _hs, raw = self.request(
            "POST", "/api/backup/check", {"items": []},
            headers={**auth, "Content-Type": "application/json"})
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])
        # POST /api/backup/upload 带 Bearer（无需 X-PhotoSorter）→ 200 入库
        content = make_png(self.tmp / "lan.png", color=(8, 88, 188))
        status, _hs, raw = self.request(
            "POST", "/api/backup/upload", content,
            headers={**auth, "Content-Type": "application/octet-stream",
                     "X-PS-Filename": "lan.png",
                     "X-PS-Source": urllib.parse.quote("相机"),
                     "X-PS-Sha256": sha256_bytes(content)})
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 200, data)
        self.assertFalse(data["duplicate"])
        self.assertEqual(data["sha256"], sha256_bytes(content))
        self.assertTrue((self.lib / "未分类" / "相机" / "lan.png").is_file())
        # 高危操作即使带 Bearer + APK Origin + X-PhotoSorter 仍 403
        status, _hs, raw = self.request(
            "POST", "/api/settings", {"retention_days": 1},
            headers={**auth, "X-PhotoSorter": "1", "Content-Type": "application/json"})
        self.assertEqual(status, 403, raw)
        status, _hs, raw = self.request(
            "POST", "/api/library", {"path": str(self.tmp)},
            headers={**auth, "X-PhotoSorter": "1", "Content-Type": "application/json"})
        self.assertEqual(status, 403, raw)
        # Item 116：/api/feed/upload（手机目标图库导入）属于白名单，坏图返回 400 而不是 403
        status, _hs, raw = self.request(
            "POST", "/api/feed/upload?name=a.png&target=%E6%9C%AA%E5%88%86%E7%B1%BB", b"x",
            headers={**auth, "X-PhotoSorter": "1",
                     "Content-Type": "application/octet-stream"})
        self.assertEqual(status, 400, raw)


class BackupWhitelistTests(unittest.TestCase):
    def test_readonly_and_write_whitelist_and_high_risk_403(self):
        # 新只读接口放行（含 Item 116 /api/photo/info 具体信息）
        for path in ("/api/meta/facets", "/api/meta/photos?facet=source&value=%E7%9B%B8%E6%9C%BA",
                     "/api/photo/info?id=abc"):
            target, rng = p2p_host.readonly_check("GET", path)
            self.assertEqual(target, path)
            self.assertIsNone(rng)
        for path in ("/api/backup/check", "/api/backup/upload",
                     "/api/classify/progress", "/api/photo/rename"):
            self.assertIn(path, p2p_host.MOBILE_WRITE_PATHS)
            target, _rng = p2p_host.readonly_check("POST", path)
            self.assertEqual(target, path)
        # 目标图库导入 /api/feed/upload 允许携带白名单 query，但其它写接口仍禁止 query
        target, _rng = p2p_host.readonly_check(
            "POST", "/api/feed/upload?name=a.jpg&target=%E6%9C%AA%E5%88%86%E7%B1%BB")
        self.assertTrue(target.startswith("/api/feed/upload?"))
        # GET 写接口 / POST 只读接口 / 未知备份路径一律 403
        for method, path in (
                ("GET", "/api/backup/check"), ("GET", "/api/backup/upload"),
                ("POST", "/api/meta/facets"), ("POST", "/api/meta/photos"),
                ("POST", "/api/backup/unknown"), ("POST", "/api/backup/check?x=1"),
                ("POST", "/api/backup/upload/"), ("PUT", "/api/backup/upload")):
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                p2p_host.readonly_check(method, path)
            self.assertEqual(ctx.exception.status, 403, (method, path))
            self.assertEqual(ctx.exception.error, "readonly_mode", (method, path))
        # 高危接口仍 403
        for method, path in (
                ("POST", "/api/settings"), ("POST", "/api/library"),
                ("POST", "/api/feed"),
                ("POST", "/api/trash/empty"), ("POST", "/api/category/delete"),
                ("POST", "/api/dir/delete"), ("POST", "/api/p2p/proxy")):
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                p2p_host.readonly_check(method, path)
            self.assertEqual(ctx.exception.status, 403, (method, path))
        # 二进制请求体校验：原样放行，空体 400，超限 413
        self.assertEqual(p2p_host.validate_write_body("/api/backup/upload", b"\x00\x01abc"),
                         b"\x00\x01abc")
        for bad in (b"", None):
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                p2p_host.validate_write_body("/api/backup/upload", bad)
            self.assertEqual(ctx.exception.status, 400)
        old_max = p2p_host.MAX_BACKUP_BODY_BYTES
        try:
            p2p_host.MAX_BACKUP_BODY_BYTES = 8
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                p2p_host.validate_write_body("/api/backup/upload", b"x" * 9)
            self.assertEqual(ctx.exception.status, 413)
        finally:
            p2p_host.MAX_BACKUP_BODY_BYTES = old_max
        # JSON 白名单接口仍要求合法 JSON 对象
        with self.assertRaises(p2p_host.ProxyDenied) as ctx:
            p2p_host.validate_write_body("/api/backup/check", b"not-json")
        self.assertEqual(ctx.exception.status, 400)

    def test_android_bridge_and_manifest_static_contract(self):
        manifest = (ROOT / "android" / "app" / "src" / "main" / "AndroidManifest.xml").read_text(
            encoding="utf-8")
        self.assertIn("android.permission.READ_MEDIA_IMAGES", manifest)
        self.assertIn("android.permission.READ_MEDIA_VIDEO", manifest)
        self.assertIn("android.permission.READ_EXTERNAL_STORAGE", manifest)
        self.assertIn('android:maxSdkVersion="32"', manifest)
        bridge = (ROOT / "android" / "app" / "src" / "main" / "java" / "com" /
                  "photosorter" / "mobile" / "DownloadBridge.java").read_text(encoding="utf-8")
        media_java = (ROOT / "android" / "app" / "src" / "main" / "java" / "com" /
                      "photosorter" / "mobile" / "MediaBackupBridge.java").read_text(encoding="utf-8")
        for method in ("listMediaAlbums", "scanAlbumItems", "pickMediaFiles",
                       "uploadMediaItem"):
            self.assertIn(method, bridge, method)
            self.assertIn(method, media_java, method)
        self.assertIn("PhotoSorterAndroid", (ROOT / "android" / "app" / "src" / "main" /
                                             "java" / "com" / "photosorter" / "mobile" /
                                             "MainActivity.java").read_text(encoding="utf-8"))
        main_java = (ROOT / "android" / "app" / "src" / "main" / "java" / "com" /
                     "photosorter" / "mobile" / "MainActivity.java").read_text(encoding="utf-8")
        self.assertIn("requestPermissions", main_java)
        self.assertIn("onActivityResult", main_java)

    def test_frontend_backup_bridge_and_direct_whitelist_contract(self):
        """Item 107 合流契约：前端保留 uri / 原生流式上传 / 单选择器 / 无 subtle 兜底 / 白名单对齐。"""
        mobile_src = (ROOT / "web" / "mobile.js").read_text(encoding="utf-8")
        # 保留 Android 返回的 uri，并优先调用原生 uploadMediaItem（LAN Bearer / 本地代理 token）
        self.assertIn("uri: String(it.uri", mobile_src)
        self.assertIn("uploadMediaItem(", mobile_src)
        self.assertIn("X-PS-Proxy-Token", mobile_src)
        self.assertIn("'Authorization'", mobile_src)
        self.assertIn("'Bearer '", mobile_src)
        # pickMediaFiles 只走原生选择器，结果走 __psMediaPicked / ps-media-picked 异步回调
        self.assertIn("pickMediaFiles", mobile_src)
        self.assertIn("__psMediaPicked", mobile_src)
        self.assertIn("ps-media-picked", mobile_src)
        self.assertIn("backupPickPending", mobile_src)
        # 返回值 duplicate/skipped/sha256 解析
        self.assertIn("skipped: dup, sha256", mobile_src)
        # 非安全上下文 crypto.subtle 不可用时不传空 sha256 预检（跳过 /api/backup/check）
        self.assertIn("backupShaValid", mobile_src)
        self.assertIn("服务端计算真实 SHA-256 去重", mobile_src)
        # 客户端直连/原生隧道白名单与后端 p2p_host.READONLY_PATHS / MOBILE_WRITE_PATHS 对齐
        p2p_src = (ROOT / "web" / "p2p_client.js").read_text(encoding="utf-8")
        self.assertIn("'/api/meta/facets'", p2p_src)
        self.assertIn("'/api/meta/photos'", p2p_src)
        self.assertIn("'/api/backup/check'", p2p_src)
        # 后端白名单同时覆盖 meta 只读与 backup 写
        self.assertIn("/api/meta/facets", p2p_host.READONLY_PATHS)
        self.assertIn("/api/meta/photos", p2p_host.READONLY_PATHS)
        self.assertIn("/api/backup/check", p2p_host.MOBILE_WRITE_PATHS)
        self.assertIn("/api/backup/upload", p2p_host.MOBILE_WRITE_PATHS)
        # 手机上滑手势收藏：POST /api/favorite 已进入后端 + 直连/原生隧道客户端统一白名单
        self.assertIn("/api/favorite", p2p_host.MOBILE_WRITE_PATHS)
        self.assertIn("'/api/favorite'", p2p_src)
        # Item 116：手机端断点续分/重命名/目标图库导入也进入白名单，前后端 13=13 对齐
        for path in ("/api/classify/progress", "/api/photo/rename", "/api/feed/upload"):
            self.assertIn(path, p2p_host.MOBILE_WRITE_PATHS)
            self.assertIn("'%s'" % path, p2p_src)
        self.assertIn("/api/photo/info", p2p_host.READONLY_PATHS)
        import re as _re
        m_write = _re.search(
            r"const DIRECT_ALLOWED_WRITES = new Set\(\[(.*?)\]\);", p2p_src, _re.S)
        js_writes = _re.findall(r"'([^']+)'", m_write.group(1)) if m_write else []
        self.assertEqual(len(p2p_host.MOBILE_WRITE_PATHS), 13)
        self.assertEqual(len(js_writes), 13, js_writes)
        self.assertEqual(set(js_writes), set(p2p_host.MOBILE_WRITE_PATHS))
        self.assertIn("/api/backup/upload", js_writes)


if __name__ == "__main__":
    unittest.main()
