"""Журнал ошибок сессии GeorgDesktop.

Что и когда пишется:
  • Всю сессию ошибки копятся в памяти. Успешные события не пишутся вообще: только тихие небольшие
    ошибки (то, что раньше глоталось через `except Exception: pass`), необработанные исключения,
    предупреждения и ошибки Qt, исключения в фоновых потоках и жёсткие краши.
  • При выходе (или сразу при жёстком крахе) создаётся файл  Errors/log(ГГГГ-ММ-ДД ЧЧ-ММ-СС).txt  в корневой
    папке рядом с exe. Если за сессию не случилось ни одной ошибки — файл не создаётся.
  • Падение самого Qt/Python на уровне C (вылет без сообщения) ловит faulthandler: его след лежит во
    временном файле Errors/.native.tmp и при следующем запуске превращается в обычный лог.
  • Одинаковые ошибки не раздувают файл: повтор считается («повторилась ещё N раз»).

Использование:
    errorlog.init(ROOT_DIR, APP_VERSION)    # один раз при старте
    errorlog.silent()                       # внутри `except Exception:` вместо `pass`
    errorlog.note("где", exc)               # тихая ошибка с пояснением
    errorlog.finish()                       # при нормальном выходе (зовётся и из atexit)

Файл кладётся рядом с games.py / ui.py (assets/code/).
"""

from __future__ import annotations

import atexit
import datetime
import faulthandler
import os
import platform
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

ERRORS_DIR_NAME = "Errors"
NATIVE_TMP_NAME = ".native.tmp"
MAX_ENTRIES = 300  # разных ошибок на сессию (дальше только счётчик)
MAX_TEXT = 6_000  # символов на одну запись

_lock = threading.RLock()
_root: Path | None = None
_version = "?"
_started = datetime.datetime.now()
_entries: list[dict[str, Any]] = []
_by_sig: dict[str, dict[str, Any]] = {}
_quick: dict[str, dict[str, Any]] = {}  # быстрый ключ (тип+место) -> та же запись
_dropped = 0
_crashed = False
_written: Path | None = None
_native_fh = None
_initialized = False
_prev_excepthook = None

# Шум Qt, который не является ошибкой Георга.
_QT_IGNORE = (
    "propagateSizeHints",
    "QWindowsContext: OleInitialize",
    "libpng warning",
    "QSoundEffect(qaudio)",
)


def _now_str() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")


def _short(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n…(обрезано)"


def _add(kind: str, where: str, text: str) -> None:
    global _dropped
    sig = f"{kind}|{where}|{text.splitlines()[-1] if text else ''}"
    with _lock:
        known = _by_sig.get(sig)
        if known is not None:
            known["count"] += 1
            return
        if len(_entries) >= MAX_ENTRIES:
            _dropped += 1
            return
        entry = {"time": _now_str(), "kind": kind, "where": where, "text": _short(text), "count": 1}
        _entries.append(entry)
        _by_sig[sig] = entry


def _location(tb) -> str:
    """Последний кадр трассировки: «файл:строка в функции»."""
    last = None
    for frame in traceback.extract_tb(tb):
        last = frame
    if last is None:
        return "?"
    return f"{Path(last.filename).name}:{last.lineno} в {last.name}()"


def note(where: str, exc: BaseException | None = None, text: str = "") -> None:
    """Тихая ошибка: приложение продолжает работать."""
    try:
        if exc is not None:
            body = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
            if text:
                body = f"{text}\n{body}"
        else:
            body = text
        _add("тихая ошибка", where, body)
    except Exception:  # сам журнал никогда не должен ронять приложение
        pass


def silent() -> None:
    """Зовётся внутри `except Exception:` вместо `pass`: записывает текущее исключение (повторы — счётчиком)."""
    try:
        etype, exc, tb = sys.exc_info()
        if exc is None:
            return
        where = _location(tb)
        quick = f"тихая ошибка|{where}|{etype.__name__}"
        with _lock:
            known = _quick.get(quick)
            if known is not None:  # такую уже писали: форматировать трассировку заново незачем
                known["count"] += 1
                return
        body = "".join(traceback.format_exception(etype, exc, tb)).rstrip()
        _add("тихая ошибка", where, body)
        with _lock:
            sig = f"тихая ошибка|{where}|{body.splitlines()[-1] if body else ''}"
            if sig in _by_sig:
                _quick[quick] = _by_sig[sig]
    except Exception:
        pass


def _excepthook(etype, exc, tb) -> None:
    """Необработанное исключение (например, в слоте Qt). Приложение живёт дальше, но запись пишем сразу."""
    try:
        body = "".join(traceback.format_exception(etype, exc, tb)).rstrip()
        _add("необработанное исключение", _location(tb), body)
        _write_file(reason="необработанное исключение (приложение продолжило работу)", keep_open=True)
    except Exception:
        pass


def _thread_excepthook(args) -> None:
    try:
        body = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)).rstrip()
        name = args.thread.name if args.thread else "?"
        _add("ошибка в потоке", f"поток {name}: {_location(args.exc_traceback)}", body)
    except Exception:
        pass


