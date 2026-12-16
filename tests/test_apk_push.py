# -*- coding: utf-8 -*-
r"""Item 108：手机版 APK 本地缓存 / 局域网直传接口 + Item 107 后端 P3 收口测试。


覆盖：
  1. find_mobile_apk 查找优先级：app_home 缓存 → 资源根 → android/dist；
  2. GET /api/apk/info（不可用/可用字段、LAN 已鉴权才可查、局域网下载 URL）；
  3. GET /api/apk/download（200 APK 头/内容/头、缺失 404、LAN 免登 + Host 白名单）；
  4. POST /api/apk/fetch（仅回环、非回环 403、缺 X-PhotoSorter/跨源 403、
     Mock 下载校验 PK 头后原子落盘、拒绝内网/link-local 跳转、大小上限）；
  5. tmp-backup 异常零残留（multipart 第二文件段 / 表单超限）与服务启动清理；
  6. 坏图 400 错误脱敏：绝不透传 Pillow 异常里的本机绝对路径。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import shutil
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import lan_access  # noqa: E402
import paths       # noqa: E402
import server      # noqa: E402


def make_png(path: Path, color=(40, 50, 60)) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (20, 16), color).save(str(path), "PNG")
    return path.read_bytes()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeResponse:
    def __init__(self, data: bytes, status=200, headers=None):
        self._data = bytes(data)
        self._pos = 0
        self.status = int(status)
        self.code = int(status)
        self.headers = headers if headers is not None else {
            "Content-Length": str(len(self._data))}

    def read(self, size=-1):
        if size is None or size < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
        else:
            chunk = self._data[self._pos:self._pos + int(size)]
            self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def close(self):
        pass


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def open(self, req, timeout=None):
        self.urls.append(req.full_url)
        if not self.responses:
            raise AssertionError("FakeOpener 响应已用完：%s" % req.full_url)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def make_two_part_multipart(boundary="----psApkBoundary1234"):
    """第一段是合法 PNG 文件，第二段是超限普通表单字段（触发 _MultipartError）。"""
    png = Image.new("RGB", (8, 8), (1, 2, 3))
    import io
    buf = io.BytesIO()
    png.save(buf, "PNG")
    file_bytes = buf.getvalue()
    out = []
    out.append(("--%s\r\n" % boundary).encode("utf-8"))
    out.append(b'Content-Disposition: form-data; name="file"; filename="ok.png"\r\n')
    out.append(b"Content-Type: image/png\r\n\r\n")
    out.append(file_bytes + b"\r\n")
    out.append(("--%s\r\n" % boundary).encode("utf-8"))
    out.append(b'Content-Disposition: form-data; name="note"\r\n\r\n')
    out.append(b"x" * (server.MULTIPART_FIELD_LIMIT + 8192) + b"\r\n")
    out.append(("--%s--\r\n" % boundary).encode("utf-8"))
    return b"".join(out), boundary, file_bytes


def make_two_file_multipart(boundary="----psApkBoundaryFile2"):
    """两段都是文件：第一段已落盘，第二段触发「一次只能上传一个文件」。"""
    def png_bytes(color):
        im = Image.new("RGB", (8, 8), color)
        import io
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()
    out = []
    for idx, color in enumerate(((4, 5, 6), (7, 8, 9))):
        out.append(("--%s\r\n" % boundary).encode("utf-8"))
        out.append(('Content-Disposition: form-data; name="file%d"; filename="f%d.png"\r\n'
                    % (idx, idx)).encode("utf-8"))
        out.append(b"Content-Type: image/png\r\n\r\n")
        out.append(png_bytes(color) + b"\r\n")
    out.append(("--%s--\r\n" % boundary).encode("utf-8"))
    return b"".join(out), boundary


class ApkPushTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ps-apk-push-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        paths.ensure_app_dirs(self.home)
        self.state = server.AppState(paths.config_file(self.home), self.home,
                                     log=lambda m: None, load_last=False)
        self.state.open_library(str(self.lib))
        self.httpd = None
        self.thread = None
        self.port = 0
        self._start_server()

    def _start_server(self, lan=None):
        self.httpd = server.make_server(self.state, port=0, lan=lan)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def _stop_server(self):
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            finally:
                if self.thread is not None:
                    self.thread.join(timeout=5)
            self.httpd = None
            self.thread = None

    def tearDown(self):
        try:
            self._stop_server()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        h = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                h.setdefault("Content-Type", "application/json")
            elif isinstance(body, str):
                data = body.encode("utf-8")
                h.setdefault("Content-Type", "application/json")
            else:
                data = body
        try:
            conn.request(method, path, body=data, headers=h)
            resp = conn.getresponse()
            raw = resp.read()
            hs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hs, raw
        finally:
            conn.close()

    def jget(self, path, headers=None):
        status, hs, raw = self.request("GET", path, headers=headers)
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:                                       # noqa: BLE001
            data = {}
        return status, hs, data

    # ------------------------------------------------------------ find_mobile_apk 优先级
    def test_find_mobile_apk_priority_app_home_resource_source(self):
        res_root = self.tmp / "resource-root"
        src_root = self.tmp / "android-dist"
        res_root.mkdir()
        src_root.mkdir()
        self.assertIsNone(server.find_mobile_apk(
            self.home, resource_root=res_root, source_root=src_root))
        src_apk = src_root / server.APK_FILENAME
        src_apk.write_bytes(b"PK\x03\x04source")
        self.assertEqual(
            server.find_mobile_apk(self.home, resource_root=res_root, source_root=src_root),
            src_apk)
        res_apk = res_root / server.APK_FILENAME
        res_apk.write_bytes(b"PK\x03\x04resource")
        self.assertEqual(
            server.find_mobile_apk(self.home, resource_root=res_root, source_root=src_root),
            res_apk)
        home_apk = self.home / server.APK_FILENAME
        home_apk.write_bytes(b"PK\x03\x04home-cache")
        self.assertEqual(
            server.find_mobile_apk(self.home, resource_root=res_root, source_root=src_root),
            home_apk)
        # 空文件视为不可用，继续回退资源根
        home_apk.write_bytes(b"")
        self.assertEqual(
            server.find_mobile_apk(self.home, resource_root=res_root, source_root=src_root),
            res_apk)

    # ------------------------------------------------------------ /api/apk/info + /download
    def test_apk_info_and_download_available_and_missing(self):
        with mock.patch.object(server, "find_mobile_apk", return_value=None):
            status, _hs, data = self.jget("/api/apk/info")
            self.assertEqual(status, 200, data)
            self.assertTrue(data["ok"])
            self.assertFalse(data["available"])
            self.assertNotIn("url", data)
            self.assertNotIn("size", data)
            self.assertEqual(data["github_url"], server.APK_GITHUB_URL)
            self.assertEqual(data["lan_download_urls"], [])
            status, _hs, data = self.jget("/api/apk/download")
            self.assertEqual(status, 404, data)
            self.assertFalse(data["ok"])
        apk_bytes = b"PK\x03\x04" + b"fake-apk-body-" * 64
        (self.home / server.APK_FILENAME).write_bytes(apk_bytes)
        status, _hs, info = self.jget("/api/apk/info")
        self.assertEqual(status, 200, info)
        self.assertTrue(info["available"])
        self.assertEqual(info["size"], len(apk_bytes))
        self.assertEqual(info["sha256"], sha256_bytes(apk_bytes))
        self.assertEqual(info["url"], "/api/apk/download")
        self.assertEqual(info["github_url"], server.APK_GITHUB_URL)
        status, hs, raw = self.request("GET", "/api/apk/download")
        self.assertEqual(status, 200)
        self.assertEqual(hs.get("content-type"), "application/vnd.android.package-archive")
        self.assertEqual(hs.get("content-disposition"),
                         'attachment; filename="PhotoSorter-mobile.apk"')
        self.assertEqual(int(hs.get("content-length") or 0), len(apk_bytes))
        self.assertEqual(raw, apk_bytes)
        # HEAD 只回头不回 body
        status, hs, raw = self.request("HEAD", "/api/apk/download")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"")
        self.assertEqual(int(hs.get("content-length") or 0), len(apk_bytes))

    # ------------------------------------------------------------ LAN：info 需鉴权，download 免登 + Host 白名单
    def test_apk_lan_info_requires_auth_and_download_exempt_with_host_whitelist(self):
        apk_bytes = b"PK\x03\x04lan-apk-payload"
        (self.home / server.APK_FILENAME).write_bytes(apk_bytes)
        self._stop_server()
        self.lan = lan_access.LanAccess(
            enabled=True, pin="246810", candidate_ips=["192.168.50.10"],
            loopback_trusted=False)
        self._start_server(lan=self.lan)
        # 未鉴权查 /api/apk/info → 401 auth_required
        status, _hs, raw = self.request("GET", "/api/apk/info")
        self.assertEqual(status, 401, raw)
        self.assertTrue(json.loads(raw.decode("utf-8")).get("auth_required"))
        # PIN 换 token 后已鉴权可查，返回局域网下载 URL
        status, _hs, raw = self.request("POST", "/api/lan/auth", {"pin": "246810"})
        self.assertEqual(status, 200, raw)
        token = json.loads(raw.decode("utf-8"))["token"]
        status, _hs, info = self.jget(
            "/api/apk/info", headers={"Authorization": "Bearer " + token})
        self.assertEqual(status, 200, info)
        self.assertTrue(info["available"])
        self.assertEqual(
            info["lan_download_urls"],
            ["http://192.168.50.10:%d/api/apk/download" % self.port])
        # /api/apk/download 已加入 LAN_EXEMPT_API：不带 token 也能下
        status, _hs, raw = self.request("GET", "/api/apk/download")
        self.assertEqual(status, 200, raw[:100])
        self.assertEqual(raw, apk_bytes)
        # 局域网同网段 Host 白名单（候选 IP）可访问
        status, _hs, raw = self.request(
            "GET", "/api/apk/download",
            headers={"Host": "192.168.50.10:%d" % self.port})
        self.assertEqual(status, 200, raw[:100])
        self.assertEqual(raw, apk_bytes)
        # Host 不在白名单 → 403（防 DNS 重绑定 / 任意 Host 探测）
        status, _hs, raw = self.request(
            "GET", "/api/apk/download",
            headers={"Host": "evil.example:%d" % self.port})
        self.assertEqual(status, 403, raw[:200])

    # ------------------------------------------------------------ /api/apk/fetch
    def test_apk_fetch_loopback_pk_validation_and_atomic_replace(self):
        apk_bytes = b"PK\x03\x04" + b"mock-github-release-apk" * 32
        opener = FakeOpener([FakeResponse(apk_bytes)])
        with mock.patch.object(server, "_apk_download_opener", return_value=opener):
            status, _hs, raw = self.request(
                "POST", "/api/apk/fetch", {},
                headers={"X-PhotoSorter": "1"})
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["size"], len(apk_bytes))
        self.assertEqual(data["sha256"], sha256_bytes(apk_bytes))
        self.assertEqual(data["url"], "/api/apk/download")
        saved = self.home / server.APK_FILENAME
        self.assertTrue(saved.is_file())
        self.assertEqual(saved.read_bytes(), apk_bytes)
        self.assertEqual(opener.urls, [server.APK_RELEASE_DOWNLOAD_URL])
        leftovers = [p.name for p in self.home.iterdir() if p.name.endswith(".download")]
        self.assertEqual(leftovers, [])
        # 落盘后 /api/apk/info、/api/apk/download 立即可用
        status, _hs, info = self.jget("/api/apk/info")
        self.assertEqual(status, 200, info)
        self.assertTrue(info["available"])
        self.assertEqual(info["sha256"], sha256_bytes(apk_bytes))
        status, _hs, raw = self.request("GET", "/api/apk/download")
        self.assertEqual(status, 200)
        self.assertEqual(raw, apk_bytes)
        # 缺 X-PhotoSorter / 跨站 Origin 一律 403
        status, _hs, raw = self.request("POST", "/api/apk/fetch", {})
        self.assertEqual(status, 403, raw[:200])
        status, _hs, raw = self.request(
            "POST", "/api/apk/fetch", {},
            headers={"X-PhotoSorter": "1", "Origin": "http://evil.example"})
        self.assertEqual(status, 403, raw[:200])
        # 同源 Origin + X-PhotoSorter 正常（用新 payload 覆盖）
        apk2 = b"PK\x03\x04second-release" * 8
        opener2 = FakeOpener([FakeResponse(apk2)])
        with mock.patch.object(server, "_apk_download_opener", return_value=opener2):
            status, _hs, raw = self.request(
                "POST", "/api/apk/fetch", {},
                headers={"X-PhotoSorter": "1",
                         "Origin": "http://127.0.0.1:%d" % self.port})
        data2 = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 200, data2)
        self.assertEqual(saved.read_bytes(), apk2)

    def test_apk_fetch_non_loopback_403(self):
        with mock.patch.object(server.lan_access, "is_loopback_ip", return_value=False), \
                mock.patch.object(server, "fetch_mobile_apk") as fetched:
            status, _hs, raw = self.request(
                "POST", "/api/apk/fetch", {},
                headers={"X-PhotoSorter": "1"})
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 403, data)
        self.assertFalse(data["ok"])
        self.assertIn("仅限本机", data["error"])
        fetched.assert_not_called()
        self.assertFalse((self.home / server.APK_FILENAME).exists())

    def test_apk_fetch_rejects_bad_pk_and_cleans_temp(self):
        opener = FakeOpener([FakeResponse(b"<html>not an apk</html>")])
        with mock.patch.object(server, "_apk_download_opener", return_value=opener):
            status, _hs, raw = self.request(
                "POST", "/api/apk/fetch", {},
                headers={"X-PhotoSorter": "1"})
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 502, data)
        self.assertIn("PK", data["error"])
        self.assertFalse((self.home / server.APK_FILENAME).exists())
        leftovers = [p.name for p in self.home.iterdir() if p.name.endswith(".download")]
        self.assertEqual(leftovers, [])

    def test_fetch_mobile_apk_redirect_rules_and_size_limit(self):
        # 内网 / link-local / localhost / 非 https 跳转全部拒绝
        bad_targets = [
            "http://127.0.0.1:%d/x.apk",
            "https://127.0.0.1/x.apk",
            "https://192.168.1.5/x.apk",
            "https://10.0.0.8/x.apk",
            "https://169.254.169.254/latest/meta-data",
            "https://[::1]/x.apk",
            "https://[fe80::1]/x.apk",
            "https://localhost/x.apk",
            "https://printer.local/x.apk",
            "http://github.com/kesvin1/photo-sorter/releases/x.apk",
        ]
        for target in bad_targets:
            err = urllib.error.HTTPError(
                server.APK_RELEASE_DOWNLOAD_URL, 302, "Found",
                {"Location": target}, None)
            opener = FakeOpener([err])
            with self.assertRaises(server.ApkFetchError, msg=target) as ctx:
                server.fetch_mobile_apk(self.home, opener=opener)
            self.assertEqual(ctx.exception.status, 502, target)
            self.assertFalse((self.home / server.APK_FILENAME).exists(), target)
            self.assertEqual(opener.urls, [server.APK_RELEASE_DOWNLOAD_URL], target)
        # 公网域名解析到内网 IP 也拒绝
        err = urllib.error.HTTPError(
            server.APK_RELEASE_DOWNLOAD_URL, 302, "Found",
            {"Location": "https://downloads.example.com/x.apk"}, None)
        with self.assertRaises(server.ApkFetchError) as ctx:
            server.fetch_mobile_apk(
                self.home, opener=FakeOpener([err]),
                resolver=lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                                           ("10.1.2.3", 443))])
        self.assertIn("内网", str(ctx.exception))
        # 正常 GitHub Release 跳转（公网 IP）允许跟随并落盘
        apk_bytes = b"PK\x03\x04redirected-apk" * 16
        redirect = urllib.error.HTTPError(
            server.APK_RELEASE_DOWNLOAD_URL, 302, "Found",
            {"Location": "https://objects.githubusercontent.com/release/PhotoSorter-mobile.apk"},
            None)
        opener = FakeOpener([redirect, FakeResponse(apk_bytes)])
        result = server.fetch_mobile_apk(
            self.home, opener=opener,
            resolver=lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                                       ("185.199.108.133", 443))])
        self.assertTrue(result["ok"])
        self.assertEqual(result["sha256"], sha256_bytes(apk_bytes))
        self.assertEqual((self.home / server.APK_FILENAME).read_bytes(), apk_bytes)
        self.assertEqual(opener.urls, [
            server.APK_RELEASE_DOWNLOAD_URL,
            "https://objects.githubusercontent.com/release/PhotoSorter-mobile.apk",
        ])
        # 大小上限：超限立即丢弃，不留文件
        (self.home / server.APK_FILENAME).unlink()
        big = b"PK\x03\x04" + b"x" * 128
        with self.assertRaises(server.ApkFetchError) as ctx:
            server.fetch_mobile_apk(
                self.home, opener=FakeOpener([FakeResponse(big)]), max_bytes=32)
        self.assertEqual(ctx.exception.status, 413)
        self.assertFalse((self.home / server.APK_FILENAME).exists())
        leftovers = [p.name for p in self.home.iterdir() if p.name.endswith(".download")]
        self.assertEqual(leftovers, [])
        # 空响应体也拒绝
        with self.assertRaises(server.ApkFetchError):
            server.fetch_mobile_apk(
                self.home, opener=FakeOpener([FakeResponse(b"")]))
        self.assertFalse((self.home / server.APK_FILENAME).exists())

    # ------------------------------------------------------------ tmp-backup 异常零残留
    def test_tmp_backup_multipart_failure_leaves_zero_residue(self):
        body, boundary, _png = make_two_part_multipart()
        status, _hs, raw = self.request(
            "POST", "/api/backup/upload", body,
            headers={"X-PhotoSorter": "1",
                     "Content-Type": "multipart/form-data; boundary=%s" % boundary})
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 400, data)
        self.assertIn("multipart", data["error"])
        tmp_dir = self.home / "tmp-backup"
        leftovers = [p.name for p in tmp_dir.iterdir()] if tmp_dir.is_dir() else []
        self.assertEqual(leftovers, [])
        # 第二个文件段导致「一次只能上传一个文件」：第一段已落盘也必须删掉
        body2, boundary2 = make_two_file_multipart()
        status, _hs, raw = self.request(
            "POST", "/api/backup/upload", body2,
            headers={"X-PhotoSorter": "1",
                     "Content-Type": "multipart/form-data; boundary=%s" % boundary2})
        data2 = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 400, data2)
        self.assertIn("一次只能上传一个文件", data2["error"])
        leftovers = [p.name for p in tmp_dir.iterdir()] if tmp_dir.is_dir() else []
        self.assertEqual(leftovers, [])

    def test_startup_cleanup_removes_stale_tmp_backup_residue(self):
        tmp_dir = self.home / "tmp-backup"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        stale1 = tmp_dir / "stale-upload.part"
        stale1.write_bytes(b"half-written")
        stale2 = tmp_dir / ".keep-residue.bin"
        stale2.write_bytes(b"old")
        nested = tmp_dir / "old-subdir"
        nested.mkdir()
        (nested / "x.part").write_bytes(b"x")
        httpd2 = server.make_server(self.state, port=0)
        try:
            self.assertEqual(
                [p.name for p in tmp_dir.iterdir()], [],
                "服务启动时必须清空 tmp-backup 遗留残留")
        finally:
            httpd2.server_close()

    # ------------------------------------------------------------ 坏图 400 脱敏
    def test_bad_image_400_does_not_leak_absolute_path(self):
        broken = b"\x89PNG\r\n\x1a\nbroken-not-an-image"
        status, _hs, raw = self.request(
            "POST", "/api/backup/upload", broken,
            headers={"X-PhotoSorter": "1", "X-PS-Filename": "broken.png",
                     "Content-Type": "application/octet-stream"})
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 400, data)
        self.assertFalse(data["ok"])
        err = data["error"]
        self.assertIn("图片损坏或无法解码", err)
        self.assertNotIn(str(self.home), err)
        self.assertNotIn(str(self.tmp), err)
        self.assertNotIn("C:\\", err)
        self.assertNotIn("tmp-backup", err)
        tmp_dir = self.home / "tmp-backup"
        leftovers = [p.name for p in tmp_dir.iterdir()] if tmp_dir.is_dir() else []
        self.assertEqual(leftovers, [])
        # 投喂上传坏图同样 400 且不含临时文件绝对路径
        status, _hs, raw = self.request(
            "POST", "/api/feed/upload?name=broken2.png", broken,
            headers={"X-PhotoSorter": "1",
                     "Content-Type": "application/octet-stream"})
        data2 = json.loads(raw.decode("utf-8"))
        self.assertEqual(status, 400, data2)
        self.assertIn("图片损坏或无法解码", data2["error"])
        self.assertNotIn(str(self.home), data2["error"])
        self.assertNotIn("C:\\", data2["error"])
        self.assertNotIn("tmp-feed", data2["error"])


if __name__ == "__main__":
    unittest.main()
