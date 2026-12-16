# -*- coding: utf-8 -*-
r"""干净 git archive 导出 + 隐私合规验证：只靠仓库里被跟踪的文件，能不能跑起来且不泄露隐私。

步骤：
  1. `git archive HEAD` 导出 zip → 临时目录解压；
  2. 断言没有运行期产物 / 构建产物混进仓库，且文档与脚本符合公开发布白名单
     （仅允许 README.md / README_EN.md / NOTICE.md / docs/udp_tunnel_protocol.md 这些 Markdown 文档，
      仅允许 android/build_apk.ps1、run.bat、launch.vbs 脚本）；
  3. 隐私扫描：对导出包里的全部文本文件应用**通用敏感规则**（个人用户目录、私钥头、
     常见云厂商 AccessKey / GitHub / Slack / API token、硬编码 Bearer 长令牌等）；
     另可通过环境变量 `PHOTO_SORTER_PRIVATE_PATTERNS_FILE` 加载**本机临时**私有敏感词规则
     （JSON 字符串数组或逐行正则，支持 # 注释）做更严格的本地核验——该文件绝不入库；
  4. 在导出目录里跑全量 unittest（discover，不依赖仓库外文件）；
  5. 在导出目录里真起 server.py，问 /api/health、/api/state 与首页，再正常终止；
  6. 断言导出目录里没有生成 data/、logs/、config.json 等运行期产物。

用法：python tests\verify_clean_export.py
环境变量：
  PHOTO_SORTER_PRIVATE_PATTERNS_FILE  可选；仅本机验证时指向临时私有规则文件（不要提交到仓库）。
退出码：0 = 通过；1 = 失败。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable

PRIVATE_PATTERNS_ENV = "PHOTO_SORTER_PRIVATE_PATTERNS_FILE"

# --------------------------------------------------------------------------- 公开文档/脚本白名单
ALLOWED_DOC_FILES = frozenset({
    "README.md", "README_EN.md", "NOTICE.md", "docs/udp_tunnel_protocol.md",
})
ALLOWED_PS1_FILES = frozenset({"android/build_apk.ps1"})
ALLOWED_BAT_FILES = frozenset({"run.bat"})
ALLOWED_VBS_FILES = frozenset({"launch.vbs"})

# --------------------------------------------------------------------------- 通用敏感规则（不含任何真实私人字面量）
# 用户目录规则排除常见占位用户名（如测试夹具里的 C:\Users\x\... / /home/user/...），
# 真实个人用户名路径仍会被命中；更具体的私有敏感词可通过本机临时规则文件补充。
_PLACEHOLDER_USERS = r"(?:x|user|username|test|demo|example|yourname|your-name|you|me|%username%|~)"
GENERIC_PRIVATE_PATTERNS = [
    ("Windows 用户目录", re.compile(
        r"[A-Za-z]:[\\/]Users[\\/](?!" + _PLACEHOLDER_USERS + r"(?:[\\/]|$))[^\\/\s\"'<>]+",
        re.IGNORECASE)),
    ("Unix 用户目录", re.compile(
        r"/(?:home|Users)/(?!" + _PLACEHOLDER_USERS + r"(?:/|$))[^/\s\"'<>]+",
        re.IGNORECASE)),
    ("私钥文件头", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    ("云厂商 AccessKey", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub Token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("API Secret Key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("硬编码 Bearer Token", re.compile(
        r"Authorization\s*[:=]\s*['\"]?Bearer\s+[A-Za-z0-9._-]{24,}", re.IGNORECASE)),
]

TEXT_SUFFIXES = {
    ".py", ".js", ".html", ".css", ".java", ".md", ".ps1", ".yml", ".yaml",
    ".bat", ".cmd", ".vbs", ".json", ".txt", ".gradle", ".properties", ".xml",
    ".gitignore", ".spec", ".psd1", ".sh", ".toml", ".cfg", ".ini",
}


def free_port():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def wait_health(port, timeout=25):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=1.5) as r:
                data = json.loads(r.read().decode("utf-8"))
                if data.get("ok"):
                    return data
        except Exception as e:                                  # noqa: BLE001
            last = "%s: %s" % (type(e).__name__, e)
        time.sleep(0.25)
    raise RuntimeError("健康检查超时：%s" % last)


def load_private_patterns():
    """加载通用规则 + 可选本机临时私有规则文件（环境变量；文件不进仓库）。"""
    patterns = list(GENERIC_PRIVATE_PATTERNS)
    raw_path = str(os.environ.get(PRIVATE_PATTERNS_ENV) or "").strip()
    if not raw_path:
        return patterns
    path = Path(raw_path)
    if not path.is_file():
        raise RuntimeError("%s 指向的文件不存在：%s" % (PRIVATE_PATTERNS_ENV, raw_path))
    text = path.read_text(encoding="utf-8")
    entries = None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            entries = [str(item) for item in parsed if str(item).strip()]
    except json.JSONDecodeError:
        entries = None
    if entries is None:
        entries = [line.strip() for line in text.splitlines()
                   if line.strip() and not line.strip().startswith("#")]
    for idx, raw in enumerate(entries, 1):
        try:
            compiled = re.compile(raw)
        except re.error as exc:
            raise RuntimeError("本地私有规则 #%d 不是合法正则：%s" % (idx, exc))
        patterns.append(("本地私有规则 #%d" % idx, compiled))
    return patterns


def scan_private(export: Path, names: list[str], patterns=None):
    """对导出包全部文本文件做隐私扫描，返回 {规则类别: [命中位置...]}。"""
    active_patterns = list(patterns) if patterns is not None else load_private_patterns()
    hits: dict[str, list[str]] = {}
    for name in names:
        if name.endswith("/"):
            continue
        base = name.rsplit("/", 1)[-1]
        path = export / name
        suffix = os.path.splitext(name)[1].lower()
        if suffix not in TEXT_SUFFIXES and base not in (".gitignore", "run.bat"):
            continue
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for label, pattern in active_patterns:
                if pattern.search(line):
                    snippet = line.strip()[:90]
                    hits.setdefault(label, []).append("%s:%d %s" % (name, lineno, snippet))
    return hits


def _run(tmp: Path) -> int:
    zip_path = tmp / "src.zip"
    export = tmp / "export"
    home = tmp / "home"
    lib = tmp / "lib"
    lib.mkdir()
    (lib / "sample.jpg").write_bytes(b"\xff\xd8\xff\xe0demo")

    print("[1] git archive HEAD")
    r = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=zip",
                        "-o", str(zip_path), "HEAD"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print("  FAIL git archive：%s" % (r.stderr or r.stdout))
        return 1
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        z.extractall(export)
    print("  ok  导出 %d 个文件，%.1f KB" % (len(names), zip_path.stat().st_size / 1024))

    print("[2] 仓库里没有运行期产物 / 构建产物，且文档与脚本在白名单内")
    banned_prefixes = ("data/", "logs/", "__pycache__/", "tools/",
                       "android/.gradle/", "android/app/build/", "android/build/",
                       "android/dist/", "android/app/src/main/assets/")
    bad = []
    for n in names:
        if n.endswith("/"):
            continue
        if n.startswith(banned_prefixes) \
                or n.endswith(("config.json", "index.json", ".apk", ".keystore",
                               ".pyc", ".pyo", ".class", ".log",
                               "mobile_identity.json", "backup_ledger.db")) \
                or ".photo-sorter-trash" in n \
                or "__pycache__" in n:
            bad.append(n)
            continue
        if n.endswith(".md") and n not in ALLOWED_DOC_FILES:
            bad.append(n)
            continue
        if n.startswith("docs/") and n not in ALLOWED_DOC_FILES:
            bad.append(n)
            continue
        if n.endswith(".ps1") and n not in ALLOWED_PS1_FILES:
            bad.append(n)
            continue
        if n.endswith(".vbs") and n not in ALLOWED_VBS_FILES:
            bad.append(n)
            continue
        if n.endswith((".bat", ".cmd", ".psd1")) and n not in ALLOWED_BAT_FILES:
            bad.append(n)
            continue
    print("  %s 运行期产物/非白名单文档脚本检查（命中：%s）" % ("ok " if not bad else "FAIL", bad[:8]))
    if bad:
        return 1
    for must in ("client_app.py", "server.py", "lan_access.py", "bridge_server.py",
                 "p2p_host.py", "udp_tunnel.py", "public_beacon.py", "thumb_warmer.py",
                 "autostart.py", "tray.py", "library.py", "config.py", "paths.py", "runtime.py",
                 "web/index.html", "web/app.js", "web/style.css",
                 "web/mobile.css", "web/mobile.js", "web/connect.html",
                 "web/p2p_client.js", "web/sponsor_qr.png",
                 "web/webrtc_host.html", "web/webrtc_host.js",
                 "tests/test_library.py", "tests/test_server.py", "tests/test_client.py",
                 "tests/test_mobile_bridge.py", "tests/test_p2p_bridge.py",
                 "tests/test_udp_tunnel.py", "tests/test_android_java.py",
                 "tests/test_mobile_native_tunnel.py", "tests/test_thumb_warmer.py",
                 "tests/test_backup.py", "tests/test_config.py", "tests/test_item115.py",
                 "tests/test_apk_push.py", "tests/verify_clean_export.py",
                 "tests/ui_smoke.py",
                 "tests/fixtures/sample.webm", "README.md", "README_EN.md",
                 "LICENSE", "NOTICE.md", "requirements.txt", "photo_sorter.spec",
                 "run.bat", "launch.vbs", ".github/workflows/release.yml",
                 "docs/udp_tunnel_protocol.md",
                 "android/settings.gradle", "android/build.gradle", "android/gradle.properties",
                 "android/app/build.gradle", "android/build_apk.ps1",
                 "android/app/src/main/AndroidManifest.xml",
                 "android/app/src/main/mobile-entry.html",
                 "android/app/src/main/res/drawable/ic_launcher.xml",
                 "android/app/src/main/res/values/strings.xml",
                 "android/app/src/main/res/values/themes.xml",
                 "android/app/src/main/res/values-night/themes.xml",
                 "android/app/src/main/java/com/photosorter/mobile/MainActivity.java",
                 "android/app/src/main/java/com/photosorter/mobile/DownloadBridge.java",
                 "android/app/src/main/java/com/photosorter/mobile/LocalTunnelProxy.java",
                 "android/app/src/main/java/com/photosorter/mobile/MediaBackupBridge.java",
                 "android/app/src/main/java/com/photosorter/mobile/BeaconBridge.java",
                 "android/app/src/main/java/com/photosorter/mobile/MiniJson.java",
                 "android/app/src/main/java/com/photosorter/mobile/NativeUdpTunnel.java",
                 "android/app/src/main/java/com/photosorter/mobile/QrDecoder.java",
                 "android/app/src/main/java/com/photosorter/mobile/ScanQrActivity.java",
                 "android/app/src/main/java/com/photosorter/mobile/TunnelCrypto.java",
                 "android/tools/QrDecoderSelfTest.java",
                 "android/tools/TunnelCryptoSelfTest.java",
                 "android/tools/TunnelIntegrationSelfTest.java"):
        if must not in names:
            print("  FAIL 导出里缺 %s" % must)
            return 1
    print("  ok  关键文件齐全（PC + Android + 开源文档/CI）")

    print("[3] 隐私扫描（全部文本文件：通用敏感规则 + 可选本机临时私有规则）")
    patterns = load_private_patterns()
    extra = len(patterns) - len(GENERIC_PRIVATE_PATTERNS)
    if extra > 0:
        print("  info 已从环境变量 %s 加载 %d 条本机私有规则（仅本次生效，不入库）"
              % (PRIVATE_PATTERNS_ENV, extra))
    hits = scan_private(export, names, patterns)
    for label, _pat in patterns:
        items = hits.get(label) or []
        print("  %s %s（命中 %d）%s" % ("ok " if not items else "FAIL", label, len(items),
                                       ("：" + "；".join(items[:3])) if items else ""))
    if hits:
        return 1

    print("[4] 导出目录里跑全量 unittest")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run([PY, "-m", "unittest", "discover", "-s", "tests"],
                       cwd=str(export), env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=900)
    tail = (r.stderr or r.stdout).strip().splitlines()[-3:]
    print("  %s unittest（%s）" % ("ok " if r.returncode == 0 else "FAIL", " / ".join(tail)))
    if r.returncode != 0:
        print(r.stderr[-2500:])
        return 1

    print("[5] 导出目录里真起服务")
    port = free_port()
    proc = subprocess.Popen([PY, "server.py", "--port", str(port), "--app-home", str(home),
                             "--library", str(lib), "--no-open"],
                            cwd=str(export), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                            errors="replace")
    try:
        data = wait_health(port)
        print("  ok  /api/health：%s" % data.get("service"))
        with urllib.request.urlopen("http://127.0.0.1:%d/api/state" % port, timeout=5) as resp:
            state = json.loads(resp.read().decode("utf-8"))
        print("  ok  /api/state：%d 张照片，und=%d" %
              (state["counts"]["total"], state["counts"]["unclassified"]))
        if state["counts"]["total"] != 1:
            print("  FAIL 图库张数不对")
            return 1
        with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=5) as resp:
            html = resp.read().decode("utf-8")
        print("  ok  首页 %d 字节" % len(html))
        if "照片筛选器" not in html:
            print("  FAIL 首页内容不对")
            return 1
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
    print("  ok  服务已按测试要求终止（exit=%s）" % proc.returncode)

    print("[6] 导出目录没被运行期数据污染")
    leftovers = [p for p in ("data", "logs", "config.json", "mobile_identity.json",
                             "backup_ledger.db") if (export / p).exists()]
    print("  %s 无运行期产物（命中：%s）" % ("ok " if not leftovers else "FAIL",
                                         leftovers))
    if leftovers:
        return 1
    if not (home / "config.json").exists():
        print("  FAIL app-home 里没有生成 config.json")
        return 1
    print("  ok  配置写在 app-home：%s" % (home / "config.json"))

    print("\n结果：干净 git archive 导出可独立运行，隐私扫描 0 命中，全部通过")
    return 0


def main() -> int:
    """创建临时目录并保证无论成功/失败/异常都清掉。"""
    tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-export-"))
    try:
        return _run(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:                                           # noqa: BLE001
        import traceback
        traceback.print_exc()
        raise SystemExit(1)
