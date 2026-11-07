# Build on Windows: uv run pyinstaller --noconfirm svior.spec
from pathlib import Path

root = Path(SPECPATH)
a = Analysis(
    [str(root / 'main.py')],
    pathex=[str(root)],
    binaries=[],
    datas=[(str(root / 'assets' / 'image' / 'background.png'), 'assets/image')],
    hiddenimports=['svior.desktop', 'svior.runtime', 'svior.orchestration', 'svior.channels',
                   'svior.memory', 'svior.governance', 'websockets.asyncio.client'],
    hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=['PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets', 'tkinter', 'pytest'],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name='svior',
          debug=False, bootloader_ignore_signals=False, strip=False,
          upx=False, console=False, disable_windowed_traceback=False)
