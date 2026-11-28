"""P2P-мультиплеер Георга через встроенные UDP-сокеты (JSON-пакеты), до 5 игроков.

Топология «звезда»: хост открывает UDP-порт (подходит для Radmin VPN), клиенты
подключаются по IP:порт. Хост ретранслирует состояния всех участников каждому клиенту
и пересылает адресные пакеты (поле "to") между клиентами.

Ключи self.peers (dict[tuple[str, int], dict]):
  • у хоста — реальный UDP-адрес клиента (ip, port);
  • у клиента — адрес хоста для самого хоста и (pid, 0) для друзей, пришедших через ретрансляцию.

Адаптивная частота синхронизации: первые 30 с после создания/входа в лобби интервал 300 мс, пока хост
меряет RTT (пакеты rtt/rtt_r, а также ts в ping/pong). Дальше хост раз в несколько секунд пересчитывает
интервал по худшему RTT в лобби и рассылает его клиентам в полях sync_ms (state/pong).

Кооп «Слова на двоих»: join_req / join_resp -> coop_word_start -> coop_word_move* -> coop_word_end.
Важные кооп-пакеты отправляются трижды (дедупликация по session и номеру хода).
"""

from __future__ import annotations

import json
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QGuiApplication, QIcon, QMouseEvent
from PyQt6.QtWidgets import QInputDialog, QLabel, QMenu, QVBoxLayout, QWidget

from pet import get_cached_sprite
from skins_data import DEFAULT_SKIN_ID, SKINS, normalize_skin_id
from ui import clamp_to_screen

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController
    from pet import GeorgPetState
    from ui import GeorgUI

MAX_PLAYERS = 5
MAX_REMOTE_PEERS = MAX_PLAYERS - 1
PEER_TIMEOUT_S = 5.0
HANDSHAKE_WARN_MS = 3_000
SYNC_BASE_MS = 300  # безопасный базовый интервал (~3.3 FPS): первые 30 с и при плохой связи
SYNC_INTERVAL_MS = SYNC_BASE_MS
SYNC_MIN_MS = 30  # границы для sync_ms из сети
SYNC_MAX_MS = 400
ADAPT_GRACE_S = 30.0  # столько секунд после создания/входа в лобби держим базовый интервал
ADAPT_RECOMPUTE_S = 4.0  # как часто хост пересчитывает интервал
ADAPT_TICK_MS = 1_000  # как часто применяем интервал к sync_timer
RTT_PROBE_MS = 1_000  # эхо-пакеты замера RTT
RTT_EMA_ALPHA = 0.3  # сглаживание RTT
RTT_MIN_SAMPLES = 3  # замеров на игрока, чтобы доверять его пингу
RTT_STALE_S = 10.0  # замер старше — считаем связь сомнительной
RTT_GOOD_MS = 60.0  # < 60 мс — 20–30 FPS
RTT_BAD_MS = 150.0  # > 150 мс — 3–5 FPS
NEW_PEER_CAP_MS = 100  # пока у нового игрока нет замеров, быстрее 10 FPS не идём
ALLOWED_SKINS = tuple(skin.skin_id for skin in SKINS)

# Подарки: 1 Золотой мандарин другу, кулдаун 10 минут.
GIFT_AMOUNT = 1
GIFT_COOLDOWN_S = 10 * 60
HELLO_COOLDOWN_S = 4.0  # «привет» другу не чаще раза в 4 с (и приём тоже)
FEED_COOLDOWN_S = 6.0  # мандарин другу не чаще раза в 6 с
CHAT_MAX_LEN = 300
GIFT_COSTS_SENDER = True  # True — мандарин списывается у дарящего; False — дарится «из воздуха»
SLEEP_FRAMES = {  # anim из пакета state -> файл спрайта (включая «ест мандарин»)
    "eat": "georg_eat.png",
    "sleep1": "georg_sleep1.png",
    "sleep2": "georg_sleep2.png",
    "sleep3": "georg_sleep3.png",
}


def get_local_ipv4_addresses() -> list[str]:
    """Возвращает локальные IPv4-адреса машины (включая интерфейс Radmin VPN)."""
    ips: set[str] = {"127.0.0.1"}
    try:
        host_info = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        for item in host_info:
            ip = item[4][0]
            if ip and not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(ips)


def is_external_or_virtual_ipv4(ip: str) -> bool:
    """True, если адрес не loopback/RFC1918-LAN (например, Radmin VPN 26.* или внешний IPv4)."""
    raw = ip.strip()
    parts = raw.split(".")
    if len(parts) != 4:
        return False
    try:
        octets = [int(p) for p in parts]
    except ValueError:
        return False
    if any(o < 0 or o > 255 for o in octets):
        return False
    o0, o1 = octets[0], octets[1]
    if o0 == 127 or o0 == 0 or o0 >= 224:
        return False
    if o0 == 10:
        return False
    if o0 == 192 and o1 == 168:
        return False
    if o0 == 172 and 16 <= o1 <= 31:
        return False
    if o0 == 169 and o1 == 254:
        return False
    return True


def sync_interval_for_rtt(worst_rtt_ms: float) -> int:
    """Интервал синхронизации по худшему пингу в лобби.

    < 60 мс: 35–50 мс (20–30 FPS); 60–150 мс: 70–100 мс (10–15 FPS); > 150 мс: 200–300 мс (3–5 FPS).
    """
    rtt = max(0.0, float(worst_rtt_ms))
    if rtt < RTT_GOOD_MS:
        return int(round(35 + 15 * rtt / RTT_GOOD_MS))
    if rtt <= RTT_BAD_MS:
        return int(round(70 + 30 * (rtt - RTT_GOOD_MS) / (RTT_BAD_MS - RTT_GOOD_MS)))
    return int(round(min(300.0, 200.0 + (rtt - RTT_BAD_MS))))


def _to_int(value: object, default: int) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


class FriendPetWindow(QWidget):
    """Прозрачное окно Георга одного друга в P2P-сессии."""

    def __init__(self, manager: "MultiplayerManager", peer_key: tuple[str, int]) -> None:
        super().__init__()
        self.manager = manager
        self.peer_key = peer_key
        self.sprite_key: tuple[str, str, int, float] | None = None
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        self.pic_label = QLabel(self)
        self.pic_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pic_label.setScaledContents(False)
        layout.addWidget(self.pic_label)

        self.nick_label = QLabel("друг", self)
        self.nick_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.nick_label.setStyleSheet(
            "background: #333333; color: #FFFFFF; font-size: 9pt; font-weight: bold; padding: 1px 4px;"
        )
        layout.addWidget(self.nick_label)

        self.boost_label = QLabel("", self)  # бустер друга: яркая плашка, видна на любом фоне
        self.boost_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.boost_label.hide()
        layout.addWidget(self.boost_label)

        self.status_label = QLabel("", self)
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setStyleSheet(
            "background: #222222; color: #FFFFFF; font-size: 8pt; padding: 1px 4px;"
        )
        self.status_label.hide()
        layout.addWidget(self.status_label)

        self._drag_offset = None
        self._moved = False

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self.manager.on_friend_window_moved(self.peer_key)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if self.manager.pvp_hit_if_dueling(self.peer_key) or self.manager.coop_hit_if_hunting(
                self.peer_key
            ):
                self._drag_offset = None
                self._moved = True  # клик ушёл в ПВП или в ловлю Георгов: ни перетаскивания, ни «привета»
                return
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
            self._moved = False
        elif event.button() == Qt.MouseButton.RightButton:
            self.manager.open_friend_menu(self.peer_key, event.globalPosition().toPoint())

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None:
            self._moved = True
            self.move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
            if not self._moved:
                self.manager.on_friend_clicked(self.peer_key)


