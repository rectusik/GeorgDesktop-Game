"""P2P-мультиплеер Георга через встроенные UDP-сокеты (JSON-пакеты), до 10 игроков.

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

import base64
import hashlib
import json
import re
import secrets
import socket
import ssl
import struct
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit, urlunsplit

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QGuiApplication, QIcon, QMouseEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from pet import get_cached_sprite
from skins_data import DEFAULT_SKIN_ID, SKINS, normalize_skin_id
from ui import BoosterBadge, clamp_to_screen, make_floating_dialog, show_floating_dialog
import themes

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController
    from pet import GeorgPetState
    from ui import GeorgUI

MAX_PLAYERS = 10
PUBLIC_RELAY_URL = "wss://georg-room-relay.official-rectus7.workers.dev"
PUBLIC_ROOM_CODE_RE = re.compile(r"^GEORG-[A-Z0-9]{4}$")
MAX_REMOTE_PEERS = MAX_PLAYERS - 1
DEFAULT_MAX_PLAYERS = 5
PEER_TIMEOUT_S = 5.0
HANDSHAKE_WARN_MS = 3_000
SYNC_BASE_MS = 300  # безопасный базовый интервал (~3.3 FPS): первые 3 с и при плохой связи
SYNC_INTERVAL_MS = SYNC_BASE_MS
PUBLIC_SYNC_INTERVAL_MS = 500
SYNC_MIN_MS = 16  # границы для sync_ms из сети (16 мс = 60 FPS)
SYNC_MAX_MS = 400
ADAPT_GRACE_S = 3.0  # столько секунд после создания/входа в лобби держим базовый интервал
ADAPT_RECOMPUTE_S = 4.0  # как часто хост пересчитывает интервал
ADAPT_TICK_MS = 1_000  # как часто применяем интервал к sync_timer
RTT_PROBE_MS = 1_000  # эхо-пакеты замера RTT
RTT_EMA_ALPHA = 0.3  # сглаживание RTT
RTT_MIN_SAMPLES = 3  # замеров на игрока, чтобы доверять его пингу
RTT_STALE_S = 10.0  # замер старше — считаем связь сомнительной
RTT_GOOD_MS = 60.0  # < 60 мс — 40–60 FPS
RTT_BAD_MS = 150.0  # > 150 мс — 3–5 FPS (60–150 мс — 20–30 FPS)
NEW_PEER_CAP_MS = 100  # пока у нового игрока нет замеров, быстрее 10 FPS не идём
SMOOTH_TICK_MS = 16  # плавное движение окон друзей (60 FPS)
FRIEND_LERP = 0.35  # доля пути до целевой точки за один тик интерполяции
FRIEND_SNAP_PX = 500  # дальше — телепорт без плавности (смена монитора, первый пакет)
ROSTER_MAX = 8
PENDING_PEER_TTL_S = 8.0  # после миграции ждём друзей на новом хосте не дольше
ALLOWED_SKINS = tuple(skin.skin_id for skin in SKINS)


class RelayWebSocket:
    """Small RFC 6455 client for the optional public room relay."""

    _GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    _MAX_FRAME_BYTES = 1_048_576

    def __init__(self, url: str) -> None:
        self.url = url
        self.sock: socket.socket | None = None
        self._buffer = bytearray()
        self._send_lock = threading.Lock()

    def connect(self) -> None:
        parsed = urlsplit(self.url)
        if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
            raise ValueError("Неверно настроен адрес облачного сервера.")
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        raw = socket.create_connection((parsed.hostname, port), timeout=12)
        if parsed.scheme == "wss":
            raw = ssl.create_default_context().wrap_socket(
                raw, server_hostname=parsed.hostname
            )
        self.sock = raw
        raw.settimeout(12)
        nonce = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        host = parsed.hostname if parsed.port is None else f"{parsed.hostname}:{parsed.port}"
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {nonce}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        raw.sendall(request)
        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = raw.recv(4096)
            if not chunk:
                raise OSError("Облачный сервер закрыл подключение.")
            response.extend(chunk)
            if len(response) > 16_384:
                raise OSError("Некорректный ответ облачного сервера.")
        header, _, remainder = response.partition(b"\r\n\r\n")
        self._buffer.extend(remainder)
        lines = header.decode("iso-8859-1").split("\r\n")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        if not lines or " 101 " not in f" {lines[0]} ":
            status = lines[0] if lines else "пустой ответ"
            if " 404 " in f" {status} ":
                raise OSError("Комната не найдена или уже закрыта.")
            if " 409 " in f" {status} ":
                raise OSError("Код занят или комната заполнена. Попробуй ещё раз.")
            if " 429 " in f" {status} ":
                raise OSError("Слишком много запросов к облачному серверу. Попробуй позже.")
            raise OSError(f"Не удалось подключиться к комнате: {status}.")
        expected = base64.b64encode(
            hashlib.sha1((nonce + self._GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise OSError("Облачный сервер вернул неверное подтверждение WebSocket.")
        raw.settimeout(1.0)

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        if len(payload) > self._MAX_FRAME_BYTES:
            raise ValueError("Сообщение для облачной комнаты слишком большое.")
        mask = secrets.token_bytes(4)
        size = len(payload)
        if size < 126:
            header = bytes((0x81, 0x80 | size))
        elif size <= 65_535:
            header = bytes((0x81, 0xFE)) + struct.pack("!H", size)
        else:
            header = bytes((0x81, 0xFF)) + struct.pack("!Q", size)
        masked = bytes(value ^ mask[index & 3] for index, value in enumerate(payload))
        with self._send_lock:
            sock = self.sock
            if sock is None:
                raise OSError("Подключение к облачной комнате закрыто.")
            sock.sendall(header + mask + masked)

    def recv_text(self) -> str | None:
        fragments = bytearray()
        message_opcode = 0
        while True:
            first, second = self._read_exact(2)
            final = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            if length > self._MAX_FRAME_BYTES:
                raise OSError("Облачный сервер прислал слишком большой пакет.")
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length)
            if masked:
                payload = bytes(value ^ mask[index & 3] for index, value in enumerate(payload))
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                self._send_control(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                message_opcode = opcode
                fragments = bytearray(payload)
            elif opcode == 0x0 and message_opcode:
                fragments.extend(payload)
            else:
                continue
            if final:
                if message_opcode != 0x1:
                    message_opcode = 0
                    fragments.clear()
                    continue
                try:
                    return fragments.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise OSError("Облачный сервер прислал некорректный UTF-8.") from exc

    def _read_exact(self, size: int) -> bytes:
        while len(self._buffer) < size:
            sock = self.sock
            if sock is None:
                raise OSError("Подключение к облачной комнате закрыто.")
            try:
                chunk = sock.recv(max(4096, size - len(self._buffer)))
            except socket.timeout:
                continue
            if not chunk:
                raise OSError("Соединение с облачной комнатой потеряно.")
            self._buffer.extend(chunk)
        result = bytes(self._buffer[:size])
        del self._buffer[:size]
        return result

    def _send_control(self, opcode: int, payload: bytes) -> None:
        mask = secrets.token_bytes(4)
        header = bytes((0x80 | opcode, 0x80 | len(payload)))
        masked = bytes(value ^ mask[index & 3] for index, value in enumerate(payload))
        with self._send_lock:
            if self.sock is not None:
                self.sock.sendall(header + mask + masked)

    def close(self) -> None:
        sock, self.sock = self.sock, None
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


def _public_room_url(
    code: str,
    create: bool,
    capacity: int,
    public: bool = False,
    host_name: str = "",
) -> str:
    parsed = urlsplit(PUBLIC_RELAY_URL.strip())
    if parsed.scheme not in ("ws", "wss") or not parsed.netloc:
        raise ValueError("Облачный сервер комнат не настроен.")
    path = parsed.path.rstrip("/") + f"/room/{code}"
    query = {"create": "1", "capacity": str(capacity)} if create else {}
    if create and public:
        query["public"] = "1"
        query["host_name"] = host_name[:32] or "Игрок"
    return urlunsplit((parsed.scheme, parsed.netloc, path, urlencode(query), ""))


def _public_rooms_url() -> str:
    parsed = urlsplit(PUBLIC_RELAY_URL.strip())
    if parsed.scheme not in ("ws", "wss") or not parsed.netloc:
        raise ValueError("Облачный сервер комнат не настроен.")
    scheme = "https" if parsed.scheme == "wss" else "http"
    path = parsed.path.rstrip("/") + "/rooms"
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


# Подарки: 1 Золотой мандарин другу, кулдаун 10 минут.
GIFT_AMOUNT = 1
GIFT_COOLDOWN_S = 10 * 60
HELLO_COOLDOWN_S = 4.0  # «привет» другу не чаще раза в 4 с (и приём тоже)
FEED_COOLDOWN_S = 6.0  # мандарин другу не чаще раза в 6 с
CHAT_MAX_LEN = 300
GIFT_COSTS_SENDER = True  # True — мандарин списывается у дарящего; False — дарится «из воздуха»
SLEEP_FRAMES = {  # anim из пакета state -> файл спрайта (включая «ест мандарин»)
    "eat": "georg_eat.png",
    # pet.sleep_index = 0, 1, 2: индекс увеличивается ПОСЛЕ показа кадра, поэтому «sleep0» — это только что
    # показанный третий кадр (sleep3). Без этого ключа друг каждые 1.5 с проваливался в georg_idle1.png.
    "sleep0": "georg_sleep3.png",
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

    < 60 мс: 16–25 мс (40–60 FPS); 60–150 мс: 33–50 мс (20–30 FPS); > 150 мс: 200–300 мс (3–5 FPS).
    """
    rtt = max(0.0, float(worst_rtt_ms))
    if rtt < RTT_GOOD_MS:
        return int(round(16 + 9 * rtt / RTT_GOOD_MS))
    if rtt <= RTT_BAD_MS:
        return int(round(33 + 17 * (rtt - RTT_GOOD_MS) / (RTT_BAD_MS - RTT_GOOD_MS)))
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

        self.boost_label = BoosterBadge(small=True, parent=self)  # бустер друга: плашка цвета множителя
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

    def wheelEvent(self, event) -> None:
        """Колесо над Георгом друга: размер у себя (как пункт «Размер у себя» в ПКМ)."""
        peer = self.manager.peers.get(self.peer_key)
        if peer is None or self.manager._friend_fight_active(peer):
            return
        cur = self.manager.friend_local_size.get(str(peer["pid"])) or max(32, min(512, int(peer["state"].get("size", 128) or 128)))
        step = 16 if event.angleDelta().y() > 0 else -16
        self.manager.set_friend_local_size(self.peer_key, cur + step)
        event.accept()


