# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir spec for PhotoSorter (Windows green build).

Build:  pyinstaller --noconfirm --clean photo_sorter.spec
Output: dist/PhotoSorter/PhotoSorter.exe (+ _internal/ with web/ and dependencies)
"""
from pathlib import Path

ROOT = Path(SPECPATH)
APP_NAME = "PhotoSorter"

a = Analysis(
    [str(ROOT / "client_app.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "web"), "web"),
    ],
    hiddenimports=[
        "server",
        "paths",
        "runtime",
        "config",
        "library",
        # Pillow (image thumbnails / feed validation)
        "PIL",
        "PIL.Image",
        "PIL.ImageOps",
        # tkinter folder picker
        "tkinter",
        "tkinter.filedialog",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["playwright"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)
