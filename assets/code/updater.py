"""Автообновление GeorgDesktop через GitHub Releases.

Как это работает:
  1. При каждом запуске Георг ОДИН раз тихо спрашивает GitHub: «есть версия новее?».
     Нет — молчит. Есть — говорит «Найдена обнова X.Y — перезапусти Георга!» и сам ставит её в очередь
     (скачивает zip релиза в папку update/).
  2. Галочка «Обновление Георга» в меню (Система и сеть): стоит — обновление в очереди, снял — очередь отменена
     (скачанное удаляется, эта версия больше не ставится сама; вручную поставить можно снова).
  3. Установка происходит при перезапуске: на выходе (или при следующем старте) Георг создаёт папку backup/
     с копией save.json и запускает маленький .bat. Он ждёт закрытия Георга, копирует новые файлы поверх
     старых (save.json и папки backup/ update/ НЕ трогает) и запускает новую версию.

Версии: «2.1» — мажор.минор, «2.1.1» — патч. Новее = больше по числам (2.1 < 2.1.1 < 2.2 < 3.0).
Текущая версия — константа APP_VERSION в GeorgDesktop.py.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController

# >>> ЗАМЕНИ на свой репозиторий вида "ТвойНик/GeorgDesktop". Пока тут заглушка — проверка обновлений выключена.
GITHUB_REPO = "rectusik/GeorgDesktop-Game"

API_URL = "https://api.github.com/repos/{repo}/releases/latest"
ALLOWED_HOSTS = ("https://github.com/", "https://api.github.com/", "https://objects.githubusercontent.com/",
                 "https://release-assets.githubusercontent.com/")
HTTP_TIMEOUT_S = 15
STARTUP_CHECK_DELAY_MS = 8_000  # проверка через пару секунд после запуска, чтобы не тормозить старт
MAX_BACKUPS = 5
MAX_ZIP_MB = 400

QUEUE_KEY = "UpdateQueued"  # в save.json: {"version": "2.2", "file": "update/GeorgDesktop-2.2.zip", "ready": bool}
SKIP_KEY = "UpdateSkipped"  # версия, очередь которой пользователь отменил
INSTALLED_KEY = "UpdateInstalled"  # тег, который мы только что ставили (защита от бесконечных обновлений)


# --- Версии ---


def parse_version(text: str) -> tuple[int, ...] | None:
    """'v2.1.1' / '2.1' -> (2, 1, 1). Мусор -> None."""
    m = re.search(r"(\d+(?:\.\d+)*)", str(text))
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def _padded(v: tuple[int, ...], n: int = 4) -> tuple[int, ...]:
    return v + (0,) * (n - len(v))


def is_newer(candidate: str, current: str) -> bool:
    """Версия candidate строго новее current (2.1 == 2.1.0, 2.1.1 > 2.1, 2.2 > 2.1.9)."""
    a, b = parse_version(candidate), parse_version(current)
    if a is None or b is None:
        return False
    return _padded(a) > _padded(b)


def same_version(a: str, b: str) -> bool:
    pa, pb = parse_version(a), parse_version(b)
    return pa is not None and pb is not None and _padded(pa) == _padded(pb)


# --- Сеть ---


def _open(url: str):
    if not url.startswith(ALLOWED_HOSTS):
        raise ValueError("Недоверенный адрес обновления")
    req = urllib.request.Request(
        url, headers={"User-Agent": "GeorgDesktop-Updater", "Accept": "application/vnd.github+json"}
    )
    return urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S)


def fetch_latest_release(repo: str) -> dict | None:
    """{'version','tag','url','name','size'} последнего релиза или None."""
    with _open(API_URL.format(repo=repo)) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("draft") or data.get("prerelease"):
        return None
    tag = str(data.get("tag_name", ""))
    parsed = parse_version(tag)
    if parsed is None:
        return None
    assets = [a for a in data.get("assets", []) if str(a.get("name", "")).lower().endswith(".zip")]
    if not assets:
        return None
    assets.sort(key=lambda a: ("georgdesktop" not in str(a.get("name", "")).lower(), str(a.get("name"))))
    asset = assets[0]
    return {
        "version": ".".join(str(p) for p in parsed),
        "tag": tag,
        "url": str(asset.get("browser_download_url", "")),
        "name": str(asset.get("name", "")),
        "size": int(asset.get("size", 0) or 0),
    }


# --- Установка (работает и без Qt) ---


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    dest = dest.resolve()
    for member in zf.infolist():
        target = (dest / member.filename).resolve()
        if dest != target and dest not in target.parents:
            raise ValueError(f"Небезопасный путь в архиве: {member.filename}")
    zf.extractall(dest)


def _payload_root(stage: Path) -> Path:
    """Если всё в архиве лежит внутри одной папки — берём её содержимое."""
    entries = [p for p in stage.iterdir()]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return stage


def make_backup(root: Path, save_path: Path, version: str) -> Path | None:
    """Копирует save.json в backup/save_<версия>_<время>.json, держит последние MAX_BACKUPS."""
    if not save_path.exists():
        return None
    folder = root / "backup"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"save_v{version}_{time.strftime('%Y%m%d-%H%M%S')}.json"
    shutil.copy2(save_path, target)
    backups = sorted(folder.glob("save_v*.json"), key=lambda p: p.stat().st_mtime)
    for old in backups[:-MAX_BACKUPS]:
        try:
            old.unlink()
        except OSError:
            pass
    return target


BAT_TEMPLATE = r"""@echo off
chcp 65001 >nul
set "PID={pid}"
:wait
tasklist /FI "PID eq %PID%" 2>nul | find "%PID%" >nul
if not errorlevel 1 (
  timeout /t 1 /nobreak >nul
  goto wait
)
robocopy "{src}" "{dst}" /E /XF save.json /XD backup update /R:5 /W:1 /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 (
  echo Ошибка копирования файлов обновления> "{dst}\update_error.txt"
) else (
  rmdir /S /Q "{update_dir}" 2>nul
)
start "" {launch}
(goto) 2>nul & del "%~f0"
"""


def launch_command(root: Path) -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    return f'"{sys.executable}" "{root / "GeorgDesktop.py"}"'


def prepare_install(root: Path, save_path: Path, zip_path: Path, current_version: str) -> Path:
    """Распаковывает zip, делает бэкап save.json, пишет .bat. Возвращает путь к .bat."""
    update_dir = root / "update"
    stage = update_dir / "_stage"
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        _safe_extract(zf, stage)
    src = _payload_root(stage)
    if not any(src.iterdir()):
        raise ValueError("Архив обновления пустой")
    make_backup(root, save_path, current_version)
    bat = Path(tempfile.gettempdir()) / f"georg_update_{os.getpid()}.bat"
    bat.write_text(
        BAT_TEMPLATE.format(
            pid=os.getpid(), src=src, dst=root, update_dir=update_dir, launch=launch_command(root)
        ),
        encoding="utf-8",
    )
    return bat


def run_installer(bat: Path) -> None:
    flags = 0
    if sys.platform.startswith("win"):
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        ["cmd", "/c", str(bat)],
        creationflags=flags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


# --- Менеджер ---


class UpdateManager(QObject):
    _check_done = pyqtSignal(object, bool, str)  # результат, ручная ли проверка, ошибка
    _download_done = pyqtSignal(dict, str)  # info, ошибка

    def __init__(self, controller: "GeorgAppController", version: str, root: Path, save_path: Path) -> None:
        super().__init__()
        self.controller = controller
        self.version = version
        self.root = root
        self.save_path = save_path
        self.downloading = False
        self.checking = False
        self._check_done.connect(self._on_check_done)
        self._download_done.connect(self._on_download_done)

    # --- Состояние очереди (хранится в save.json) ---

    @property
    def _save(self) -> dict:
        return self.controller.save_data

    def queued(self) -> dict | None:
        q = self._save.get(QUEUE_KEY)
        return q if isinstance(q, dict) and q.get("version") else None

    def is_queued(self) -> bool:
        return self.queued() is not None

    def _set_queue(self, info: dict | None) -> None:
        if info is None:
            self._save.pop(QUEUE_KEY, None)
        else:
            self._save[QUEUE_KEY] = info
        self.controller.save_state()

    @property
    def _zip_dir(self) -> Path:
        return self.root / "update"

    # --- Меню ---

    def menu_title(self) -> str:
        q = self.queued()
        if self.downloading:
            return f"☑ Обновление Георга: качаю {q['version'] if q else ''}…"
        if q:
            return f"☑ Обновление Георга: {q['version']} в очереди"
        if self.checking:
            return "⬜ Обновление Георга: проверяю…"
        return f"⬜ Обновление Георга (сейчас {self.version})"

    def populate_menu(self, menu) -> None:
        act = menu.addAction(self.menu_title())
        act.triggered.connect(self.toggle)
        info = menu.addAction(f"ℹ️ Версия Георга: {self.version}")
        info.setEnabled(False)

    def toggle(self) -> None:
        """Галочка в меню: есть очередь — отменяем; нет — ищем версию новее."""
        ui = self.controller.ui
        if self.is_queued():
            q = self.queued() or {}
            self._cancel_queue(q)
            ui.show_bubble(f"Обновление {q.get('version', '')} убрано из очереди.", duration_ms=3_500)
            return
        if self.checking or self.downloading:
            ui.show_bubble("Уже проверяю обновления… подожди секунду.", duration_ms=2_500)
            return
        ui.show_bubble("🔎 Ищу обновление…", duration_ms=2_000)
        self.check_async(manual=True)

    def _cancel_queue(self, q: dict) -> None:
        self._save[SKIP_KEY] = str(q.get("version", ""))
        self._set_queue(None)
        self.downloading = False
        try:
            shutil.rmtree(self._zip_dir, ignore_errors=True)
        except OSError:
            pass

    # --- Проверка ---

    @property
    def enabled(self) -> bool:
        return "/" in GITHUB_REPO and not GITHUB_REPO.startswith("YOUR_GITHUB_NAME")

    def schedule_startup_check(self) -> None:
        if self.enabled:
            QTimer.singleShot(STARTUP_CHECK_DELAY_MS, lambda: self.check_async(manual=False))

    def check_async(self, manual: bool) -> None:
        if self.checking:
            return
        if not self.enabled:
            if manual:
                self.controller.ui.show_bubble(
                    "Автообновление не настроено: укажи свой репозиторий в updater.py (GITHUB_REPO).",
                    duration_ms=5_000,
                )
            return
        self.checking = True

        def work() -> None:
            try:
                info = fetch_latest_release(GITHUB_REPO)
                self._check_done.emit(info, manual, "")
            except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
                self._check_done.emit(None, manual, str(exc))

        threading.Thread(target=work, daemon=True).start()

    def _on_check_done(self, info, manual: bool, error: str) -> None:
        self.checking = False
        ui = self.controller.ui
        if error:
            if manual:
                ui.show_bubble("Не получилось проверить обновления (нет сети или GitHub недоступен).", duration_ms=4_000)
            return
        if not info or not is_newer(info["version"], self.version):
            if manual:  # тихо при запуске, говорим только когда спросили сами
                ui.show_bubble(f"У тебя последняя версия: {self.version} ✅", duration_ms=3_500)
            return
        installed = str(self._save.get(INSTALLED_KEY, ""))
        if installed and same_version(info["version"], installed):
            return  # уже ставили эту версию, а APP_VERSION не поднят — не зацикливаемся
        skipped = str(self._save.get(SKIP_KEY, ""))
        if not manual and skipped and same_version(info["version"], skipped):
            return  # ты отменял очередь этой версии
        q = self.queued()
        if q and same_version(q["version"], info["version"]) and q.get("ready"):
            return
        self._save.pop(SKIP_KEY, None)
        self._queue_and_download(info)

    # --- Скачивание ---

    def _queue_and_download(self, info: dict) -> None:
        self.controller.ui.show_bubble(
            f"🔄 Найдена обнова {info['version']}! Перезапусти Георга, чтобы установить.",
            duration_ms=6_000,
        )
        self._set_queue({"version": info["version"], "tag": info["tag"], "file": "", "ready": False})
        self.downloading = True
        self._zip_dir.mkdir(parents=True, exist_ok=True)
        target = self._zip_dir / f"GeorgDesktop-{info['version']}.zip"

        def work() -> None:
            part = target.with_suffix(".zip.part")
            try:
                with _open(info["url"]) as resp, open(part, "wb") as out:
                    total = 0
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_ZIP_MB * 1024 * 1024:
                            raise ValueError("Слишком большой архив обновления")
                        out.write(chunk)
                if not zipfile.is_zipfile(part):
                    raise ValueError("Скачанный файл — не zip")
                os.replace(part, target)
                self._download_done.emit({**info, "path": str(target)}, "")
            except (urllib.error.URLError, OSError, ValueError) as exc:
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
                self._download_done.emit(info, str(exc))

        threading.Thread(target=work, daemon=True).start()

    def _on_download_done(self, info: dict, error: str) -> None:
        self.downloading = False
        q = self.queued()
        if q is None or not same_version(q["version"], info["version"]):
            return  # очередь отменили, пока качалось
        if error:
            self._set_queue(None)
            self.controller.ui.show_bubble(
                "Не получилось скачать обновление. Попробую в следующий раз.", duration_ms=4_000
            )
            return
        self._set_queue({**q, "file": str(Path(info["path"]).name), "ready": True})

    # --- Установка ---

    def pending_zip(self) -> Path | None:
        q = self.queued()
        if not q or not q.get("ready"):
            return None
        path = self._zip_dir / str(q.get("file", ""))
        return path if path.exists() else None

    def install_pending(self) -> bool:
        """Готовит установку и запускает .bat (он дождётся выхода Георга). True — запущено."""
        zip_path = self.pending_zip()
        q = self.queued()
        if zip_path is None or q is None:
            return False
        try:
            bat = prepare_install(self.root, self.save_path, zip_path, self.version)
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            self._set_queue(None)
            self.controller.ui.show_bubble(f"Обновление не установилось: {exc}", duration_ms=5_000)
            return False
        self._save[INSTALLED_KEY] = str(q["tag"] or q["version"])
        self._set_queue(None)  # очередь сбрасываем до запуска: иначе при сбое будет цикл
        run_installer(bat)
        return True


def apply_pending_on_startup(root: Path, save_path: Path, current_version: str) -> bool:
    """Вызывается в main() ДО создания окон: если обновление скачано и в очереди — ставим сразу.

    Возвращает True, если запущен установщик и программе надо немедленно выйти.
    """
    try:
        data = json.loads(save_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    q = data.get(QUEUE_KEY) if isinstance(data, dict) else None
    if not isinstance(q, dict) or not q.get("ready"):
        return False
    zip_path = root / "update" / str(q.get("file", ""))
    if not zip_path.exists():
        return False
    try:
        bat = prepare_install(root, save_path, zip_path, current_version)
    except (OSError, ValueError, zipfile.BadZipFile):
        return False
    data[INSTALLED_KEY] = str(q.get("tag") or q.get("version"))
    data.pop(QUEUE_KEY, None)
    tmp = save_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, save_path)
    run_installer(bat)
    return True
