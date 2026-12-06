import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ICON = ROOT / "assets" / "texture" / "georg.ico"

# Тяжёлые стандартные модули, которые игре не нужны (уменьшают вес .exe)
EXCLUDE = [
    "tkinter", "_tkinter", "unittest", "pydoc", "doctest",
    "lib2to3", "distutils", "setuptools", "pip", "wheel",
    "xmlrpc", "ftplib", "imaplib", "poplib", "smtplib", "telnetlib",
    "turtle", "turtledemo", "idlelib", "ensurepip", "venv",
    "PyQt6.QtWebEngineCore", "PyQt6.QtWebEngineWidgets", "PyQt6.QtQuick",
    "PyQt6.QtQml", "PyQt6.Qt3DCore", "PyQt6.QtSql", "PyQt6.QtPdf",
]

# 1. Автоматически достаем версию из GeorgDesktop.py
code = (ROOT / "GeorgDesktop.py").read_text(encoding="utf-8")
found = re.search(r'APP_VERSION\s*=\s*["\']([^"\']+)["\']', code)
if not found:
    print("ОШИБКА: Не удалось найти APP_VERSION в GeorgDesktop.py")
    sys.exit(1)

ver = sys.argv[1] if len(sys.argv) > 1 else found.group(1)
if ver != found.group(1):
    print(f"APP_VERSION в GeorgDesktop.py = {found.group(1)}, а ты собираешь {ver}. Поправь версию.")
    sys.exit(1)

print(f"=== Сборка релиза GeorgDesktop {ver} ===")

# 2. Установка зависимостей и генерация иконки
subprocess.run(
    [sys.executable, "-m", "pip", "install", "pyinstaller", "pillow", "pypresence", "urllib3"],
    check=True,
)
if (ROOT / "make_icon.py").is_file():
    subprocess.run([sys.executable, "make_icon.py"], cwd=ROOT, check=True)

# 3. Сборка EXE через PyInstaller
cmd = [
    sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed",
    "--name", "GeorgDesktop",
    "--paths", str(ROOT / "assets" / "code"),
    "--hidden-import", "speech_recognition",
    "--hidden-import", "pypresence",
    "--hidden-import", "ai_chat",
    "--hidden-import", "urllib3",
]
if ICON.is_file():
    cmd += ["--icon", str(ICON)]
else:
    print("Иконки нет (assets/texture/georg.ico) — собираю без неё.")

cmd += [f"--exclude-module={m}" for m in EXCLUDE]
cmd.append("GeorgDesktop.py")

if subprocess.run(cmd, cwd=ROOT).returncode != 0:
    print("ОШИБКА: Сборка PyInstaller не удалась.")
    sys.exit(1)

# 4. Подготовка папки release_tmp и упаковка в ZIP
release_tmp = ROOT / "release_tmp"
if release_tmp.exists():
    shutil.rmtree(release_tmp)

assets_dst = release_tmp / "assets"
assets_dst.mkdir(parents=True)

shutil.copy2(ROOT / "dist" / "GeorgDesktop.exe", release_tmp / "GeorgDesktop.exe")

for folder in ["code", "icons", "texture", "text", "patchnotes", "sounds"]:
    src = ROOT / "assets" / folder
    if src.exists():
        shutil.copytree(src, assets_dst / folder)

zip_path = ROOT / f"GeorgDesktop-{ver}"
shutil.make_archive(str(zip_path), "zip", release_tmp)
shutil.rmtree(release_tmp)

print(f"\nГотово: {zip_path.name}.zip (загрузи его в GitHub Release с тегом v{ver})")