def _unraisable_hook(unraisable) -> None:
    try:
        exc = unraisable.exc_value
        body = "".join(
            traceback.format_exception(unraisable.exc_type, exc, unraisable.exc_traceback)
        ).rstrip()
        _add("неподнятое исключение", str(unraisable.err_msg or "?"), body)
    except Exception:
        pass


def _install_qt_handler() -> None:
    try:
        from PyQt6.QtCore import QtMsgType, qInstallMessageHandler
    except Exception:
        return

    def handler(mode, context, message) -> None:
        try:
            if mode in (QtMsgType.QtDebugMsg, QtMsgType.QtInfoMsg):
                return
            msg = str(message)
            if any(s in msg for s in _QT_IGNORE):
                return
            kind = {
                QtMsgType.QtWarningMsg: "предупреждение Qt",
                QtMsgType.QtCriticalMsg: "ошибка Qt",
                QtMsgType.QtFatalMsg: "фатальная ошибка Qt",
            }.get(mode, "сообщение Qt")
            where = ""
            if context is not None and getattr(context, "file", None):
                where = f"{Path(str(context.file)).name}:{context.line}"
            _add(kind, where or "Qt", msg)
            if mode == QtMsgType.QtFatalMsg:
                _write_file(reason="фатальная ошибка Qt", keep_open=False)
        except Exception:
            pass

    qInstallMessageHandler(handler)


def _recover_native_crash(errors_dir: Path) -> None:
    """Если прошлая сессия упала на уровне C — превращаем след faulthandler в обычный лог."""
    tmp = errors_dir / NATIVE_TMP_NAME
    try:
        if tmp.is_file() and tmp.stat().st_size > 0:
            stamp = datetime.datetime.fromtimestamp(tmp.stat().st_mtime).strftime("%Y-%m-%d %H-%M-%S")
            target = _unique_path(errors_dir, f"log({stamp})")
            body = tmp.read_text(encoding="utf-8", errors="replace")
            target.write_text(
                "GeorgDesktop: прошлая сессия оборвалась жёстким крахом (вылет на уровне Qt/Python).\n"
                "Ниже — след, который успел записать faulthandler.\n\n" + body,
                encoding="utf-8",
            )
        if tmp.exists():
            tmp.unlink()
    except OSError:
        pass


def _unique_path(errors_dir: Path, stem: str) -> Path:
    path = errors_dir / f"{stem}.txt"
    n = 2
    while path.exists():
        path = errors_dir / f"{stem}-{n}.txt"
        n += 1
    return path