class MultiplayerManager(QObject):
    """P2P-синхронизация Георга по UDP (JSON-пакеты), до 5 игроков."""

    packet_received = pyqtSignal(dict, tuple)

    def __init__(
        self,
        controller: "GeorgAppController",
        pet: "GeorgPetState",
        ui: "GeorgUI",
    ) -> None:
        super().__init__()
        self.controller = controller
        self.pet = pet
        self.ui = ui

        self.my_pid: str = uuid.uuid4().hex[:8]
        self.active: bool = False
        self.is_host: bool = False
        self.connected: bool = False  # для клиента: хендшейк с хостом выполнен
        self.sock: socket.socket | None = None
        self.host_addr: tuple[str, int] | None = None
        self.host_pid: str = ""
        self.host_last_seen: float = 0.0
        self.peers: dict[tuple[str, int], dict] = {}
        self.party_id: str | None = None
        self.lobby_ip: str | None = None
        self.lobby_port: int | None = None
        self.radmin_warning_active: bool = False

        self._stop_event = threading.Event()
        self._session_token = 0
        self._seen_gifts: list[str] = []
        self._seen_feeds: list[str] = []
        self._seen_chat: list[str] = []
        self._hello_sent: dict[str, float] = {}
        self._hello_got: dict[str, float] = {}
        self._feed_sent: dict[str, float] = {}
        # Чат: история по каналам ("all" — общий, иначе pid друга) и непрочитанные
        self.chat_history: dict[str, list[tuple[float, str, str, bool]]] = {}
        self.chat_unread: dict[str, int] = {}
        self.chat_window = None  # id уже принятых подарков (пакеты шлются повторно)
        self._gift_from: dict[str, float] = {}  # pid дарителя -> время последнего принятого подарка

        # Адаптивная частота синхронизации
        self._session_started: float = time.monotonic()
        self._adaptive_ms: int = SYNC_BASE_MS  # хост: рекомендованный интервал для всех
        self._host_sync_ms: int = SYNC_BASE_MS  # клиент: что рекомендует хост
        self._last_recompute: float = 0.0
        self.my_rtt_ms: float | None = None  # клиент: свой пинг до хоста (ping/pong)

        self.packet_received.connect(self._handle_packet)

        self.sync_timer = QTimer(self)
        self.sync_timer.timeout.connect(self.send_state)
        self.cleanup_timer = QTimer(self)
        self.cleanup_timer.timeout.connect(self._cleanup_peers)
        self.rtt_timer = QTimer(self)  # эхо-пакеты замера RTT
        self.rtt_timer.timeout.connect(self._probe_rtt)
        self.adapt_timer = QTimer(self)  # применяет интервал к sync_timer
        self.adapt_timer.timeout.connect(self._apply_sync_interval)

    # --- Меню ---

    def populate_menu(self, menu: QMenu) -> None:
        menu.addAction("🟢 Создать лобби (Хост UDP)", self.create_lobby)
        menu.addAction("🔗 Войти в лобби (по IP)", self.join_lobby)
        if self.active:
            friends = self._friend_list()
            players = len(friends) + 1
            info = menu.addAction(f"👥 Игроков в лобби: {players}/{MAX_PLAYERS}")
            info.setEnabled(False)
            net = menu.addAction(self.net_status_text())
            net.setEnabled(False)
            menu.addAction("🔴 Закрыть лобби", lambda: self.close_lobby(silent=False))

    def open_menu(self) -> None:
        menu = QMenu()
        self.populate_menu(menu)
        menu.exec(self.ui.mapToGlobal(self.ui.rect().center()))

    # --- Публичный интерфейс для лобби слов и чата ---

    def send_to(self, pid: str, payload: dict[str, object], burst: bool = False) -> None:
        self._send_to_pid(pid, payload, burst=burst)

    def peer_name(self, pid: str) -> str:
        for peer in self.peers.values():
            if peer.get("pid") == pid:
                return str(peer.get("name", "друг"))
        return "друг"

    def has_peer(self, pid: str) -> bool:
        return self._addr_of_pid(pid) is not None

    def friend_pids(self) -> list[tuple[str, str]]:
        """[(pid, ник)] друзей, которые сейчас в лобби."""
        return [(str(p["pid"]), str(p["name"])) for _, p in self._friend_list()]

    def peer_skin(self, pid: str) -> str:
        for peer in self.peers.values():
            if peer.get("pid") == pid:
                return normalize_skin_id(peer.get("state", {}).get("skin", DEFAULT_SKIN_ID))
        return DEFAULT_SKIN_ID

    def _broadcast_burst(self, payload: dict[str, object], exclude: tuple[str, int] | None = None) -> None:
        self._broadcast(payload, exclude=exclude)
        for delay in (120, 320):
            QTimer.singleShot(delay, lambda p=payload, e=exclude: self._broadcast(p, exclude=e))

    def _friend_list(self) -> list[tuple[tuple[str, int], dict]]:
        return sorted(self.peers.items(), key=lambda kv: str(kv[1].get("name", "")))

    # --- Discord Rich Presence Helpers ---

    def _pick_host_ip(self) -> tuple[str, bool]:
        """Возвращает (ip, is_routable_or_radmin)."""
        ips = get_local_ipv4_addresses()
        radmin_ip = next((ip for ip in ips if ip.startswith("26.")), None)
        if radmin_ip is not None:
            return radmin_ip, True
        external_ip = next((ip for ip in ips if is_external_or_virtual_ipv4(ip)), None)
        if external_ip is not None:
            return external_ip, True
        fallback = next((ip for ip in ips if not ip.startswith("127.")), ips[0])
        return fallback, False

    def get_discord_party_info(self) -> tuple[str, str | None] | None:
        """Возвращает (party_id, join_secret_or_none) для активного лобби."""
        if not self.active or not self.party_id:
            return None
        if self.is_host and self.radmin_warning_active:
            return self.party_id, None
        if self.lobby_ip and self.lobby_port and is_external_or_virtual_ipv4(self.lobby_ip):
            return self.party_id, f"{self.lobby_ip}:{self.lobby_port}"
        return self.party_id, None

    # --- Создание/вход ---

    def _open_session(
        self,
        sock: socket.socket,
        is_host: bool,
        host_addr: tuple[str, int] | None,
        party_id: str | None = None,
        lobby_ip: str | None = None,
        lobby_port: int | None = None,
    ) -> None:
        self.sock = sock
        self.is_host = is_host
        self.host_addr = host_addr
        self.host_pid = ""
        self.host_last_seen = time.monotonic()
        self.connected = is_host
        self.active = True
        self.peers = {}
        self.party_id = party_id or uuid.uuid4().hex[:16]
        self.lobby_ip = lobby_ip
        self.lobby_port = lobby_port
        self.radmin_warning_active = False
        self._session_token += 1

        self._stop_event = threading.Event()
        threading.Thread(
            target=self._recv_loop, args=(sock, self._stop_event), daemon=True
        ).start()
        self._session_started = time.monotonic()
        self._last_recompute = self._session_started
        self._adaptive_ms = SYNC_BASE_MS
        self._host_sync_ms = SYNC_BASE_MS
        self.my_rtt_ms = None
        self.sync_timer.start(SYNC_BASE_MS)  # первые 30 с — безопасные 300 мс
        self.cleanup_timer.start(1_000)
        self.rtt_timer.start(RTT_PROBE_MS)
        self.adapt_timer.start(ADAPT_TICK_MS)

    def create_lobby(self) -> None:
        self.close_lobby(silent=True)
        port, ok = QInputDialog.getInt(
            None,
            "🌐 Создать P2P-лобби",
            "UDP-порт (для Radmin VPN):",
            value=self.pet.last_mp_port or 50555,
            min=1024,
            max=65535,
        )
        if not ok:
            return

        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", port))
            sock.settimeout(0.2)
        except OSError as exc:
            self.ui.show_bubble(f"⚠️ Не удалось открыть порт {port}: {exc}", duration_ms=6_000)
            return

        ips = get_local_ipv4_addresses()
        best, has_valid_net = self._pick_host_ip()
        party_id = uuid.uuid4().hex[:16]
        self._open_session(
            sock,
            is_host=True,
            host_addr=None,
            party_id=party_id,
            lobby_ip=best if has_valid_net else None,
            lobby_port=port if has_valid_net else None,
        )
        self.pet.last_mp_port = port
        self.controller.save_state()

        QGuiApplication.clipboard().setText(f"{best}:{port}")
        if not has_valid_net:
            self.radmin_warning_active = True
            self.ui.show_bubble(
                '⚠️ Radmin VPN не запущен — кнопка "Присоединиться" в Discord отключена.\n'
                f"Локальный адрес {best}:{port} скопирован в буфер.",
                duration_ms=12_000,
            )
            return

        self.ui.show_bubble(
            f"🌐 Лобби создано (до {MAX_PLAYERS} игроков)!\n"
            f"{best}:{port} — скопировано в буфер.\n"
            f"Все адреса: {', '.join(ips)}",
            duration_ms=12_000,
        )

    def connect_to_host(self, host_ip: str, port: int) -> str | None:
        """Подключает клиента к хосту по IP и UDP-порту. Возвращает текст ошибки или None."""
        cleaned_ip = host_ip.strip()
        if not cleaned_ip or not (1024 <= port <= 65535):
            return "Некорректный адрес или порт хоста."

        self.close_lobby(silent=True)
        try:
            resolved = socket.gethostbyname(cleaned_ip)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("0.0.0.0", 0))
            sock.settimeout(0.2)
        except OSError as exc:
            return f"Не удалось подключиться к {cleaned_ip}:{port}: {exc}"

        self._open_session(
            sock,
            is_host=False,
            host_addr=(resolved, port),
            party_id=None,
            lobby_ip=resolved if is_external_or_virtual_ipv4(resolved) else None,
            lobby_port=port,
        )
        self.pet.last_mp_host = cleaned_ip
        self.pet.last_mp_port = port
        self.controller.save_state()

        self._send_ping()
        token = self._session_token
        QTimer.singleShot(HANDSHAKE_WARN_MS, lambda: self._check_handshake(token))
        self.ui.show_bubble(f"🔗 Подключаюсь к {cleaned_ip}:{port}...", duration_ms=2_500)
        return None

    def join_lobby(self) -> None:
        self.close_lobby(silent=True)
        host_ip, ok = QInputDialog.getText(
            None,
            "🔗 Войти в P2P-лобби",
            "Введи IP хоста (например, IP из Radmin VPN):",
            text=self.pet.last_mp_host or "127.0.0.1",
        )
        if not ok or not host_ip.strip():
            return
        host_ip = host_ip.strip()

        port, ok2 = QInputDialog.getInt(
            None,
            "🔗 Порт лобби",
            "UDP-порт хоста:",
            value=self.pet.last_mp_port or 50555,
            min=1024,
            max=65535,
        )
        if not ok2:
            return

        err = self.connect_to_host(host_ip, port)
        if err:
            self.ui.show_bubble(f"⚠️ {err}", duration_ms=6_000)

    def _check_handshake(self, token: int) -> None:
        if token == self._session_token and self.active and not self.is_host and not self.connected:
            self.ui.show_bubble(
                "⚠️ Хост не отвечает. Проверь IP, порт и что лобби создано.",
                duration_ms=6_000,
            )

    # --- Сеть: приём/отправка ---

    def _recv_loop(self, sock: socket.socket, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                if stop.is_set():
                    break
                stop.wait(0.05)  # например, WSAECONNRESET — не крутим CPU впустую
                continue
            try:
                msg = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(msg, dict):
                self.packet_received.emit(msg, addr)

    def _sendto(self, addr: tuple[str, int], payload: dict[str, object]) -> None:
        if not self.active or self.sock is None:
            return
        try:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.sock.sendto(raw, addr)
        except OSError:
            pass

    def _broadcast(self, payload: dict[str, object], exclude: tuple[str, int] | None = None) -> None:
        """Хост: отправляет пакет всем подключённым клиентам."""
        if not self.active or self.sock is None:
            return
        try:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            return
        for addr in list(self.peers):
            if addr != exclude:
                try:
                    self.sock.sendto(raw, addr)
                except OSError:
                    pass

    def _base(self) -> dict[str, object]:
        return {"pid": self.my_pid, "name": self.pet.user_name, "host": self.is_host}

    def _send_ping(self) -> None:
        if self.host_addr is not None:
            self._sendto(self.host_addr, {"type": "ping", "ts": time.monotonic(), **self._base()})

    def _addr_of_pid(self, pid: str) -> tuple[str, int] | None:
        for addr, peer in self.peers.items():
            if peer.get("pid") == pid:
                return addr
        return None

    def _dispatch_to(self, pid: str, packet: dict[str, object]) -> None:
        if not self.active:
            return
        if self.is_host:
            addr = self._addr_of_pid(pid)
            if addr is not None:
                self._sendto(addr, packet)
        elif self.host_addr is not None:
            self._sendto(self.host_addr, packet)  # хост перешлёт по полю "to"

    def _send_to_pid(self, pid: str, payload: dict[str, object], burst: bool = False) -> None:
        """Адресная отправка другу (напрямую от хоста или через хост-ретранслятор)."""
        packet = {**self._base(), **payload, "to": pid}
        self._dispatch_to(pid, packet)
        if burst:  # защита от потери UDP-пакетов: повторы, получатель дедуплицирует
            for delay in (120, 320):
                QTimer.singleShot(delay, lambda p=pid, k=packet: self._dispatch_to(p, k))

    def _state_packet(self) -> dict[str, object]:
        pos = self.ui.pos()
        if self.pet.sleeping:
            anim = f"sleep{self.pet.sleep_index}"
        elif self.pet.mp_eating:
            anim = "eat"
        else:
            anim = "idle"
        party_info = self.get_discord_party_info()
        return {
            "type": "state",
            **self._base(),
            "x": pos.x(),
            "y": pos.y(),
            "size": self.pet.current_size,
            "skin": self.pet.skin_name,
            "anim": anim,
            "sleeping": self.pet.sleeping,
            "sleep_forced": self.pet.sleep_forced,
            "status": self.pet.mp_status,
            "speech": self.pet.mp_speech_bubble,
            "level": self.pet.user_lvl,
            "xp": self.pet.user_xp,
            "next_xp": self.pet.next_lvl_xp,
            "boost": self.pet.xp_multiplier if self.pet.booster_timer.isActive() else 1,
            "boost_left": max(0, self.pet.booster_timer.remainingTime() // 1000),
            "sync_ms": self._adaptive_ms if self.is_host else SYNC_BASE_MS,
            "party_id": party_info[0] if party_info else None,
            "join_secret": party_info[1] if party_info else None,
        }

    # --- Адаптивная частота: замер RTT и подстройка sync_timer ---

    def _probe_rtt(self) -> None:
        """Хост шлёт каждому клиенту эхо-пакет с меткой времени; клиент слегка «пингует» хост (ts в ping/pong)."""
        if not self.active:
            return
        if self.is_host:
            packet = {"type": "rtt", "ts": time.monotonic(), **self._base()}
            for addr in list(self.peers):
                self._sendto(addr, packet)
        elif self.connected:
            self._send_ping()

    @staticmethod
    def _ema(old: float | None, new: float) -> float:
        return new if old is None else old + RTT_EMA_ALPHA * (new - old)

    def _record_peer_rtt(self, addr: tuple[str, int], echoed_ts: object, now: float) -> None:
        peer = self.peers.get(addr)
        if peer is None:
            return
        try:
            rtt_ms = (now - float(echoed_ts)) * 1000.0  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return
        if not 0.0 <= rtt_ms <= 5_000.0:
            return
        peer["rtt_ms"] = self._ema(peer.get("rtt_ms"), rtt_ms)
        peer["rtt_n"] = int(peer.get("rtt_n", 0)) + 1
        peer["rtt_at"] = now

    def _worst_and_avg_rtt(self, now: float) -> tuple[float, float] | None:
        """(худший, средний) RTT по игрокам с надёжными замерами; None — их нет."""
        rtts = [
            float(p["rtt_ms"])
            for p in self.peers.values()
            if p.get("rtt_ms") is not None
            and int(p.get("rtt_n", 0)) >= RTT_MIN_SAMPLES
            and now - float(p.get("rtt_at", 0.0)) <= RTT_STALE_S
        ]
        if not rtts:
            return None
        return max(rtts), sum(rtts) / len(rtts)

    def _recompute_adaptive(self, now: float) -> None:
        """Хост: интервал по худшему RTT. Нет замеров / связь сомнительная -> безопасные 300 мс."""
        self._last_recompute = now
        if not self.peers:
            self._adaptive_ms = SYNC_BASE_MS
            return
        stats = self._worst_and_avg_rtt(now)
        unmeasured = [
            p for p in self.peers.values()
            if int(p.get("rtt_n", 0)) < RTT_MIN_SAMPLES or now - float(p.get("rtt_at", 0.0)) > RTT_STALE_S
        ]
        if stats is None:
            self._adaptive_ms = SYNC_BASE_MS
            return
        target = sync_interval_for_rtt(stats[0])
        if unmeasured:
            long_silent = any(now - float(p.get("joined", now)) > ADAPT_GRACE_S for p in unmeasured)
            target = SYNC_BASE_MS if long_silent else max(target, NEW_PEER_CAP_MS)
        self._adaptive_ms = max(SYNC_MIN_MS, min(SYNC_MAX_MS, target))

    def _apply_sync_interval(self) -> None:
        if not self.active:
            return
        now = time.monotonic()
        if self.is_host and now - self._last_recompute >= ADAPT_RECOMPUTE_S:
            self._recompute_adaptive(now)
        in_grace = now - self._session_started < ADAPT_GRACE_S
        if in_grace or (not self.is_host and not self.connected):
            target = SYNC_BASE_MS
        elif self.is_host:
            target = self._adaptive_ms
        else:
            target = self._host_sync_ms
        if abs(self.sync_timer.interval() - target) >= 5:
            self.sync_timer.setInterval(target)

    def _read_sync_ms(self, msg: dict) -> None:
        """Клиент: рекомендация хоста из state/pong (мусор и старые хосты без поля игнорируются)."""
        if "sync_ms" in msg:
            self._host_sync_ms = max(SYNC_MIN_MS, min(SYNC_MAX_MS, _to_int(msg.get("sync_ms"), SYNC_BASE_MS)))

    def net_status_text(self) -> str:
        interval = max(1, self.sync_timer.interval())
        fps = round(1000 / interval)
        if self.is_host:
            stats = self._worst_and_avg_rtt(time.monotonic())
            if stats is None:
                return f"📶 Пинг: замеряю... · синхр. {fps} FPS"
            return f"📶 Пинг: макс {stats[0]:.0f} / ср. {stats[1]:.0f} мс · синхр. {fps} FPS"
        if self.my_rtt_ms is None:
            return f"📶 Пинг: замеряю... · синхр. {fps} FPS"
        return f"📶 Пинг до хоста: {self.my_rtt_ms:.0f} мс · синхр. {fps} FPS"

    def send_state(self) -> None:
        if not self.active:
            return
        if self.is_host:
            self._broadcast(self._state_packet())
        elif not self.connected:
            self._send_ping()  # пока нет pong — продолжаем хендшейк
        elif self.host_addr is not None:
            self._sendto(self.host_addr, self._state_packet())

    # --- Обработка пакетов (главный поток) ---

    def _handle_packet(self, msg: dict, addr: tuple) -> None:
        if not self.active or self.sock is None:
            return
        pid = str(msg.get("pid", ""))[:16]
        if not pid or pid == self.my_pid:
            return
        addr = (str(addr[0]), _to_int(addr[1], 0))
        mtype = str(msg.get("type", ""))
        now = time.monotonic()
        if self.is_host:
            self._handle_as_host(msg, mtype, pid, addr, now)
        else:
            self._handle_as_client(msg, mtype, pid, addr, now)

    def _handle_as_host(
        self, msg: dict, mtype: str, pid: str, addr: tuple[str, int], now: float
    ) -> None:
        peer = self.peers.get(addr)
        if peer is not None and peer["pid"] != pid:
            self._remove_peer(addr, announce=True)  # адрес занял другой клиент
            peer = None
        if peer is None:
            if mtype not in ("ping", "state"):
                return  # новых игроков пускаем только через хендшейк (state = тихое переподключение)
            old = self._addr_of_pid(pid)
            if old is not None:  # тот же клиент переподключился с другого порта
                self._remove_peer(old, announce=False)
            if len(self.peers) >= MAX_REMOTE_PEERS:
                self._sendto(addr, {"type": "full", **self._base()})
                return
            peer = {
                "pid": pid, "name": "друг", "last_seen": now, "state": {}, "window": None,
                "joined": now, "rtt_ms": None, "rtt_n": 0, "rtt_at": 0.0,
            }
            self.peers[addr] = peer
        peer["last_seen"] = now
        name = str(msg.get("name", "") or "")[:24]
        if name:
            peer["name"] = name

        to = str(msg.get("to", ""))
        if to and to != self.my_pid:
            target = self._addr_of_pid(to)  # ретрансляция адресного пакета другому клиенту
            if target is not None:
                self._sendto(target, msg)
            return

        if mtype == "ping":
            self._sendto(
                addr,
                {
                    "type": "pong",
                    "players": len(self.peers) + 1,
                    "ts": msg.get("ts"),  # клиент по нему считает свой RTT
                    "sync_ms": self._adaptive_ms,
                    **self._base(),
                },
            )
        elif mtype == "rtt_r":
            self._record_peer_rtt(addr, msg.get("ts"), now)
        elif mtype == "state":
            self._update_friend(addr, msg)
            self._broadcast(msg, exclude=addr)  # хост ретранслирует состояние остальным
        elif mtype == "leave":
            self._remove_peer(addr, announce=True)
        elif mtype == "chat" and not to:
            self._on_chat(msg, pid)  # общий чат: показываем у себя и пересылаем остальным
            self._broadcast(msg, exclude=addr)
        else:
            self._handle_direct(msg, mtype, pid)

    def _handle_as_client(
        self, msg: dict, mtype: str, pid: str, addr: tuple[str, int], now: float
    ) -> None:
        if self.host_addr is None:
            return
        if addr != self.host_addr:
            if mtype == "pong" and msg.get("host") and addr[1] == self.host_addr[1]:
                self.host_addr = addr  # у хоста несколько адресов — берём тот, с которого ответили
            else:
                return
        self.host_last_seen = now
        from_host = bool(msg.get("host"))
        if from_host:
            self.host_pid = pid

        if mtype == "pong":
            if from_host:
                self._read_sync_ms(msg)
                try:
                    rtt_ms = (now - float(msg.get("ts"))) * 1000.0  # type: ignore[arg-type]
                    if 0.0 <= rtt_ms <= 5_000.0:
                        self.my_rtt_ms = self._ema(self.my_rtt_ms, rtt_ms)
                except (TypeError, ValueError):
                    pass
            if not self.connected:
                self.connected = True
                players = _to_int(msg.get("players"), 2)
                self.ui.show_bubble(
                    f"🌐 Подключено! Игроков в лобби: {players}/{MAX_PLAYERS}", duration_ms=4_000
                )
        elif mtype == "full":
            self.ui.show_bubble(
                f"⚠️ Лобби заполнено (максимум {MAX_PLAYERS} игроков).", duration_ms=5_000
            )
            self.close_lobby(silent=True)
        elif mtype == "closed":
            self.ui.show_bubble("🌐 Хост закрыл лобби.", duration_ms=4_000)
            self.close_lobby(silent=True)
        elif mtype == "leave":
            self._remove_peer((pid, 0), announce=False)
        elif mtype == "rtt" and from_host:
            self._sendto(self.host_addr, {"type": "rtt_r", "ts": msg.get("ts"), **self._base()})
        elif mtype == "state":
            if from_host:
                self._read_sync_ms(msg)
                remote_party = str(msg.get("party_id", "") or "").strip()
                remote_secret = str(msg.get("join_secret", "") or "").strip()
                if remote_party:
                    self.party_id = remote_party
                if remote_secret and ":" in remote_secret:
                    r_ip, _, r_port_s = remote_secret.rpartition(":")
                    try:
                        r_port = int(r_port_s)
                    except ValueError:
                        r_port = 0
                    if is_external_or_virtual_ipv4(r_ip) and 1024 <= r_port <= 65535:
                        self.lobby_ip = r_ip
                        self.lobby_port = r_port
                elif "join_secret" in msg and not remote_secret:
                    self.lobby_ip = None
            self._update_friend(self.host_addr if from_host else (pid, 0), msg)
        else:
            self._handle_direct(msg, mtype, pid)

    def _handle_direct(self, msg: dict, mtype: str, pid: str) -> None:
        games = self.controller.games
        if mtype == "wake_req":
            if self.pet.sleeping and not self.pet.sleep_forced:
                self.pet.wake_up(show_wug=True)
        elif mtype == "gift":
            self._on_gift(msg, pid)
        elif mtype.startswith("wl_"):
            games.on_wl_packet(mtype, msg, pid)
        elif mtype.startswith("pvp_"):
            games.on_pvp_packet(mtype, msg, pid)
        elif mtype.startswith("ch_"):  # совместная ловля Георгов
            games.on_ch_packet(mtype, msg, pid)
        elif mtype == "hello":
            self._on_hello(msg, pid)
        elif mtype == "feed":
            self._on_feed(msg, pid)
        elif mtype == "feed_resp":
            self._on_feed_resp(msg, pid)
        elif mtype == "chat":
            self._on_chat(msg, pid)

    # --- Друзья: окна и состояния ---

    def _update_friend(self, key: tuple[str, int], msg: dict) -> None:
        peer = self.peers.get(key)
        if peer is None:
            if len(self.peers) >= MAX_REMOTE_PEERS:
                return
            peer = {
                "pid": str(msg.get("pid", ""))[:16],
                "name": "друг",
                "last_seen": time.monotonic(),
                "state": {},
                "window": None,
            }
            self.peers[key] = peer
        peer["last_seen"] = time.monotonic()
        peer["state"] = msg
        name = str(msg.get("name", "") or "")[:24]
        peer["name"] = name or peer.get("name") or "друг"
        self._sync_friend_window(key, peer)

    def _sync_friend_window(self, key: tuple[str, int], peer: dict) -> None:
        state: dict = peer["state"]
        size = max(32, min(512, _to_int(state.get("size"), 128)))
        # normalize_skin_id понимает и старые имена (Classic/NY/ES/BD) от друзей на старой версии.
        skin = normalize_skin_id(state.get("skin", DEFAULT_SKIN_ID))
        if skin not in ALLOWED_SKINS:
            skin = DEFAULT_SKIN_ID
        frame_name = SLEEP_FRAMES.get(str(state.get("anim", "idle")), "georg_idle1.png")

        win: FriendPetWindow | None = peer.get("window")
        if win is None:
            win = FriendPetWindow(self, key)
            peer["window"] = win

        dpr = round(max(1.0, min(4.0, win.devicePixelRatioF())), 2)
        sprite_key = (skin, frame_name, size, dpr)
        if win.sprite_key != sprite_key:  # спрайт берётся из глобального кэша (PNG масштабируется один раз)
            win.pic_label.setPixmap(
                get_cached_sprite(self.pet.skins_dir, skin, frame_name, size, dpr)
            )
            win.sprite_key = sprite_key
        win.nick_label.setText(peer["name"])

        boost = _to_int(state.get("boost"), 1)
        if boost > 1:
            from ui import BOOSTER_STYLE, format_mmss

            win.boost_label.setStyleSheet(BOOSTER_STYLE.format(border="#FFF200") + " font-size: 8pt;")
            win.boost_label.setText(f"⚡ x{boost} — {format_mmss(_to_int(state.get('boost_left'), 0))}")
            win.boost_label.show()
        else:
            win.boost_label.hide()

        speech = str(state.get("speech", ""))[:120]
        status = str(state.get("status", ""))[:60]
        if speech:
            win.status_label.setText(f"💬 {speech}")
            win.status_label.show()
        elif status:
            win.status_label.setText(status)
            win.status_label.show()
        else:
            win.status_label.hide()

        win.adjustSize()
        pos = clamp_to_screen(
            _to_int(state.get("x"), 200), _to_int(state.get("y"), 200), win.width(), win.height()
        )
        # «Передвигать у себя»: окно друга стоит там, где его поставили мы (только на нашем клиенте).
        keep_local = bool(peer.get("local_move") or peer.get("coop_hold")) and win.isVisible()
        if not keep_local and win.pos() != pos:
            win.move(pos)
        if not win.isVisible():
            win.show()

    def on_friend_window_moved(self, key: tuple[str, int]) -> None:
        """Окно друга оказалось на мониторе с другим DPR — перезагружаем его спрайт."""
        peer = self.peers.get(key)
        win = peer.get("window") if peer else None
        if win is None or win.sprite_key is None:
            return
        dpr = round(max(1.0, min(4.0, win.devicePixelRatioF())), 2)
        if abs(dpr - win.sprite_key[3]) > 0.001:
            self._sync_friend_window(key, peer)

    def _remove_peer(self, key: tuple[str, int], announce: bool) -> None:
        peer = self.peers.pop(key, None)
        if peer is None:
            return
        win = peer.get("window")
        if win is not None:
            win.close()
            win.deleteLater()
        pid = str(peer.get("pid", ""))
        name = str(peer.get("name", "друг"))
        if self.is_host and announce:
            self._broadcast({"type": "leave", "pid": pid, "host": False})
        self._notify_peer_gone(pid)
        self.ui.show_bubble(f"👋 {name} вышел из лобби", duration_ms=2_500)

    def _notify_peer_gone(self, pid: str) -> None:
        self.controller.games.on_peer_gone(pid)
        if self.chat_window is not None:
            self.chat_window.refresh_channels()

    def _cleanup_peers(self) -> None:
        """Автоудаление друзей, от которых 5 секунд нет пакетов."""
        if not self.active:
            return
        now = time.monotonic()
        for key, peer in list(self.peers.items()):
            if now - float(peer["last_seen"]) > PEER_TIMEOUT_S:
                self._remove_peer(key, announce=self.is_host)
        if not self.is_host and self.connected and now - self.host_last_seen > PEER_TIMEOUT_S:
            self.connected = False
            for key in list(self.peers):
                self._remove_peer(key, announce=False)
            self.ui.show_bubble(
                "⚠️ Хост не отвечает — пробую переподключиться...", duration_ms=5_000
            )

    # --- Клики по другу ---

    def pvp_hit_if_dueling(self, key: tuple[str, int]) -> bool:
        """Левый клик по Георгу соперника во время ПВП = удар. True — клик поглощён дуэлью."""
        duel = self.controller.games.pvp
        peer = self.peers.get(key)
        if duel is None or peer is None or duel.finished or str(peer.get("pid")) != duel.opp_pid:
            return False
        duel.hit()
        return True

    def coop_hit_if_hunting(self, key: tuple[str, int]) -> bool:
        """Левый клик по Георгу друга во время совместной ловли = попытка поймать. True — клик поглощён."""
        game = self.controller.games.coop_game
        peer = self.peers.get(key)
        if game is None or peer is None or game.finished:
            return False
        return game.hit(str(peer.get("pid")))

    def _coop_peer(self, pid: str) -> dict | None:
        for peer in self.peers.values():
            if peer.get("pid") == pid:
                return peer
        return None

    def coop_friend_pos(self, pid: str) -> tuple[int, int] | None:
        """Где сейчас окно Георга друга на нашем экране (None — окна ещё нет)."""
        peer = self._coop_peer(pid)
        win = peer.get("window") if peer else None
        if win is None or not win.isVisible():
            return None
        return win.x(), win.y()

    def coop_move_friend(self, pid: str, x: int, y: int) -> None:
        """Ловля Георгов: ставит окно друга по быстрым пакетам; обычная синхронизация (адаптивный интервал) его не трогает."""
        peer = self._coop_peer(pid)
        win = peer.get("window") if peer else None
        if win is None or not win.isVisible():
            return
        peer["coop_hold"] = True
        pos = clamp_to_screen(int(x), int(y), win.width(), win.height())
        if win.pos() != pos:
            win.move(pos)

    def coop_release_friends(self) -> None:
        """Конец ловли: окна друзей снова живут по обычной синхронизации."""
        for key, peer in list(self.peers.items()):
            if peer.pop("coop_hold", None):
                self._sync_friend_window(key, peer)

    def on_friend_clicked(self, key: tuple[str, int]) -> None:
        peer = self.peers.get(key)
        if peer is None:
            return
        state: dict = peer["state"]
        name = str(peer["name"])
        sleeping = bool(state.get("sleeping", False))
        forced = bool(state.get("sleep_forced", False))

        if sleeping and not forced:
            self._send_to_pid(str(peer["pid"]), {"type": "wake_req"})
            self.ui.show_bubble(f"👋 Ты разбудил {name}! 😈", duration_ms=3_000)
        elif sleeping and forced:
            self.ui.show_bubble(f"😴 {name} сам решил поспать. Не мешай!", duration_ms=3_000)
        else:
            self.ui.set_frame(self.pet.bye_frame)
            QTimer.singleShot(2_000, lambda: self.ui.set_frame(self.pet.idle_frame))
            self.ui.show_bubble(f"Привет, {name}! 👋", duration_ms=2_000)
            pid = str(peer["pid"])
            now = time.monotonic()
            if now - self._hello_sent.get(pid, -99.0) >= HELLO_COOLDOWN_S:
                self._hello_sent[pid] = now
                self._send_to_pid(pid, {"type": "hello"})

    # --- Меню друга (ПКМ) и подарки ---

    def _gm_icon(self) -> QIcon | None:
        path = Path(self.pet.root_dir) / "assets" / "texture" / "currency" / "golden_tangerine.png"
        if path.exists():
            icon = QIcon(str(path))
            if not icon.isNull():
                return icon
        return None

    def _gift_cooldown_left(self) -> int:
        """Сколько секунд осталось до следующего подарка (0 — можно дарить)."""
        elapsed = time.time() - float(self.pet.last_gift_ts)
        if elapsed < 0:  # часы переведены назад — не блокируем навсегда
            return 0
        return max(0, int(GIFT_COOLDOWN_S - elapsed + 0.999))

    def open_friend_menu(self, key: tuple[str, int], global_pos) -> None:
        peer = self.peers.get(key)
        if peer is None:
            return
        menu = QMenu()
        stats_act = menu.addAction("📊 Статистика друга")
        stats_act.triggered.connect(lambda: self.show_friend_stats(key))
        left = self._gift_cooldown_left()
        icon = self._gm_icon()
        title = f"Подарить: {GIFT_AMOUNT} золотой мандарин (кд {GIFT_COOLDOWN_S // 60} мин)"
        if left > 0:
            title = f"Подарить: {GIFT_AMOUNT} золотой мандарин — ещё {left // 60}:{left % 60:02d}"
        if icon is not None:
            gift_act = menu.addAction(icon, title)
        else:
            gift_act = menu.addAction("🍊 " + title)
        gift_act.setEnabled(left <= 0)
        gift_act.triggered.connect(lambda: self.send_gift(key))

        feed_act = menu.addAction("🍊 Дать мандарин (бесплатно)")
        feed_act.triggered.connect(lambda: self.send_feed(key))

        # Слова: звать можно, пока лобби не стартовало
        wl_state = self.controller.games.word_lobby_state()
        if wl_state:
            pid = str(peer["pid"])
            game = self.controller.games.lobby_game
            if game is not None and game.is_banned(pid):
                act = menu.addAction("🚫 Пригласить в слова — запрещено вами")
                act.setEnabled(False)
            elif wl_state != "lobby":
                act = menu.addAction("🎯 Пригласить в слова (игра уже идёт)")
                act.setEnabled(False)
            else:
                act = menu.addAction("🎯 Пригласить в слова")
                act.triggered.connect(lambda: self.invite_to_words(key))

        pvp_act = menu.addAction("⚔ ПВП")
        pvp_act.triggered.connect(lambda: self.invite_to_pvp(key))

        # Ловля Георгов: звать можно, пока лобби не стартовало (пункт есть только у хоста лобби)
        coop_state = self.controller.games.coop_hunt_state()
        if coop_state:
            if coop_state != "lobby":
                act = menu.addAction("🏹 Пригласить в ловлю Георгов (игра уже идёт)")
                act.setEnabled(False)
            else:
                act = menu.addAction("🏹 Пригласить в ловлю Георгов")
                act.triggered.connect(lambda: self.invite_to_coop(key))

        menu.addSeparator()
        local_act = menu.addAction("Передвигать у себя")
        local_act.setCheckable(True)
        local_act.setChecked(bool(peer.get("local_move")))
        local_act.triggered.connect(lambda checked: self.set_local_move(key, checked))
        menu.exec(global_pos)

    def set_local_move(self, key: tuple[str, int], enabled: bool) -> None:
        """Друг застрял на месте и мешает: двигаем его Георга только у себя (другие не видят)."""
        peer = self.peers.get(key)
        if peer is None:
            return
        peer["local_move"] = bool(enabled)
        name = str(peer["name"])
        if enabled:
            self.ui.show_bubble(
                f"🖱 {name} теперь двигается только у тебя. Таскай его мышкой!", duration_ms=3_500
            )
        else:
            self.ui.show_bubble(f"{name} снова ходит как у него на экране.", duration_ms=2_500)
            self._sync_friend_window(key, peer)

    def invite_to_pvp(self, key: tuple[str, int]) -> None:
        from pvp import send_pvp_invite

        peer = self.peers.get(key)
        if peer is None:
            return
        err = send_pvp_invite(self.controller.games, str(peer["pid"]))
        if err:
            self.ui.show_bubble(f"⚔ {err}", duration_ms=3_500)
        else:
            self.ui.show_bubble(f"⚔ Вызов отправлен: {peer['name']}", duration_ms=2_500)

    def invite_to_coop(self, key: tuple[str, int]) -> None:
        peer = self.peers.get(key)
        game = self.controller.games.coop_game
        if peer is None or game is None:
            return
        err = game.invite(str(peer["pid"]))
        if err:
            self.ui.show_bubble(err, duration_ms=3_500)
        else:
            self.ui.show_bubble(f"🏹 Приглашение отправлено: {peer['name']}", duration_ms=2_500)

    def invite_to_words(self, key: tuple[str, int]) -> None:
        peer = self.peers.get(key)
        game = self.controller.games.lobby_game
        if peer is None or game is None:
            return
        err = game.invite(str(peer["pid"]))
        if err:
            self.ui.show_bubble(err, duration_ms=3_500)
        else:
            self.ui.show_bubble(f"🎯 Приглашение отправлено: {peer['name']}", duration_ms=2_500)

    # --- Привет и мандарин другу ---

    def _on_hello(self, msg: dict, sender_pid: str) -> None:
        now = time.monotonic()
        if now - self._hello_got.get(sender_pid, -99.0) < HELLO_COOLDOWN_S - 0.5:
            return
        self._hello_got[sender_pid] = now
        sender = str(msg.get("name", "друг"))[:24] or "друг"
        self.ui.show_bubble(f"👋 {sender} передаёт тебе привет!", duration_ms=3_000)

    def send_feed(self, key: tuple[str, int]) -> None:
        peer = self.peers.get(key)
        if peer is None or not self.active:
            return
        pid = str(peer["pid"])
        now = time.monotonic()
        if now - self._feed_sent.get(pid, -99.0) < FEED_COOLDOWN_S:
            self.ui.show_bubble("🍊 Не так быстро, дай ему прожевать!", duration_ms=2_500)
            return
        self._feed_sent[pid] = now
        self._send_to_pid(pid, {"type": "feed", "fid": uuid.uuid4().hex[:10]}, burst=True)
        self.ui.show_bubble(f"🍊 Мандарин отправлен: {peer['name']}", duration_ms=2_000)

    def _on_feed(self, msg: dict, sender_pid: str) -> None:
        fid = str(msg.get("fid", ""))[:16]
        if not fid or fid in self._seen_feeds:
            return
        self._seen_feeds.append(fid)
        del self._seen_feeds[:-30]
        sender = str(msg.get("name", "друг"))[:24] or "друг"
        status = self.controller.give_mandarin(from_name=sender)
        self._send_to_pid(sender_pid, {"type": "feed_resp", "fid": fid, "status": status}, burst=True)

    def _on_feed_resp(self, msg: dict, pid: str) -> None:
        fid = "r" + str(msg.get("fid", ""))[:16]
        if fid in self._seen_feeds:
            return
        self._seen_feeds.append(fid)
        name = self.peer_name(pid)
        status = str(msg.get("status", "ok"))
        if status == "ok":
            self.ui.show_bubble(f"😋 {name} съел твой мандарин!", duration_ms=3_000)
        elif status == "digesting":
            self.ui.show_bubble(f"😖 {name} сыт — мандарин остался у тебя.", duration_ms=3_500)
        elif status == "sleeping":
            self.ui.show_bubble(f"💤 {name} спит — мандарин остался у тебя.", duration_ms=3_500)
        else:
            self.ui.show_bubble(f"{name} сейчас занят — мандарин остался у тебя.", duration_ms=3_500)

    # --- Чат ---

    def chat_menu_title(self) -> str:
        group = self.chat_unread.get("all", 0)
        private = sum(n for ch, n in self.chat_unread.items() if ch != "all")
        if group or private:
            return f"💬 Чат (группа: {group} / тебе: {private})"
        return "💬 Чат"

    def open_chat(self) -> None:
        from chat import ChatWindow

        if self.chat_window is None:
            self.chat_window = ChatWindow(self)
        self.chat_window.present()

    def send_chat(self, channel: str, text: str) -> None:
        text = " ".join(text.split())[:CHAT_MAX_LEN]
        if not text or not self.active:
            return
        mid = uuid.uuid4().hex[:12]
        self._seen_chat.append(mid)
        packet: dict[str, object] = {"type": "chat", "mid": mid, "text": text}
        if channel == "all":
            if self.is_host:
                self._broadcast_burst({**self._base(), **packet})
            elif self.host_addr is not None:
                for delay in (0, 120, 320):
                    QTimer.singleShot(delay, lambda: self._sendto(self.host_addr, {**self._base(), **packet}) if self.host_addr else None)
        else:
            self._send_to_pid(channel, packet, burst=True)
        self._store_chat(channel, self.pet.user_name, text, mine=True)

    def _on_chat(self, msg: dict, sender_pid: str) -> None:
        mid = str(msg.get("mid", ""))[:16]
        if not mid or mid in self._seen_chat:
            return
        self._seen_chat.append(mid)
        del self._seen_chat[:-120]
        text = " ".join(str(msg.get("text", "")).split())[:CHAT_MAX_LEN]
        if not text:
            return
        name = str(msg.get("name", "друг"))[:24] or "друг"
        to = str(msg.get("to", ""))
        channel = sender_pid if to else "all"  # личное — канал по отправителю
        self._store_chat(channel, name, text, mine=False)

    def _store_chat(self, channel: str, name: str, text: str, mine: bool) -> None:
        hist = self.chat_history.setdefault(channel, [])
        hist.append((time.time(), name, text, mine))
        del hist[:-200]
        win = self.chat_window
        viewing = win is not None and win.isVisible() and win.current_channel == channel
        if not mine and not viewing:
            self.chat_unread[channel] = self.chat_unread.get(channel, 0) + 1
        if win is not None and win.isVisible():
            win.on_message(channel, mine)

    def _reset_chat(self) -> None:
        self.chat_history.clear()
        self.chat_unread.clear()
        if self.chat_window is not None:
            self.chat_window.close()
            self.chat_window = None

    def send_gift(self, key: tuple[str, int]) -> None:
        peer = self.peers.get(key)
        if peer is None or not self.active:
            return
        name = str(peer["name"])
        left = self._gift_cooldown_left()
        if left > 0:
            self.ui.show_bubble(
                f"⏳ Следующий подарок можно отправить через {left // 60}:{left % 60:02d}",
                duration_ms=3_000,
            )
            return
        if GIFT_COSTS_SENDER and self.pet.golden_tangerines < GIFT_AMOUNT:
            self.ui.show_bubble(
                "🍊 У тебя нет Золотых мандаринов, чтобы сделать подарок.", duration_ms=3_500
            )
            return

        gid = uuid.uuid4().hex[:12]
        self._send_to_pid(
            str(peer["pid"]),
            {"type": "gift", "gid": gid, "kind": "zm", "amount": GIFT_AMOUNT},
            burst=True,
        )
        if GIFT_COSTS_SENDER:
            self.pet.golden_tangerines -= GIFT_AMOUNT
        self.pet.last_gift_ts = time.time()
        self.pet.stat_gifts_sent += 1
        self.controller.save_state()
        if self.pet.on_stats_refresh:
            self.pet.on_stats_refresh()
        self.ui.show_bubble(f"🎁 Ты подарил {name} Золотой мандарин! 🍊", duration_ms=4_000)

    def _on_gift(self, msg: dict, sender_pid: str) -> None:
        gid = str(msg.get("gid", ""))[:24]
        if not gid or gid in self._seen_gifts:
            return
        self._seen_gifts.append(gid)
        del self._seen_gifts[:-50]
        if str(msg.get("kind", "")) != "zm":
            return
        now = time.time()
        # Защита от накрутки: от одного друга принимаем не чаще, чем раз в кулдаун.
        if now - self._gift_from.get(sender_pid, 0.0) < GIFT_COOLDOWN_S - 30:
            return
        self._gift_from[sender_pid] = now

        self.pet.golden_tangerines += GIFT_AMOUNT  # сумма фиксирована, из пакета не берём
        self.pet.stat_gifts_received += 1
        self.controller.save_state()
        if self.pet.on_stats_refresh:
            self.pet.on_stats_refresh()
        sender = str(msg.get("name", "друг"))[:24] or "друг"
        self.ui.show_bubble(
            f"🎁 Подарок от {sender}: +{GIFT_AMOUNT} Золотой мандарин! 🍊\n"
            f"Всего: {self.pet.golden_tangerines} шт.",
            duration_ms=5_000,
        )

    def show_friend_stats(self, key: tuple[str, int]) -> None:
        peer = self.peers.get(key)
        if peer is None:
            return
        state: dict = peer["state"]
        lvl = _to_int(state.get("level"), 1)
        xp = _to_int(state.get("xp"), 0)
        next_xp = _to_int(state.get("next_xp"), 10)
        status = str(state.get("status", "")) or "свободен"
        boost = _to_int(state.get("boost"), 1)
        boost_line = ""
        if boost > 1:
            from ui import format_mmss

            boost_line = f"\n⚡ Бустер x{boost}: {format_mmss(_to_int(state.get('boost_left'), 0))}"
        self.ui.show_bubble(
            f"Георг {peer['name']}\nУровень: {lvl}\nОпыт: {xp} / {next_xp} XP{boost_line}\nСтатус: {status}",
            duration_ms=5_000,
        )

    # --- Закрытие ---

    def close_lobby(self, silent: bool = False) -> None:
        was_active = self.active
        if was_active:
            if self.is_host:
                self._broadcast({"type": "closed", **self._base()})
            elif self.host_addr is not None:
                self._sendto(self.host_addr, {"type": "leave", **self._base()})

        if was_active and hasattr(self.controller, "games"):
            games = self.controller.games
            if games.lobby_game is not None and not games.lobby_game.finished:
                games.lobby_game.on_peer_gone(games.lobby_game.host_pid)
            if games.lobby_game is not None and games.lobby_game.role == "host":
                games.lobby_game.close()
            if games.invite_popup is not None:
                games.invite_popup.cancel()
            self._reset_chat()

        self.active = False
        self.connected = False
        self.party_id = None
        self.lobby_ip = None
        self.lobby_port = None
        self.radmin_warning_active = False
        self.sync_timer.stop()
        self.cleanup_timer.stop()
        self.rtt_timer.stop()
        self.adapt_timer.stop()
        self._adaptive_ms = SYNC_BASE_MS
        self._host_sync_ms = SYNC_BASE_MS
        self.my_rtt_ms = None
        self._stop_event.set()
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        for peer in self.peers.values():
            win = peer.get("window")
            if win is not None:
                win.close()
                win.deleteLater()
        self.peers.clear()
        self.host_addr = None
        self.host_pid = ""
        self._session_token += 1
        if not silent and was_active:
            self.ui.show_bubble("🌐 P2P-соединение завершено.", duration_ms=3_000)