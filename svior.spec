# Build on Windows: uv run pyinstaller --noconfirm svior.spec
from pathlib import Path
import sys
import sysconfig

from PyInstaller.utils.hooks import copy_metadata

root = Path(SPECPATH)
# Pin CPython's own OpenSSL DLLs: a polluted PATH (e.g. Git's mingw64 during a
# Git-Bash build) otherwise shadows them and _ssl.pyd fails to load frozen.
_dlls = Path(sysconfig.get_config_var('DLLs_dir') or (Path(sys.base_prefix) / 'DLLs'))
_ssl_dlls = [(str(p), '.') for pattern in ('libcrypto-*.dll', 'libssl-*.dll')
             for p in sorted(_dlls.glob(pattern))]
# Diagnose and the framework's version/profile discovery use distribution metadata.
# Keep this explicit: recursive collection would include unused provider extras.
datas = [(str(root / 'assets' / 'image' / 'background.png'), 'assets/image'),
         (str(root / 'svior' / 'web' / 'static'), 'svior/web/static')]
for distribution in (
    'deepagents', 'langchain', 'langchain-core', 'langchain-openai',
    'langgraph', 'langgraph-checkpoint', 'langgraph-checkpoint-sqlite',
    'langgraph-prebuilt', 'langgraph-sdk', 'langsmith', 'urllib3',
):
    datas += copy_metadata(distribution)

a = Analysis(
    [str(root / 'main.py')],
    pathex=[str(root)],
    binaries=_ssl_dlls,
    datas=datas,
    hiddenimports=['svior.web', 'websockets.asyncio.client',
                   # tiktoken discovers this namespace plugin with pkgutil/importlib.
                   'tiktoken_ext.openai_public', 'langgraph.checkpoint.sqlite.aio',
                   # uvicorn resolves loop/protocol/lifespan implementations by name.
                   'uvicorn.loops.auto', 'uvicorn.loops.asyncio',
                   'uvicorn.protocols.http.auto', 'uvicorn.protocols.http.h11_impl',
                   'uvicorn.protocols.websockets.auto', 'uvicorn.protocols.websockets.websockets_impl',
                   'uvicorn.lifespan.on', 'anyio._backends._asyncio'],
    hookspath=[], hooksconfig={}, runtime_hooks=[],
    # The hosted-model runtime does not use local ML stacks or data-science extras.
    excludes=['tkinter', 'pytest', 'torch', 'tensorflow', 'transformers',
              'sentence_transformers', 'numpy', 'pandas', 'scipy', 'sklearn',
              'matplotlib'],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name='svior',
          debug=False, bootloader_ignore_signals=False, strip=False,
          upx=False, console=False, disable_windowed_traceback=False)
