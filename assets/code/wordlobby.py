"""Лобби слов в мультиплеере: до 5 игроков + Георг, очередь ходов, приглашения, запреты.

Архитектура: «хост партии» (тот, кто открыл «Слова» в мультиплеере) — единственный источник правды.
Он проверяет слова, ведёт очередь и рассылает всем снимок состояния (wl_state). Гости только
показывают снимок и отправляют свои слова (wl_word). Пакеты шлются через MultiplayerManager.send_to
(важные — с повторами, у получателя есть дедупликация по seq / mid / iid).

Пакеты:
  wl_invite       хост -> гость   приглашение (15 с на ответ)
  wl_invite_resp  гость -> хост   принял / отказался (reason: busy | timeout | "")
  wl_cancel       хост -> гость   приглашение отозвано
  wl_state        хост -> гости   снимок партии (лобби / игра / конец)
  wl_word         гость -> хост   слово на своём ходу
  wl_reject       хост -> гость   слово не принято (текст причины)
  wl_ok           хост -> гость   слово принято (+XP)
  wl_leave        гость -> хост   гость вышел
  wl_georg_call   гость -> хост   просьба вернуть Георга после отдыха
"""

from __future__ import annotations

import ai_chat
import themes

import random
import time
import uuid
from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QButtonGroup,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from games import (
    LIGHT_PANEL_STYLE,
    FriendInvitePanel,
    WordGameWindow,
    check_word_move,
    get_last_significant_letter,
    give_up_phrase,
    normalize_word,
    place_near_pet,
    word_key,
)
from ui import available_geometry_for

if TYPE_CHECKING:
    from games import GameController

GEORG = "georg"  # «pid» Георга в очереди ходов
MAX_HUMANS = 5  # игроков-людей в партии (Георг — сверх этого)
INVITE_SECONDS = 15  # столько висит приглашение у друга
INVITE_GRACE_S = 2.0  # запас хоста на сетевую задержку
TURN_TIMEOUT_S = 60.0  # ход человека по умолчанию: не успел — ход пропускается
TURN_TIMEOUT_MIN_S = 10  # своё значение таймера хода: от 10 до 300 секунд
TURN_TIMEOUT_MAX_S = 300
BOT_NAME = "🤖 Георг (Бот)"  # бот всегда подписан так, чтобы его не путали с живым игроком по имени Георг
BOT_HTML = '<span style="color:#1E5AA8"><b>🤖 Георг (Бот)</b></span>'


def looks_like_georg(name: str) -> bool:
    """Ник живого игрока похож на «Георг» (рус./лат.) — его помечаем 👤, чтобы не путать с ботом."""
    low = name.strip().lower().replace("ё", "е")
    return low.startswith("георг") or low.startswith("georg") or low.startswith("gеorg")


def human_label(name: str) -> str:
    return f"👤 {name}" if looks_like_georg(name) else name
STATE_RESEND_S = 3.0  # хост раз в 3 с повторяет последний снимок (лечит потерю UDP)

TEMPLATES: dict[str, str] = {
    "georg_first": "Георг → игроки",
    "mixed": "Игроки → Георг → игроки",
    "georg_last": "Игроки → Георг",
}

STATUS_TEXT: dict[str, str] = {
    "host": "👑 {n} (хост)",
    "joined": "✅ {n}",
    "pending": "⏳ {n} — приглашён",
    "declined": "❌ {n} — отказался",
    "timeout": "⌛ {n} — не ответил",
    "busy": "💤 {n} — занят",
    "left": "🚪 {n} — вышел",
}


def build_order(humans: list[str], georg: bool, template: str) -> list[str]:
    """Очередь ходов: люди в порядке входа (хост первый) + Георг по шаблону."""
    if not georg:
        return list(humans)
    if template == "georg_first":
        return [GEORG] + list(humans)
    if template == "mixed":
        k = (len(humans) + 1) // 2
        return list(humans[:k]) + [GEORG] + list(humans[k:])
    return list(humans) + [GEORG]


def phase_is_playing(v: dict) -> bool:
    return str(v.get("phase", "")) == "playing"


# --- Окно партии ---


class WordLobbyWindow(WordGameWindow):
    """Окно слов с панелью игроков и кнопками лобби (видны только хосту до старта)."""

    def __init__(self, title: str, give_up_text: str) -> None:
        super().__init__(title, give_up_text)
        lay = self.layout()
        self.players_lbl = QLabel("")
        self.players_lbl.setWordWrap(True)
        self.players_lbl.setTextFormat(Qt.TextFormat.RichText)
        lay.insertWidget(1, self.players_lbl)

        self.chk_less_thinking = QCheckBox("⚡ Меньше думай")
        lay.insertWidget(2, self.chk_less_thinking)
        self.lobby_bar = QWidget()
        bar = QHBoxLayout(self.lobby_bar)
        bar.setContentsMargins(0, 0, 0, 0)
        self.btn_lobby = QPushButton("⚙ Лобби Слова")
        self.btn_start = QPushButton("▶ Начать")
        bar.addWidget(self.btn_lobby)
        bar.addWidget(self.btn_start)
        lay.insertWidget(3, self.lobby_bar)
        self.lobby_bar.hide()
        self.georg_bar = QWidget()
        georg_row = QHBoxLayout(self.georg_bar)
        georg_row.setContentsMargins(0, 0, 0, 0)
        self.btn_recall_georg = QPushButton("Позвать Георга")
        georg_row.addWidget(self.btn_recall_georg)
        lay.insertWidget(4, self.georg_bar)
        self.georg_bar.hide()
        self.invites = FriendInvitePanel()  # друзья онлайн + «➕ Пригласить» (только хосту в лобби)
        lay.insertWidget(5, self.invites)
        self.invites.hide()
        self.setMinimumWidth(400)


