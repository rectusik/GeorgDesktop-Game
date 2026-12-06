"""Автообновление GeorgDesktop через GitHub Releases (версия 2.1.2).

Как это работает:
  1. Георг сам и тихо проверяет GitHub Releases: через 5 секунд после запуска и дальше каждые 10 минут.
     Пока обновлений нет — в меню «⚙️ Система и сеть» серый пункт «⬜ Обновлений нет (версия X)».
     Нашлась версия новее — пункт оживает («🚀 Обновить до Y»), а Георг один раз показывает бабл с кнопками.
  2. Нажатие «🚀 Обновить до Y»: основной Георг сохраняет save.json, делает бэкап в backup/ (последние 5)
     и запускает ОТДЕЛЬНЫЙ процесс-апдейтер с флагом --run-updater, после чего сразу закрывается:
       • .exe: Windows не даёт перезаписать запущенный exe, поэтому exe копируется во временный
         GeorgDesktop_updater.exe, и обновляет Георга уже он;
       • .py: запускается  python assets/code/updater.py --run-updater <папка> <версия> <url>.
  3. Окно UpdateProgressWindow (поверх всех окон) само, без кликов: ждёт выхода старого Георга (максимум 10 с),
     проверяет место на диске (>= 250 МБ), скачивает архив с прогрессом/скоростью/ETA, проверяет его
     (Content-Length, лимит размера, zip, защита от Zip-Slip) и копирует файлы поверх (save.json, backup/,
     update/ и Errors/ не трогает). В конце — «✅ Георг обновлён…» с кнопками «Запустить» и «Закрыть».
     Любая ошибка (нет интернета, нет места, антивирус...) — понятный текст и кнопки «Повторить» / «Скачать вручную».

Версии: «2.1» — мажор.минор, «2.1.1» — патч. Новее = больше по числам (2.1 < 2.1.1 < 2.2 < 3.0).
Текущая версия — константа APP_VERSION в GeorgDesktop.py.

Этот файл работает и без остального Георга: его можно запустить напрямую (режим --run-updater),
ему нужны только стандартная библиотека и PyQt6.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import socket
import ssl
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

from PyQt6.QtCore import QObject, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController

GITHUB_REPO = "rectusik/GeorgDesktop-Game"
GITHUB_BRANCH = "main"

API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
ALLOWED_HOSTS = (
    "https://github.com/",
    "https://api.github.com/",
    "https://objects.githubusercontent.com/",
    "https://release-assets.githubusercontent.com/",
)
USER_AGENT = "GeorgDesktop-Updater"
HTTP_TIMEOUT_S = 15

STARTUP_CHECK_DELAY_MS = 5_000  # первая проверка через 5 секунд после запуска
CHECK_INTERVAL_MS = 600_000  # дальше каждые 10 минут
LOW_SPACE_WARN_DELAY_MS = 6_000  # предупреждение о нехватке места при запуске
MIN_FREE_SPACE_MB = 250  # меньше — не обновляемся и предупреждаем

MAX_BACKUPS = 5
MAX_ZIP_MB = 400  # больше — это не наш архив
MAX_UNPACKED_MB = 2_000  # защита от zip-бомбы
PARENT_EXIT_TIMEOUT_S = 10  # жёсткий потолок ожидания закрытия старого Георга
COPY_ATTEMPTS = 5  # попыток скопировать каждый файл (Defender может ещё сканировать новый .exe)
COPY_RETRY_DELAY_S = 0.5
DOWNLOAD_CHUNK = 256 * 1024

# Что обновление не трогает никогда.
PROTECTED_TOP_DIRS = {"backup", "update", "errors", "screenshots"}
PROTECTED_FILE_NAMES = {"save.json", "save.tmp"}

UPDATER_FLAG = "--run-updater"
ENV_PARENT_PID = "GEORG_UPDATER_PARENT_PID"  # PID старого Георга: апдейтер дожидается его выхода
TEMP_UPDATER_NAME = "GeorgDesktop_updater.exe"

# Устаревшие ключи старой схемы с очередью обновления: чистим из save.json.
LEGACY_SAVE_KEYS = ("UpdateQueued", "UpdateSkipped", "UpdateInstalled")

MB = 1024 * 1024


def cleanup_old_updater_exes() -> None:
    """Removes stale temporary updater copies without deleting this running executable."""
    temp_dir = Path(tempfile.gettempdir())
    try:
        running_exe = os.path.normcase(str(Path(sys.executable).resolve()))
    except OSError:
        running_exe = os.path.normcase(os.path.abspath(sys.executable))
    for candidate in temp_dir.glob("GeorgDesktop_updater*.exe"):
        try:
            if os.path.normcase(str(candidate.resolve())) != running_exe:
                candidate.unlink(missing_ok=True)
        except OSError:
            pass


cleanup_old_updater_exes()


class UpdateError(Exception):
    """Понятная пользователю ошибка обновления (текст показывается в окне апдейтера)."""


class UpdateCancelled(Exception):
    """Пользователь закрыл окно, пока шло скачивание."""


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


# --- Сеть (безопасный SSL) ---


_SSL_CONTEXTS: list[ssl.SSLContext] | None = None


def _ssl_contexts() -> list[ssl.SSLContext]:
    """Контексты по порядку: certifi (если установлен), затем системное хранилище сертификатов Windows.

    Проверка сертификата НИКОГДА не отключается: если первый контекст не сработал (например, в сборке
    PyInstaller нет bundle certifi), пробуем второй, а не обходим проверку.
    """
    global _SSL_CONTEXTS
    if _SSL_CONTEXTS is not None:
        return _SSL_CONTEXTS
    contexts: list[ssl.SSLContext] = []
    try:
        import certifi  # type: ignore[import-not-found]

        cafile = certifi.where()
        if cafile and os.path.isfile(cafile):
            contexts.append(ssl.create_default_context(cafile=cafile))
    except Exception:
        pass
    try:
        contexts.append(ssl.create_default_context())  # на Windows подтягивает системные корневые сертификаты
    except Exception:
        pass
    _SSL_CONTEXTS = contexts
    return contexts


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """GitHub отдаёт файл через редирект на CDN: разрешаем только https."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not newurl.lower().startswith("https://"):
            raise urllib.error.URLError("Небезопасный редирект (не https)")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url: str, accept: str = "*/*"):
    """Открывает https-адрес GitHub: свой SSL-контекст, таймаут 15 с, User-Agent GeorgDesktop-Updater."""
    if not url.startswith(ALLOWED_HOSTS):
        raise UpdateError("Недоверенный адрес обновления.")
    contexts = _ssl_contexts()
    if not contexts:
        raise UpdateError("В системе недоступна проверка SSL-сертификатов.")
    last_ssl: Exception | None = None
    for ctx in contexts:
        opener = urllib.request.build_opener(_HttpsOnlyRedirect(), urllib.request.HTTPSHandler(context=ctx))
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
        try:
            return opener.open(req, timeout=HTTP_TIMEOUT_S)
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ssl.SSLError):
                last_ssl = exc
                continue
            raise
        except ssl.SSLError as exc:
            last_ssl = exc
            continue
    raise UpdateError(f"Не удалось проверить SSL-сертификат GitHub ({last_ssl}).")