def init(root_dir: Path, version: str) -> None:
    """Ставит перехватчики. Папка Errors/ создаётся лишь тогда, когда в неё есть что записать."""
    global _root, _version, _initialized, _prev_excepthook, _native_fh
    if _initialized:
        return
    _initialized = True
    _root = Path(root_dir)
    _version = version
    errors_dir = _root / ERRORS_DIR_NAME
    _recover_native_crash(errors_dir)

    _prev_excepthook = sys.excepthook
    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook
    sys.unraisablehook = _unraisable_hook
    _install_qt_handler()
    atexit.register(finish)

    try:  # жёсткие краши на уровне C: след пишется во временный файл, который на нормальном выходе удаляется
        errors_dir.mkdir(parents=True, exist_ok=True)
        _native_fh = open(errors_dir / NATIVE_TMP_NAME, "w", encoding="utf-8")
        faulthandler.enable(file=_native_fh, all_threads=True)
    except Exception:
        _native_fh = None


def mark_crash(exc: BaseException | None = None, where: str = "main") -> None:
    """Жёсткий крах всего приложения (исключение вылетело из главного цикла)."""
    global _crashed
    _crashed = True
    if exc is not None:
        body = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
        _add("КРАШ", where, body)
    _write_file(reason="КРАШ приложения", keep_open=False)


def _header(reason: str) -> str:
    now = datetime.datetime.now()
    try:
        from PyQt6.QtCore import PYQT_VERSION_STR, QT_VERSION_STR

        qt = f"Qt {QT_VERSION_STR}, PyQt {PYQT_VERSION_STR}"
    except Exception:
        qt = "Qt ?"
    return (
        f"GeorgDesktop {_version}: журнал ошибок сессии\n"
        f"Запуск: {_started:%Y-%m-%d %H:%M:%S}\n"
        f"Запись: {now:%Y-%m-%d %H:%M:%S}  ({reason})\n"
        f"Система: {platform.platform()} · Python {platform.python_version()} · {qt}\n"
        f"Режим: {'exe' if getattr(sys, 'frozen', False) else 'скрипт'}\n"
        f"{'=' * 60}\n"
    )


def _render(reason: str) -> str:
    parts = [_header(reason)]
    for e in _entries:
        repeat = f"  (повторилась ещё {e['count'] - 1} раз)" if e["count"] > 1 else ""
        parts.append(f"[{e['time']}] {e['kind'].upper()} · {e['where']}{repeat}\n{e['text']}\n")
    if _dropped:
        parts.append(f"… и ещё {_dropped} других ошибок не поместились в журнал.\n")
    return "\n".join(parts)


def _write_file(reason: str, keep_open: bool) -> Path | None:
    """Пишет Errors/log(дата).txt. keep_open=True — сессия продолжается: следующий вызов перезапишет тот же файл."""
    global _written
    with _lock:
        if not _entries or _root is None:
            return None
        try:
            errors_dir = _root / ERRORS_DIR_NAME
            errors_dir.mkdir(parents=True, exist_ok=True)
            if _written is None:
                stamp = datetime.datetime.now().strftime("%Y-%m-%d %H-%M-%S")
                _written = _unique_path(errors_dir, f"log({stamp})")
            _written.write_text(_render(reason), encoding="utf-8")
            return _written
        except OSError:
            return None


def finish() -> Path | None:
    """Нормальный выход: пишем журнал, если за сессию были ошибки, и убираем временный native-файл."""
    global _native_fh
    path = _write_file(reason="обычный выход" if not _crashed else "после краха", keep_open=False)
    if _native_fh is not None:
        try:
            faulthandler.disable()
            _native_fh.close()
            tmp = (_root or Path(".")) / ERRORS_DIR_NAME / NATIVE_TMP_NAME
            if tmp.exists() and tmp.stat().st_size == 0:
                tmp.unlink()
            elif tmp.exists() and not _crashed:
                tmp.unlink()  # на нормальном выходе в нём только мусор отладки
        except Exception:
            pass
        _native_fh = None
    errors_dir = (_root or Path(".")) / ERRORS_DIR_NAME
    try:  # пустая папка Errors/ после чистой сессии не нужна
        if errors_dir.is_dir() and not any(errors_dir.iterdir()):
            errors_dir.rmdir()
    except OSError:
        pass
    return path


def entry_count() -> int:
    return len(_entries)
