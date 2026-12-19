# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

audio_data = collect_data_files('librosa') + collect_data_files('pooch')
audio_metadata = sum((copy_metadata(name) for name in ('librosa', 'numpy', 'numba', 'scipy', 'soundfile')), [])
a = Analysis(
    ['run_server.py'], pathex=['src'],
    datas=[('src/mixx_dj_mcp', 'mixx_dj_mcp')] + audio_data + audio_metadata,
    hiddenimports=['uvicorn.logging','uvicorn.loops','uvicorn.loops.asyncio','uvicorn.protocols','uvicorn.protocols.http','uvicorn.protocols.http.httptools_impl','uvicorn.protocols.http.h11_impl','uvicorn.lifespan','uvicorn.lifespan.on'] + collect_submodules('librosa'),
    excludes=['tkinter','setuptools','pip','wheel','test','tests','_distutils_hack','torch','torchaudio','torchvision','transformers','demucs','essentia'],
    noarchive=True,
)
_keep_dist = ['fastmcp-', 'mcp-', 'prefab_ui-', 'opentelemetry-', 'email_validator-', 'librosa-', 'numpy-', 'numba-', 'scipy-', 'soundfile-']
_saved = [e for e in a.datas if isinstance(e, tuple) and any(k in str(e[0]) for k in _keep_dist) and '.dist-info' in str(e[0])]
for _list in [a.datas, a.binaries, a.zipfiles, a.scripts]:
    _list[:] = [e for e in _list if not (isinstance(e, tuple) and '.dist-info' in str(e[0]))]
a.datas.extend(_saved)
SKIP = ['torch','playwright','bitsandbytes','pyarrow','pymupdf','grpc','Cython','google','azure','boto3','botocore','matplotlib','PIL','pandas','onnxruntime']
a.binaries = [b for b in a.binaries if not any(s in b[0].lower() for s in SKIP)]
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.zipfiles, a.datas, name='mixx-dj-mcp-backend', debug=False, strip=False, upx=False, upx_exclude=[], runtime_tmpdir=None, console=True)