def explain_error(exc: BaseException) -> str:
    """Понятный текст вместо технической ошибки."""
    if isinstance(exc, UpdateError):
        return str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        return f"GitHub ответил ошибкой {exc.code}. Попробуй позже или скачай вручную."
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "Время ожидания ответа от GitHub истекло. Проверь интернет и нажми «Повторить»."
    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            return "Время ожидания ответа от GitHub истекло. Проверь интернет и нажми «Повторить»."
        return f"Нет связи с GitHub. Проверь интернет и нажми «Повторить». ({exc.reason})"
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC:
            return "На диске закончилось место. Освободи его и нажми «Повторить»."
        if isinstance(exc, PermissionError):
            return f"Нет доступа к файлу или папке: {exc}. Закрой программы, которые их используют, и нажми «Повторить»."
        return f"Ошибка работы с файлами: {exc}"
    return f"Что-то пошло не так: {exc}"


def fetch_latest_release() -> dict | None:
    """{'version','tag','url','name','size'} последнего релиза или None."""
    with open_url(API_URL, accept="application/vnd.github+json") as resp:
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


# --- Диск ---


def free_space_mb(path: Path) -> int | None:
    """Свободно МБ на диске, где лежит path (None — не удалось узнать: тогда не блокируем)."""
    try:
        return int(shutil.disk_usage(path).free // MB)
    except OSError:
        return None


def ensure_free_space(path: Path, need_mb: int = MIN_FREE_SPACE_MB) -> None:
    free = free_space_mb(path)
    if free is not None and free < need_mb:
        raise UpdateError(
            f"Недостаточно места на диске для безопасного обновления: свободно {free} МБ, нужно не меньше "
            f"{need_mb} МБ. Освободи место и нажми «Повторить»."
        )


# --- Бэкап ---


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


# --- Установка (работает и без Qt) ---

ProgressCb = Callable[[int, int], None]  # (сделано, всего)


def wait_for_parent_exit(pid: int, timeout_s: float = PARENT_EXIT_TIMEOUT_S) -> bool:
    """Ждёт завершения процесса pid, но не дольше timeout_s (никаких вечных циклов). True — процесс закрылся."""
    if pid <= 0 or pid == os.getpid():
        time.sleep(0.5)
        return True
    deadline = time.monotonic() + timeout_s
    if sys.platform.startswith("win"):
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            SYNCHRONIZE = 0x00100000
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not handle:
                time.sleep(0.5)  # процесса уже нет (или нет доступа)
                return True
            try:
                res = kernel32.WaitForSingleObject(handle, int(timeout_s * 1000))
            finally:
                kernel32.CloseHandle(handle)
            time.sleep(0.5)  # пусть Windows отпустит файлы
            return res == 0
        except Exception:
            pass  # откат на простой опрос ниже
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return True
        time.sleep(0.2)
    return False


def download_release(
    url: str,
    dest: Path,
    progress: Callable[[int, int, float, int], None],
    cancel: threading.Event,
) -> None:
    """Скачивает архив в dest. progress(скачано, всего, байт/с, секунд до конца); total=0 — размер неизвестен."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    limit = MAX_ZIP_MB * MB
    try:
        with open_url(url) as resp:
            ctype = resp.headers.get_content_type()
            if ctype in ("text/html", "application/json", "text/plain"):
                raise UpdateError("GitHub вернул веб-страницу вместо архива. Попробуй позже или скачай вручную.")
            total = int(resp.headers.get("Content-Length") or 0)
            if total > limit:
                raise UpdateError(f"Архив слишком большой ({total // MB} МБ, лимит {MAX_ZIP_MB} МБ).")
            ensure_free_space(dest.parent, max(MIN_FREE_SPACE_MB, total // MB + 50))
            done = 0
            speed = 0.0
            last_t = start_t = time.monotonic()
            last_done = 0
            with open(part, "wb") as out:
                while True:
                    if cancel.is_set():
                        raise UpdateCancelled()
                    chunk = resp.read(DOWNLOAD_CHUNK)
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > limit:
                        raise UpdateError(f"Архив слишком большой (лимит {MAX_ZIP_MB} МБ).")
                    out.write(chunk)
                    now = time.monotonic()
                    if now - last_t >= 0.15:
                        inst = (done - last_done) / max(1e-6, now - last_t)
                        speed = inst if speed <= 0 else speed * 0.6 + inst * 0.4  # сглаживаем
                        eta = int((total - done) / speed) if total and speed > 1 else 0
                        progress(done, total, speed, eta)
                        last_t, last_done = now, done
            elapsed = max(1e-6, time.monotonic() - start_t)
            progress(done, total or done, done / elapsed, 0)
        if total and done != total:
            raise UpdateError(f"Скачивание оборвалось ({done // 1024} из {total // 1024} КБ). Нажми «Повторить».")
        if done < 4 or not _looks_like_zip(part):
            raise UpdateError("Скачанный файл не является zip-архивом (обрыв интернета или ответ-заглушка).")
        os.replace(part, dest)
    except BaseException:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _looks_like_zip(path: Path) -> bool:
    try:
        return zipfile.is_zipfile(path)
    except OSError:
        return False


def zip_is_valid(path: Path) -> bool:
    """Файл существует, это zip и все CRC сходятся."""
    if not path.is_file() or not _looks_like_zip(path):
        return False
    try:
        with zipfile.ZipFile(path) as zf:
            return zf.testzip() is None
    except (zipfile.BadZipFile, OSError):
        return False


def extract_release(zip_path: Path, stage: Path, progress: ProgressCb) -> Path:
    """Безопасно распаковывает архив в stage (защита от Zip-Slip и zip-бомбы). Возвращает корень содержимого."""
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)
    dest = stage.resolve()
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise UpdateError("Архив обновления повреждён.") from exc
    with zf:
        members = zf.infolist()
        if not members:
            raise UpdateError("Архив обновления пустой.")
        total_size = sum(m.file_size for m in members)
        if total_size > MAX_UNPACKED_MB * MB:
            raise UpdateError("Архив распаковывается в слишком большой объём — это не похоже на обновление Георга.")
        ensure_free_space(stage, max(MIN_FREE_SPACE_MB, total_size // MB + 50))
        for member in members:  # сначала проверяем ВСЕ пути, и только потом пишем на диск
            target = (dest / member.filename).resolve()
            if target != dest and dest not in target.parents:
                raise UpdateError(f"Небезопасный путь в архиве: {member.filename}")
        count = len(members)
        for i, member in enumerate(members, 1):
            zf.extract(member, dest)
            if i % 10 == 0 or i == count:
                progress(i, count)
    payload = _payload_root(stage)
    if not any(p.is_file() for p in payload.rglob("*")):
        raise UpdateError("В архиве обновления нет файлов.")
    return payload


def _payload_root(stage: Path) -> Path:
    """Если всё в архиве лежит внутри одной папки-обёртки — берём её содержимое (но не папку assets)."""
    entries = list(stage.iterdir())
    if len(entries) == 1 and entries[0].is_dir() and entries[0].name.lower() != "assets":
        inner = entries[0]
        if (inner / "GeorgDesktop.exe").exists() or (inner / "GeorgDesktop.py").exists() or (inner / "assets").is_dir():
            return inner
    return stage


def should_skip(rel: Path) -> bool:
    """Файлы пользователя (save.json, backup/, update/, Errors/) обновление не трогает."""
    parts = [p.lower() for p in rel.parts]
    if not parts or parts[0] in PROTECTED_TOP_DIRS:
        return True
    return parts[-1] in PROTECTED_FILE_NAMES


def _copy_with_retry(src: Path, dst: Path) -> None:
    """Копирует файл поверх старого: до 5 попыток с паузой 0.5 с (антивирус / Defender может держать файл)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".georgnew")
    last: OSError | None = None
    for attempt in range(COPY_ATTEMPTS):
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
            try:
                shutil.copystat(src, dst)
            except OSError:
                pass
            return
        except OSError as exc:
            last = exc
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            if exc.errno == errno.ENOSPC:
                raise UpdateError("На диске закончилось место. Освободи его и нажми «Повторить».") from exc
            if attempt < COPY_ATTEMPTS - 1:
                time.sleep(COPY_RETRY_DELAY_S)
    raise UpdateError(
        f"Не удалось заменить файл «{dst.name}»: {last}. Возможно, его держит антивирус или другая программа. "
        "Подожди немного и нажми «Повторить»."
    ) from last