class WordLobbySettingsDialog(QDialog):
    """Настройки лобби: играет ли Георг, сколько игроков, шаблон очереди, кого запретить."""

    def __init__(
        self,
        parent: QWidget | None,
        settings: dict,
        friends: list[tuple[str, str]],
        min_players: int,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("GamePanel")
        self.setWindowTitle("⚙ Лобби Слова")
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        themes.sset(self, 
            LIGHT_PANEL_STYLE
            + " QCheckBox, QRadioButton { color: #1E1E1E; } "
            "QSpinBox, QComboBox { background: #FFFFFF; color: #1E1E1E; border: 1px solid #999; "
            "border-radius: 4px; padding: 2px 4px; } "
            "QComboBox QAbstractItemView { background: #FFFFFF; color: #1E1E1E; }"
        )
        self._friends = friends
        self._old_banned: set[str] = set(settings.get("banned", set()))

        lay = QVBoxLayout(self)
        self.chk_georg = QCheckBox("🤖 Георг играет вместе с вами")
        self.chk_georg.setChecked(bool(settings.get("georg", True)))
        lay.addWidget(self.chk_georg)
        self.chk_less_thinking = QCheckBox("Меньше думай")
        self.chk_less_thinking.setChecked(bool(settings.get("less_thinking", False)))
        lay.addWidget(self.chk_less_thinking)

        row = QHBoxLayout()
        row.addWidget(QLabel("👥 Сколько игроков (с тобой, без Георга):"))
        self.spin_max = QSpinBox()
        self.spin_max.setRange(max(1, min_players), MAX_HUMANS)
        self.spin_max.setValue(max(self.spin_max.minimum(), min(MAX_HUMANS, int(settings.get("max", 5)))))
        row.addWidget(self.spin_max)
        lay.addLayout(row)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("🔁 Очередь ходов:"))
        self.combo_template = QComboBox()
        for key, title in TEMPLATES.items():
            self.combo_template.addItem(title, key)
        idx = self.combo_template.findData(settings.get("template", "georg_last"))
        self.combo_template.setCurrentIndex(max(0, idx))
        row2.addWidget(self.combo_template, 1)
        lay.addLayout(row2)
        self.chk_georg.toggled.connect(self.combo_template.setEnabled)
        self.combo_template.setEnabled(self.chk_georg.isChecked())

        # Таймер передачи хода при АФК
        lay.addWidget(QLabel("⏳ Время на ход:"))
        cur = int(settings.get("turn_timeout", 60))
        self.rb_60 = QRadioButton("60 сек (по умолчанию)")
        self.rb_never = QRadioButton("Никогда (без таймера)")
        self.rb_custom = QRadioButton("Своё (от 10 до 300 сек):")
        group = QButtonGroup(self)
        for rb in (self.rb_60, self.rb_never, self.rb_custom):
            group.addButton(rb)
        self.spin_turn = QSpinBox()
        self.spin_turn.setRange(TURN_TIMEOUT_MIN_S, TURN_TIMEOUT_MAX_S)
        self.spin_turn.setSuffix(" с")
        self.spin_turn.setValue(cur if TURN_TIMEOUT_MIN_S <= cur <= TURN_TIMEOUT_MAX_S and cur != 60 else 30)
        (self.rb_never if cur == 0 else self.rb_60 if cur == 60 else self.rb_custom).setChecked(True)
        lay.addWidget(self.rb_60)
        lay.addWidget(self.rb_never)
        custom_row = QHBoxLayout()
        custom_row.addWidget(self.rb_custom)
        custom_row.addWidget(self.spin_turn)
        custom_row.addStretch(1)
        lay.addLayout(custom_row)
        self.rb_custom.toggled.connect(self.spin_turn.setEnabled)
        self.spin_turn.setEnabled(self.rb_custom.isChecked())

        lay.addWidget(QLabel("🚫 Запретить игрокам (их нельзя будет пригласить):"))
        self.ban_boxes: dict[str, QCheckBox] = {}
        if friends:
            for pid, name in friends:
                box = QCheckBox(name)
                box.setChecked(pid in self._old_banned)
                self.ban_boxes[pid] = box
                lay.addWidget(box)
        else:
            empty = QLabel("(в лобби пока никого нет)")
            themes.sset(empty, "color: #777777;")
            lay.addWidget(empty)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def result_settings(self) -> dict:
        online = {pid for pid, _ in self._friends}
        banned = {pid for pid in self._old_banned if pid not in online}  # офлайн-запреты не теряем
        banned |= {pid for pid, box in self.ban_boxes.items() if box.isChecked()}
        return {
            "georg": self.chk_georg.isChecked(),
            "less_thinking": self.chk_less_thinking.isChecked(),
            "max": self.spin_max.value(),
            "template": str(self.combo_template.currentData()),
            "turn_timeout": 0 if self.rb_never.isChecked() else (60 if self.rb_60.isChecked() else self.spin_turn.value()),
            "banned": banned,
        }


# --- Приглашение (всплывашка слева сверху) ---


class _DrainBar(QWidget):
    """Полоска, которая опустошается слева направо (fraction: 1.0 -> 0.0)."""

    def __init__(self) -> None:
        super().__init__()
        self.fraction = 1.0
        self.setFixedHeight(10)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#CFC58A"))
        p.drawRoundedRect(QRectF(0, 0, w, h), 4, 4)
        f = max(0.0, min(1.0, self.fraction))
        if f > 0:
            color = QColor("#43A047") if f > 0.33 else QColor("#E53935")
            p.setBrush(color)
            p.drawRoundedRect(QRectF(0, 0, w * f, h), 4, 4)
        p.end()


class WordInvitePopup(QWidget):
    """Приглашение в слова: сверху слева, полная шкала опустошается за 15 с."""

    def __init__(
        self, host_pid: str, host_name: str, session: str, on_result, text: str | None = None
    ) -> None:
        super().__init__()
        self.host_pid = host_pid
        self.session = session
        self._on_result = on_result
        self._done = False
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setObjectName("InvitePopup")
        themes.sset(self, 
            "QWidget#InvitePopup { background-color: #FFFFD8; border: 1px solid #888; "
            "border-radius: 6px; } QLabel { color: #1E1E1E; } "
            "QPushButton { background-color: #FFFDF0; color: #1E1E1E; border: 1px solid #999; "
            "border-radius: 4px; padding: 4px 10px; } "
            "QPushButton:hover { background-color: #F3E7A3; }"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        title = QLabel(text or f"🎯 {host_name} зовёт тебя в «Слова»!")
        title.setWordWrap(True)
        themes.sset(title, "font-weight: bold;")
        lay.addWidget(title)
        self.bar = _DrainBar()
        lay.addWidget(self.bar)
        row = QHBoxLayout()
        self.btn_accept = QPushButton("✅ Принять")
        self.btn_decline = QPushButton("❌ Отклонить")
        self.btn_accept.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_decline.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_accept.clicked.connect(lambda: self._finish(True, ""))
        self.btn_decline.clicked.connect(lambda: self._finish(False, ""))
        row.addWidget(self.btn_accept)
        row.addWidget(self.btn_decline)
        lay.addLayout(row)
        self.setFixedWidth(300)

        self._deadline = time.monotonic() + INVITE_SECONDS
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)

    def present(self) -> None:
        geo = available_geometry_for(None)
        self.adjustSize()
        self.move(geo.left() + 16, geo.top() + 16)
        self.show()
        self._timer.start()

    def _tick(self) -> None:
        left = self._deadline - time.monotonic()
        self.bar.fraction = max(0.0, left / INVITE_SECONDS)
        self.bar.update()
        if left <= 0:
            self._finish(False, "timeout")

    def _finish(self, accepted: bool, reason: str) -> None:
        if self._done:
            return
        self._done = True
        self._timer.stop()
        self.hide()
        callback, self._on_result = self._on_result, None
        self.deleteLater()
        if callback:
            callback(accepted, reason)

    def cancel(self) -> None:
        """Хост отозвал приглашение или отключился: закрываем без ответа."""
        if self._done:
            return
        self._done = True
        self._timer.stop()
        self.hide()
        callback, self._on_result = self._on_result, None
        self.deleteLater()
        if callback:
            callback(None, "cancelled")  # type: ignore[arg-type]

    def closeEvent(self, event) -> None:
        self.cancel()
        event.accept()


