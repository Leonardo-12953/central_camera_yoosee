# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

import os

project_dir = Path(SPECPATH)
icon_file = project_dir / "static" / "favicon.ico"

# Templates e assets ficam dentro de _internal (onedir). O runtime não extrai
# nada para %TEMP%, então não sobram pastas _MEI após fechar o programa.
datas = [
    (str(project_dir / "templates"), "templates"),
    (str(project_dir / "static"), "static"),
]

# O Live Viewer faz parte do mesmo pacote. Segredos, config real, streams e
# logs são criados no computador de destino e nunca entram no executável.
viewer_dir = project_dir / "live_viewer"
if viewer_dir.is_dir():
    for path in viewer_dir.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(viewer_dir)
        if relative.parts[0] in {"streams", "logs", "__pycache__", "models", "events"}:
            continue
        if path.name in {"secrets.json", "config.json"}:
            continue
        datas.append((str(path), str(Path("live_viewer") / relative.parent)))

# FFmpeg local opcional: coloque ffmpeg.exe em bin/ antes de compilar para
# distribuir sem depender de instalação no computador de destino.
binaries = []
for folder in ("bin", "vendor/ffmpeg", "ffmpeg"):
    ffmpeg_exe = project_dir / folder / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if ffmpeg_exe.is_file():
        binaries.append((str(ffmpeg_exe), folder))
        break

hiddenimports = collect_submodules("waitress")

# IA/detecção (opencv + numpy + onnxruntime): inclui quando disponível no
# ambiente de build; se ausente, o executável sobe sem detecção (fallback seguro).
for _pkg in ("cv2", "numpy", "onnxruntime"):
    try:
        __import__(_pkg)
    except Exception:
        continue
    try:
        hiddenimports += collect_submodules(_pkg)
    except Exception:
        hiddenimports.append(_pkg)

# yt-dlp e OBRIGATORIO no pacote (cameras publicas/YouTube). Usa collect_all
# para levar submodulos, datas e binarios (extractors dinamicos). Falha o build
# se nao estiver instalado: nunca gerar pacote silenciosamente quebrado.
try:
    _yt_datas, _yt_binaries, _yt_hidden = collect_all("yt_dlp")
except Exception as exc:
    raise SystemExit(
        "ERRO: yt-dlp nao encontrado no ambiente de build. "
        "Instale as dependencias (pip install -r requirements-build.txt) "
        f"antes de compilar. Detalhe: {exc}"
    ) from exc
datas += _yt_datas
binaries += _yt_binaries
hiddenimports += _yt_hidden


a = Analysis(
    [str(project_dir / "app.py")],
    pathex=[str(project_dir)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CentralCameras",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(icon_file) if icon_file.is_file() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CentralCameras",
)