class MultiplayerManager(QObject):
    """P2P-синхронизация Георга по UDP (JSON-пакеты), до 10 игроков."""

    packet_received = pyqtSignal(dict, tuple)
    public_connected_signal = pyqtSignal(object, str, bool, int)
    public_message_signal = pyqtSignal(dict)
    public_error_signal = pyqtSignal(str)
    public_status_signal = pyqtSignal(str)
    public_rooms_result = pyqtSignal(int, object, object)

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
        self.friend_local_size: dict[str, int] = {}  # pid друга -> размер его Георга только у нас (ПКМ -> Размер)
        self.party_id: str | None = None
        self.lobby_ip: str | None = None
        self.lobby_port: int | None = None
        self.session_port: int = 0  # настоящий UDP-порт лобби (по нему клиенты находят нового хоста)
        self.roster: list[dict] = []  # клиент: последний список игроков от хоста (для миграции хоста)
        self._pending_peers: dict[str, dict] = {}  # после миграции: друзья с окнами, ждущие переподключения
        self._pending_since: float = 0.0
        self._roster_ip: str = ""
        self._roster_ip_at: float = -99.0
        self._lost_connection: bool = False  # связь с хостом пропадала: при возврате чат начинаем с чистого листа
        self.radmin_warning_active: bool = False
        self.max_players: int = DEFAULT_MAX_PLAYERS
        self._recv_thread: threading.Thread | None = None
        self._multiplayer_window: QDialog | None = None
        self.public_mode = False
        self.public_room_code: str | None = None
        self.public_room = False
        self.public_players = 0
        self.public_ws: RelayWebSocket | None = None
        self.public_thread: threading.Thread | None = None
        self._public_stop_event = threading.Event()
        self._public_rooms_request_id = 0

        self._stop_event = threading.Event()
        self._session_token = 0
        self._seen_gifts: list[str] = []
        self._seen_feeds: list[str] = []
        self._seen_chat: list[str] = []
        self._hello_sent: dict[str, float] = {}
        self._hello_got: dict[tuple[str, int], float] = {}
        self._feed_got: dict[tuple[str, int], float] = {}  # время последнего мандарина с адреса (защита от спама)
        self._feed_sent: dict[str, float] = {}
        # Чат: история по каналам ("all" — общий, иначе pid друга) и непрочитанные
        self.chat_history: dict[str, list[tuple[float, str, str, bool]]] = {}
        self.chat_unread: dict[str, int] = {}
        self.chat_window = None  # id уже принятых подарков (пакеты шлются повторно)
        self._gift_from: dict[tuple[str, int], float] = {}  # адрес дарителя -> время последнего принятого подарка

        # Адаптивная частота синхронизации
        self._session_started: float = time.monotonic()
        self._adaptive_ms: int = SYNC_BASE_MS  # хост: рекомендованный интервал для всех
        self._host_sync_ms: int = SYNC_BASE_MS  # клиент: что рекомендует хост
        self._last_recompute: float = 0.0
        self.my_rtt_ms: float | None = None  # клиент: свой пинг до хоста (ping/pong)

        self.packet_received.connect(self._handle_packet)
        self.public_connected_signal.connect(self._on_public_connected)
        self.public_message_signal.connect(self._on_public_message)
        self.public_error_signal.connect(self._on_public_error)
        self.public_status_signal.connect(self._on_public_status)
        self.public_rooms_result.connect(self._on_public_rooms_result)

        self.sync_timer = QTimer(self)
        self.sync_timer.timeout.connect(self.send_state)
        self.cleanup_timer = QTimer(self)
        self.cleanup_timer.timeout.connect(self._cleanup_peers)
        self.rtt_timer = QTimer(self)  # эхо-пакеты замера RTT
        self.rtt_timer.timeout.connect(self._probe_rtt)
        self.adapt_timer = QTimer(self)  # применяет интервал к sync_timer
        self.adapt_timer.timeout.connect(self._apply_sync_interval)
        self.smooth_timer = QTimer(self)  # плавное движение окон друзей к последней позиции из state
        self.smooth_timer.setInterval(SMOOTH_TICK_MS)
        self.smooth_timer.timeout.connect(self._smooth_friends)

    def create_public_room(self, capacity: int, public: bool = False) -> str | None:
        if not PUBLIC_RELAY_URL.strip():
            self.public_status_signal.emit("Облачный сервер не настроен. Доступен локальный режим.")
            return None
        if not (3 <= int(capacity) <= MAX_PLAYERS):
            self.public_status_signal.emit("Лимит облачной комнаты должен быть от 3 до 10 игроков.")
            return None
        code = f"GEORG-{secrets.randbelow(10_000):04d}"
        self._begin_public_connection(
            code, True, int(capacity), public=public, host_name=self.pet.user_name
        )
        return code

    def join_public_room(self, raw_code: str) -> str | None:
        if not PUBLIC_RELAY_URL.strip():
            self.public_status_signal.emit("Облачный сервер не настроен. Доступен локальный режим.")
            return None
        code = raw_code.strip().upper()
        if re.fullmatch(r"\d{4}", code):
            code = f"GEORG-{code}"
        if not PUBLIC_ROOM_CODE_RE.fullmatch(code):
            self.public_status_signal.emit("Введи код комнаты в формате GEORG-4821.")
            return None
        self._begin_public_connection(code, False, MAX_PLAYERS)
        return code

    def _begin_public_connection(
        self,
        code: str,
        create: bool,
        capacity: int,
        public: bool = False,
        host_name: str = "",
    ) -> None:
        self.close_lobby(silent=True)
        try:
            url = _public_room_url(code, create, capacity, public, host_name)
        except ValueError as exc:
            self.public_status_signal.emit(str(exc))
            return
        stop = threading.Event()
        self._public_stop_event = stop
        self.public_mode = True
        self.public_room_code = code
        self.public_room = create and public
        self.public_players = 1
        self.party_id = code
        self.max_players = capacity
        self.active = True
        self.is_host = create
        self.connected = False
        self.public_ws = None
        self.host_addr = ("public-relay", 443)
        self.host_pid = ""
        self.peers = {}
        self.public_status_signal.emit(
            f"{'Создаю' if create else 'Подключаюсь к'} облачной комнате {code}…"
        )
        self._refresh_multiplayer_window()

        def connect_and_receive() -> None:
            ws = RelayWebSocket(url)
            try:
                ws.connect()
                if stop.is_set():
                    ws.close()
                    return
                self.public_connected_signal.emit(ws, code, create, capacity)
                while not stop.is_set():
                    raw = ws.recv_text()
                    if raw is None:
                        break
                    try:
                        message = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(message, dict):
                        self.public_message_signal.emit(message)
                if not stop.is_set():
                    self.public_error_signal.emit("Связь с облачной комнатой потеряна.")
            except (OSError, ValueError, ssl.SSLError) as exc:
                if not stop.is_set():
                    self.public_error_signal.emit(str(exc) or "Не удалось подключиться к комнате.")
            finally:
                ws.close()

        self.public_thread = threading.Thread(target=connect_and_receive, daemon=True)
        self.public_thread.start()

    def _on_public_connected(
        self, ws: RelayWebSocket, code: str, create: bool, capacity: int
    ) -> None:
        if not self.active or not self.public_mode or self.public_room_code != code:
            ws.close()
            return
        self.public_ws = ws
        self.is_host = create
        self.connected = create
        self.host_pid = self.my_pid if create else ""
        self.host_addr = None if create else ("public-relay", 443)
        self.lobby_ip = None
        self.lobby_port = None
        self.max_players = max(3, min(MAX_PLAYERS, capacity))
        self.session_port = 0
        try:
            ws.send_text(
                json.dumps(
                    {"type": "hello", "pid": self.my_pid, "name": self.pet.user_name[:32]},
                    ensure_ascii=False,
                )
            )
        except (OSError, ValueError):
            self.public_error_signal.emit("Не удалось зарегистрироваться в облачной комнате.")
            return
        self._session_token += 1
        self._stop_event = threading.Event()
        self._session_started = time.monotonic()
        self._last_recompute = self._session_started
        self._adaptive_ms = SYNC_BASE_MS
        self._host_sync_ms = SYNC_BASE_MS
        self.my_rtt_ms = None
        self.sync_timer.start(PUBLIC_SYNC_INTERVAL_MS)
        self.cleanup_timer.start(1_000)
        self.adapt_timer.start(ADAPT_TICK_MS)
        self.smooth_timer.start()
        self.public_status_signal.emit(f"Комната {code} подключена.")
        self._refresh_multiplayer_window()
        self.ui.show_bubble(f"☁️ Онлайн-комната {code} подключена.", duration_ms=4_000)

    def _on_public_message(self, message: dict) -> None:
        if not self.public_mode:
            return
        message_type = str(message.get("type", ""))
        if message_type == "room_state":
            self.max_players = max(
                3, min(MAX_PLAYERS, _to_int(message.get("capacity"), self.max_players))
            )
            host_pid = str(message.get("host_pid", "") or "")
            if host_pid:
                self.host_pid = host_pid[:16]
                if not self.is_host:
                    self.host_addr = (self.host_pid, 0)
            player_count = _to_int(message.get("players"), len(self.peers) + 1)
            self.public_players = max(1, min(self.max_players, player_count))
            self.public_status_signal.emit(
                f"Комната {self.public_room_code}: {self.public_players}/{self.max_players} игроков."
            )
            self._refresh_multiplayer_window()
            return
        if message_type == "player_count":
            player_count = _to_int(message.get("players"), len(self.peers) + 1)
            self.public_players = max(1, min(self.max_players, player_count))
            self.public_status_signal.emit(
                f"Комната {self.public_room_code}: {self.public_players}/{self.max_players} игроков."
            )
            self._refresh_multiplayer_window()
            return
        if message_type == "error":
            self._on_public_error(str(message.get("error", "Ошибка облачного сервера.")))
            return
        if message_type == "room_closed":
            self._on_public_error("Хост закрыл комнату.")
            return
        if not self.active:
            return
        relay_to = str(message.get("relay_to", ""))
        if relay_to and relay_to != self.my_pid:
            return
        pid = str(message.get("pid", ""))[:16]
        if not pid:
            return
        if not self.is_host and message.get("to") and str(message["to"]) != self.my_pid:
            return
        self.packet_received.emit(message, (pid, 0))

    def _on_public_error(self, message: str) -> None:
        if not self.public_mode:
            return
        self.public_status_signal.emit(f"Ошибка онлайн-комнаты: {message}")
        dialog = self._multiplayer_window
        if dialog is not None and hasattr(dialog, "public_copy_button"):
            try:
                dialog.public_copy_button.setEnabled(False)
            except RuntimeError:
                pass
        if self.active:
            self.ui.show_bubble(f"⚠️ Онлайн-комната: {message}", duration_ms=6_000)
        self._public_stop_event.set()
        ws = self.public_ws
        self.public_ws = None
        if ws is not None:
            ws.close()
        self.close_lobby(silent=True)
        self._on_public_status(f"Онлайн-комната недоступна: {message}")

    def _on_public_status(self, message: str) -> None:
        dialog = self._multiplayer_window
        if dialog is not None and hasattr(dialog, "public_status_label"):
            try:
                dialog.public_status_label.setText(message)
            except RuntimeError:
                pass
        self._refresh_multiplayer_window()

    def refresh_public_rooms(self) -> None:
        if not PUBLIC_RELAY_URL.strip():
            self.public_status_signal.emit("Облачный сервер не настроен. Доступен локальный режим.")
            return
        try:
            url = _public_rooms_url()
        except ValueError as exc:
            self.public_status_signal.emit(str(exc))
            return
        self._public_rooms_request_id += 1
        request_id = self._public_rooms_request_id
        self.public_status_signal.emit("Обновляю список публичных комнат…")

        def fetch_rooms() -> None:
            try:
                request = urllib.request.Request(
                    url,
                    headers={
                        "Accept": "application/json",
                        "User-Agent": "GeorgDesktop/2.2",
                    },
                )
                with urllib.request.urlopen(request, timeout=8) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if not isinstance(payload, dict) or not isinstance(payload.get("rooms"), list):
                    raise ValueError("Сервер вернул некорректный список комнат.")
                rooms = [
                    room
                    for room in payload["rooms"]
                    if isinstance(room, dict)
                    and PUBLIC_ROOM_CODE_RE.fullmatch(str(room.get("code", "")))
                ]
                self.public_rooms_result.emit(request_id, rooms, None)
            except urllib.error.HTTPError as exc:
                self.public_rooms_result.emit(
                    request_id, None, f"Список комнат недоступен (HTTP {exc.code})."
                )
            except urllib.error.URLError as exc:
                self.public_rooms_result.emit(
                    request_id, None, f"Не удалось получить список комнат: {exc.reason}."
                )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self.public_rooms_result.emit(
                    request_id, None, f"Не удалось получить список комнат: {exc}."
                )

        threading.Thread(target=fetch_rooms, name="PublicRoomList", daemon=True).start()

    def _on_public_rooms_result(
        self, request_id: int, rooms: object, error: object
    ) -> None:
        if request_id != self._public_rooms_request_id:
            return
        dialog = self._multiplayer_window
        if dialog is None or not hasattr(dialog, "public_rooms_list"):
            return
        try:
            room_list = dialog.public_rooms_list
            room_list.clear()
            if isinstance(error, str) and error:
                room_list.addItem(error)
                self._on_public_status(error)
                return
            rows = rooms if isinstance(rooms, list) else []
            if not rows:
                room_list.addItem("Сейчас нет открытых публичных комнат.")
                self._on_public_status("Публичных комнат сейчас нет.")
                return
            for room in rows:
                code = str(room.get("code", ""))
                host_name = str(room.get("host_name", "Игрок"))[:32]
                players = max(0, _to_int(room.get("players"), 0))
                capacity = max(3, min(MAX_PLAYERS, _to_int(room.get("capacity"), 3)))
                item = QListWidgetItem(
                    f"{code} · {host_name} · {players}/{capacity} игроков"
                )
                item.setData(Qt.ItemDataRole.UserRole, code)
                room_list.addItem(item)
            self._on_public_status(f"Найдено публичных комнат: {len(rows)}.")
        except RuntimeError:
            return

    def _refresh_multiplayer_window(self) -> None:
        dialog = self._multiplayer_window
        if dialog is None:
            return
        try:
            active = self.active
            button = getattr(dialog, "disconnect_button", None)
            if button is not None:
                button.setEnabled(active)
            status = getattr(dialog, "lobby_status_label", None)
            if status is not None:
                if not active:
                    status.setText("Нет активного соединения.")
                else:
                    if self.public_mode:
                        role = f"онлайн-комната {self.public_room_code}"
                    else:
                        role = "локальный хост" if self.is_host else "подключение к локальному хосту"
                    players = (
                        self.public_players
                        if self.public_mode
                        else len(self.peers) + 1
                    )
                    status.setText(
                        f"Активно: {role} · {players}/{self.max_players} игроков."
                    )
        except RuntimeError:
            return

    # --- Меню ---

    def populate_menu(self, menu: QMenu) -> None:
        menu.addAction("🟢 Создать лобби (Хост UDP)", self.create_lobby)
        menu.addAction("🔗 Войти в лобби (по IP)", self.join_lobby)
        if self.active:
            friends = self._friend_list()
            players = len(friends) + 1
            info = menu.addAction(f"👥 Игроков в лобби: {players}/{self.max_players}")
            info.setEnabled(False)
            net = menu.addAction(self.net_status_text())
            net.setEnabled(False)
            menu.addAction("🔴 Закрыть лобби", lambda: self.close_lobby(silent=False))

    def open_menu(self) -> None:
        menu = QMenu()
        self.populate_menu(menu)
        menu.exec(self.ui.mapToGlobal(self.ui.rect().center()))

    def open_multiplayer_window(self) -> None:
        if self._multiplayer_window is not None:
            try:
                self._multiplayer_window.show()
                self._multiplayer_window.raise_()
                self._multiplayer_window.activateWindow()
                return
            except RuntimeError:
                self._multiplayer_window = None

        dialog = make_floating_dialog("🌐 Мультиплеер")
        themes.sset(
            dialog,
            themes.dialog_surface_qss()
            + "QDialog { background-color: #FFFFD8; color: #1E1E1E; } "
            "QGroupBox { border: 1px solid #999999; border-radius: 6px; margin-top: 8px; "
            "padding: 8px; font-weight: bold; color: #1E1E1E; } "
            "QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 3px; } "
            "QLabel { color: #1E1E1E; } QLineEdit, QSpinBox { padding: 4px; } "
            "QListWidget { background-color: #FFFFFF; color: #1E1E1E; "
            "border: 1px solid #999999; }",
        )
        layout = QVBoxLayout(dialog)
        tabs = QTabWidget()
        layout.addWidget(tabs)

        online_tab = QWidget()
        online_tab.setObjectName("MultiplayerOnlineTab")
        online_layout = QVBoxLayout(online_tab)
        online_hint = QLabel(
            "Создай комнату и поделись кодом — IP-адрес участникам не показывается."
        )
        online_hint.setWordWrap(True)
        online_layout.addWidget(online_hint)
        public_checkbox = QCheckBox("🌍 Публичная комната (видна всем)")
        public_checkbox.setChecked(False)
        online_layout.addWidget(public_checkbox)
        online_capacity_row = QHBoxLayout()
        online_capacity_row.addWidget(QLabel("Лимит игроков:"))
        online_capacity = QSpinBox()
        online_capacity.setRange(3, MAX_PLAYERS)
        online_capacity.setValue(max(3, min(MAX_PLAYERS, self.max_players)))
        online_capacity_row.addWidget(online_capacity)
        online_capacity_row.addStretch(1)
        online_layout.addLayout(online_capacity_row)
        create_public_button = QPushButton("Создать онлайн-комнату")
        online_layout.addWidget(create_public_button)
        room_list_header = QHBoxLayout()
        room_list_header.addWidget(QLabel("Открытые публичные комнаты:"))
        refresh_rooms_button = QPushButton("🔄 Обновить список комнат")
        room_list_header.addWidget(refresh_rooms_button)
        online_layout.addLayout(room_list_header)
        public_rooms_list = QListWidget()
        public_rooms_list.setMinimumHeight(90)
        online_layout.addWidget(public_rooms_list)
        code_row = QHBoxLayout()
        code_label = QLabel("Код появится после создания комнаты.")
        code_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        copy_code_button = QPushButton("Скопировать код")
        copy_code_button.setEnabled(False)
        code_row.addWidget(code_label, 1)
        code_row.addWidget(copy_code_button)
        online_layout.addLayout(code_row)
        join_code_row = QHBoxLayout()
        join_code = QLineEdit()
        join_code.setPlaceholderText("Код комнаты, например GEORG-4821")
        join_public_button = QPushButton("Войти")
        join_code_row.addWidget(join_code, 1)
        join_code_row.addWidget(join_public_button)
        online_layout.addLayout(join_code_row)
        online_status = QLabel("")
        online_status.setWordWrap(True)
        online_layout.addWidget(online_status)
        tabs.addTab(online_tab, "☁️ Онлайн-комнаты")

        if not PUBLIC_RELAY_URL.strip():
            online_status.setText(
                "Облачный сервер не настроен. Владелец приложения может указать "
                "PUBLIC_RELAY_URL; пока доступен локальный режим."
            )
            for widget in (
                online_capacity,
                public_checkbox,
                create_public_button,
                refresh_rooms_button,
                copy_code_button,
                join_code,
                join_public_button,
            ):
                widget.setEnabled(False)
            public_rooms_list.addItem("Список появится после настройки облачного сервера.")

        local_tab = QWidget()
        local_tab.setObjectName("MultiplayerLocalTab")
        local_layout = QVBoxLayout(local_tab)
        tabs.addTab(local_tab, "🏠 Локально (IP:Порт)")
        join_group = QGroupBox("Присоединиться")
        join_layout = QHBoxLayout(join_group)
        address = QLineEdit()
        address.setPlaceholderText("IP:Порт, например 26.14.88.10:50000")
        if self.pet.last_mp_host:
            address.setText(f"{self.pet.last_mp_host}:{self.pet.last_mp_port or 50555}")
        join_button = QPushButton("Подключиться")
        join_layout.addWidget(address, 1)
        join_layout.addWidget(join_button)
        local_layout.addWidget(join_group)

        host_group = QGroupBox("Создать сервер (локальный)")
        host_layout = QVBoxLayout(host_group)
        address_label = QLabel()
        address_label.setWordWrap(True)
        port_row = QHBoxLayout()
        port_row.addWidget(QLabel("Порт:"))
        port_spin = QSpinBox()
        port_spin.setRange(1024, 65535)
        port_spin.setValue(self.pet.last_mp_port or 50555)
        port_row.addWidget(port_spin)
        port_row.addSpacing(12)
        port_row.addWidget(QLabel("Игроков:"))
        local_player_limit = QSpinBox()
        local_player_limit.setRange(3, MAX_PLAYERS)
        local_player_limit.setValue(max(3, min(MAX_PLAYERS, self.max_players)))
        port_row.addWidget(local_player_limit)
        port_row.addStretch(1)
        copy_button = QPushButton("Скопировать адрес")
        port_row.addWidget(copy_button)
        host_layout.addLayout(port_row)
        host_layout.addWidget(address_label)
        create_button = QPushButton("Создать сервер")
        host_layout.addWidget(create_button)
        local_layout.addWidget(host_group)

        status = QLabel("")
        status.setWordWrap(True)
        local_layout.addWidget(status)
        local_layout.addStretch(1)
        lobby_status = QLabel()
        lobby_status.setObjectName("MultiplayerLobbyStatus")
        lobby_status.setWordWrap(True)
        layout.addWidget(lobby_status)
        disconnect_button = QPushButton("🚪 Отключиться / Закрыть комнату")
        disconnect_button.setEnabled(self.active)
        disconnect_button.clicked.connect(lambda: self.close_lobby(silent=False))
        layout.addWidget(disconnect_button)

        dialog.public_status_label = online_status
        dialog.public_copy_button = copy_code_button
        dialog.public_code_label = code_label
        dialog.public_checkbox = public_checkbox
        dialog.public_rooms_refresh_button = refresh_rooms_button
        dialog.public_rooms_list = public_rooms_list
        dialog.public_join_code = join_code
        dialog.disconnect_button = disconnect_button
        dialog.lobby_status_label = lobby_status
        dialog.local_status_label = status
        if self.public_room_code:
            code_label.setText(self.public_room_code)
            copy_code_button.setEnabled(True)
        if self.public_mode:
            online_status.setText(f"Комната {self.public_room_code}: {len(self.peers) + 1}/{self.max_players}.")

        def refresh_addresses() -> None:
            port = port_spin.value()
            ips = [ip for ip in get_local_ipv4_addresses() if not ip.startswith("127.")]
            best, _has_valid_net = self._pick_host_ip()
            if best not in ips:
                ips.insert(0, best)
            address_label.setText(
                "Локальный/VPN адрес для подключения:\n"
                + "\n".join(f"{ip}:{port}" for ip in ips)
            )

        def copy_address() -> None:
            best, _has_valid_net = self._pick_host_ip()
            QGuiApplication.clipboard().setText(f"{best}:{port_spin.value()}")
            status.setText("Адрес скопирован в буфер обмена.")

        def connect_to_address() -> None:
            raw = address.text().strip()
            if ":" in raw:
                host, _, port_text = raw.rpartition(":")
                try:
                    port = int(port_text.strip())
                except ValueError:
                    status.setText("Укажи корректный порт после двоеточия.")
                    return
            else:
                host = raw
                port = self.pet.last_mp_port or 50555
            if not host.strip() or not (1024 <= port <= 65535):
                status.setText("Проверь IP и порт (1024–65535).")
                return
            error = self.connect_to_host(host.strip(), port)
            if error:
                status.setText(error)
                self.ui.show_bubble(f"⚠️ {error}", duration_ms=5_000)
                return
            status.setText("Подключение запущено. Ожидаю подтверждения хоста…")
            self._refresh_multiplayer_window()

        def create_server() -> None:
            self.create_lobby(port_spin.value(), local_player_limit.value())
            if self.active and self.is_host:
                status.setText("Локальная комната создана.")
                self._refresh_multiplayer_window()
            else:
                status.setText("Не удалось создать сервер. Проверь сообщение Георга.")

        def create_public_server() -> None:
            code = self.create_public_room(
                online_capacity.value(), public_checkbox.isChecked()
            )
            if code:
                code_label.setText(code)
                copy_code_button.setEnabled(True)
                room_visibility = "публичная" if public_checkbox.isChecked() else "приватная"
                online_status.setText(
                    f"Создаю {room_visibility} онлайн-комнату {code}…"
                )
                self._refresh_multiplayer_window()

        def connect_public() -> None:
            code = self.join_public_room(join_code.text())
            if code:
                code_label.setText(code)
                online_status.setText(f"Подключаюсь к онлайн-комнате {code}…")

        def copy_public_code() -> None:
            code = self.public_room_code or code_label.text()
            if PUBLIC_ROOM_CODE_RE.fullmatch(code):
                QGuiApplication.clipboard().setText(code)
                online_status.setText(f"Код {code} скопирован.")

        def select_public_room(item: QListWidgetItem) -> None:
            code = str(item.data(Qt.ItemDataRole.UserRole) or "")
            if PUBLIC_ROOM_CODE_RE.fullmatch(code):
                join_code.setText(code)

        port_spin.valueChanged.connect(refresh_addresses)
        copy_button.clicked.connect(copy_address)
        join_button.clicked.connect(connect_to_address)
        address.returnPressed.connect(connect_to_address)
        create_button.clicked.connect(create_server)
        create_public_button.clicked.connect(create_public_server)
        join_public_button.clicked.connect(connect_public)
        join_code.returnPressed.connect(connect_public)
        copy_code_button.clicked.connect(copy_public_code)
        refresh_rooms_button.clicked.connect(self.refresh_public_rooms)
        public_rooms_list.itemClicked.connect(select_public_room)
        refresh_addresses()
        dialog.finished.connect(lambda _result: setattr(self, "_multiplayer_window", None))
        self._multiplayer_window = dialog
        self._refresh_multiplayer_window()
        show_floating_dialog(dialog, self.ui, 560, 650)
        if PUBLIC_RELAY_URL.strip():
            self.refresh_public_rooms()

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
        if self.public_mode and self.public_room_code:
            return f"party:{self.public_room_code}", f"join:{self.public_room_code}"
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
        listen_port: int = 0,
        max_players: int = DEFAULT_MAX_PLAYERS,
    ) -> None:
        self.sock = sock
        self.session_port = listen_port
        self.roster = []
        self._pending_peers = {}
        self._lost_connection = False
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
        self.max_players = max(3, min(MAX_PLAYERS, int(max_players)))
        self._session_token += 1

        self._stop_event = threading.Event()
        self._recv_thread = threading.Thread(
            target=self._recv_loop, args=(sock, self._stop_event), daemon=True
        )
        self._recv_thread.start()
        self._session_started = time.monotonic()
        self._last_recompute = self._session_started
        self._adaptive_ms = SYNC_BASE_MS
        self._host_sync_ms = SYNC_BASE_MS
        self.my_rtt_ms = None
        self.sync_timer.start(SYNC_BASE_MS)  # первые 3 с — безопасные 300 мс, потом адаптивно до 60 FPS
        self.cleanup_timer.start(1_000)
        self.rtt_timer.start(RTT_PROBE_MS)
        self.adapt_timer.start(ADAPT_TICK_MS)
        self.smooth_timer.start()
        self._refresh_multiplayer_window()

    def create_lobby(
        self, port: int | None = None, max_players: int | None = None
    ) -> None:
        if port is None:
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
        if not (1024 <= port <= 65535):
            self.ui.show_bubble("⚠️ Укажи UDP-порт от 1024 до 65535.", duration_ms=5_000)
            return
        player_limit = DEFAULT_MAX_PLAYERS if max_players is None else max_players
        if not (3 <= player_limit <= MAX_PLAYERS):
            self.ui.show_bubble("⚠️ Лимит сервера должен быть от 3 до 10 игроков.", duration_ms=5_000)
            return
        self.close_lobby(silent=True)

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
            listen_port=port,
            max_players=player_limit,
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
            f"🌐 Лобби создано (до {self.max_players} игроков)!\n"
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
            listen_port=port,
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
        if not self.active:
            return
        if self.public_mode:
            ws = self.public_ws
            if ws is None:
                return
            packet = dict(payload)
            if self.is_host and addr[0] != "public-relay":
                packet.setdefault("relay_to", str(addr[0]))
            try:
                ws.send_text(json.dumps(packet, ensure_ascii=False))
            except (OSError, ValueError):
                self.public_error_signal.emit("Не удалось отправить пакет в облачную комнату.")
            return
        if self.sock is None:
            return
        try:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.sock.sendto(raw, addr)
        except OSError:
            pass

    def _broadcast(self, payload: dict[str, object], exclude: tuple[str, int] | None = None) -> None:
        """Хост: отправляет пакет всем подключённым клиентам."""
        if not self.active:
            return
        try:
            serialized = json.dumps(payload, ensure_ascii=False)
        except (TypeError, ValueError):
            return
        if self.public_mode:
            ws = self.public_ws
            if ws is not None:
                try:
                    ws.send_text(serialized)
                except (OSError, ValueError):
                    self.public_error_signal.emit("Не удалось отправить пакет в облачную комнату.")
            return
        if self.sock is None:
            return
        raw = serialized.encode("utf-8")
        for addr in list(self.peers):
            if addr != exclude:
                try:
                    self.sock.sendto(raw, addr)
                except OSError:
                    pass

    def _base(self) -> dict[str, object]:
        return {
            "pid": self.my_pid,
            "name": self.pet.user_name,
            "host": self.is_host,
            "max_players": self.max_players,
        }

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
            **({"roster": self._build_roster()} if self.is_host else {}),
        }

    def _build_roster(self) -> list[dict]:
        """Хост: упорядоченный список игроков. Первый — текущий хост, дальше клиенты в порядке подключения.
        По нему клиенты выбирают нового хоста, если этот выйдет или отвалится."""
        port = self.session_port or (self.lobby_port or 0)
        my_ip = self.lobby_ip
        if not my_ip or my_ip.startswith("127."):  # не кэшируем loopback как адрес для миграции хоста
            now = time.monotonic()
            if (
                not self._roster_ip
                or self._roster_ip.startswith("127.")
                or now - self._roster_ip_at > 5.0
            ):
                self._roster_ip, self._roster_ip_at = self._pick_host_ip()[0], now
            my_ip = self._roster_ip
        roster = [{"pid": self.my_pid, "name": self.pet.user_name[:24], "ip": my_ip, "port": port}]
        for addr, peer in self.peers.items():
            roster.append({"pid": str(peer.get("pid", "")), "name": str(peer.get("name", "друг"))[:24], "ip": addr[0], "port": port})
        return roster[:ROSTER_MAX]

    def _store_roster(self, raw: object) -> None:
        """Клиент: запоминает ростер из state хоста (мусор отбрасываем)."""
        if not isinstance(raw, list):
            return
        clean: list[dict] = []
        for item in raw[:ROSTER_MAX]:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("pid", ""))[:16]
            ip = str(item.get("ip", ""))[:45]
            port = _to_int(item.get("port"), 0)
            try:
                socket.inet_aton(ip)
            except OSError:
                continue
            if pid and 1024 <= port <= 65535:
                clean.append({"pid": pid, "name": str(item.get("name", "друг"))[:24], "ip": ip, "port": port})
        if clean:
            self.roster = clean

    # --- Адаптивная частота: замер RTT и подстройка sync_timer ---

    def _probe_rtt(self) -> None:
        """Хост шлёт каждому клиенту эхо-пакет с меткой времени; клиент слегка «пингует» хост (ts в ping/pong)."""
        if not self.active or self.public_mode:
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
        if self.public_mode:
            if self.sync_timer.interval() != PUBLIC_SYNC_INTERVAL_MS:
                self.sync_timer.setInterval(PUBLIC_SYNC_INTERVAL_MS)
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
        if not self.active or (self.sock is None and not self.public_mode):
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
            if len(self.peers) >= self.max_players - 1:
                self._sendto(addr, {"type": "full", **self._base()})
                return
            peer = self._pending_peers.pop(pid, None)  # друг с окном, пережившим миграцию хоста
            if peer is not None:
                peer.update({"last_seen": now, "joined": now, "rtt_ms": None, "rtt_n": 0, "rtt_at": 0.0})
                win = peer.get("window")
                if win is not None:
                    win.peer_key = addr
            else:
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
            if not self.public_mode:
                self._broadcast(msg, exclude=addr)  # UDP-хост ретранслирует состояние остальным
        elif mtype == "leave":
            self._remove_peer(addr, announce=True)
        elif mtype == "chat" and not to:
            self._on_chat(msg, pid)  # общий чат: показываем у себя и пересылаем остальным
            if not self.public_mode:
                self._broadcast(msg, exclude=addr)
        else:
            self._handle_direct(msg, mtype, pid, addr)

    def _handle_as_client(
        self, msg: dict, mtype: str, pid: str, addr: tuple[str, int], now: float
    ) -> None:
        if self.public_mode and not bool(msg.get("host")):
            if mtype == "state":
                self._update_friend((pid, 0), msg)
            elif mtype == "leave":
                self._remove_peer((pid, 0), announce=False)
            elif not msg.get("to") or str(msg.get("to")) == self.my_pid:
                self._handle_direct(msg, mtype, pid, (pid, 0))
            return
        if self.host_addr is None:
            if not self.public_mode:
                return
        if not self.public_mode and addr != self.host_addr:
            if mtype == "pong" and msg.get("host") and addr[1] == self.host_addr[1]:
                self.host_addr = addr  # у хоста несколько адресов — берём тот, с которого ответили
            else:
                return
        if self.public_mode and bool(msg.get("host")):
            self.host_addr = (pid, 0)
        self.host_last_seen = now
        from_host = bool(msg.get("host"))
        if from_host:
            self.host_pid = pid
            self.max_players = max(3, min(MAX_PLAYERS, _to_int(msg.get("max_players"), self.max_players)))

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
                self._refresh_multiplayer_window()
                if self._lost_connection:  # хост вернулся (возможно, перезапущенный): старые каналы мертвы
                    self._lost_connection = False
                    self._reset_chat()
                players = _to_int(msg.get("players"), 2)
                self.ui.show_bubble(
                    f"🌐 Подключено! Игроков в лобби: {players}/{self.max_players}", duration_ms=4_000
                )
        elif mtype == "full":
            self.ui.show_bubble(
                f"⚠️ Лобби заполнено (максимум {self.max_players} игроков).", duration_ms=5_000
            )
            self.close_lobby(silent=True)
        elif mtype == "closed":
            self._on_host_lost(closed=True)
        elif mtype == "leave":
            self._remove_peer((pid, 0), announce=False)
        elif mtype == "rtt" and from_host:
            self._sendto(self.host_addr, {"type": "rtt_r", "ts": msg.get("ts"), **self._base()})
        elif mtype == "state":
            if from_host:
                self._read_sync_ms(msg)
                self._store_roster(msg.get("roster"))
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
            self._handle_direct(msg, mtype, pid, addr)

    def _handle_direct(self, msg: dict, mtype: str, pid: str, addr: tuple[str, int]) -> None:
        games = self.controller.games
        if mtype == "wake_req":
            if self.pet.sleeping and not self.pet.sleep_forced:
                self.pet.wake_up(show_wug=True)
        elif mtype == "gift":
            self._on_gift(msg, addr)
        elif mtype.startswith("wl_"):
            games.on_wl_packet(mtype, msg, pid)
        elif mtype.startswith("pvp_"):
            games.on_pvp_packet(mtype, msg, pid)
        elif mtype.startswith("ch_"):  # совместная ловля Георгов
            games.on_ch_packet(mtype, msg, pid)
        elif mtype == "hello":
            self._on_hello(msg, addr)
        elif mtype == "feed":
            self._on_feed(msg, pid, addr)
        elif mtype == "feed_resp":
            self._on_feed_resp(msg, pid)
        elif mtype == "chat":
            self._on_chat(msg, pid)

    # --- Друзья: окна и состояния ---

    def _update_friend(self, key: tuple[str, int], msg: dict) -> None:
        peer = self.peers.get(key)
        if peer is None:
            if len(self.peers) >= self.max_players - 1:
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
        self._refresh_multiplayer_window()

    def _sync_friend_window(self, key: tuple[str, int], peer: dict) -> None:
        state: dict = peer["state"]
        size = max(32, min(512, _to_int(state.get("size"), 128)))
        # Размер друга «у себя» (ПКМ -> Размер): только на нашем клиенте. В ПВП и ловле — реальный размер (честно).
        local_size = self.friend_local_size.get(str(peer.get("pid", "")))
        if local_size and not self._friend_fight_active(peer):
            size = local_size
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
            from ui import format_mmss

            win.boost_label.set_boost(boost, f"x{boost} — {format_mmss(_to_int(state.get('boost_left'), 0))}")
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
        peer["target"] = (pos.x(), pos.y())  # к ней окно плавно подтягивает _smooth_friends (16 мс)
        if not keep_local and not win.isVisible():
            win.move(pos)  # первое появление — сразу на место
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
        self._refresh_multiplayer_window()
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
        if self._pending_peers and now - self._pending_since > PENDING_PEER_TTL_S:
            self._drop_pending_peers()
        if not self.is_host and self.connected and now - self.host_last_seen > PEER_TIMEOUT_S:
            if self.public_mode:
                self.ui.show_bubble("⚠️ Хост онлайн-комнаты отключился.", duration_ms=4_000)
                self.close_lobby(silent=True)
            else:
                self._on_host_lost(closed=False)

    # --- Миграция хоста ---

    def _on_host_lost(self, closed: bool) -> None:
        """Хост закрыл лобби или пропал. Лобби не закрываем: следующий в ростере становится новым хостом."""
        old_pid = self.host_pid
        old_name = next((str(e["name"]) for e in self.roster if e["pid"] == old_pid), "Хост")
        candidates = [e for e in self.roster if e["pid"] != old_pid]
        self.roster = candidates  # если и новый хост пропадёт — в следующий раз возьмём следующего
        if self.host_addr is not None and self.host_addr in self.peers:  # окно старого хоста убираем тихо
            peer = self.peers.pop(self.host_addr)
            win = peer.get("window")
            if win is not None:
                win.close()
                win.deleteLater()
            self._notify_peer_gone(str(peer.get("pid", "")))

        if not any(e["pid"] == self.my_pid for e in candidates) and candidates:
            candidates = []  # нас нет в ростере (хост нас ещё не записал) — безопасно не мигрируем
        if not candidates:
            if closed:
                self.ui.show_bubble("🌐 Хост закрыл лобби.", duration_ms=4_000)
                self.close_lobby(silent=True)
            else:  # старое поведение: ждём возвращения хоста, но мёртвые каналы чата не оставляем
                self.connected = False
                self._lost_connection = True
                for key in list(self.peers):
                    self._remove_peer(key, announce=False)
                self._reset_chat()
                self.ui.show_bubble("⚠️ Хост не отвечает — пробую переподключиться...", duration_ms=5_000)
            return

        new = candidates[0]
        if new["pid"] == self.my_pid:
            self._become_host(old_name)
        else:
            self._follow_new_host(new, old_name)

    def _follow_new_host(self, new: dict, old_name: str) -> None:
        """Остаёмся клиентом, но переключаемся на нового хоста. Чат и окна друзей сохраняются."""
        new_addr = (str(new["ip"]), int(new["port"]))
        self.host_addr = new_addr
        self.host_pid = str(new["pid"])
        self.host_last_seen = time.monotonic()
        self.my_rtt_ms = None
        virtual = (str(new["pid"]), 0)  # новый хост раньше был «обычным клиентом» с виртуальным ключом
        peer = self.peers.pop(virtual, None)
        if peer is not None:
            self.peers[new_addr] = peer
            win = peer.get("window")
            if win is not None:
                win.peer_key = new_addr
        self._send_ping()
        if self.chat_window is not None:
            self.chat_window.refresh_channels()
        self.ui.show_bubble(f"👑 {old_name} вышел. Новый хост: {new['name']}!", duration_ms=5_000)

    def _become_host(self, old_name: str) -> None:
        """Мы следующий в ростере: открываем сокет на порту лобби и продолжаем рассылать state."""
        port = self.session_port
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", port))
            sock.settimeout(0.2)
        except OSError as exc:
            self.ui.show_bubble(f"⚠️ Не удалось стать хостом (порт {port}): {exc}", duration_ms=6_000)
            self.close_lobby(silent=True)
            return
        self._stop_event.set()  # старый приёмный поток завершится сам
        old_sock = self.sock
        self.sock = sock
        if old_sock is not None:
            try:
                old_sock.close()
            except OSError:
                pass
        self._stop_event = threading.Event()
        self._recv_thread = threading.Thread(
            target=self._recv_loop, args=(sock, self._stop_event), daemon=True
        )
        self._recv_thread.start()

        # Друзья с открытыми окнами ждут переподключения (их адреса хост узнает из пакетов).
        self._pending_peers = {str(p.get("pid", "")): p for p in self.peers.values() if p.get("pid")}
        self._pending_since = time.monotonic()
        self.peers = {}
        self.is_host = True
        self.connected = True
        self.host_addr = None
        self.host_pid = ""
        best, has_valid_net = self._pick_host_ip()
        self.lobby_ip = best if has_valid_net else None  # Discord RPC: party_id тот же, join_secret — наш адрес
        self.lobby_port = port if has_valid_net else None
        self._session_started = time.monotonic()
        self._last_recompute = self._session_started
        self._adaptive_ms = SYNC_BASE_MS
        self._session_token += 1
        if self.chat_window is not None:
            self.chat_window.refresh_channels()
        self.ui.show_bubble(f"👑 {old_name} вышел. Новый хост: {self.pet.user_name} (это ты)!", duration_ms=5_000)

    def _drop_pending_peers(self) -> None:
        for peer in self._pending_peers.values():
            win = peer.get("window")
            if win is not None:
                win.close()
                win.deleteLater()
            self._notify_peer_gone(str(peer.get("pid", "")))
        self._pending_peers.clear()

    # --- Плавное движение окон друзей ---

    def _smooth_friends(self) -> None:
        """Подтягивает окна друзей к последней позиции из state (интерполяция 60 FPS, без рывков при скачках пинга)."""
        for peer in list(self.peers.values()) + list(self._pending_peers.values()):
            win = peer.get("window")
            target = peer.get("target")
            if win is None or target is None or not win.isVisible():
                continue
            if peer.get("local_move") or peer.get("coop_hold") or win._drag_offset is not None:
                continue
            cur = win.pos()
            dx, dy = target[0] - cur.x(), target[1] - cur.y()
            if dx == 0 and dy == 0:
                continue
            if abs(dx) + abs(dy) > FRIEND_SNAP_PX or (abs(dx) <= 1 and abs(dy) <= 1):
                win.move(target[0], target[1])
                continue
            nx = cur.x() + (dx * FRIEND_LERP if abs(dx) > 1 else dx)
            ny = cur.y() + (dy * FRIEND_LERP if abs(dy) > 1 else dy)
            win.move(int(round(nx)), int(round(ny)))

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
        fighting = self._friend_fight_active(peer)
        size_menu = menu.addMenu("🔍 Размер у себя")
        cur_size = self.friend_local_size.get(str(peer["pid"])) or max(32, min(512, _to_int(peer["state"].get("size"), 128)))
        for label, delta in (("➖ Меньше", -16), ("➕ Больше", 16)):
            act = size_menu.addAction(label)
            act.setEnabled(not fighting)
            act.triggered.connect(lambda _c=False, d=delta: self.set_friend_local_size(key, cur_size + d))
        reset_act = size_menu.addAction("↺ Как у друга")
        reset_act.setEnabled(not fighting and str(peer["pid"]) in self.friend_local_size)
        reset_act.triggered.connect(lambda: self.set_friend_local_size(key, None))
        if fighting:
            size_menu.setTitle("🔍 Размер у себя (недоступно в бою)")
        local_act = menu.addAction("Передвигать у себя")
        local_act.setCheckable(True)
        local_act.setChecked(bool(peer.get("local_move")))
        local_act.triggered.connect(lambda checked: self.set_local_move(key, checked))
        menu.exec(global_pos)

    def _friend_fight_active(self, peer: dict) -> bool:
        """Идёт ПВП или ловля Георгов с этим другом: размер менять нельзя (иначе в него легче попасть)."""
        games = self.controller.games
        pid = str(peer.get("pid", ""))
        pvp = games.pvp
        if pvp is not None and not pvp.finished and pvp.opp_pid == pid:
            return True
        return games.coop_game is not None and not games.coop_game.finished

    def set_friend_local_size(self, key: tuple[str, int], size: int | None) -> None:
        """Размер Георга друга только у нас (друг и остальные ничего не видят). None — как у друга."""
        peer = self.peers.get(key)
        if peer is None:
            return
        pid = str(peer.get("pid", ""))
        if size is None:
            self.friend_local_size.pop(pid, None)
        else:
            self.friend_local_size[pid] = max(48, min(256, (int(size) // 16) * 16))
        self._sync_friend_window(key, peer)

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

    def invite_pvp_pid(self, pid: str) -> None:
        """Вызов на дуэль по pid друга (из меню «Мини-игры → Вызвать на ПВП»): без поиска окна друга на экране."""
        key = next((k for k, p in self.peers.items() if p.get("pid") == pid), None)
        if key is None:
            self.ui.show_bubble("⚔ Этого друга уже нет в сети", duration_ms=2_500)
            return
        self.invite_to_pvp(key)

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

    def _on_hello(self, msg: dict, sender_addr: tuple[str, int]) -> None:
        now = time.monotonic()
        if now - self._hello_got.get(sender_addr, -99.0) < HELLO_COOLDOWN_S - 0.5:
            return
        self._hello_got[sender_addr] = now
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

    def _on_feed(self, msg: dict, sender_pid: str, sender_addr: tuple[str, int]) -> None:
        fid = str(msg.get("fid", ""))[:16]
        if not fid or fid in self._seen_feeds:
            return
        # Защита от спама: кулдаун проверяем и у получателя (раньше он стоял только у отправителя,
        # и модифицированный клиент мог закидать Георга мандаринами за секунду).
        now = time.monotonic()
        if now - self._feed_got.get(sender_addr, -99.0) < FEED_COOLDOWN_S - 0.5:
            self._seen_feeds.append(fid)
            self._send_to_pid(sender_pid, {"type": "feed_resp", "fid": fid, "status": "digesting"}, burst=True)
            return
        self._feed_got[sender_addr] = now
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

    def _on_gift(self, msg: dict, sender_addr: tuple[str, int]) -> None:
        gid = str(msg.get("gid", ""))[:24]
        if not gid or gid in self._seen_gifts:
            return
        self._seen_gifts.append(gid)
        del self._seen_gifts[:-50]
        if str(msg.get("kind", "")) != "zm":
            return
        now = time.time()
        # Защита от накрутки: от одного друга принимаем не чаще, чем раз в кулдаун.
        if now - self._gift_from.get(sender_addr, 0.0) < GIFT_COOLDOWN_S - 30:
            return
        self._gift_from[sender_addr] = now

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

            boost_line = f"\nБустер x{boost}: {format_mmss(_to_int(state.get('boost_left'), 0))}"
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
        self.public_mode = False
        self.public_room_code = None
        self.public_room = False
        self.public_players = 0
        self.radmin_warning_active = False
        self.sync_timer.stop()
        self.cleanup_timer.stop()
        self.rtt_timer.stop()
        self.adapt_timer.stop()
        self.smooth_timer.stop()
        self._drop_pending_peers()
        self.roster = []
        self.session_port = 0
        self._adaptive_ms = SYNC_BASE_MS
        self._host_sync_ms = SYNC_BASE_MS
        self.my_rtt_ms = None
        self._stop_event.set()
        self._public_stop_event.set()
        if self.public_ws is not None:
            self.public_ws.close()
            self.public_ws = None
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
        dialog = self._multiplayer_window
        if dialog is not None:
            try:
                public_status = getattr(dialog, "public_status_label", None)
                if public_status is not None:
                    public_status.setText("Нет активной онлайн-комнаты.")
                code_label = getattr(dialog, "public_code_label", None)
                if code_label is not None:
                    code_label.setText("Код появится после создания комнаты.")
                copy_button = getattr(dialog, "public_copy_button", None)
                if copy_button is not None:
                    copy_button.setEnabled(False)
                local_status = getattr(dialog, "local_status_label", None)
                if local_status is not None:
                    local_status.clear()
            except RuntimeError:
                pass
        self._refresh_multiplayer_window()
        if not silent and was_active:
            self.ui.show_bubble("🌐 Соединение с лобби завершено.", duration_ms=3_000)