# --- Партия ---


class WordLobbyGame(QObject):
    """Партия в слова через мультиплеер. role: "host" (ведёт партию) или "guest"."""

    word_validation_result = pyqtSignal(int, object, object)

    def __init__(
        self,
        games: "GameController",
        words: list[str],
        role: str,
        session: str | None = None,
        host_pid: str = "",
        host_name: str = "",
    ) -> None:
        super().__init__(games)
        self.games = games
        self.pet = games.pet
        self.mp = games.controller.mp
        self.role = role
        self.words = [normalize_word(word) for word in words]
        self.word_set = {word_key(word) for word in self.words}
        self.session = session or uuid.uuid4().hex[:8]
        self.my_pid = self.mp.my_pid
        self.host_pid = self.my_pid if role == "host" else host_pid
        self.host_name = host_name or self.pet.user_name
        self.finished = False
        self.phase = "lobby"

        # Состояние хоста (источник правды)
        self.settings = games.word_lobby_settings
        self.players: list[dict] = []
        if role == "host":
            self.players.append({"pid": self.my_pid, "name": self.pet.user_name, "status": "host"})
        self.order: list[str] = []
        self.turn_idx = 0
        self.used: list[str] = []
        self.used_set: set[str] = set()
        self.last_letter = ""
        self.move_no = 0
        self.moves: list[tuple[int, str, str]] = []
        self._georg_fatigue_at: int | None = None
        self._georg_tired = False
        self._georg_recall_at = 0.0
        self._guest_georg_recall_at = 0.0
        self.word_counts: dict[str, int] = {}
        self.last_mover = ""
        self.seq = 0
        self.rewards: dict[str, int] = {}
        self.end_reason = ""
        self.end_winner = ""
        self._turn_token = 0
        self._turn_deadline = 0.0
        self._last_state_sent = 0.0
        self._seen_mids: list[str] = []
        self.event_text = ""
        self._word_validation_id = 0
        self._pending_word_validation: dict[str, object] | None = None
        self.word_validation_result.connect(self._on_word_validation_result)

        # Состояние вида (и у хоста, и у гостей)
        self.view: dict = {}
        self.last_seq = -1
        self.seen_move_n = 0
        self.my_words = 0
        self._rewarded = False
        self._awaiting_since = 0.0
        self._view_deadline = 0.0  # когда у текущего игрока закончится время хода (по нашим часам); 0 — без таймера
        self._invites_at = 0.0

        title = "🎯 Слова (лобби)" if role == "host" else f"🎯 Слова — {self.host_name}"
        give_up = "✖ Закрыть лобби" if role == "host" else "🏳 Выйти"
        self.window = WordLobbyWindow(title, give_up)
        self.window.chk_less_thinking.setChecked(bool(self.settings.get("less_thinking", False)))
        self.window.chk_less_thinking.setEnabled(role == "host")
        self.window.chk_less_thinking.toggled.connect(self._set_less_thinking)
        self.window.submitted.connect(self.submit_text)
        self.window.give_up_requested.connect(self._on_give_up)
        self.window.closed.connect(self._on_window_closed)
        self.window.btn_lobby.clicked.connect(self.open_settings)
        self.window.btn_start.clicked.connect(self.start_game)
        self.window.btn_recall_georg.clicked.connect(self._on_recall_georg)
        self.window.invites.invite_requested.connect(self._on_invite_click)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1_000)
        self._tick_timer.timeout.connect(self._on_tick)
        self._word_validation_timer = QTimer(self)
        self._word_validation_timer.setSingleShot(True)
        self._word_validation_timer.timeout.connect(self._on_word_validation_timeout)

    # --- Запуск / закрытие ---

    def start(self) -> None:
        self.pet.set_speaking(True)
        self.pet.mp_status = "играет в Слова 🎯"
        if self.role != "host":
            self.games.note_game_played("words_mp")  # у хоста засчитывает GameController.start_word_game
        self.games._voice_word_callback = self.submit_text
        self._tick_timer.start()
        if self.role == "host":
            themes.sset(self.window.feedback, "color: #1E5AA8; font-weight: bold;")
            self.window.feedback.setText("ПКМ по другу → «Пригласить в слова». Можно начать и сразу.")
            self._publish()
        else:
            self.window.set_prompt("Ждём начала игры...")
            self.window.set_input_enabled(False)
        self.window.resize(self.window.sizeHint())
        place_near_pet(self.window, self.games.ui)
        self.window.show()

    def close(self) -> None:
        self.window.close()

    def _finish_local(self) -> None:
        if self.finished:
            return
        self.finished = True
        self._tick_timer.stop()
        self._word_validation_timer.stop()
        self._word_validation_id += 1
        self._pending_word_validation = None
        self._turn_token += 1
        self.games.word_game_active = False
        self.games._voice_word_callback = None
        self.pet.mp_status = ""
        self.pet.set_speaking(False)
        self.window.lobby_bar.hide()
        self.window.georg_bar.hide()
        self.window.chk_less_thinking.setEnabled(False)
        self.window.set_input_enabled(False)
        self.window.set_prompt("Игра окончена")
        self.window.btn_give_up.setText("Закрыть")

    def _on_window_closed(self) -> None:
        if not self.finished:
            if self.role == "host":
                self._end_game("host_closed", text="Хост закрыл игру.")
            else:
                self.mp.send_to(
                    self.host_pid, {"type": "wl_leave", "session": self.session}, burst=True
                )
        self._finish_local()
        self.games._on_lobby_game_closed(self)

    def _on_give_up(self) -> None:
        if self.finished:
            self.window.close()
            return
        if self.role == "guest":
            self.window.show_feedback(give_up_phrase(self.my_words), "#C0392B")
        self.window.close()

    # --- Вспомогательное ---

    def _player(self, pid: str) -> dict | None:
        return next((p for p in self.players if p["pid"] == pid), None)

    def _name_of(self, pid: str) -> str:
        if pid == GEORG:
            return BOT_NAME
        for row in self.view.get("players", []):
            if row[0] == pid:
                return human_label(str(row[1]))
        p = self._player(pid)
        return human_label(str(p["name"])) if p else "игрок"

    def is_banned(self, pid: str) -> bool:
        return pid in self.settings.get("banned", set())

    def _slots_taken(self) -> int:
        return sum(1 for p in self.players if p["status"] in ("host", "joined", "pending"))

    def _guest_pids(self) -> list[str]:
        return [p["pid"] for p in self.players if p["status"] == "joined"]

    def _humans_in_game(self) -> list[str]:
        return [pid for pid in self.order if pid != GEORG]

    def _has_candidates(self) -> bool:
        letter = self.last_letter
        key = word_key(letter)
        return any(
            word_key(w) not in self.used_set and word_key(w).startswith(key)
            for w in self.words
        )

    def _candidates(self) -> list[str]:
        letter = word_key(self.last_letter)
        return [
            w for w in self.words
            if word_key(w) not in self.used_set and word_key(w).startswith(letter)
        ]

    def _turn_timeout(self) -> int:
        """Секунд на ход (настройка хоста); 0 — «Никогда»."""
        try:
            value = int(self.settings.get("turn_timeout", int(TURN_TIMEOUT_S)))
        except (TypeError, ValueError):
            value = int(TURN_TIMEOUT_S)
        if value <= 0:
            return 0
        return max(TURN_TIMEOUT_MIN_S, min(TURN_TIMEOUT_MAX_S, value))

    # --- Снимок состояния ---

    def _snapshot(self) -> dict:
        timeout = self._turn_timeout()
        turn_left = -1
        if self.phase == "playing" and timeout > 0 and self._turn_deadline > 0:
            turn_left = max(0, int(self._turn_deadline - time.monotonic() + 0.999))
        turn = ""
        if self.phase == "playing" and self.order:
            turn = self.order[self.turn_idx % len(self.order)]
        return {
            "seq": self.seq,
            "phase": self.phase,
            "players": [[p["pid"], p["name"], p["status"]] for p in self.players],
            "order": list(self.order),
            "turn": turn,
            "letter": self.last_letter,
            "moves": [list(m) for m in self.moves[-10:]],
            "max": int(self.settings.get("max", 5)),
            "georg": bool(self.settings.get("georg", True)),
            "less_thinking": bool(self.settings.get("less_thinking", False)),
            "georg_tired": self._georg_tired,
            "georg_recall_in": (
                max(0, int(self._georg_recall_at - time.monotonic() + 0.999))
                if self._georg_tired
                else 0
            ),
            "template": str(self.settings.get("template", "georg_last")),
            "turn_timeout": timeout,
            "turn_left": turn_left,
            "text": self.event_text,
            "winner": self.end_winner,
            "reason": self.end_reason,
            "rewards": dict(self.rewards),
        }

    def _publish(self, to: list[str] | None = None) -> None:
        """Хост: новый снимок -> себе и всем гостям."""
        if self.role != "host":
            return
        self.seq += 1
        snap = self._snapshot()
        self._send_snapshot(snap, to)
        self.event_text = ""
        self._apply_view(snap)

    def _send_snapshot(self, snap: dict, to: list[str] | None = None, burst: bool = True) -> None:
        payload = {"type": "wl_state", "session": self.session, **snap}
        for pid in to if to is not None else self._guest_pids():
            self.mp.send_to(pid, payload, burst=burst)
        self._last_state_sent = time.monotonic()

    # --- Отображение (общее для хоста и гостей) ---

    def _roster_html(self, v: dict) -> str:
        rows = v.get("players", [])
        if v.get("phase") == "playing":
            order = v.get("order", [])
            turn = v.get("turn", "")
            names = {r[0]: r[1] for r in rows}
            parts = []
            for pid in order:
                if pid == GEORG:
                    parts.append(f"▶ {BOT_HTML}" if pid == turn else BOT_HTML)
                    continue
                n = human_label(str(names.get(pid, "игрок"))).replace("<", "&lt;")
                parts.append(f"<b>▶ {n}</b>" if pid == turn else n)
            return "Очередь: " + " → ".join(parts) if parts else ""
        lines = []
        for pid, name, status in rows:
            tpl = STATUS_TEXT.get(status, "{n}")
            lines.append(tpl.format(n=human_label(str(name)).replace("<", "&lt;")))
        if v.get("georg", True):
            lines.append(f"{BOT_HTML} играет · очередь: {TEMPLATES.get(v.get('template'), '')}")
        else:
            lines.append(f"{BOT_HTML} не играет")
        lines.append(f"Игроков: макс. {v.get('max', 5)}")
        return "<br>".join(lines)

    def _apply_view(self, v: dict) -> None:
        was_georg_tired = bool(self.view.get("georg_tired", False))
        self.view = v
        win = self.window
        phase = str(v.get("phase", "lobby"))
        self.phase = phase if self.role == "guest" else self.phase
        if self.role == "guest":
            is_georg_tired = bool(v.get("georg_tired", False))
            if is_georg_tired and not was_georg_tired:
                try:
                    cooldown = max(0, int(v.get("georg_recall_in", 120)))
                except (TypeError, ValueError):
                    cooldown = 120
                self._guest_georg_recall_at = time.monotonic() + cooldown
            elif not is_georg_tired:
                self._guest_georg_recall_at = 0.0

        win.players_lbl.setText(self._roster_html(v))
        win.chk_less_thinking.blockSignals(True)
        win.chk_less_thinking.setChecked(bool(v.get("less_thinking", False)))
        win.chk_less_thinking.setEnabled(self.role == "host" and not self.finished)
        win.chk_less_thinking.blockSignals(False)
        turn_left = int(v.get("turn_left", -1)) if str(v.get("turn_left", "-1")).lstrip("-").isdigit() else -1
        self._view_deadline = time.monotonic() + turn_left if phase_is_playing(v) and turn_left >= 0 else 0.0
        for n, name, word in v.get("moves", []):
            n = int(n)
            if n > self.seen_move_n:
                self.seen_move_n = n
                win.add_log(f"{name}: {word}")

        text = str(v.get("text", ""))
        if text and phase != "ended":
            win.show_feedback(text, "#1E5AA8")
            win.add_log(text)

        win.invites.setVisible(self.role == "host" and phase == "lobby" and not self.finished)
        self._refresh_invites()
        self._refresh_georg_button()
        if phase == "lobby":
            win.lobby_bar.setVisible(self.role == "host" and not self.finished)
            win.set_prompt(
                "Лобби слов: зови друзей или начни сразу"
                if self.role == "host"
                else "Ждём начала игры..."
            )
            win.set_input_enabled(False)
        elif phase == "playing":
            win.lobby_bar.hide()
            self.games.word_game_active = True
            win.btn_give_up.setText("🏳 Закончить" if self.role == "host" else "🏳 Выйти")
            self._refresh_turn_ui(v)
        else:  # ended
            win.lobby_bar.hide()
            self._on_ended(v)
        win.adjustSize()

    def _refresh_turn_ui(self, v: dict) -> None:
        turn = str(v.get("turn", ""))
        letter = str(v.get("letter", ""))
        win = self.window
        left = ""
        if self._view_deadline and turn != GEORG:  # обратный отсчёт (при «Никогда» таймера нет)
            left = f" (осталось {max(0, int(self._view_deadline - time.monotonic() + 0.999))} с)"
        if turn == self.my_pid:
            hint = f"на «{letter.upper()}»" if letter else "(любое слово)"
            win.set_prompt(f"Твой ход {hint}{left}")
            win.set_input_enabled(self._awaiting_since == 0.0)
        elif turn == GEORG:
            win.set_prompt(f"{BOT_NAME} думает...")
            win.set_input_enabled(False)
        else:
            hint = f" (ему на «{letter.upper()}»)" if letter else ""
            win.set_prompt(f"⏳ Ход: {self._name_of(turn)}{hint}{left}")
            win.set_input_enabled(False)

    def _on_ended(self, v: dict) -> None:
        if self.finished and self._rewarded:
            return
        reason = str(v.get("reason", ""))
        text = str(v.get("text", "")) or "Игра окончена."
        color = "#1E8E3E" if reason == "exhausted" else "#C0392B"
        if not self._rewarded:
            self._rewarded = True
            xp = int(dict(v.get("rewards", {})).get(self.my_pid, 0))
            if xp > 0:
                self.pet.add_xp(xp)
                self.games.controller.save_state()
                text = self.pet.with_xp_progress(f"{text} +{xp} XP")
        self.window.show_feedback(text, color)
        self._finish_local()
        self.window.btn_give_up.setText("Закрыть")

    # --- Ввод слова ---

    def submit_text(self, raw: str) -> None:
        if self.finished:
            return
        word = normalize_word(raw)
        if not word:
            return
        if self.role == "guest":
            if self.view.get("phase") != "playing" or self.view.get("turn") != self.my_pid:
                return
            if self._awaiting_since:
                return
            self._awaiting_since = time.monotonic()
            self.window.set_input_enabled(False)
            self.window.show_feedback("Проверяю слово...", "#1E5AA8")
            self.mp.send_to(
                self.host_pid,
                {"type": "wl_word", "session": self.session, "word": word[:64], "mid": uuid.uuid4().hex[:10]},
                burst=True,
            )
            return
        # хост
        if self.phase != "playing" or self._current() != self.my_pid:
            return
        self._validate_host_word(self.my_pid, word)

    # --- Логика хоста ---

    def _current(self) -> str:
        if not self.order:
            return ""
        return self.order[self.turn_idx % len(self.order)]

    def open_settings(self) -> None:
        if self.role != "host" or self.phase != "lobby" or self.finished:
            return
        friends = self.mp.friend_pids()
        joined = sum(1 for p in self.players if p["status"] in ("host", "joined"))
        dlg = WordLobbySettingsDialog(self.window, self.settings, friends, joined)
        if not dlg.exec():
            return
        new = dlg.result_settings()
        old_banned = set(self.settings.get("banned", set()))
        self.settings.update(new)
        for pid in set(new["banned"]) - old_banned:
            self._kick_for_ban(pid)
        # Лимит уменьшили: лишние приглашения отзываем (с конца).
        while self._slots_taken() > int(self.settings["max"]):
            pend = [p for p in self.players if p["status"] == "pending"]
            if not pend:
                break
            self.mp.send_to(pend[-1]["pid"], {"type": "wl_cancel", "session": self.session}, burst=True)
            self.players.remove(pend[-1])
        self._publish()

    def _set_less_thinking(self, enabled: bool) -> None:
        if self.role != "host" or self.finished:
            return
        if bool(self.settings.get("less_thinking", False)) == enabled:
            return
        self.settings["less_thinking"] = enabled
        self._publish()

    def _kick_for_ban(self, pid: str) -> None:
        p = self._player(pid)
        if p is None:
            return
        status = p["status"]
        self.players.remove(p)
        if status == "pending":
            self.mp.send_to(pid, {"type": "wl_cancel", "session": self.session}, burst=True)
        elif status == "joined":
            snap = {
                **self._snapshot(),
                "phase": "ended",
                "reason": "kicked",
                "text": "Хост закрыл тебе доступ в эту игру.",
                "rewards": {},
            }
            self.seq += 1
            snap["seq"] = self.seq
            self.mp.send_to(pid, {"type": "wl_state", "session": self.session, **snap}, burst=True)

    def _invite_rows(self) -> list[tuple[str, str, str]]:
        rows = []
        for pid, name in self.mp.friend_pids():
            p = self._player(pid)
            if self.is_banned(pid):
                state = "banned"
            elif p is not None and p["status"] == "joined":
                state = "in"
            elif p is not None and p["status"] == "pending":
                state = "pending"
            else:
                state = "free"
            rows.append((pid, human_label(name), state))
        return rows

    def _refresh_invites(self) -> None:
        if self.role == "host" and self.window.invites.isVisible():
            self.window.invites.set_friends(self._invite_rows())

    def _refresh_georg_button(self) -> None:
        tired = (
            self._georg_tired
            if self.role == "host"
            else bool(self.view.get("georg_tired", False))
        )
        visible = (
            self.role in ("host", "guest")
            and tired
            and not self.finished
            and self.phase == "playing"
        )
        self.window.georg_bar.setVisible(visible)
        if not visible:
            return
        deadline = (
            self._georg_recall_at
            if self.role == "host"
            else self._guest_georg_recall_at
        )
        remaining = max(0, int(deadline - time.monotonic() + 0.999))
        self.window.btn_recall_georg.setEnabled(remaining == 0)
        self.window.btn_recall_georg.setText(
            "Позвать Георга" if remaining == 0 else f"Позвать Георга ({remaining} с)"
        )

    def _on_recall_georg(self) -> None:
        if self.role == "host":
            self._call_georg()
            return
        if (
            self.finished
            or self.phase != "playing"
            or not self.view.get("georg_tired", False)
            or time.monotonic() < self._guest_georg_recall_at
        ):
            self._refresh_georg_button()
            return
        self.mp.send_to(
            self.host_pid,
            {"type": "wl_georg_call", "session": self.session},
            burst=True,
        )

    def _on_invite_click(self, pid: str) -> None:
        err = self.invite(pid)
        if err:
            self.window.show_feedback(err, "#C0392B")
        self._refresh_invites()

    def invite(self, pid: str) -> str:
        """Пригласить друга. Возвращает текст ошибки или "" при успехе."""
        if self.role != "host" or self.finished:
            return "Ты не ведёшь эту партию"
        name = self.mp.peer_name(pid)
        if self.is_banned(pid):
            return f"🚫 {name}: запрещено вами"
        if self.phase != "lobby":
            return "Игра уже идёт"
        if not self.mp.has_peer(pid):
            return f"{name} сейчас не в сети"
        p = self._player(pid)
        if p is not None and p["status"] == "joined":
            return f"{name} уже в лобби"
        if p is not None and p["status"] == "pending":
            return f"{name} уже приглашён"
        if self._slots_taken() >= int(self.settings.get("max", 5)):
            return f"Лобби заполнено (максимум {int(self.settings.get('max', 5))})"
        if p is None:
            p = {"pid": pid, "name": name, "status": "pending"}
            self.players.append(p)
        p["name"] = name
        p["status"] = "pending"
        p["expires"] = time.monotonic() + INVITE_SECONDS + INVITE_GRACE_S
        self.mp.send_to(
            pid,
            {"type": "wl_invite", "session": self.session, "iid": uuid.uuid4().hex[:8]},
            burst=True,
        )
        self._publish()
        return ""

    def _on_invite_resp(self, pid: str, accepted: bool, reason: str) -> None:
        p = self._player(pid)
        if p is None or p["status"] != "pending":
            return
        name = str(p["name"])
        if self.phase != "lobby" or self.is_banned(pid):
            self.mp.send_to(pid, {"type": "wl_cancel", "session": self.session}, burst=True)
            self.players.remove(p)
            self._publish()
            return
        if accepted:
            p["status"] = "joined"
            self.games.ui.show_bubble(f"✅ {name} присоединился к «Словам»", duration_ms=2_500)
        elif reason == "busy":
            p["status"] = "busy"
            self.games.ui.show_bubble(f"{name} сейчас занят.", duration_ms=3_000)
        elif reason == "timeout":
            p["status"] = "timeout"
            self.games.ui.show_bubble(f"{name} не ответил на приглашение.", duration_ms=3_000)
        else:
            p["status"] = "declined"
            self.games.ui.show_bubble(f"{name} отказался от игры.", duration_ms=3_500)
        self._publish()

    def start_game(self) -> None:
        if self.role != "host" or self.phase != "lobby" or self.finished:
            return
        # Висящие приглашения отзываем: начинаем с теми, кто уже в лобби.
        for p in list(self.players):
            if p["status"] == "pending":
                self.mp.send_to(p["pid"], {"type": "wl_cancel", "session": self.session}, burst=True)
                self.players.remove(p)
        humans = [p["pid"] for p in self.players if p["status"] in ("host", "joined")]
        order = build_order(humans, bool(self.settings.get("georg", True)), str(self.settings.get("template")))
        if len(order) < 2:
            self.window.show_feedback(
                "Нужен соперник: позови друга или включи Георга в «Лобби Слова».", "#C0392B"
            )
            self._publish()
            return
        self.order = order
        self.turn_idx = 0
        self.phase = "playing"
        self._georg_tired = False
        self._georg_recall_at = 0.0
        self._georg_fatigue_at = (
            self.move_no + random.randint(45, 80) if GEORG in order else None
        )
        self.word_counts = {pid: 0 for pid in humans}
        self.games.word_game_active = True
        self.event_text = "Игра началась!"
        self._begin_turn()  # сначала дедлайн хода, чтобы снимок нёс верный turn_left
        self._publish()

    def _begin_turn(self) -> None:
        self._turn_token += 1
        timeout = self._turn_timeout()
        self._turn_deadline = time.monotonic() + timeout if timeout > 0 else 0.0  # 0 — «Никогда»
        if self.phase == "playing" and self._current() == GEORG:
            token = self._turn_token
            QTimer.singleShot(random.randint(700, 1300), lambda: self._georg_move(token))

    def _georg_move(self, token: int) -> None:
        if self.finished or token != self._turn_token or self.phase != "playing":
            return
        if self._current() != GEORG:
            return
        if self._georg_fatigue_at is not None and self.move_no >= self._georg_fatigue_at:
            self._georg_tired = True
            self._georg_recall_at = time.monotonic() + 120
            self.order.remove(GEORG)
            self.turn_idx %= len(self.order)
            self.event_text = (
                f"{BOT_NAME} устал вспоминать слова и временно вышел из партии. "
                "Позвать его снова можно через 2 минуты."
            )
            self._begin_turn()
            self._publish()
            return
        candidates = self._candidates()
        if not candidates:
            self._end_game("exhausted", winner=self.last_mover, text=f"{BOT_NAME} не знает слов — партия окончена.")
            return
        self._accept_word(GEORG, BOT_NAME, random.choice(candidates))

    def _call_georg(self) -> None:
        if (
            self.role != "host"
            or self.finished
            or self.phase != "playing"
            or not self._georg_tired
            or time.monotonic() < self._georg_recall_at
        ):
            self._refresh_georg_button()
            return
        current = self._current()
        humans = self._humans_in_game()
        self.order = build_order(
            humans, True, str(self.settings.get("template", "georg_last"))
        )
        self.turn_idx = self.order.index(current) if current in self.order else 0
        self._georg_tired = False
        self._georg_recall_at = 0.0
        self._georg_fatigue_at = self.move_no + random.randint(45, 80)
        self.event_text = f"{BOT_NAME} вернулся в партию! Продолжаем."
        self._begin_turn()
        self._publish()

    def _accept_word(self, pid: str, name: str, word: str) -> None:
        word = normalize_word(word)
        self.used.append(word)
        self.used_set.add(word_key(word))
        self.last_letter = get_last_significant_letter(word)
        self.move_no += 1
        self.moves.append((self.move_no, BOT_NAME if pid == GEORG else human_label(name), word))
        self.moves = self.moves[-10:]
        self.last_mover = pid
        if pid != GEORG:
            self._reward_move(pid)
        if not self._has_candidates():
            who = BOT_NAME if pid == GEORG else human_label(name)
            self._end_game(
                "exhausted",
                winner=pid,
                text=f'🏆 Слов на «{self.last_letter.upper()}» больше нет — побеждает {who}!',
            )
            return
        self.turn_idx = (self.turn_idx + 1) % len(self.order)
        self._begin_turn()  # сначала дедлайн хода, чтобы снимок нёс верный turn_left
        self._publish()

    def _validate_host_word(self, pid: str, word: str, mid: str = "") -> None:
        word = normalize_word(word)
        if self.phase != "playing" or self._current() != pid:
            self._reject_host_word(pid, "Сейчас не твой ход.")
            return
        if any(word_key(word) == word_key(previous) for previous in self.used):
            self._reject_host_word(pid, "Это слово уже было.")
            return
        key = word_key(word)
        is_known = key in self.word_set or any(word_key(item) == key for item in self.word_set)
        needs_validation = not is_known or ai_chat.has_suspicious_word_variant(word, self.used)
        if needs_validation and not bool(self.settings.get("less_thinking", False)):
            self._word_validation_id += 1
            request_id = self._word_validation_id
            self._pending_word_validation = {
                "pid": pid,
                "word": word,
                "mid": mid,
                "turn_token": self._turn_token,
            }
            if pid == self.my_pid:
                self.window.show_feedback("Проверяю слово...", "#1E5AA8")
                self.window.set_input_enabled(False)
            self._word_validation_timer.start(ai_chat.WORD_TIMEOUT_S * 1_000)
            used_words = list(self.used)
            ai_chat.run_async(
                lambda: ai_chat.correct_russian_noun(
                    word, ai_chat.WORD_TIMEOUT_S, used_words
                ),
                lambda canonical, error: self.word_validation_result.emit(
                    request_id, canonical, error
                ),
            )
            return
        self._finish_host_word(pid, word)

    def _on_word_validation_timeout(self) -> None:
        pending = self._pending_word_validation
        if pending is None:
            return
        self._on_word_validation_result(self._word_validation_id, None, "timeout")

    def _on_word_validation_result(
        self, request_id: int, canonical: object, _error: object
    ) -> None:
        if request_id != self._word_validation_id or self._pending_word_validation is None:
            return
        self._word_validation_timer.stop()
        pending = self._pending_word_validation
        self._pending_word_validation = None
        self._word_validation_id += 1
        pid = str(pending["pid"])
        if (
            self.finished
            or self.phase != "playing"
            or self._current() != pid
            or int(pending["turn_token"]) != self._turn_token
        ):
            if not self.finished and pid != self.my_pid:
                self._reject_host_word(pid, "Время хода истекло.")
            if pid == self.my_pid and not self.finished:
                self._refresh_turn_ui(self.view)
            return
        if not isinstance(canonical, str) or not canonical:
            self._reject_host_word(pid, f'Я не знаю такое слово: "{pending["word"]}"')
            return
        self._finish_host_word(
            pid,
            canonical,
            str(pending["word"]),
            validated=True,
        )

    def _finish_host_word(
        self,
        pid: str,
        word: str,
        submitted_word: str | None = None,
        validated: bool = False,
    ) -> None:
        word = normalize_word(word)
        if validated:
            self.word_set.add(word_key(word))
        err = check_word_move(word, self.word_set, self.used, self.last_letter)
        if err:
            self._reject_host_word(pid, err)
            return
        if submitted_word is not None and word_key(submitted_word) != word_key(word):
            self.event_text = f"{word.capitalize()} (пишется правильно именно так 😉)"
        self.word_set.add(word_key(word))
        if pid == self.my_pid:
            self.window.show_feedback("", "#1E1E1E")
        self._accept_word(pid, self._name_of(pid), word)

    def _reject_host_word(self, pid: str, reason: str) -> None:
        if pid == self.my_pid:
            self.window.show_feedback(reason, "#C0392B")
            self._refresh_turn_ui(self.view)
            return
        self.mp.send_to(
            pid,
            {"type": "wl_reject", "session": self.session, "reason": reason[:120]},
        )

    def _reward_move(self, pid: str) -> None:
        self.word_counts[pid] = self.word_counts.get(pid, 0) + 1
        multi = len(self._humans_in_game()) >= 2
        if pid == self.my_pid:
            self.my_words += 1
            self.pet.add_word_xp()  # +1 XP за каждое слово (бустер действует вдвое слабее)
            self.games.controller.save_state()
        elif multi:
            self.mp.send_to(pid, {"type": "wl_ok", "session": self.session}, burst=True)

    def _end_game(self, reason: str, winner: str = "", text: str = "") -> None:
        if self.role != "host" or self.phase == "ended":
            return
        humans = self._humans_in_game()
        self.rewards = {}
        if reason == "exhausted" and winner and winner != GEORG and winner in humans:
            if len(humans) >= 2:  # победитель +10, остальные +5 (только за слова ходов XP не дублируем)
                for pid in humans:
                    self.rewards[pid] = 10 if pid == winner else 5
            else:
                self.rewards[winner] = 10
        self.phase = "ended"
        self.end_reason = reason
        self.end_winner = winner
        self.event_text = text
        self._turn_token += 1
        self.seq += 1
        snap = self._snapshot()
        snap["text"] = text
        # Конец партии шлём всем, кто ещё в лобби/игре.
        self._send_snapshot(snap, to=self._guest_pids())
        for p in list(self.players):
            if p["status"] == "pending":
                self.mp.send_to(p["pid"], {"type": "wl_cancel", "session": self.session}, burst=True)
        self.event_text = ""
        self._apply_view(snap)

    # --- Пакеты ---

    def on_packet(self, mtype: str, msg: dict, pid: str) -> None:
        if self.finished and mtype != "wl_state":
            return
        if self.role == "host":
            if mtype == "wl_invite_resp":
                accepted = bool(msg.get("accepted", False))
                self._on_invite_resp(pid, accepted, str(msg.get("reason", ""))[:12])
            elif mtype == "wl_word":
                self._on_remote_word(pid, msg)
            elif (
                mtype == "wl_georg_call"
                and str(msg.get("session", "")) == self.session
                and pid in self._humans_in_game()
            ):
                self._call_georg()
            elif mtype == "wl_leave":
                self._remove_player(pid, "left")
            return
        # гость
        if pid != self.host_pid:
            return
        if mtype == "wl_state":
            seq = int(msg.get("seq", -1)) if str(msg.get("seq", "")).lstrip("-").isdigit() else -1
            view = {
                k: v
                for k, v in msg.items()
                if k not in ("type", "pid", "name", "host", "to", "session")
            }
            if seq <= self.last_seq:
                if bool(view.get("georg_tired", False)) != bool(
                    self.view.get("georg_tired", False)
                ):
                    self._apply_view(view)
                return
            self.last_seq = seq
            self._awaiting_since = 0.0
            self._apply_view(view)
        elif mtype == "wl_reject":
            self._awaiting_since = 0.0
            self.window.show_feedback(str(msg.get("reason", "Слово не принято."))[:120], "#C0392B")
            self._refresh_turn_ui(self.view)
        elif mtype == "wl_ok":
            self.my_words += 1
            self.pet.add_word_xp()
            self.games.controller.save_state()

    def _on_remote_word(self, pid: str, msg: dict) -> None:
        mid = str(msg.get("mid", ""))[:16]
        if mid:
            if mid in self._seen_mids:
                return
            self._seen_mids.append(mid)
            del self._seen_mids[:-40]
        if self.phase != "playing" or self._current() != pid:
            self._reject_host_word(pid, "Сейчас не твой ход.")
            return
        word = normalize_word(str(msg.get("word", "")))[:64]
        self._validate_host_word(pid, word, mid)

    def _remove_player(self, pid: str, reason: str) -> None:
        p = self._player(pid)
        if p is None or self.finished or pid == self.my_pid:
            return
        name = str(p["name"])
        if self.phase == "lobby":
            if p["status"] == "joined":
                p["status"] = "left"
                self.games.ui.show_bubble(f"🚪 {name} вышел из «Слов»", duration_ms=2_500)
            elif p["status"] == "pending":
                self.players.remove(p)
            self._publish()
            return
        if self.phase != "playing":
            return
        p["status"] = "left"
        if pid in self.order:
            cur = self._current()
            idx = self.order.index(pid)
            self.order.pop(idx)
            if len(self._humans_in_game()) < 1 or len(self.order) < 2:
                self._end_game("all_left", text=f"{name} вышел. Играть больше не с кем.")
                return
            if cur == pid:
                self.turn_idx = idx % len(self.order)
                self.event_text = f"{name} вышел из игры."
                self._begin_turn()
                self._publish()
            else:
                self.turn_idx = self.order.index(cur)
                self.event_text = f"{name} вышел из игры."
                self._publish()
        self.games.ui.show_bubble(f"🚪 {name} вышел из «Слов»", duration_ms=2_500)

    def on_peer_gone(self, pid: str) -> None:
        if self.finished:
            return
        if self.role == "host":
            self._remove_player(pid, "disconnected")
        elif pid == self.host_pid:
            self.window.show_feedback("Хост отключился.", "#C0392B")
            self._finish_local()

    # --- Таймер раз в секунду ---

    def _on_tick(self) -> None:
        if self.finished:
            return
        now = time.monotonic()
        self._refresh_georg_button()
        if self.role == "guest":
            if self._awaiting_since and now - self._awaiting_since > 4.0:
                self._awaiting_since = 0.0
                self._refresh_turn_ui(self.view)
            elif self._view_deadline and self.view.get("phase") == "playing":
                self._refresh_turn_ui(self.view)  # обратный отсчёт хода
            return
        changed = False
        if self.phase == "lobby":
            for p in self.players:
                if p["status"] == "pending" and now > float(p.get("expires", 0.0)):
                    p["status"] = "timeout"
                    self.games.ui.show_bubble(f"{p['name']} не ответил на приглашение.", duration_ms=3_000)
                    self.mp.send_to(p["pid"], {"type": "wl_cancel", "session": self.session})
                    changed = True
        elif self.phase == "playing":
            cur = self._current()
            if self._view_deadline or self._turn_deadline:
                self._refresh_turn_ui(self.view)  # обратный отсчёт у хоста
            if cur != GEORG and self._turn_deadline and now > self._turn_deadline:
                self.event_text = f"⏭ {self._name_of(cur)} пропустил ход (время вышло)."
                self.turn_idx = (self.turn_idx + 1) % len(self.order)
                self._begin_turn()
                self._publish()
                return
        if self.phase == "lobby" and now - self._invites_at > 1.0:  # друзья приходят и уходят
            self._invites_at = now
            self._refresh_invites()
        if changed:
            self._publish()
        elif self.phase in ("lobby", "playing") and now - self._last_state_sent > STATE_RESEND_S:
            self._send_snapshot(self._snapshot())  # тот же seq: гости с потерянным пакетом наверстают


