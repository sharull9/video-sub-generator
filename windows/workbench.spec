import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

root = Path(SPECPATH).parent
whisper = Path(os.environ["SUBTITLE_BUILD_WHISPER_DIR"])
ffmpeg = Path(os.environ["SUBTITLE_BUILD_FFMPEG_DIR"])
notices = Path(os.environ["SUBTITLE_BUILD_NOTICES"])
binaries = []
datas = [(str(root / "web"), "web"), (str(root / "brand"), "brand")]
datas.extend([(str(notices), "licenses"), (str(root / "README.md"), ".")])
hidden = []
for package in ("rapidocr", "onnxruntime", "ctranslate2", "sentencepiece"):
    package_data, package_binaries, package_modules = collect_all(package)
    datas.extend(package_data)
    binaries.extend(package_binaries)
    hidden.extend(package_modules)

for engine in whisper.glob("*"):
    if engine.suffix.lower() == ".dll" or engine.name == "whisper-cli.exe":
        datas.append((str(engine), ".runtime/whisper"))
for engine in ffmpeg.glob("*.dll"):
    datas.append((str(engine), ".runtime/ffmpeg"))
for name in ("ffmpeg.exe", "ffprobe.exe"):
    datas.append((str(ffmpeg / name), ".runtime/ffmpeg"))

a = Analysis(
    [str(root / "windows" / "entry.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    hookspath=[str(root / 'windows' / 'hooks')],
    excludes=["IPython", "matplotlib", "pandas", "torch", "scipy"],
)
pyz = PYZ(a.pure)
app = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name="Subtitle Workbench", icon=str(root / "brand" / "app.ico"),
    console=False, upx=False, disable_windowed_traceback=False,
)
worker = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name="SubtitleWorkbenchWorker",
    console=True, upx=False,
)
bundle = COLLECT(app, worker, a.binaries, a.datas, name="Subtitle Workbench", upx=False)
