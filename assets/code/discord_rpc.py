"""Discord Rich Presence для GeorgDesktop.

Показывает в профиле Discord «Играет в GeorgDesktop», уровень, серию заходов
и при активном лобби — размер группы и кнопку «Присоединиться».
Работает в фоновом потоке, полностью молча: если pypresence не установлен или
Discord закрыт — ничего не выводится, Георг просто пробует снова позже.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from PyQt6.QtCore import QObject, pyqtSignal

CLIENT_ID = "1572352025981624494"
LARGE_IMAGE = "georg_icon"
REPO_URL = "https://github.com/rectusik/GeorgDesktop-Game"
DOWNLOAD_URL = "https://github.com/rectusik/GeorgDesktop-Game/releases/latest"
# Необязательные поля: у старого pypresence их нет (TypeError) — тогда отправляем без них, RPC не падает.
OPTIONAL_ACTIVITY_KEYS = ("large_url", "small_url", "details_url", "buttons")

UPDATE_INTERVAL_S = 15.0  # Discord принимает не чаще одного обновления в 15 секунд
POLL_TIMEOUT_S = 0.2  # как часто читаем входящие IPC-события (включая ACTIVITY_JOIN)
RETRY_INTERVAL_S = 30.0  # пауза, если Discord не запущен


@dataclass(frozen=True)
class DiscordStatus:
    """Состояние активности для Discord Rich Presence."""

    details: str
    state: str
    party_id: str | None = None
    party_size: tuple[int, int] | None = None
    join_secret: str | None = None
    small_image: str | None = None  # прямая ссылка на картинку текущего скина
    small_text: str | None = None  # подпись к маленькой иконке (название скина)


class DiscordRPC(QObject):
    """Мост между фоновым потоком pypresence и главным потоком PyQt6."""

    join_requested = pyqtSignal(str)

    def __init__(self, get_status: Callable[[], DiscordStatus]) -> None:
        super().__init__()
        self._get_status = get_status
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_at = int(time.time())

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        try:
            import pypresence  # noqa: F401
        except ImportError:
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(self._stop,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _on_activity_join(self, payload: Any) -> None:
        """Вызывается pypresence при клике друга по кнопке «Присоединиться»."""
        secret = ""
        if isinstance(payload, dict):
            raw_secret = payload.get("secret")
            if isinstance(raw_secret, str):
                secret = raw_secret.strip()
        if secret:
            self.join_requested.emit(secret)

    @staticmethod
    def _build_activity_kwargs(status: DiscordStatus, started_at: int) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "details": status.details[:128],
            "state": status.state[:128],
            "large_image": LARGE_IMAGE,
            "large_text": "GeorgDesktop",
            "start": started_at,
            # Клик по большой/маленькой иконке и по заголовку ведёт на GitHub игры.
            "large_url": REPO_URL,
            "small_url": REPO_URL,
            "details_url": REPO_URL,
        }
        if status.small_image:
            kwargs["small_image"] = status.small_image[:256]
            kwargs["small_text"] = (status.small_text or "GeorgDesktop")[:128]
        has_party = (
            bool(status.party_id)
            and status.party_size is not None
            and len(status.party_size) == 2
        )
        if has_party and status.party_id and status.party_size is not None:
            current_size, max_size = int(status.party_size[0]), int(status.party_size[1])
            if 1 <= current_size <= max_size and max_size > 0:
                party_id = status.party_id[:128]
                kwargs["party_id"] = party_id
                kwargs["party_size"] = [current_size, max_size]
                if status.join_secret and current_size < max_size:
                    join_secret = status.join_secret[:128]
                    if join_secret == party_id:
                        join_secret = f"join:{join_secret}"[:128]
                    kwargs["join"] = join_secret
        if "join" not in kwargs:  # кнопка «Присоединиться» от join_secret и наша кнопка вместе не уживаются
            kwargs["buttons"] = [{"label": "📥 Скачать GeorgDesktop", "url": DOWNLOAD_URL}]
        return kwargs

    @staticmethod
    def _set_activity_safe(client: Any, kwargs: dict[str, Any]) -> None:
        """Отправляет активность; на старом pypresence без *_url и buttons повторяет без них (RPC не падает)."""
        try:
            client.set_activity(**kwargs)
        except TypeError:
            client.set_activity(**{k: v for k, v in kwargs.items() if k not in OPTIONAL_ACTIVITY_KEYS})

    def _run(self, stop: threading.Event) -> None:
        try:
            from pypresence import Client
        except Exception:
            return

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        client: Any = None
        last_signature: tuple[Any, ...] | None = None
        last_update_at = 0.0

        while not stop.is_set():
            try:
                if client is None:
                    client = Client(CLIENT_ID, loop=loop)
                    client.start()
                    client.register_event("ACTIVITY_JOIN", self._on_activity_join)
                    last_signature = None
                    last_update_at = 0.0

                now = time.monotonic()
                status = self._get_status()
                kwargs = self._build_activity_kwargs(status, self._started_at)
                signature = (
                    kwargs.get("details"),
                    kwargs.get("state"),
                    kwargs.get("party_id"),
                    tuple(kwargs["party_size"]) if "party_size" in kwargs else None,
                    kwargs.get("join"),
                    kwargs.get("small_image"),
                    "buttons" in kwargs,
                )

                if signature != last_signature or (now - last_update_at) >= UPDATE_INTERVAL_S:
                    self._set_activity_safe(client, kwargs)
                    last_signature = signature
                    last_update_at = now

                try:
                    loop.run_until_complete(
                        asyncio.wait_for(client.read_output(), timeout=POLL_TIMEOUT_S)
                    )
                except (asyncio.TimeoutError, TimeoutError):
                    pass
            except Exception:
                if client is not None:
                    try:
                        client.clear_activity()
                    except Exception:
                        pass
                    try:
                        client.close()
                    except Exception:
                        pass
                client = None
                last_signature = None
                stop.wait(RETRY_INTERVAL_S)

        if client is not None:
            try:
                client.clear_activity()
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass
        try:
            loop.close()
        except Exception:
            pass