# --- Входящие пакеты лобби слов (вызывает GameController.on_wl_packet) ---


def handle_wl_packet(games: "GameController", mtype: str, msg: dict, pid: str) -> None:
    session = str(msg.get("session", ""))[:16]
    mp = games.controller.mp

    if mtype == "wl_invite":
        _on_invite(games, msg, pid, session)
        return
    if mtype == "wl_cancel":
        popup = games.invite_popup
        if popup is not None and popup.host_pid == pid and popup.session == session:
            popup.cancel()
        return

    game = games.lobby_game
    if game is None or game.session != session:
        return
    game.on_packet(mtype, msg, pid)


_seen_invites: list[str] = []


def _on_invite(games: "GameController", msg: dict, pid: str, session: str) -> None:
    mp = games.controller.mp
    iid = str(msg.get("iid", ""))[:12]
    if not session or not iid or iid in _seen_invites:
        return  # дубликат из повторной отправки
    _seen_invites.append(iid)
    del _seen_invites[:-30]
    name = str(msg.get("name", "друг"))[:24] or "друг"

    def reply(accepted: bool, reason: str = "") -> None:
        mp.send_to(
            pid,
            {"type": "wl_invite_resp", "session": session, "accepted": accepted, "reason": reason},
            burst=True,
        )

    if games.is_busy_for_invite():
        reply(False, "busy")
        return

    def on_result(accepted, reason: str) -> None:
        games.invite_popup = None
        if accepted is None:  # отозвано хостом
            return
        if not accepted:
            reply(False, reason)
            return
        if games.is_busy_for_invite():
            reply(False, "busy")
            return
        game = WordLobbyGame(games, [], role="guest", session=session, host_pid=pid, host_name=name)
        games.lobby_game = game
        game.start()
        reply(True)

    popup = WordInvitePopup(pid, name, session, on_result)
    games.invite_popup = popup
    popup.present()
