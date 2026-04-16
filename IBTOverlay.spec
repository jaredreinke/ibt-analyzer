# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for IBT Overlay
#
# Build with:
#   pyinstaller IBTOverlay.spec --clean
#
# Output: dist\IBTOverlay.exe
#
# The exe is a single-file bundle — all Python + Qt DLLs are packed inside.
# overlay_config.json is NOT bundled; it is written next to the exe at runtime.

block_cipher = None

a = Analysis(
    ["overlay_qt.py"],
    pathex=["."],
    binaries=[],
    datas=[],
    hiddenimports=[
        # iRacing SDK
        "pyirsdk",
        # pyqtgraph items used at runtime (not always auto-detected)
        "pyqtgraph",
        "pyqtgraph.graphicsItems.PlotCurveItem",
        "pyqtgraph.graphicsItems.ScatterPlotItem",
        # Core dependencies
        "numpy",
        "PyQt5",
        "PyQt5.QtCore",
        "PyQt5.QtGui",
        "PyQt5.QtWidgets",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Strip unused packages to keep the exe smaller
        "tkinter",
        "matplotlib",
        "scipy",
        "IPython",
        "pandas",
        "PIL",
        "fastapi",
        "uvicorn",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="IBTOverlay",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,            # compress the bundle if UPX is available
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,       # no terminal window — GUI only
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    # icon="icon.ico",   # uncomment and set path to add a custom icon
)