def copy_release_files(payload: Path, root: Path, progress: ProgressCb) -> int:
    """Копирует новые файлы поверх ROOT_DIR. Возвращает число скопированных файлов."""
    root_resolved = root.resolve()
    files = [p for p in sorted(payload.rglob("*")) if p.is_file()]
    todo: list[tuple[Path, Path]] = []
    for src in files:
        rel = src.relative_to(payload)
        if should_skip(rel):
            continue
        dst = root / rel
        resolved = dst.resolve()
        if resolved != root_resolved and root_resolved not in resolved.parents:
            raise UpdateError(f"Небезопасный путь назначения: {rel}")
        todo.append((src, dst))
    total = len(todo)
    for i, (src, dst) in enumerate(todo, 1):
        _copy_with_retry(src, dst)
        progress(i, total)
    return total


# --- Запуск процессов ---


def _gui_python() -> str:
    """python без консоли (pythonw.exe на Windows), если он лежит рядом."""
    exe = Path(sys.executable)
    if sys.platform.startswith("win"):
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            return str(pythonw)
    return str(exe)


def _clean_env(extra: dict[str, str] | None = None, drop: tuple[str, ...] = ()) -> dict[str, str]:
    """Окружение для дочернего процесса. Из onefile-PyInstaller нельзя тащить его служебные переменные:
    иначе новый exe решит, что он часть старого процесса, и полезет в папку, которую старый уже удалил."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("_PYI") and k != "_MEIPASS2" and k not in drop
    }
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if extra:
        env.update(extra)
    return env


def _detached_flags() -> int:
    if sys.platform.startswith("win"):
        return getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
        )
    return 0


def spawn_updater_process(root: Path, version: str, url: str) -> None:
    """Запускает отдельный процесс-апдейтер (--run-updater). Основной Георг после этого должен закрыться.

    Бросает OSError, если запустить не получилось.
    """
    env = _clean_env({ENV_PARENT_PID: str(os.getpid())})
    if getattr(sys, "frozen", False):
        # Запущенный .exe нельзя перезаписать, поэтому обновляет Георга его временная копия.
        temp_dir = Path(tempfile.gettempdir())
        temp_exe = temp_dir / TEMP_UPDATER_NAME
        try:
            shutil.copy2(sys.executable, temp_exe)
        except OSError:  # прошлая копия ещё запущена и заблокирована — берём другое имя
            temp_exe = temp_dir / f"GeorgDesktop_updater_{os.getpid()}.exe"
            shutil.copy2(sys.executable, temp_exe)
        cmd = [str(temp_exe), UPDATER_FLAG, str(root), version, url]
    else:
        cmd = [_gui_python(), str(Path(__file__).resolve()), UPDATER_FLAG, str(root), version, url]
    subprocess.Popen(
        cmd,
        env=env,
        cwd=str(Path(tempfile.gettempdir())),
        creationflags=_detached_flags(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def find_launch_command(root: Path) -> list[str] | None:
    """Как запустить обновлённого Георга: exe при сборке, иначе GeorgDesktop.py."""
    exe = root / "GeorgDesktop.exe"
    py = root / "GeorgDesktop.py"
    order = [("exe", exe), ("py", py)] if getattr(sys, "frozen", False) else [("py", py), ("exe", exe)]
    for kind, path in order:
        if path.is_file():
            return [str(path)] if kind == "exe" else [_gui_python(), str(path)]
    return None


def launch_updated_georg(root: Path) -> bool:
    cmd = find_launch_command(root)
    if cmd is None:
        return False
    try:
        subprocess.Popen(
            cmd,
            env=_clean_env(drop=(ENV_PARENT_PID,)),
            cwd=str(root),
            creationflags=_detached_flags(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError:
        return False
    return True


def open_releases_page() -> None:
    QDesktopServices.openUrl(QUrl(RELEASES_PAGE))


# --- Окно апдейтера ---


def format_eta(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


class _WorkerSignals(QObject):
    status = pyqtSignal(str)
    progress = pyqtSignal(int, str)  # процент (-1 — неизвестно), подпись под полосой
    done = pyqtSignal()
    failed = pyqtSignal(str)


class UpdateProgressWindow(QWidget):
    """Окно обновления поверх всех окон. Всё идёт само; в конце — «Запустить» и «Закрыть»."""

    def __init__(self, root: Path, version: str, url: str, parent_pid: int = 0) -> None:
        super().__init__()
        self.root = root
        self.version = version
        self.url = url
        self.parent_pid = parent_pid
        self._parent_waited = False
        self._critical = False  # идёт копирование файлов: закрывать окно нельзя
        self._running = False
        self._cancel = threading.Event()
        self._signals = _WorkerSignals()
        self._signals.status.connect(self._on_status)
        self._signals.progress.connect(self._on_progress)
        self._signals.done.connect(self._on_done)
        self._signals.failed.connect(self._on_failed)

        self.setWindowTitle(f"Обновление Георга до {version}")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowMinimizeButtonHint
        )
        self.setObjectName("UpdateWindow")
        self.setStyleSheet(
            "QWidget#UpdateWindow { background-color: #FFFFD8; } QLabel { color: #1E1E1E; } "
            "QPushButton { background-color: #FFFDF0; color: #1E1E1E; border: 1px solid #999; "
            "border-radius: 4px; padding: 7px 14px; font-weight: bold; } "
            "QPushButton:hover { background-color: #F3E7A3; } "
            "QProgressBar { border: 1px solid #888; border-radius: 4px; background: #FFFFFF; "
            "color: #1E1E1E; text-align: center; min-height: 20px; } "
            "QProgressBar::chunk { background-color: #FF9A1F; border-radius: 3px; }"
        )
        self.setMinimumWidth(460)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(10)
        self.title_lbl = QLabel(f"🔄 Обновление Георга до версии {version}")
        self.title_lbl.setStyleSheet("font-size: 14pt; font-weight: bold;")
        self.status_lbl = QLabel("Готовлюсь…")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setStyleSheet("font-size: 10pt;")
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.detail_lbl = QLabel("")
        self.detail_lbl.setStyleSheet("color: #555555; font-size: 9pt;")
        for w in (self.title_lbl, self.status_lbl, self.bar, self.detail_lbl):
            lay.addWidget(w)

        self.btn_launch = QPushButton(f"🚀 Запустить ({version})")
        self.btn_close = QPushButton("Закрыть")
        self.btn_retry = QPushButton("🔄 Повторить")
        self.btn_manual = QPushButton("🌐 Скачать вручную")
        self.btn_launch.clicked.connect(self._launch_and_close)
        self.btn_close.clicked.connect(self.close)
        self.btn_retry.clicked.connect(self.start)
        self.btn_manual.clicked.connect(open_releases_page)
        row = QHBoxLayout()
        row.setSpacing(8)
        for b in (self.btn_launch, self.btn_close, self.btn_retry, self.btn_manual):
            row.addWidget(b)
        lay.addLayout(row)
        self._show_buttons(())

    # --- Кнопки и состояния ---

    def _show_buttons(self, visible: tuple[QPushButton, ...]) -> None:
        for b in (self.btn_launch, self.btn_close, self.btn_retry, self.btn_manual):
            b.setVisible(b in visible)

    def start(self) -> None:
        """Запускает (или повторяет) обновление в фоновом потоке."""
        if self._running:
            return
        self._running = True
        self._cancel.clear()
        self._show_buttons(())
        self.title_lbl.setText(f"🔄 Обновление Георга до версии {self.version}")
        self.status_lbl.setStyleSheet("font-size: 10pt;")
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.detail_lbl.setText("")
        threading.Thread(target=self._work, daemon=True).start()

    def _on_status(self, text: str) -> None:
        self.status_lbl.setText(text)

    def _on_progress(self, percent: int, detail: str) -> None:
        if percent < 0:
            self.bar.setRange(0, 0)  # бегающая полоса: размер неизвестен
        else:
            if self.bar.maximum() == 0:
                self.bar.setRange(0, 100)
            self.bar.setValue(max(0, min(100, percent)))
        self.detail_lbl.setText(detail)

    def _on_done(self) -> None:
        self._running = False
        self.bar.setRange(0, 100)
        self.bar.setValue(100)
        self.title_lbl.setText("✅ Готово!")
        self.status_lbl.setText(f"✅ Георг обновлён до версии {self.version}!")
        self.status_lbl.setStyleSheet("font-size: 11pt; font-weight: bold; color: #1E8E3E;")
        self.detail_lbl.setText("Можно запускать Георга или просто закрыть это окно.")
        self._show_buttons((self.btn_launch, self.btn_close))
        self.raise_()
        self.activateWindow()

    def _on_failed(self, message: str) -> None:
        self._running = False
        self.bar.setRange(0, 100)
        self.title_lbl.setText("⚠️ Не удалось обновить Георга")
        self.status_lbl.setText(message)
        self.status_lbl.setStyleSheet("font-size: 10pt; font-weight: bold; color: #B3261E;")
        self.detail_lbl.setText("Твои сохранения целы: save.json и backup/ обновление не трогает.")
        self._show_buttons((self.btn_retry, self.btn_manual))
        self.raise_()
        self.activateWindow()

    def _launch_and_close(self) -> None:
        if not launch_updated_georg(self.root):
            self._on_status("Не нашёл GeorgDesktop.exe / GeorgDesktop.py рядом. Запусти Георга вручную.")
            return
        self.close()

    def closeEvent(self, event) -> None:
        if self._critical:  # посреди копирования файлов закрывать нельзя: останется половина версии
            self.status_lbl.setText("⏳ Идёт установка файлов — подожди пару секунд, закрывать окно сейчас нельзя.")
            event.ignore()
            return
        self._cancel.set()
        event.accept()
        QApplication.quit()

    # --- Фоновая работа (поток) ---

    def _work(self) -> None:
        try:
            self._pipeline()
            self._signals.done.emit()
        except UpdateCancelled:
            return
        except BaseException as exc:  # noqa: BLE001 — апдейтер не должен падать молча
            self._critical = False
            self._signals.failed.emit(explain_error(exc))

    def _pipeline(self) -> None:
        sig = self._signals
        root = self.root

        # 1. Дожидаемся закрытия старого Георга (жёсткий потолок 10 секунд).
        if not self._parent_waited:
            sig.status.emit("⏳ Жду, пока старый Георг закроется…")
            sig.progress.emit(-1, "")
            wait_for_parent_exit(self.parent_pid, PARENT_EXIT_TIMEOUT_S)
            self._parent_waited = True

        # 2. Свободное место.
        sig.status.emit("💽 Проверяю свободное место на диске…")
        ensure_free_space(root)

        # 3. Скачивание (на «Повторить» уже скачанный целый архив берём как есть).
        update_dir = root / "update"
        zip_path = update_dir / f"GeorgDesktop-{self.version}.zip"
        if not zip_is_valid(zip_path):
            if update_dir.exists():
                shutil.rmtree(update_dir, ignore_errors=True)
            update_dir.mkdir(parents=True, exist_ok=True)
            sig.status.emit(f"⬇ Скачиваю Георга {self.version}…")
            sig.progress.emit(0, "Подключаюсь к GitHub…")

            def on_download(done: int, total: int, speed: float, eta: int) -> None:
                speed_mb = speed / MB
                if total > 0:
                    sig.progress.emit(
                        int(done * 100 / total),
                        f"{done / MB:.1f} / {total / MB:.1f} МБ · {speed_mb:.1f} МБ/с · ETA: {format_eta(eta)}",
                    )
                else:
                    sig.progress.emit(-1, f"{done / MB:.1f} МБ · {speed_mb:.1f} МБ/с")

            download_release(self.url, zip_path, on_download, self._cancel)
            if not zip_is_valid(zip_path):
                raise UpdateError("Скачанный архив повреждён. Нажми «Повторить».")

        # 4. Распаковка и копирование поверх (save.json, backup/, update/, Errors/ не трогаем).
        sig.status.emit("📦 Распаковываю архив…")
        sig.progress.emit(0, "")
        stage = update_dir / "_stage"
        payload = extract_release(
            zip_path, stage, lambda i, n: sig.progress.emit(int(i * 100 / max(1, n)), f"Файлов: {i} / {n}")
        )

        sig.status.emit("📂 Устанавливаю новые файлы…")
        sig.progress.emit(0, "")
        self._critical = True
        try:
            copy_release_files(
                payload, root, lambda i, n: sig.progress.emit(int(i * 100 / max(1, n)), f"Файлов: {i} / {n}")
            )
        finally:
            self._critical = False

        shutil.rmtree(update_dir, ignore_errors=True)


def _log_crash(root: Path, exc: BaseException) -> None:
    try:
        import traceback

        folder = root / "Errors"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "updater-crash.txt").write_text(
            "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)), encoding="utf-8"
        )
    except Exception:
        pass


def run_updater_cli(argv: list[str]) -> int:
    """Режим «--run-updater <папка Георга> <версия> <url>»: открывает окно обновления и сразу его запускает."""
    if UPDATER_FLAG not in argv:
        return 2
    args = argv[argv.index(UPDATER_FLAG) + 1 :]
    if len(args) < 3:
        return 2
    root, version, url = Path(args[0]), args[1], args[2]
    try:
        parent_pid = int(os.environ.get(ENV_PARENT_PID, "0") or 0)
    except ValueError:
        parent_pid = 0
    try:
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        app = QApplication.instance() or QApplication([argv[0] if argv else "GeorgDesktop"])
        app.setQuitOnLastWindowClosed(True)
        icon = root / "assets" / "texture" / "georg.ico"
        if icon.is_file():
            from PyQt6.QtGui import QIcon

            app.setWindowIcon(QIcon(str(icon)))
        win = UpdateProgressWindow(root, version, url, parent_pid)
        win.show()
        win.raise_()
        win.activateWindow()
        win.start()
        return app.exec()
    except Exception as exc:  # noqa: BLE001
        _log_crash(root, exc)
        return 1


# --- Менеджер в основном Георге ---


class UpdateManager(QObject):
    """Фоновая проверка GitHub, пункт меню и запуск отдельного апдейтера."""

    _check_done = pyqtSignal(object, str)  # информация о релизе (или None), ошибка

    def __init__(self, controller: "GeorgAppController", version: str, root: Path, save_path: Path) -> None:
        super().__init__()
        self.controller = controller
        self.version = version
        self.root = root
        self.save_path = save_path
        self.available: dict | None = None  # найденный релиз новее текущей версии
        self.checking = False
        self.last_error: str | None = None
        self.updating = False
        self._announced_version = ""
        self._timer = QTimer(self)
        self._timer.setInterval(CHECK_INTERVAL_MS)
        self._timer.timeout.connect(self.check_async)
        self._check_done.connect(self._on_check_done)
        for key in LEGACY_SAVE_KEYS:  # хвосты старой схемы с очередью обновления
            controller.save_data.pop(key, None)

    @property
    def enabled(self) -> bool:
        return "/" in GITHUB_REPO

    # --- Меню ---

    def populate_menu(self, menu) -> None:
        """Один пункт обновления: серый, пока нового нет, и живой «🚀 Обновить до X», когда версия найдена."""
        if self.available is not None:
            act = menu.addAction(f"🚀 Обновить до {self.available['version']}")
            act.setEnabled(True)
            act.triggered.connect(self.start_update)
        else:
            act = menu.addAction(f"⬜ Обновлений нет (версия {self.version})")
            act.setEnabled(False)

    # --- Расписание ---

    def schedule_startup_check(self) -> None:
        shutil.rmtree(self.root / "update", ignore_errors=True)  # недокачанное от прошлых попыток
        if self.enabled:
            QTimer.singleShot(STARTUP_CHECK_DELAY_MS, self.check_async)
            self._timer.start()
        QTimer.singleShot(LOW_SPACE_WARN_DELAY_MS, self._warn_low_space)

    def _warn_low_space(self) -> None:
        free = free_space_mb(self.root)
        if free is None or free >= MIN_FREE_SPACE_MB or self.controller.pet.muted:
            return
        self.controller.ui.show_bubble(
            f"⚠️ На диске осталось мало места ({free} МБ < {MIN_FREE_SPACE_MB} МБ)! "
            "Освободи место, иначе обновления могут не скачаться.",
            duration_ms=8_000,
        )

    # --- Проверка ---

    def check_async(self) -> None:
        if self.checking or self.updating:
            return
        if not self.enabled:
            self.last_error = "Источник обновлений не настроен."
            return
        self.last_error = None
        self.checking = True

        def work() -> None:
            try:
                self._check_done.emit(fetch_latest_release(), "")
            except Exception as exc:  # noqa: BLE001 — фоновая проверка молчит при любых сбоях
                self._check_done.emit(None, explain_error(exc))

        threading.Thread(target=work, daemon=True).start()

    def _on_check_done(self, info, error: str) -> None:
        self.checking = False
        self.last_error = error or None
        if error:
            return  # нет сети / GitHub недоступен: тихо, прошлое состояние меню остаётся
        if info and is_newer(info["version"], self.version) and info.get("url"):
            self.available = info
            self._announce(info)
        else:
            self.available = None

    def _announce(self, info: dict) -> None:
        """Один раз за запуск показывает бабл «Вышла новая версия» (в режиме «Не беспокоить» молчит)."""
        version = str(info["version"])
        if self._announced_version == version or self.updating or self.controller.pet.muted:
            return
        self._announced_version = version
        self.controller.ui.show_choice_bubble(
            f"🎉 Вышла новая версия {version}! Обновить сейчас?",
            options=[(f"🚀 Обновить до {version}", self.start_update), ("Позже", lambda: None)],
            timeout_ms=30_000,
        )

    # --- Запуск обновления ---

    def start_update(self) -> None:
        info = self.available
        if info is None or self.updating:
            return
        ui = self.controller.ui
        free = free_space_mb(self.root)
        if free is not None and free < MIN_FREE_SPACE_MB:
            ui.show_choice_bubble(
                f"⚠️ Места на диске недостаточно для безопасного обновления: {free} МБ из нужных {MIN_FREE_SPACE_MB} МБ. "
                "Освободи место и проверь снова.",
                options=[("🔄 Проверить снова", self.start_update), ("Отмена", lambda: None)],
                timeout_ms=30_000,
            )
            return

        self.updating = True
        version = str(info["version"])
        try:
            self.controller.save_state()
            make_backup(self.root, self.save_path, self.version)
        except OSError:
            pass  # бэкап — страховка; сам save.json апдейтер всё равно не трогает
        try:
            spawn_updater_process(self.root, version, str(info["url"]))
        except OSError as exc:
            self.updating = False
            ui.show_choice_bubble(
                f"Не получилось запустить обновление: {exc}",
                options=[("🌐 Скачать вручную", open_releases_page), ("Закрыть", lambda: None)],
                timeout_ms=20_000,
            )
            return
        self.controller.quit_for_update()


if __name__ == "__main__":
    sys.exit(run_updater_cli(sys.argv))
