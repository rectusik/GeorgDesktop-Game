"""Мини-игры (Фрукты, Слова, Слова на двоих, Поймай курсор, Охота на Георга, Камень-ножницы-бумага),
Казино, а также запуск окон «Кейсы и квесты» (сами окна — в cases.py).

Все игры неблокирующие: без exec(), while + sleep и processEvents().
Раундовые игры — конечные автоматы на QTimer 16 мс (60 FPS).
"""

from __future__ import annotations

import ai_chat
import themes

import collections
import math
import random
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from PyQt6.QtCore import QObject, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QKeySequence,
    QShortcut,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from pet import DEFAULT_PET_SIZE
from skins_data import RARITIES, SKINS_BY_ID, pick_casino_skin
from ui import available_geometry_for, clamp_to_screen

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController
    from pet import GeorgPetState
    from ui import GeorgUI
    from cases import CaseOpenWindow, CasesWindow
    from coophunt import CoopHuntGame
    from pvp import PvpDuel
    from wordlobby import WordInvitePopup, WordLobbyGame

FRUIT_LIST = ["мандарин", "персик", "нектарин", "яблоко", "слива", "манго"]

# --- Казино: призы, шансы (веса на 1000 => сумма ровно 100.0%) ---
# «ничего» = 5 слотов по 47 = 23.5%; «кейс» = 5.0%; «+3 XP» = 13.3%; джекпоты вместе 1.2%; остальные призы — по таблице весов
# ниже (их веса не менялись: кейс и добавка к «+3 XP» забраны только у слотов «ничего»).
CASINO_CASE_REWARD = 1  # сколько кейсов даёт выигрыш «кейс»
CASINO_PRIZES = [
    "ничего",
    "ничего",
    "ничего",
    "ничего",
    "ничего",
    "+3 XP",
    "x2 опыт (4 мин)",
    "x3 опыт (4 мин)",
    "x4 опыт (4 мин)",
    "джекпот x6 опыт (5 мин)",
    "+10 XP",
    "+20 XP",
    "+50 XP",
    "+100 XP",
    "джекпот +1000 XP",
    "+1 ЗМ",
    "+2 ЗМ",
    "+5 ЗМ",
    "джекпот +10 ЗМ",
    "кейс",
    "заморозка",
]
CASINO_WEIGHTS = [
    47, 47, 47, 47, 40,  # ничего: 4 x 47 + 40 = 228 -> 22.8% (7 ушло на «заморозку»)
    138,  # +3 XP            13.8% (+0.5%: сюда ушла доля от «+100 XP»)
    160,  # x2 опыт (4 мин)  16.0%
    70,  # x3 опыт (4 мин)    7.0%
    30,  # x4 опыт (4 мин)    3.0%
    6,  # джекпот x6 (6 мин)  0.6% (было 1.0%)
    110,  # +10 XP           11.0%
    60,  # +20 XP             6.0%
    30,  # +50 XP             3.0%
    10,  # +100 XP            1.0% (было 1.5%)
    3,  # джекпот +1000 XP    0.3% (было 0.5%)
    55,  # +1 ЗМ              5.5%
    27,  # +2 ЗМ              2.7%
    13,  # +5 ЗМ              1.3%
    3,  # джекпот +10 ЗМ      0.3% (было 0.5%)
    50,  # кейс               5.0%
    7,  # заморозка серии     0.7% (не джекпот; всегда 1 шт)
]
assert len(CASINO_PRIZES) == len(CASINO_WEIGHTS)
assert sum(CASINO_WEIGHTS) == 1000, "веса казино должны давать ровно 1000 (=100.0%)"
CASINO_WIN_CHANCE = sum(w for p, w in zip(CASINO_PRIZES, CASINO_WEIGHTS) if p != "ничего") / sum(
    CASINO_WEIGHTS
)
CASINO_SPIN_SECONDS = 4.0
# Базовые интервалы между шагами барабана (мс) при скорости x1: сначала быстро, потом медленнее.
CASINO_SPIN_INTERVALS_MS = [50] * 20 + [80] * 10 + [130] * 5 + [200] * 4 + [350] * 3
CASINO_MIN_SPEED = 1
CASINO_MAX_SPEED = 10

# Сколько XP даёт каждый XP-приз и сколько ЗМ — каждый приз с Золотыми мандаринами.
CASINO_XP_REWARD: dict[str, int] = {
    "+3 XP": 3,
    "+10 XP": 10,
    "+20 XP": 20,
    "+50 XP": 50,
    "+100 XP": 100,
    "джекпот +1000 XP": 1000,
}
# Бустеры опыта: ключ приза -> (множитель, секунд).
CASINO_BOOSTERS: dict[str, tuple[int, int]] = {
    "x2 опыт (4 мин)": (2, 240),
    "x3 опыт (4 мин)": (3, 240),
    "x4 опыт (4 мин)": (4, 240),
    "джекпот x6 опыт (5 мин)": (6, 300),
}
# Если уже идёт бустер не хуже выпавшего, приз добавляет время (секунды) по уровню выпавшего.
CASINO_BOOSTER_BONUS_SEC: dict[int, int] = {2: 60, 3: 120, 4: 180, 6: 240}  # (больше не используется: бустеры складываются)
CASINO_GM_REWARD: dict[str, int] = {
    "+1 ЗМ": 1,
    "+2 ЗМ": 2,
    "+5 ЗМ": 5,
    "джекпот +10 ЗМ": 10,
}

# Лента барабана: пустые ячейки равномерно чередуются с призами.
# (эмодзи, подпись «Наведено: ...», ключ приза). Для призов ЗМ вместо эмодзи
# в ячейку ставится композитная картинка (эмодзи 🍊 — лишь запасной вариант).
CASINO_REEL: list[tuple[str, str, str]] = [
    ("😢", "Ничего", "ничего"),
    ("⭐", "+3 XP", "+3 XP"),
    ("🚀", "x2 опыт (4 мин)", "x2 опыт (4 мин)"),
    ("🍊", "+1 Золотой мандарин", "+1 ЗМ"),
    ("🍋", "Ничего", "ничего"),
    ("💰", "+10 XP", "+10 XP"),
    ("🌟", "x3 опыт (4 мин)", "x3 опыт (4 мин)"),
    ("🍊", "+2 Золотых мандарина", "+2 ЗМ"),
    ("🍇", "Ничего", "ничего"),
    ("🔥", "+20 XP", "+20 XP"),
    ("💥", "x4 опыт (4 мин)", "x4 опыт (4 мин)"),
    ("🍊", "+5 Золотых мандаринов", "+5 ЗМ"),
    ("❓", "Ничего", "ничего"),
    ("🚀", "+50 XP", "+50 XP"),
    ("🌠", "👑 ДЖЕКПОТ: x6 опыт (5 мин)!", "джекпот x6 опыт (5 мин)"),
    ("🍊", "👑 ДЖЕКПОТ: +10 ЗМ!", "джекпот +10 ЗМ"),
    ("📦", "Кейс", "кейс"),
    ("🌑", "Ничего", "ничего"),
    ("🏆", "+100 XP", "+100 XP"),
    ("💎", "Джекпот +1000 XP", "джекпот +1000 XP"),
    ("🎁", "Скин для Георга", "скин"),
    ("🧊", "Заморозка серии", "заморозка"),
]

PRIZE_VISUAL: dict[str, tuple[str, str]] = {
    "ничего": ("😢", "Ничего"),
    "+3 XP": ("⭐", "+3 XP"),
    "x2 опыт (4 мин)": ("🚀", "x2 опыт (4 мин)"),
    "x3 опыт (4 мин)": ("🌟", "x3 опыт (4 мин)"),
    "x4 опыт (4 мин)": ("💥", "x4 опыт (4 мин)"),
    "джекпот x6 опыт (5 мин)": ("🌠", "👑 ДЖЕКПОТ: x6 опыт (5 мин)!"),
    "+10 XP": ("💰", "+10 XP"),
    "+20 XP": ("🔥", "+20 XP"),
    "+50 XP": ("🚀", "+50 XP"),
    "+100 XP": ("🏆", "+100 XP"),
    "джекпот +1000 XP": ("💎", "Джекпот +1000 XP"),
    "+1 ЗМ": ("🍊", "+1 Золотой мандарин"),
    "+2 ЗМ": ("🍊", "+2 Золотых мандарина"),
    "+5 ЗМ": ("🍊", "+5 Золотых мандаринов"),
    "джекпот +10 ЗМ": ("🍊", "👑 ДЖЕКПОТ: +10 ЗМ!"),
    "скин": ("🎁", "Скин для Георга"),
    "кейс": ("📦", "Кейс"),
    "заморозка": ("🧊", "Заморозка серии"),
}

CASINO_ICON_SIZE = 44  # логический размер картинки слота ЗМ, px

CATCH_SPEED_PX_S = 1440.0  # = 24 px за кадр 16 мс, как в исходной версии
HUNT_SPEED_PX_S = 420.0  # = 7 px за кадр 16 мс
# Охота: множитель скорости Георга по раундам (1-й как раньше, дальше быстрее).
HUNT_ROUND_SPEED: tuple[float, ...] = (1.0, 1.3, 1.6, 1.9, 2.2)
HUNT_MAX_SIZE = 176  # максимальный размер (хитбокс) Георга в охоте; больше — ужимается на время игры
HUNT_SHIELD_S = 2.0  # первые секунды раунда Георга нельзя поймать — он успевает убежать
HUNT_PIN_WINDOW_S = 0.3  # «загнан в угол»: за это время сдвинулся меньше HUNT_PIN_MOVE_PX ...
HUNT_PIN_MOVE_PX = 14.0
HUNT_PIN_CURSOR_RANGE = 650.0  # ... а курсор при этом ближе этого расстояния
HUNT_DASH_SPEED_PX_S = 1500.0  # скорость рывка из угла
HUNT_DASH_MAX_S = 0.45
HUNT_DASH_COOLDOWN_S = 0.9

LIGHT_PANEL_STYLE = (
    "QWidget#GamePanel { background-color: #FFFFD8; } "
    "QLabel { color: #1E1E1E; } "
    "QLineEdit { background: #FFFFFF; color: #1E1E1E; border: 1px solid #999; "
    "border-radius: 4px; padding: 4px; } "
    "QPlainTextEdit { background: #FFFDF0; color: #1E1E1E; border: 1px solid #BBB; } "
    "QPushButton { background-color: #FFFDF0; color: #1E1E1E; border: 1px solid #999; "
    "border-radius: 4px; padding: 5px 10px; } "
    "QPushButton:hover { background-color: #F3E7A3; } "
    "QPushButton:disabled { color: #888888; }"
)

class FriendInvitePanel(QWidget):
    """Друзья из мультиплеер-лобби с кнопкой «➕ Пригласить» напротив ника (как в Discord).

    Состояния кнопки: free — «➕ Пригласить», pending — «⏳ Ждём...», in — «✅ В игре», banned — «🚫 Запрещён».
    """

    invite_requested = pyqtSignal(str)
    STATES = {
        "free": ("➕ Пригласить", True),
        "pending": ("⏳ Ждём...", False),
        "in": ("✅ В игре", False),
        "banned": ("🚫 Запрещён", False),
    }

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 4)
        lay.setSpacing(3)
        title = QLabel("👥 Друзья в лобби (онлайн):")
        themes.sset(title, "font-weight: bold;")
        lay.addWidget(title)
        self.empty = QLabel("Пока никого нет: создай или войди в мультиплеер-лобби.")
        themes.sset(self.empty, "color: #777777; font-size: 9pt;")
        lay.addWidget(self.empty)
        self._rows_lay = QVBoxLayout()
        self._rows_lay.setSpacing(3)
        lay.addLayout(self._rows_lay)
        self._rows: dict[str, tuple[QWidget, QLabel, QPushButton]] = {}

    def set_friends(self, rows: list[tuple[str, str, str]]) -> None:
        """rows: [(pid, ник, состояние)]. Пересоздаёт только изменившиеся строки."""
        pids = [r[0] for r in rows]
        for pid in [p for p in self._rows if p not in pids]:
            widget, _lbl, _btn = self._rows.pop(pid)
            self._rows_lay.removeWidget(widget)
            widget.deleteLater()
        for pid, name, state in rows:
            if pid not in self._rows:
                widget = QWidget()
                h = QHBoxLayout(widget)
                h.setContentsMargins(0, 0, 0, 0)
                lbl = QLabel()
                btn = QPushButton()
                btn.setMinimumWidth(130)
                btn.clicked.connect(lambda _c=False, p=pid: self.invite_requested.emit(p))
                h.addWidget(lbl, 1)
                h.addWidget(btn)
                self._rows_lay.addWidget(widget)
                self._rows[pid] = (widget, lbl, btn)
            _w, lbl, btn = self._rows[pid]
            if lbl.text() != name:
                lbl.setText(name)
            text, enabled = self.STATES.get(state, self.STATES["free"])
            if btn.text() != text:
                btn.setText(text)
            btn.setEnabled(enabled)
        self.empty.setVisible(not rows)


WINDOW_FLAGS = (
    Qt.WindowType.Window
    | Qt.WindowType.WindowStaysOnTopHint
    | Qt.WindowType.WindowTitleHint
    | Qt.WindowType.WindowCloseButtonHint
)


def get_last_significant_letter(word: str) -> str:
    """Возвращает последнюю букву слова, пропуская ь, ъ, ы."""
    for ch in reversed(word.strip().lower()):
        if ch not in ("ь", "ъ", "ы"):
            return ch
    return ""


def normalize_word(word: str) -> str:
    return word.strip().lower()


def word_key(word: str) -> str:
    return normalize_word(word).replace("ё", "е")


def load_word_list(path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raw = path.read_text(encoding="cp1251")
    except OSError:
        return []
    return [normalize_word(w) for w in raw.splitlines() if w.strip()]


def check_word_move(word: str, word_set: set[str], used: list[str], last_letter: str) -> str | None:
    """Проверка хода в слова. Возвращает текст ошибки или None, если ход валиден."""
    word = normalize_word(word)
    if not word:
        return "Введи слово."
    key = word_key(word)
    if any(key == word_key(previous) for previous in used):
        return "Это слово уже было."
    if key not in word_set and not any(word_key(item) == key for item in word_set):
        return f'Я не знаю такое слово: "{word}"'
    if last_letter and not key.startswith(word_key(last_letter)):
        return f'Нужно слово на "{last_letter}"'
    return None


def give_up_phrase(words_typed: int) -> str:
    """Фраза Георга, когда игрок сдался: зависит от того, сколько слов он успел ввести."""
    if words_typed <= 0:
        return "Эх ты, даже не попробовал..."
    if words_typed < 3:
        return "Короткая игра."
    return "Ты сдался. Было весело!"


def place_near_pet(widget: QWidget, ui: "GeorgUI") -> None:
    """Ставит окно рядом с Георгом, не выпуская за границы экрана."""
    widget.adjustSize()
    w, h = widget.width(), widget.height()
    pet_geo = ui.frameGeometry()
    geo = available_geometry_for(pet_geo.center())
    x = pet_geo.right() + 12
    if x + w - 1 > geo.right():
        x = pet_geo.left() - w - 12
    widget.move(clamp_to_screen(x, pet_geo.top(), w, h, pet_geo.center()))


# --- Общие окна ---


class _PanelWindow(QWidget):
    """Базовое обычное неблокирующее окно игры (всегда поверх, закрытие -> closed)."""

    closed = pyqtSignal()

    def __init__(self, title: str, light: bool = True) -> None:
        super().__init__()
        self.setObjectName("GamePanel")
        self.setWindowTitle(title)
        self.setWindowFlags(WINDOW_FLAGS)
        if light:
            themes.sset(self, LIGHT_PANEL_STYLE)
        self._closed_emitted = False

    def closeEvent(self, event) -> None:
        if not self._closed_emitted:
            self._closed_emitted = True
            self.closed.emit()
        super().closeEvent(event)


class FruitGameWindow(_PanelWindow):
    ROUND_SECONDS = 15.0

    def __init__(self, games: "GameController") -> None:
        super().__init__("🍎 Угадай фрукт")
        self.games = games
        self.secret = ""
        self.deadline = 0.0
        self.round_active = False

        lay = QVBoxLayout(self)
        self.question = QLabel("Какой фрукт я загадал?")
        themes.sset(self.question, "font-weight: bold; font-size: 11pt;")
        self.timer_lbl = QLabel("")
        self.edit = QLineEdit()
        self.edit.returnPressed.connect(self.guess)
        lay.addWidget(self.question)
        lay.addWidget(self.timer_lbl)
        lay.addWidget(self.edit)

        row = QHBoxLayout()
        self.btn_guess = QPushButton("Угадать")
        self.btn_hint = QPushButton("💡 Подсказка")
        self.btn_close = QPushButton("Закрыть")
        self.btn_guess.clicked.connect(self.guess)
        self.btn_hint.clicked.connect(self.hint)
        self.btn_close.clicked.connect(self.close)
        for b in (self.btn_guess, self.btn_hint, self.btn_close):
            row.addWidget(b)
        lay.addLayout(row)

        self.feedback = QLabel("")
        self.feedback.setWordWrap(True)
        self.feedback.setMinimumHeight(36)
        lay.addWidget(self.feedback)

        self.btn_again = QPushButton("🔁 Ещё раз")
        self.btn_again.clicked.connect(self.new_round)
        self.btn_again.hide()
        lay.addWidget(self.btn_again)

        self.tick_timer = QTimer(self)
        self.tick_timer.setInterval(200)
        self.tick_timer.timeout.connect(self._tick)
        self.setMinimumWidth(320)

    def new_round(self) -> None:
        self.secret = random.choice(FRUIT_LIST)
        self.deadline = time.monotonic() + self.ROUND_SECONDS
        self.round_active = True
        self.edit.setEnabled(True)
        self.edit.clear()
        self.edit.setFocus()
        self.btn_guess.setEnabled(True)
        self.btn_hint.setEnabled(True)
        self.feedback.setText("")
        self.btn_again.hide()
        self._tick()
        self.tick_timer.start()

    def _tick(self) -> None:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            self._end_round(f"⌛ Времени нет! Я загадал {self.secret}!", "#C0392B")
            return
        self.timer_lbl.setText(f"⏱ Осталось: {remaining:0.0f} сек")

    def hint(self) -> None:
        if self.round_active:
            themes.sset(self.feedback, "color: #1E5AA8; font-weight: bold;")
            self.feedback.setText("💡 Возможные фрукты: " + ", ".join(FRUIT_LIST))

    def guess(self) -> None:
        if not self.round_active:
            return
        text = self.edit.text().strip().lower()
        if not text:
            self._end_round("Эм... ты даже не попробовал :(", "#C0392B")
            return
        if text == self.secret:
            self.games.pet.add_xp(10)
            self.games.controller.save_state()
            self._end_round(
                self.games.pet.with_xp_progress(
                    f"🎉 Ага! Я загадал {self.secret}! Ты читаешь мои мысли! +10 XP"
                ),
                "#1E8E3E",
            )
        else:
            self._end_round(f"Эх! Я загадал {self.secret}! Попробуешь ещё раз?", "#C0392B")

    def _end_round(self, text: str, color: str) -> None:
        self.tick_timer.stop()
        self.round_active = False
        self.timer_lbl.setText("")
        self.edit.setEnabled(False)
        self.btn_guess.setEnabled(False)
        self.btn_hint.setEnabled(False)
        themes.sset(self.feedback, f"color: {color}; font-weight: bold;")
        self.feedback.setText(text)
        self.btn_again.show()

    def closeEvent(self, event) -> None:
        self.tick_timer.stop()
        super().closeEvent(event)


class WordGameWindow(_PanelWindow):
    """Окно игры в слова (общее для соло и кооп)."""

    submitted = pyqtSignal(str)
    give_up_requested = pyqtSignal()

    def __init__(self, title: str, give_up_text: str) -> None:
        super().__init__(title)
        lay = QVBoxLayout(self)
        self.prompt = QLabel("")
        self.prompt.setWordWrap(True)
        themes.sset(self.prompt, "font-weight: bold; font-size: 11pt;")
        lay.addWidget(self.prompt)

        self.less_thinking = QCheckBox("Меньше думай")
        self.less_thinking.setChecked(False)
        self.less_thinking.hide()
        lay.addWidget(self.less_thinking)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(110)
        self.log.setMaximumHeight(150)
        lay.addWidget(self.log)

        self.edit = QLineEdit()
        self.edit.returnPressed.connect(self._send)
        lay.addWidget(self.edit)

        row = QHBoxLayout()
        self.btn_send = QPushButton("Отправить")
        self.btn_send.clicked.connect(self._send)
        self.btn_give_up = QPushButton(give_up_text)
        self.btn_give_up.clicked.connect(self.give_up_requested.emit)
        row.addWidget(self.btn_send)
        row.addWidget(self.btn_give_up)
        lay.addLayout(row)

        self.feedback = QLabel("")
        self.feedback.setWordWrap(True)
        self.feedback.setMinimumHeight(34)
        lay.addWidget(self.feedback)
        self.setMinimumWidth(340)

    def _send(self) -> None:
        if not self.edit.isEnabled():
            return
        text = self.edit.text()
        self.edit.clear()
        self.submitted.emit(text)

    def set_prompt(self, text: str) -> None:
        self.prompt.setText(text)

    def set_input_enabled(self, enabled: bool) -> None:
        self.edit.setEnabled(enabled)
        self.btn_send.setEnabled(enabled)
        if enabled:
            self.edit.setFocus()

    def add_log(self, line: str) -> None:
        self.log.appendPlainText(line)

    def show_feedback(self, text: str, color: str = "#1E1E1E") -> None:
        themes.sset(self.feedback, f"color: {color}; font-weight: bold;")
        self.feedback.setText(text)


# --- Слова: соло ---


class SoloWordGame(QObject):
    ai_word_result = pyqtSignal(int, object, object)
    noun_validation_result = pyqtSignal(int, str, object, object)

    def __init__(self, games: "GameController", words: list[str]) -> None:
        super().__init__(games)
        self.games = games
        self.pet = games.pet
        self.words = [normalize_word(word) for word in words]
        self.word_set = {word_key(word) for word in self.words}
        self.used: list[str] = []
        self.used_keys: set[str] = set()
        self._validated_words: set[str] = set()
        self.last_letter = ""
        self.player_words = 0
        self.finished = False
        self._thinking = False
        self._fatigue_threshold = 80
        self._word_request_id = 0
        self._validation_request_id = 0
        self._pending_validation_word = ""
        self._validation_prompt = ""
        self._pending_correction_note = ""
        self._word_timeout = QTimer(self)
        self._word_timeout.setSingleShot(True)
        self._word_timeout.timeout.connect(self._on_word_timeout)
        self._validation_timeout = QTimer(self)
        self._validation_timeout.setSingleShot(True)
        self._validation_timeout.timeout.connect(self._on_validation_timeout)
        self.ai_word_result.connect(self._on_ai_word_result)
        self.noun_validation_result.connect(self._on_noun_validation_result)

        self.window = WordGameWindow("🎯 Слова", "🏳 Сдаться")
        self.window.less_thinking.setChecked(False)
        self.window.submitted.connect(self.submit_text)
        self.window.give_up_requested.connect(self._on_give_up)
        self.window.closed.connect(self._on_window_closed)

    def start(self) -> None:
        self._fatigue_threshold = random.randint(45, 80)
        self.pet.set_speaking(True)
        self.pet.mp_status = "играет в Слова 🎯"
        self.games.word_game_active = True
        self.games._voice_word_callback = self.submit_text
        self.window.less_thinking.show()
        self.window.set_prompt("Введи слово для начала:")
        self.window.set_input_enabled(True)
        self.window.resize(self.window.sizeHint())
        place_near_pet(self.window, self.games.ui)
        self.window.show()
        self.window.edit.setFocus()

    def submit_text(self, raw: str) -> None:
        if self.finished or self._thinking:
            return
        word = normalize_word(raw)
        if not word:
            return
        key = word_key(word)
        if key in self.used_keys:
            self.window.show_feedback("Это слово уже было.", "#C0392B")
            return
        suspicious = ai_chat.has_suspicious_word_variant(word, self.used)
        needs_validation = (
            (key not in self.word_set or suspicious)
            and key not in self._validated_words
            and not self.window.less_thinking.isChecked()
        )
        if (
            self.last_letter
            and not key.startswith(word_key(self.last_letter))
            and not needs_validation
        ):
            self.window.show_feedback(f'Нужно слово на "{self.last_letter}"', "#C0392B")
            return
        if needs_validation:
            self._thinking = True
            self._validation_request_id += 1
            request_id = self._validation_request_id
            self._pending_validation_word = word
            self._validation_prompt = self.window.prompt.text()
            self.window.set_input_enabled(False)
            self.window.set_prompt("Проверяю слово...")
            self.window.less_thinking.setEnabled(False)
            self._validation_timeout.start(ai_chat.WORD_TIMEOUT_S * 1_000)
            ai_chat.run_async(
                lambda: ai_chat.correct_russian_noun(
                    word, ai_chat.WORD_TIMEOUT_S, used_words=list(self.used)
                ),
                lambda valid, error: self.noun_validation_result.emit(
                    request_id, word, valid, error
                ),
            )
            return
        err = check_word_move(word, self.word_set, self.used, self.last_letter)
        if err:
            self.window.show_feedback(err, "#C0392B")
            return

        self.used.append(word)
        self.used_keys.add(key)
        self._validated_words.discard(key)
        self.last_letter = get_last_significant_letter(word)
        self.player_words += 1
        self.window.add_log(f"Ты: {word}")
        self.window.show_feedback("", "#1E1E1E")
        self.pet.add_word_xp()  # +1 XP за каждое слово (бустер действует вдвое слабее)
        self.games.controller.save_state()

        if not self._candidates():
            self.pet.add_xp(10)
            self.games.controller.save_state()
            self.window.show_feedback(
                self.pet.with_xp_progress(
                    f'🏆 Я не знаю слов на "{self.last_letter}"... Ты победил! +10 XP'
                ),
                "#1E8E3E",
            )
            self._finish()
            return

        self._thinking = True
        self.window.set_input_enabled(False)
        self.window.set_prompt("Георг думает... 🤔")
        self.window.less_thinking.setEnabled(False)
        if self.window.less_thinking.isChecked():
            self._georg_reply()
        else:
            QTimer.singleShot(600, self._georg_reply)

    def _candidates(self) -> list[str]:
        return [
            w
            for w in self.words
            if word_key(w) not in self.used_keys
            and word_key(w).startswith(word_key(self.last_letter))
        ]

    def _georg_reply(self) -> None:
        if self.finished:
            return
        if len(self.used) >= self._fatigue_threshold:
            self._player_wins(
                "Ох, я что-то устал столько слов вспоминать... Сдаюсь, твоя победа! 🍊 +10 XP"
            )
            return
        candidates = self._candidates()
        if not candidates:
            self._player_wins()
            return
        if self.window.less_thinking.isChecked():
            self._choose_georg_word(random.choice(candidates))
            return
        self._word_request_id += 1
        request_id = self._word_request_id
        required_letter = self.last_letter
        used_words = list(self.used)
        self._word_timeout.start(ai_chat.WORD_TIMEOUT_S * 1_000)
        ai_chat.run_async(
            lambda: ai_chat.request_word(required_letter, used_words),
            lambda word, error: self.ai_word_result.emit(request_id, word, error),
        )

    def _on_validation_timeout(self) -> None:
        request_id = self._validation_request_id
        self._on_noun_validation_result(
            request_id, self._pending_validation_word, False, None
        )

    def _on_noun_validation_result(
        self, request_id: int, word: str, valid: object, _error: object
    ) -> None:
        if self.finished or request_id != self._validation_request_id or not self._thinking:
            return
        self._validation_timeout.stop()
        self._validation_request_id += 1
        self._thinking = False
        self.window.set_prompt(self._validation_prompt)
        self._pending_validation_word = ""
        self.window.less_thinking.setEnabled(True)
        canonical = normalize_word(valid) if isinstance(valid, str) else (
            word if valid is True else ""
        )
        if canonical:
            canonical_key = word_key(canonical)
            if canonical_key in self.used_keys:
                self.window.show_feedback("Это слово уже было.", "#C0392B")
                self.window.set_input_enabled(True)
                return
            if self.last_letter and not canonical_key.startswith(word_key(self.last_letter)):
                self.window.show_feedback(f'Нужно слово на "{self.last_letter}"', "#C0392B")
                self.window.set_input_enabled(True)
                return
            self.word_set.add(canonical_key)
            self._validated_words.add(canonical_key)
            if canonical_key != word_key(word):
                self._pending_correction_note = f"{canonical.capitalize()} (так правильно 😉)"
            self.submit_text(canonical)
            return
        self.window.show_feedback(
            f'Я не знаю такое слово: "{word}"', "#C0392B"
        )
        self.window.set_input_enabled(True)

    def _on_word_timeout(self) -> None:
        self._word_request_id += 1
        self._choose_georg_word(None)

    def _on_ai_word_result(self, request_id: int, word: object, _error: object) -> None:
        if self.finished or request_id != self._word_request_id or not self._thinking:
            return
        self._word_timeout.stop()
        self._choose_georg_word(word if isinstance(word, str) else None)

    def _player_wins(self, message: str | None = None) -> None:
        self._thinking = False
        self.pet.add_xp(10)
        self.games.controller.save_state()
        self.window.show_feedback(
            self.pet.with_xp_progress(
                message or "🏆 У меня кончились слова. Ты победил! +10 XP"
            ),
            "#1E8E3E",
        )
        self._finish()

    def _choose_georg_word(self, requested: str | None) -> None:
        if self.finished:
            return
        candidates = self._candidates()
        if not candidates:
            self._player_wins()
            return
        chosen = requested if requested in candidates else random.choice(candidates)
        err = check_word_move(chosen, self.word_set, self.used, self.last_letter)
        if err:
            chosen = random.choice(candidates)
        self._thinking = False
        self.window.less_thinking.setEnabled(True)
        self.used.append(chosen)
        self.used_keys.add(word_key(chosen))
        self.last_letter = get_last_significant_letter(chosen)
        self.window.add_log(f"Георг: {chosen}")
        correction = self._pending_correction_note
        self._pending_correction_note = ""
        prefix = f"{correction} — " if correction else ""
        self.window.set_prompt(
            f"{prefix}моё слово: {chosen.capitalize()}! Тебе на {self.last_letter.upper()}"
        )
        self.window.set_input_enabled(True)

    def _on_give_up(self) -> None:
        if self.finished:
            self.window.close()
            return
        self.window.show_feedback(give_up_phrase(self.player_words), "#C0392B")
        self._finish()

    def _finish(self) -> None:
        if self.finished:
            return
        self.finished = True
        self._word_timeout.stop()
        self._validation_timeout.stop()
        self._word_request_id += 1
        self._validation_request_id += 1
        self.window.less_thinking.setEnabled(False)
        self.games.word_game_active = False
        self.games._voice_word_callback = None
        self.pet.mp_status = ""
        self.pet.set_speaking(False)
        self.window.set_input_enabled(False)
        self.window.set_prompt("Игра окончена")
        self.window.btn_give_up.setText("Закрыть")

    def _on_window_closed(self) -> None:
        self._finish()
        self.games._on_word_game_closed(self)

    def close(self) -> None:
        self.window.close()


# --- Камень, ножницы, бумага ---

RPS_MOVES: tuple[str, ...] = ("rock", "scissors", "paper")
RPS_VIEW: dict[str, tuple[str, str]] = {  # ход -> (эмодзи, название)
    "rock": ("✊", "Камень"),
    "scissors": ("✌️", "Ножницы"),
    "paper": ("✋", "Бумага"),
}
RPS_BEATS: dict[str, str] = {"rock": "scissors", "scissors": "paper", "paper": "rock"}  # ключ бьёт значение
RPS_STATUS = "играет в Камень, ножницы, бумага ✂️"  # статус в мультиплеере (и, через mp_status, в Discord)
RPS_PLAYER_WINS_NEEDED = 2  # матч до 2 побед игрока ...
RPS_GEORG_WINS_NEEDED = 3  # ... или до 3 побед Георга
RPS_LATE_LIMIT = 3  # столько «опозданий» за матч -> игра закончена ничьей, без награды
RPS_XP_REWARD = 12  # за победу в матче (через pet.add_xp -> работает бустер)
RPS_COUNT_STEP_MS = 1_000  # 3 -> 2 -> 1
RPS_PAUSE_MS = 2_200  # пауза между раундами (прочитать результат)
RPS_LATE_LINE = "Опоздал! надо было раньше нажать!"
RPS_ABORT_LINE = "Мини-игра закончена ничья из-за того что ты не выбирал"


def rps_round_result(player: str, georg: str) -> int:
    """1 — раунд за игроком, -1 — за Георгом, 0 — ничья."""
    if player == georg:
        return 0
    return 1 if RPS_BEATS[player] == georg else -1


class RpsGameWindow(_PanelWindow):
    """Окно «Камень, ножницы, бумага»: счёт, отсчёт, знак Георга, три кнопки хода."""

    move_chosen = pyqtSignal(str)
    again_requested = pyqtSignal()

    def __init__(self) -> None:
        super().__init__("✂️ Камень, ножницы, бумага")
        lay = QVBoxLayout(self)

        self.score_lbl = QLabel("")
        self.score_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themes.sset(self.score_lbl, "font-weight: bold; font-size: 11pt;")
        lay.addWidget(self.score_lbl)

        self.count_lbl = QLabel("")
        self.count_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.count_lbl.setMinimumHeight(72)
        themes.sset(self.count_lbl, "font-size: 44pt; font-weight: bold; color: #C0392B;")
        lay.addWidget(self.count_lbl)

        self.georg_lbl = QLabel("Георг: ❔")
        self.georg_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themes.sset(self.georg_lbl, "font-size: 12pt; font-weight: bold;")
        lay.addWidget(self.georg_lbl)

        self.feedback = QLabel("")
        self.feedback.setWordWrap(True)
        self.feedback.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.feedback.setMinimumHeight(44)
        lay.addWidget(self.feedback)

        row = QHBoxLayout()
        self.move_buttons: dict[str, QPushButton] = {}
        for move in RPS_MOVES:
            emoji, title = RPS_VIEW[move]
            btn = QPushButton(f"{emoji}\n{title}")
            btn.setMinimumHeight(56)
            themes.sset(btn, "QPushButton { font-size: 11pt; font-weight: bold; }")
            btn.clicked.connect(lambda _c=False, m=move: self.move_chosen.emit(m))
            self.move_buttons[move] = btn
            row.addWidget(btn)
        lay.addLayout(row)

        bottom = QHBoxLayout()
        self.btn_again = QPushButton("🔁 Играть ещё")
        self.btn_again.clicked.connect(self.again_requested.emit)
        self.btn_again.hide()
        self.btn_exit = QPushButton("✖ Закончить игру")
        self.btn_exit.clicked.connect(self.close)
        bottom.addWidget(self.btn_again)
        bottom.addWidget(self.btn_exit)
        lay.addLayout(bottom)
        self.setMinimumWidth(340)

    def set_score(self, player: int, georg: int, late: int) -> None:
        self.score_lbl.setText(
            f"Ты: {player}/{RPS_PLAYER_WINS_NEEDED}  •  Георг: {georg}/{RPS_GEORG_WINS_NEEDED}  •  "
            f"Опозданий: {late}/{RPS_LATE_LIMIT}"
        )

    def set_count(self, text: str) -> None:
        self.count_lbl.setText(text)

    def set_georg(self, text: str) -> None:
        self.georg_lbl.setText(text)

    def set_feedback(self, text: str, color: str = "#1E1E1E") -> None:
        themes.sset(self.feedback, f"color: {color}; font-weight: bold;")
        self.feedback.setText(text)

    def set_buttons_enabled(self, enabled: bool) -> None:
        for btn in self.move_buttons.values():
            btn.setEnabled(enabled)

    def show_running(self) -> None:
        self.btn_again.hide()
        self.btn_exit.setText("✖ Закончить игру")

    def show_finished(self) -> None:
        self.set_buttons_enabled(False)
        self.btn_again.show()
        self.btn_exit.setText("Закрыть")


class RpsGame(QObject):
    """Матч: отсчёт 3-2-1 на QTimer, ход кнопкой или голосом до выдачи знака Георга.

    Знак Георга выбирается заранее и не зависит от хода игрока (подглядеть нельзя).
    """

    def __init__(self, games: "GameController") -> None:
        super().__init__(games)
        self.games = games
        self.pet = games.pet
        self.ui = games.ui

        self.phase = "idle"  # idle | count | pause | over
        self.finished = False
        self.round_no = 0
        self.count_left = 0
        self.player_score = 0
        self.georg_score = 0
        self.late_count = 0
        self.georg_move = "rock"
        self.player_move: str | None = None

        self.step_timer = QTimer(self)
        self.step_timer.setSingleShot(True)
        self.step_timer.timeout.connect(self._on_step)

        self.window = RpsGameWindow()
        self.window.move_chosen.connect(self.submit_move)
        self.window.again_requested.connect(self._new_match)
        self.window.closed.connect(self._on_window_closed)

    @property
    def awaiting_move(self) -> bool:
        """Идёт отсчёт и игрок ещё не выбрал знак (голос принимает ход только сейчас)."""
        return self.phase == "count" and self.player_move is None

    # --- Жизненный цикл ---

    def start(self) -> None:
        self.pet.set_speaking(True)
        self.pet.mp_status = RPS_STATUS
        self.window.resize(self.window.sizeHint())
        place_near_pet(self.window, self.games.ui)
        self.window.show()
        self._new_match()

    def close(self) -> None:
        self.window.close()

    def _on_window_closed(self) -> None:
        self.step_timer.stop()
        self.phase = "over"
        self.finished = True
        if self.pet.mp_status == RPS_STATUS:
            self.pet.mp_status = ""
        self.pet.set_speaking(False)
        self.games._on_rps_closed(self)

    # --- Матч ---

    def _new_match(self) -> None:
        self.player_score = 0
        self.georg_score = 0
        self.late_count = 0
        self.round_no = 0
        self.finished = False
        self.window.show_running()
        self.games.note_game_played("rps")
        self._start_round()

    def _start_round(self) -> None:
        self.round_no += 1
        self.georg_move = random.choice(RPS_MOVES)
        self.player_move = None
        self.phase = "count"
        self.count_left = 3
        self.pet.touch_interaction()
        self.window.set_score(self.player_score, self.georg_score, self.late_count)
        self.window.set_georg("Георг: ❔")
        self.window.set_feedback("Выбирай знак, пока Георг считает! (кнопкой или голосом)", "#1E5AA8")
        self.window.set_buttons_enabled(True)
        self._show_count()

    def _show_count(self) -> None:
        self.window.set_count(str(self.count_left))
        self.step_timer.start(RPS_COUNT_STEP_MS)

    def _on_step(self) -> None:
        if self.phase == "count":
            self.count_left -= 1
            if self.count_left > 0:
                self._show_count()
            else:
                self._reveal()
        elif self.phase == "pause":
            self._start_round()

    def submit_move(self, move: str) -> None:
        """Ход игрока (кнопка или голос). Принимается один раз за раунд, до выдачи знака Георга."""
        if not self.awaiting_move or move not in RPS_VIEW:
            return
        self.player_move = move
        self.pet.touch_interaction()
        self.window.set_buttons_enabled(False)
        emoji, title = RPS_VIEW[move]
        self.window.set_feedback(f"Выбор принят: {emoji} {title}. Ждём Георга...", "#1E5AA8")

    def _schedule_next_round(self) -> None:
        self.phase = "pause"
        self.step_timer.start(RPS_PAUSE_MS)

    def _reveal(self) -> None:
        self.window.set_buttons_enabled(False)
        g_emoji, g_title = RPS_VIEW[self.georg_move]
        self.window.set_count(g_emoji)
        self.window.set_georg(f"Георг показал: {g_emoji} {g_title}")
        if self.player_move is None:
            self._on_late()
            return

        p_emoji, _p_title = RPS_VIEW[self.player_move]
        result = rps_round_result(self.player_move, self.georg_move)
        if result == 0:
            self.window.set_feedback(f"🤝 Ничья! {p_emoji} и {g_emoji}. Переигрываем раунд!", "#7A6A00")
        elif result > 0:
            self.player_score += 1
            self.window.set_feedback(f"✅ Раунд твой! {p_emoji} бьёт {g_emoji}", "#1E8E3E")
        else:
            self.georg_score += 1
            self.window.set_feedback(f"❌ Раунд мой! {g_emoji} бьёт {p_emoji}", "#C0392B")
        self.window.set_score(self.player_score, self.georg_score, self.late_count)

        if self.player_score >= RPS_PLAYER_WINS_NEEDED:
            self._finish_match("player")
        elif self.georg_score >= RPS_GEORG_WINS_NEEDED:
            self._finish_match("georg")
        else:
            self._schedule_next_round()

    def _on_late(self) -> None:
        self.late_count += 1
        self.window.set_score(self.player_score, self.georg_score, self.late_count)
        if self.late_count >= RPS_LATE_LIMIT:
            self._finish_match("absent")
            return
        self.window.set_feedback(f"⏰ {RPS_LATE_LINE} ({self.late_count}/{RPS_LATE_LIMIT})", "#C0392B")
        self.ui.show_bubble(RPS_LATE_LINE, duration_ms=2_500)
        self._schedule_next_round()

    def _finish_match(self, kind: str) -> None:
        self.step_timer.stop()
        self.phase = "over"
        self.finished = True
        self.window.show_finished()
        if kind == "player":
            self.pet.add_xp(RPS_XP_REWARD)
            self.games.controller.save_state()
            text = self.pet.with_xp_progress(f"🏆 Ты победил в матче! +{RPS_XP_REWARD} XP")
            color = "#1E8E3E"
        elif kind == "georg":
            text = f"😎 Я выиграл матч — {RPS_GEORG_WINS_NEEDED} победы! Реванш?"
            color = "#C0392B"
        else:
            text = RPS_ABORT_LINE  # без награды
            color = "#7A6A00"
        self.window.set_feedback(text, color)
        self.ui.show_bubble(text, duration_ms=5_000)


# --- Панель раундовых игр ---


class MiniGameHUD(QWidget):
    """Компактная неблокирующая панель раундов. Закрытие панели = остановка игры."""

    closed = pyqtSignal()

    def __init__(self, title: str) -> None:
        super().__init__()
        self.setObjectName("MiniGameHUD")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        themes.sset(self, 
            "QWidget#MiniGameHUD { background-color: #FFFFD8; border: 1px solid #888; "
            "border-radius: 6px; } QLabel { color: #1E1E1E; } "
            "QPushButton { background-color: #FFFDF0; color: #1E1E1E; border: 1px solid #999; "
            "border-radius: 4px; padding: 3px 8px; } "
            "QPushButton:hover { background-color: #F3E7A3; }"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        self.title_lbl = QLabel(title)
        self.title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themes.sset(self.title_lbl, "font-weight: bold; font-size: 11pt;")
        self.info_lbl = QLabel("")
        self.info_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.info_lbl.setMinimumWidth(300)
        self.btn_exit = QPushButton("✖ Закончить игру")
        self.btn_exit.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_exit.clicked.connect(self.close)
        lay.addWidget(self.title_lbl)
        lay.addWidget(self.info_lbl)
        lay.addWidget(self.btn_exit)
        self._closed_emitted = False

    def set_info(self, text: str) -> None:
        if self.info_lbl.text() != text:
            self.info_lbl.setText(text)

    def place_top_center(self) -> None:
        self.adjustSize()
        geo = available_geometry_for(None)
        self.move(geo.center().x() - self.width() // 2, geo.top() + 12)

    def closeEvent(self, event) -> None:
        if not self._closed_emitted:
            self._closed_emitted = True
            self.closed.emit()
        super().closeEvent(event)


class _RoundGame(QObject):
    """Конечный автомат раундов на одном QTimer (16 мс). Состояния:
    intro -> chase -> result -> (intro | outro) -> finish.
    """

    TITLE = ""
    STATUS = ""
    INTRO_S = 1.5
    RESULT_S = 1.6
    RESULT_XP_S = 2.8  # пауза, когда в баббле ещё и строка прогресса опыта (успеть прочитать)
    OUTRO_S = 3.0
    ROUND_SECONDS = 10.0

    def __init__(self, games: "GameController") -> None:
        super().__init__(games)
        self.games = games
        self.pet = games.pet
        self.ui = games.ui
        self.controller = games.controller

        self.hud = MiniGameHUD(self.TITLE)
        self.hud.closed.connect(self._on_hud_closed)
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._on_tick)

        self.finished = False
        self.state = "intro"
        self.state_until = 0.0
        self.round_no = 0
        self.round_started = 0.0
        self._last_tick = time.monotonic()
        self._fx = 0.0
        self._fy = 0.0

    # --- Жизненный цикл ---

    def begin(self) -> None:
        self.pet.set_speaking(True)
        self.pet.mp_status = self.STATUS
        self.hud.place_top_center()
        self.hud.show()
        self._last_tick = time.monotonic()
        self.timer.start()
        self._start_round()

    def finish(self) -> None:
        if self.finished:
            return
        self.finished = True
        self.timer.stop()
        self.pet.mp_status = ""
        self.pet.set_speaking(False)
        self._on_finished()
        self.games._on_round_game_done(self)
        self.hud.close()
        self.hud.deleteLater()
        self.deleteLater()

    def _on_hud_closed(self) -> None:
        self.finish()

    def _on_finished(self) -> None:
        pass

    # --- Автомат ---

    def _set_wait(self, state: str, seconds: float) -> None:
        self.state = state
        self.state_until = time.monotonic() + seconds

    def _start_round(self) -> None:
        self.round_no += 1
        self._set_wait("intro", self.INTRO_S)
        self._announce_round()

    def _on_tick(self) -> None:
        if self.finished:
            return
        now = time.monotonic()
        dt = min(0.05, max(0.0, now - self._last_tick))
        self._last_tick = now
        if self.state == "chase":
            self._chase_tick(now, dt)
        elif now >= self.state_until:
            if self.state == "intro":
                self._begin_chase(now)
            elif self.state == "result":
                self._after_result()
            elif self.state == "outro":
                self.finish()

    def _begin_chase(self, now: float) -> None:
        self.state = "chase"
        self.round_started = now
        p = self.ui.pos()
        self._fx, self._fy = float(p.x()), float(p.y())
        self._on_chase_start()

    def _bounds(self) -> tuple[float, float, float, float]:
        size = self.pet.current_size
        geo = available_geometry_for(self.ui.frameGeometry().center())
        return (
            float(geo.left()),
            float(geo.top()),
            float(geo.right() - size + 1),
            float(geo.bottom() - size + 1),
        )

    def _move_ui(self, nx: float, ny: float) -> None:
        x0, y0, x1, y1 = self._bounds()
        self._fx = max(x0, min(x1, nx))
        self._fy = max(y0, min(y1, ny))
        self.ui.move(round(self._fx), round(self._fy))

    # --- Переопределяется в играх ---

    def _announce_round(self) -> None:
        raise NotImplementedError

    def _on_chase_start(self) -> None:
        pass

    def _chase_tick(self, now: float, dt: float) -> None:
        raise NotImplementedError

    def _after_result(self) -> None:
        raise NotImplementedError


class FallingItemOverlay(QWidget):
    """Click-through transparent layer for falling catch-game objects."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.items: list[dict[str, float | str]] = []

    def set_items(self, items: list[dict[str, float | str]]) -> None:
        self.items = items
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setFont(QFont(themes.font_family(), 27))
        origin = self.geometry().topLeft()
        for item in self.items:
            x = float(item["x"]) - origin.x()
            y = float(item["y"]) - origin.y()
            painter.drawText(
                QRectF(x - 22, y - 22, 44, 44),
                int(Qt.AlignmentFlag.AlignCenter),
                str(item["emoji"]),
            )
        painter.end()


class CatchMandarinsGame(_RoundGame):
    TITLE = "🍊 Лови мандарины!"
    STATUS = "ловит мандарины 🍊"
    ROUND_SECONDS = 25.0
    ITEM_SIZE = 38.0

    def __init__(self, games: "GameController") -> None:
        super().__init__(games)
        self.score = 0
        self.items: list[dict[str, float | str]] = []
        self.play_area = available_geometry_for(self.ui.frameGeometry().center())
        self.overlay = FallingItemOverlay()
        self.next_spawn = 0.0
        self.gold_spawned = 0
        self.gold_limit = random.randint(1, 2)
        self.keyboard_x: float | None = None
        self.keyboard_until = 0.0
        self.left_shortcut = QShortcut(QKeySequence("Left"), self.hud)
        self.right_shortcut = QShortcut(QKeySequence("Right"), self.hud)
        for shortcut in (self.left_shortcut, self.right_shortcut):
            shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
            shortcut.setAutoRepeat(True)
        self.left_shortcut.activated.connect(lambda: self._move_with_key(-1))
        self.right_shortcut.activated.connect(lambda: self._move_with_key(1))

    def begin(self) -> None:
        self.pet.set_speaking(True)
        self.pet.mp_status = self.STATUS
        self.play_area = available_geometry_for(self.ui.frameGeometry().center())
        self.overlay.setGeometry(self.play_area)
        self.overlay.show()
        self.hud.place_top_center()
        self.hud.show()
        self.round_started = time.monotonic()
        self.next_spawn = self.round_started
        self.state = "chase"
        self._fx = float(self.ui.x())
        self._fy = float(self.play_area.bottom() - self.pet.current_size + 1)
        self.ui.move(round(self._fx), round(self._fy))
        self.ui.show_bubble(
            "🍊 Лови мандарины! Обычные дают очко, золотые — три и +1 ЗМ, бомбы с перцем отнимают два.",
            duration_ms=4_000,
        )
        self._last_tick = self.round_started
        self.timer.start()

    def _move_with_key(self, direction: int) -> None:
        if self.finished or self.state != "chase":
            return
        if self.keyboard_x is None:
            self.keyboard_x = self._fx + self.pet.current_size / 2
        self.keyboard_x += direction * max(20, self.pet.current_size * 0.22)
        self.keyboard_until = time.monotonic() + 1.0

    def _spawn_item(self, now: float) -> None:
        if len(self.items) >= 18:
            return
        kind = "normal"
        emoji = "🍊"
        roll = random.random()
        if self.gold_spawned < self.gold_limit and roll < 0.055:
            kind, emoji = "gold", "✨"
            self.gold_spawned += 1
        elif roll < 0.20:
            kind, emoji = "hazard", random.choice(("💣", "🌶️"))
        x = random.uniform(self.play_area.left() + self.ITEM_SIZE, self.play_area.right() - self.ITEM_SIZE)
        self.items.append(
            {
                "x": x,
                "y": float(self.play_area.top() - self.ITEM_SIZE),
                "speed": random.uniform(190.0, 330.0),
                "emoji": emoji,
                "kind": kind,
            }
        )
        self.next_spawn = now + random.uniform(0.30, 0.62)

    def _chase_tick(self, now: float, dt: float) -> None:
        elapsed = now - self.round_started
        if now >= self.next_spawn:
            self._spawn_item(now)

        size = self.pet.current_size
        if self.keyboard_x is not None and now < self.keyboard_until:
            target_x = self.keyboard_x - size / 2
        else:
            self.keyboard_x = None
            target_x = QCursor.pos().x() - size / 2
        target_x = max(self.play_area.left(), min(self.play_area.right() - size + 1, target_x))
        self._fx = target_x
        self._fy = float(self.play_area.bottom() - size + 1)
        self.ui.move(round(self._fx), round(self._fy))

        remaining: list[dict[str, float | str]] = []
        pet_rect = QRectF(self._fx, self._fy, size, size)
        for item in self.items:
            item["y"] = float(item["y"]) + float(item["speed"]) * dt
            item_rect = QRectF(
                float(item["x"]) - self.ITEM_SIZE / 2,
                float(item["y"]) - self.ITEM_SIZE / 2,
                self.ITEM_SIZE,
                self.ITEM_SIZE,
            )
            if pet_rect.intersects(item_rect):
                kind = str(item["kind"])
                if kind == "normal":
                    self.score += 1
                elif kind == "gold":
                    self.score += 3
                    self.pet.golden_tangerines += 1
                    self.controller.save_state()
                    if self.pet.on_stats_refresh:
                        self.pet.on_stats_refresh()
                else:
                    self.score -= 2
            elif float(item["y"]) < self.play_area.bottom() + self.ITEM_SIZE:
                remaining.append(item)
        self.items = remaining
        self.overlay.set_items(self.items)
        self.hud.set_info(f"Очки: {self.score}  •  ⏱ {max(0.0, self.ROUND_SECONDS - elapsed):0.1f} с")
        if elapsed >= self.ROUND_SECONDS:
            self.finish()

    def _announce_round(self) -> None:
        pass

    def _after_result(self) -> None:
        pass

    def _on_finished(self) -> None:
        self.overlay.close()
        self.overlay.deleteLater()
        if self.score >= 15:
            self.pet.add_xp(6)
            self.controller.save_state()
            text = self.pet.with_xp_progress(f"Раунд окончен! {self.score} очков — +6 XP! 🍊")
        else:
            text = f"Раунд окончен! Твой счёт: {self.score}. В следующий раз поймаешь больше! 🍊"
        self.ui.show_bubble(text, duration_ms=4_500)


# Поймай курсор: множитель скорости Георга по раундам (было ×1.0 во всех).
CATCH_ROUND_SPEED: tuple[float, ...] = (0.8, 1.1, 1.3)


class CatchCursorGame(_RoundGame):
    TITLE = "🖱 Поймай курсор"
    STATUS = "играет в Поймай курсор 🖱"
    ROUNDS = 3

    def __init__(self, games: "GameController") -> None:
        super().__init__(games)
        self.caught = 0

    def _announce_round(self) -> None:
        self.hud.set_info(f"Раунд {self.round_no}/{self.ROUNDS} — готовься! Поймано: {self.caught}")
        self.ui.show_bubble(
            f"🎯 Раунд #{self.round_no}! Георг начинает охоту за курсором!\nБыстро уворачивайся!",
            duration_ms=int(self.INTRO_S * 1000),
        )

    def _chase_tick(self, now: float, dt: float) -> None:
        elapsed = now - self.round_started
        cursor = QCursor.pos()
        half = self.pet.current_size / 2
        dx = cursor.x() - (self._fx + half)
        dy = cursor.y() - (self._fy + half)
        dist = max(1.0, math.hypot(dx, dy))

        idx = max(0, min(len(CATCH_ROUND_SPEED) - 1, self.round_no - 1))
        step = CATCH_SPEED_PX_S * CATCH_ROUND_SPEED[idx] * dt
        self._move_ui(self._fx + dx / dist * step, self._fy + dy / dist * step)
        self.hud.set_info(
            f"Раунд {self.round_no}/{self.ROUNDS} • Скорость x{CATCH_ROUND_SPEED[idx]:g} • Поймано: {self.caught} • "
            f"⏱ {max(0.0, self.ROUND_SECONDS - elapsed):0.1f} с"
        )

        if dist < self.pet.current_size // 2:
            self.caught += 1
            self.ui.show_bubble(
                f"✅ Раунд #{self.round_no} — Георг ПОЙМАЛ курсор!",
                duration_ms=int(self.RESULT_S * 1000),
            )
            self._set_wait("result", self.RESULT_S)
        elif elapsed > self.ROUND_SECONDS:
            self.pet.add_xp(2)
            self.controller.save_state()
            self.ui.show_bubble(
                self.pet.with_xp_progress(
                    f"❌ Раунд #{self.round_no} — Ты победил, {self.pet.user_name}... +2 XP"
                ),
                duration_ms=int(self.RESULT_XP_S * 1000),
            )
            self._set_wait("result", self.RESULT_XP_S)

    def _after_result(self) -> None:
        if self.round_no >= self.ROUNDS:
            if self.caught == 3:
                verdict = "✨ Я — охотник на курсоры!!"
            elif self.caught == 0:
                verdict = "😔 Эх... я проиграл..."
            else:
                verdict = "Я всё-таки что-то поймал. Но ты победил."
            text = f"🕹 Финал: поймано {self.caught} из {self.ROUNDS} курсоров.\n{verdict}"
            self.hud.set_info(f"Финал: {self.caught} из {self.ROUNDS}")
            self.ui.show_bubble(text, duration_ms=int(self.OUTRO_S * 1000))
            self._set_wait("outro", self.OUTRO_S)
        else:
            self._start_round()


def _dist_point_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    """Расстояние от точки P до отрезка AB."""
    abx, aby = bx - ax, by - ay
    length2 = abx * abx + aby * aby
    if length2 <= 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * abx + (py - ay) * aby) / length2))
    return math.hypot(px - (ax + t * abx), py - (ay + t * aby))


def hunt_pick_direction(
    fx: float,
    fy: float,
    size: float,
    cursor: tuple[float, float],
    cursor_vel: tuple[float, float],
    prev_dir: tuple[float, float],
    speed_px_s: float,
    bounds: tuple[float, float, float, float],
) -> tuple[float, float]:
    """Куда бежать Георгу: перебираем 24 направления и берём лучшее.

    Оценка направления: насколько далеко мы окажемся от ПРЕДСКАЗАННОГО курсора (с учётом его скорости),
    насколько открыто место вокруг (стены и углы — плохо), не пройдёт ли путь рядом с курсором,
    плюс небольшой бонус за продолжение прежнего курса (без дёрганья). Так Георг обегает курсор по
    дуге вдоль стены, а не упирается в угол.
    """
    x0, y0, x1, y1 = bounds
    half = size / 2
    cx, cy = fx + half, fy + half
    qx = cursor[0] + cursor_vel[0] * 0.20
    qy = cursor[1] + cursor_vel[1] * 0.20
    reach = speed_px_s * 0.30  # «заглядываем» на 0.3 с вперёд
    best_score = -1e18
    best = (0.0, 0.0)
    for i in range(24):
        ang = i * math.tau / 24
        dx, dy = math.cos(ang), math.sin(ang)
        nx = min(max(fx + dx * reach, x0), x1)
        ny = min(max(fy + dy * reach, y0), y1)
        ncx, ncy = nx + half, ny + half
        d_cur = math.hypot(ncx - qx, ncy - qy)
        wall_x = min(nx - x0, x1 - nx)
        wall_y = min(ny - y0, y1 - ny)
        clear = min(wall_x, 200.0) + min(wall_y, 200.0)
        corner = 1.0 if (wall_x < 140.0 and wall_y < 140.0) else 0.0
        d_path = _dist_point_segment(qx, qy, cx, cy, ncx, ncy)
        score = (
            d_cur
            + 0.55 * clear
            + 0.6 * min(d_path, 250.0)
            - 220.0 * corner
            + 40.0 * (dx * prev_dir[0] + dy * prev_dir[1])
        )
        if score > best_score:
            best_score, best = score, (dx, dy)
    # Сглаживание курса: 50% старого направления + 50% нового
    sx = prev_dir[0] * 0.5 + best[0] * 0.5
    sy = prev_dir[1] * 0.5 + best[1] * 0.5
    norm = math.hypot(sx, sy)
    return (sx / norm, sy / norm) if norm > 1e-6 else best


class HuntGame(_RoundGame):
    """Охота на Георга: 5 раундов, 3 поимки = победа.

    * Размер Георга на время игры молча становится стандартным (потом возвращается).
    * С каждым раундом Георг быстрее (HUNT_ROUND_SPEED).
    * Первые HUNT_SHIELD_S секунд раунда у Георга щит: кликнуть нельзя, он успевает убежать.
    * Антикемпинг: если Георга «зажали» у края/в углу и он почти не двигается, он делает рывок
      в дальнюю от курсора часть экрана.
    """

    TITLE = "🏹 Охота на Георга"
    STATUS = "охотится на Георга 🏹"
    MAX_ROUNDS = 5
    WINS_NEEDED = 3
    LOSSES_LIMIT = 3
    EDGE_MARGIN = 120.0
    FIRST_INTRO_S = 3.2  # в 1-м раунде надо успеть прочитать правила

    def __init__(self, games: "GameController") -> None:
        super().__init__(games)
        self.wins = 0
        self.losses = 0
        self._was_pressed = False
        self._trail: collections.deque[tuple[float, float, float]] = collections.deque()
        self._dash: tuple[float, float, float] | None = None  # (цель x, цель y, до какого времени)
        self._dash_ready_at = 0.0
        self._shield_on = False
        self._shield_hint_shown = False
        self._dir = (0.0, 0.0)  # текущий курс бега
        self._cur_prev: tuple[float, float, float] | None = None  # (t, x, y) курсора
        self._cur_vel = (0.0, 0.0)  # сглаженная скорость курсора, px/с

    # --- Жизненный цикл ---

    def begin(self) -> None:
        pet = self.pet
        # Большого Георга ловить слишком легко: всё, что больше HUNT_MAX_SIZE, молча ужимаем до него и после игры
        # возвращаем. Георга поменьше (или не больше 176) не трогаем: хитбокс = его настоящий размер.
        if pet.size_before_game is None and pet.current_size > HUNT_MAX_SIZE:
            pet.size_before_game = pet.current_size
            pet.set_size(HUNT_MAX_SIZE)
            if pet.on_stats_refresh:
                pet.on_stats_refresh()
        self._origin_pos = self.ui.pos()  # куда вернуть питомца после игры (может быть второй монитор)
        super().begin()

    def _on_finished(self) -> None:
        self.ui.set_shield(False)
        pet = self.pet
        if pet.size_before_game is not None:
            size = pet.size_before_game
            pet.size_before_game = None
            pet.set_size(size)
            self.controller.save_state()
            if pet.on_stats_refresh:
                pet.on_stats_refresh()
        origin = getattr(self, "_origin_pos", None)
        if origin is not None:  # возвращаем туда, где питомец сидел до игры (в пределах экрана)
            self.ui.move(clamp_to_screen(origin.x(), origin.y(), self.ui.width(), self.ui.height(), origin))
        else:
            self.ui.move(100, 100)

    # --- Раунды ---

    def _speed_mult(self) -> float:
        idx = max(0, min(len(HUNT_ROUND_SPEED) - 1, self.round_no - 1))
        return HUNT_ROUND_SPEED[idx]

    def _announce_round(self) -> None:
        self.hud.set_info(
            f"Раунд {self.round_no}/{self.MAX_ROUNDS} • Побед: {self.wins} • Поражений: {self.losses}"
        )
        if self.round_no == 1:
            text = (
                "🏹 Охота на Георга!\nЛови меня: 10 секунд на раунд, кликни по мне.\n"
                f"Первые {HUNT_SHIELD_S:g} с у меня щит 🛡, а с каждым раундом я быстрее.\n"
                "5 раундов, 3 поимки = победа!"
            )
            self.state_until = time.monotonic() + self.FIRST_INTRO_S
            self.ui.show_bubble(text, duration_ms=int(self.FIRST_INTRO_S * 1000))
        else:
            text = f"Раунд {self.round_no}: я быстрее (x{self._speed_mult():g})! 🏃"
            self.ui.show_bubble(text, duration_ms=int(self.INTRO_S * 1000))

    def _on_chase_start(self) -> None:
        self._was_pressed = bool(QGuiApplication.mouseButtons() & Qt.MouseButton.LeftButton)
        self._trail.clear()
        self._dash = None
        self._dash_ready_at = 0.0
        self._shield_hint_shown = False
        self._dir = (0.0, 0.0)
        self._cur_prev = None
        self._cur_vel = (0.0, 0.0)
        self._shield_on = True
        self.ui.set_shield(True)

    # --- Рывок из угла ---

    def _pick_dash_target(self, cursor) -> tuple[float, float]:
        """Точка для рывка: далеко от курсора, а путь к ней — не через курсор."""
        x0, y0, x1, y1 = self._bounds()
        half = self.pet.current_size / 2
        size = float(self.pet.current_size)
        sx, sy = self._fx + half, self._fy + half
        candidates: list[tuple[float, float, float, float]] = []  # (tx, ty, расстояние курсор-цель, курсор-путь)
        for _ in range(32):
            tx = random.uniform(x0, x1)
            ty = random.uniform(y0, y1)
            if math.hypot(tx - self._fx, ty - self._fy) < 250.0:
                continue  # слишком короткий рывок
            cx, cy = tx + half, ty + half
            d_target = math.hypot(cx - cursor.x(), cy - cursor.y())
            d_path = _dist_point_segment(cursor.x(), cursor.y(), sx, sy, cx, cy)
            candidates.append((tx, ty, d_target, d_path))
        for factor in (0.9, 0.6, 0.3, 0.0):  # сначала строго, потом мягче
            ok = [c for c in candidates if c[3] >= size * factor]
            if ok:
                best = max(ok, key=lambda c: c[2] + 0.5 * c[3])
                return best[0], best[1]
        corners = [(x0, y0), (x1, y0), (x0, y1), (x1, y1)]
        far = max(corners, key=lambda c: math.hypot(c[0] + half - cursor.x(), c[1] + half - cursor.y()))
        return far

    def _dash_tick(self, now: float, dt: float) -> bool:
        """Двигает Георга в рывке. True — рывок идёт (обычный бег пропускаем)."""
        if self._dash is None:
            return False
        tx, ty, until = self._dash
        dx, dy = tx - self._fx, ty - self._fy
        dist = math.hypot(dx, dy)
        step = HUNT_DASH_SPEED_PX_S * dt
        if dist <= step or now >= until:
            self._move_ui(tx if dist <= step else self._fx + dx / dist * step,
                          ty if dist <= step else self._fy + dy / dist * step)
            self._dash = None
            self._dash_ready_at = now + HUNT_DASH_COOLDOWN_S
            self._trail.clear()
        else:
            self._move_ui(self._fx + dx / dist * step, self._fy + dy / dist * step)
        return True

    def _is_pinned(self, now: float) -> bool:
        self._trail.append((now, self._fx, self._fy))
        while len(self._trail) > 2 and self._trail[1][0] <= now - HUNT_PIN_WINDOW_S:
            self._trail.popleft()
        t0, ox, oy = self._trail[0]
        if now - t0 < HUNT_PIN_WINDOW_S:
            return False
        return math.hypot(self._fx - ox, self._fy - oy) < HUNT_PIN_MOVE_PX

    # --- Погоня ---

    def _chase_tick(self, now: float, dt: float) -> None:
        elapsed = now - self.round_started
        cursor = QCursor.pos()
        half = self.pet.current_size / 2

        # Скорость курсора (сглаженная): Георг убегает от того места, куда курсор летит
        if self._cur_prev is not None:
            pt, px, py = self._cur_prev
            span = max(1e-3, now - pt)
            self._cur_vel = (
                self._cur_vel[0] * 0.6 + (cursor.x() - px) / span * 0.4,
                self._cur_vel[1] * 0.6 + (cursor.y() - py) / span * 0.4,
            )
        self._cur_prev = (now, float(cursor.x()), float(cursor.y()))

        if not self._dash_tick(now, dt):
            dist = max(1.0, math.hypot((self._fx + half) - cursor.x(), (self._fy + half) - cursor.y()))
            speed_px_s = HUNT_SPEED_PX_S * self._speed_mult()
            self._dir = hunt_pick_direction(
                self._fx,
                self._fy,
                float(self.pet.current_size),
                (float(cursor.x()), float(cursor.y())),
                self._cur_vel,
                self._dir,
                speed_px_s,
                self._bounds(),
            )
            step = speed_px_s * dt
            self._move_ui(self._fx + self._dir[0] * step, self._fy + self._dir[1] * step)

            # Загнали в угол и стоит на месте -> рывок в дальнюю часть экрана.
            if (
                self._is_pinned(now)
                and dist < HUNT_PIN_CURSOR_RANGE
                and now >= self._dash_ready_at
            ):
                tx, ty = self._pick_dash_target(cursor)
                self._dash = (tx, ty, now + HUNT_DASH_MAX_S)

        shield_left = HUNT_SHIELD_S - elapsed
        shield_now = shield_left > 0
        if shield_now != self._shield_on:
            self._shield_on = shield_now
            self.ui.set_shield(shield_now)
        shield_txt = f" • 🛡 {max(0.0, shield_left):0.1f} с" if shield_now else ""
        self.hud.set_info(
            f"Раунд {self.round_no}/{self.MAX_ROUNDS} • Побед: {self.wins} • "
            f"Поражений: {self.losses} • ⏱ {max(0.0, self.ROUND_SECONDS - elapsed):0.1f} с{shield_txt}"
        )

        pressed = bool(QGuiApplication.mouseButtons() & Qt.MouseButton.LeftButton)
        clicked_on_pet = pressed and not self._was_pressed and self.ui.geometry().contains(cursor)
        self._was_pressed = pressed

        if clicked_on_pet and shield_now:
            if not self._shield_hint_shown:
                self._shield_hint_shown = True
                self.ui.show_bubble("🛡 Щит! Пока рано, догоняй!", duration_ms=1_200)
            return

        if clicked_on_pet:
            self.wins += 1
            self.pet.add_xp(1)
            self.controller.save_state()
            self.ui.set_shield(False)
            self.ui.show_bubble(
                self.pet.with_xp_progress("Ай! Поймал! +1 опыта!"),
                duration_ms=int(self.RESULT_XP_S * 1000),
            )
            self._set_wait("result", self.RESULT_XP_S)
        elif elapsed >= self.ROUND_SECONDS:
            self.losses += 1
            self.ui.set_shield(False)
            self.ui.show_bubble("Не догнал! Я слишком быстрый!!", duration_ms=int(self.RESULT_S * 1000))
            self._set_wait("result", self.RESULT_S)

    def _after_result(self) -> None:
        if (
            self.wins >= self.WINS_NEEDED
            or self.losses >= self.LOSSES_LIMIT
            or self.round_no >= self.MAX_ROUNDS
        ):
            if self.wins >= self.WINS_NEEDED:
                self.pet.add_xp(1)
                self.controller.save_state()
                text = self.pet.with_xp_progress(
                    f"🏹 Ты победил, {self.pet.user_name}! Поймал {self.wins} из {self.MAX_ROUNDS}.\n"
                    "+1 бонусный опыт!"
                )
            else:
                text = (
                    f"🏹 Я сбежал, {self.pet.user_name}! Поймал {self.wins} из {self.MAX_ROUNDS}. "
                    "Попробуй снова!"
                )
            self.hud.set_info(f"Финал: поймано {self.wins} из {self.MAX_ROUNDS}")
            self.ui.show_bubble(text, duration_ms=int(self.OUTRO_S * 1000))
            self._set_wait("outro", self.OUTRO_S)
        else:
            self._start_round()


# --- Казино ---


class CasinoWindow(_PanelWindow):
    """Окно рулетки: НЕ закрывается после спина, результат показывается внутри."""

    def __init__(self, games: "GameController") -> None:
        super().__init__("🎰 Казино Георга", light=False)
        self.games = games
        self.pet = games.pet
        themes.sset(self, 
            "QWidget#GamePanel { background-color: #1a1a2e; } "
            "QLabel { color: #FFD700; } "
            "QRadioButton { color: #E8E8F4; font-size: 12px; font-weight: bold; spacing: 6px; "
            "background: transparent; } "
            "QRadioButton:disabled { color: #777799; } "
            # Кружок выбора рисуем сами: раньше «border: none» на кнопке прятал индикатор.
            "QRadioButton::indicator { width: 12px; height: 12px; border-radius: 8px; "
            "border: 2px solid #7A7AB0; background-color: #141426; } "
            "QRadioButton::indicator:hover { border-color: #FFD700; } "
            "QRadioButton::indicator:checked { border: 2px solid #FFD700; "
            "background-color: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5, "
            "stop:0 #FFD700, stop:0.55 #FFD700, stop:0.6 #141426, stop:1 #141426); } "
            "QRadioButton::indicator:checked:hover { border-color: #FFF2A0; } "
            "QRadioButton::indicator:disabled { border-color: #444466; background-color: #18182C; } "
            "QRadioButton::indicator:checked:disabled { border-color: #8A7A2A; "
            "background-color: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5, "
            "stop:0 #8A7A2A, stop:0.55 #8A7A2A, stop:0.6 #18182C, stop:1 #18182C); } "
            "QLineEdit { background-color: #141426; color: #FFFFFF; border: 1px solid #FFD700; "
            "border-radius: 5px; padding: 3px 6px; font-size: 12px; font-weight: bold; } "
            "QLineEdit:disabled { color: #777788; border-color: #444466; background-color: #18182C; }"
        )

        self.spinning = False
        self.prize = "ничего"
        self.skin_prize_id: str | None = None  # какой скин выпал, если prize == "скин"
        self.spin_start = 0.0
        self.reel_idx = 0
        self.target_idx = 0
        self.tick_no = 0
        self.spun_once = False
        self._quest_counted = False
        self.reel_len = len(CASINO_REEL)
        self._spin_speed = 1
        self._active_intervals = list(CASINO_SPIN_INTERVALS_MS)

        # Картинки слотов с Золотыми мандаринами (собираются один раз).
        self._gm_texture = self._load_gm_texture()
        self._gm_pixmaps: dict[str, QPixmap] = {
            key: self._build_gm_pixmap(key) for key in CASINO_GM_REWARD
        }

        lay = QVBoxLayout(self)

        head = QHBoxLayout()
        title = QLabel("🎰 Казино Георга 🎰")
        themes.sset(title, "font-size: 16px; font-weight: bold; color: #FFD700;")
        self.spins_lbl = QLabel("")
        self.spins_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        themes.sset(self.spins_lbl, 
            "font-size: 14px; font-weight: bold; color: #FFFFFF; background-color: #2b2b52; "
            "border: 1px solid #FFD700; border-radius: 6px; padding: 3px 8px;"
        )
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(self.spins_lbl)
        lay.addLayout(head)

        reel_row = QHBoxLayout()
        reel_row.setSpacing(6)
        self.slot_labels: list[QLabel] = []
        for offset in (-2, -1, 0, 1, 2):
            lbl = QLabel("·")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if offset == 0:
                lbl.setFrameShape(QFrame.Shape.Box)
                themes.sset(lbl, 
                    "font-size: 28px; font-weight: bold; color: #FFFFFF; "
                    "background-color: #2b2b52; border: 2px solid #FFD700; "
                    "border-radius: 8px; min-width: 56px; min-height: 56px;"
                )
            else:
                themes.sset(lbl, 
                    "font-size: 20px; color: #8888AA; background-color: #141426; "
                    "border: 1px solid #333355; border-radius: 6px; "
                    "min-width: 46px; min-height: 50px;"
                )
            self.slot_labels.append(lbl)
            reel_row.addWidget(lbl)
        lay.addLayout(reel_row)

        self.pointer_lbl = QLabel("Наведено: —")
        self.pointer_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themes.sset(self.pointer_lbl, 
            "font-size: 13px; font-weight: bold; color: #FFE680; padding: 4px;"
        )
        lay.addWidget(self.pointer_lbl)

        # Выбор скорости прокрутки
        speed_box = QFrame()
        themes.sset(speed_box, 
            "QFrame { background-color: #22223f; border: 1px solid #3d3d70; border-radius: 8px; }"
        )
        speed_lay = QVBoxLayout(speed_box)
        speed_lay.setContentsMargins(10, 6, 10, 6)
        speed_lay.setSpacing(4)

        speed_title = QLabel("скорость прокрутки")
        themes.sset(speed_title, 
            "font-size: 12px; font-weight: bold; color: #FFE680; background: transparent; border: none;"
        )
        speed_lay.addWidget(speed_title)

        options_row = QHBoxLayout()
        options_row.setSpacing(10)
        self._speed_group = QButtonGroup(self)
        self._preset_radios: dict[int, QRadioButton] = {}
        for mult in (1, 2, 3):
            rb = QRadioButton(f"х{mult}")
            self._speed_group.addButton(rb, mult)
            self._preset_radios[mult] = rb
            options_row.addWidget(rb)

        self.custom_radio = QRadioButton("свой")
        self._speed_group.addButton(self.custom_radio, 4)
        options_row.addWidget(self.custom_radio)

        self.custom_speed_edit = QLineEdit()
        self.custom_speed_edit.setPlaceholderText("1–10")
        self.custom_speed_edit.setFixedWidth(54)
        self.custom_speed_edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.custom_speed_edit.setEnabled(False)
        self.custom_speed_edit.textChanged.connect(self._on_custom_speed_changed)
        self.custom_speed_edit.returnPressed.connect(self._on_custom_speed_submitted)
        options_row.addWidget(self.custom_speed_edit)
        options_row.addStretch(1)
        speed_lay.addLayout(options_row)

        self.speed_hint_lbl = QLabel("")
        self.speed_hint_lbl.setWordWrap(True)
        themes.sset(self.speed_hint_lbl, 
            "font-size: 11px; font-weight: bold; color: #FF7B7B; background: transparent; border: none;"
        )
        self.speed_hint_lbl.hide()
        speed_lay.addWidget(self.speed_hint_lbl)

        self._preset_radios[1].setChecked(True)
        self._speed_group.idToggled.connect(self._on_speed_mode_toggled)
        lay.addWidget(speed_box)

        self.result_lbl = QLabel("Жми «Крутить»!")
        self.result_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.result_lbl.setWordWrap(True)
        self.result_lbl.setMinimumHeight(84)
        self._set_result("Жми «Крутить»!", "#C8C8E0", 15)
        lay.addWidget(self.result_lbl)

        self.btn_spin = QPushButton("🎲 Крутить!")
        themes.sset(self.btn_spin, 
            "QPushButton { font-size: 14px; font-weight: bold; padding: 8px; color: #FFD700; "
            "background-color: #2b2b52; border: 1px solid #FFD700; border-radius: 6px; } "
            "QPushButton:hover { background-color: #3a3a70; } "
            "QPushButton:disabled { color: #777766; border-color: #555544; }"
        )
        self.btn_spin.clicked.connect(self.start_spin)
        lay.addWidget(self.btn_spin)

        self.next_lbl = QLabel("")
        self.next_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themes.sset(self.next_lbl, "font-size: 12px; color: #9999BB;")
        lay.addWidget(self.next_lbl)

        self.spin_timer = QTimer(self)
        self.spin_timer.timeout.connect(self._on_spin_tick)
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setInterval(1_000)
        self.refresh_timer.timeout.connect(self.refresh_header)
        self.refresh_timer.start()

        self._render_reel(0)
        self.refresh_header()
        self.setMinimumWidth(380)

    # --- Скорость прокрутки ---

    def _set_speed_hint(self, text: str) -> None:
        if text:
            self.speed_hint_lbl.setText(text)
            self.speed_hint_lbl.show()
        else:
            self.speed_hint_lbl.setText("")
            self.speed_hint_lbl.hide()

    def _set_speed_controls_enabled(self, enabled: bool) -> None:
        for rb in self._preset_radios.values():
            rb.setEnabled(enabled)
        self.custom_radio.setEnabled(enabled)
        self.custom_speed_edit.setEnabled(enabled and self.custom_radio.isChecked())

    def _parse_custom_speed(self) -> tuple[int | None, str]:
        raw = self.custom_speed_edit.text().strip().lstrip("хxХX")
        if not raw:
            return None, f"Введите цифру в диапазоне х{CASINO_MIN_SPEED}-{CASINO_MAX_SPEED}"
        try:
            value = int(raw)
        except ValueError:
            return None, f"Нужна цифра! Допустимый диапазон: х{CASINO_MIN_SPEED}-{CASINO_MAX_SPEED}"
        if value < CASINO_MIN_SPEED or value > CASINO_MAX_SPEED:
            return None, f"Выход за пределы! Допустимый диапазон: х{CASINO_MIN_SPEED}-{CASINO_MAX_SPEED}"
        return value, ""

    def _on_speed_mode_toggled(self, btn_id: int, checked: bool) -> None:
        if not checked:
            return
        is_custom = btn_id == 4
        self.custom_speed_edit.setEnabled(is_custom and not self.spinning)
        if not is_custom:
            self._spin_speed = btn_id
            self._set_speed_hint("")
        else:
            self.custom_speed_edit.setFocus()
            self.custom_speed_edit.selectAll()
            parsed, hint = self._parse_custom_speed()
            if parsed is not None:
                self._spin_speed = parsed
                self._set_speed_hint("")
            else:
                self._set_speed_hint(hint)

    def _on_custom_speed_changed(self, _text: str) -> None:
        if not self.custom_radio.isChecked():
            return
        parsed, hint = self._parse_custom_speed()
        if parsed is not None:
            self._spin_speed = parsed
            self._set_speed_hint("")
        elif not self.custom_speed_edit.text().strip():
            self._set_speed_hint("")
        else:
            self._set_speed_hint(hint)

    def _on_custom_speed_submitted(self) -> None:
        if not self.custom_radio.isChecked():
            return
        parsed, hint = self._parse_custom_speed()
        if parsed is not None:
            self._spin_speed = parsed
            self._set_speed_hint("")
            if not self.spinning and self.pet.casino_spins_left > 0:
                self.start_spin()
        else:
            self._set_speed_hint(hint)

    def _resolve_spin_speed(self) -> int | None:
        if not self.custom_radio.isChecked():
            checked_id = self._speed_group.checkedId()
            return checked_id if checked_id in (1, 2, 3) else 1
        parsed, hint = self._parse_custom_speed()
        if parsed is None:
            self._set_speed_hint(hint)
            self.custom_speed_edit.setFocus()
            self.custom_speed_edit.selectAll()
            return None
        self._set_speed_hint("")
        return parsed

    @staticmethod
    def _build_intervals_for_speed(speed: int) -> list[int]:
        return [max(10, round(ms / speed)) for ms in CASINO_SPIN_INTERVALS_MS]

    # --- Картинки Золотых мандаринов ---

    def _load_gm_texture(self) -> QPixmap | None:
        """Загружает assets/texture/currency/golden_tangerine.png (None, если нет файла)."""
        root = getattr(self.pet, "root_dir", None)
        root_path = Path(root) if root else Path(__file__).resolve().parent
        path = root_path / "assets" / "texture" / "currency" / "golden_tangerine.png"
        if not path.exists():
            return None
        pm = QPixmap(str(path))
        return None if pm.isNull() else pm

    def _draw_gm_icon(self, painter: QPainter, x: float, y: float, size: float) -> None:
        """Рисует один Золотой мандарин (текстура или запасная золотая монетка)."""
        target = QRectF(x, y, size, size)
        if self._gm_texture is not None:
            painter.drawPixmap(target, self._gm_texture, QRectF(self._gm_texture.rect()))
            return
        # Запасная золотая монетка на прозрачном фоне.
        inset = max(0.5, size * 0.04)
        coin = target.adjusted(inset, inset, -inset, -inset)
        grad = QRadialGradient(coin.center().x() - size * 0.12, coin.center().y() - size * 0.15, size * 0.65)
        grad.setColorAt(0.0, QColor("#FFF6B0"))
        grad.setColorAt(0.55, QColor("#FFD700"))
        grad.setColorAt(1.0, QColor("#B8860B"))
        painter.setBrush(QBrush(grad))
        painter.setPen(QPen(QColor("#8A6508"), max(0.8, size * 0.06)))
        painter.drawEllipse(coin)
        ring = coin.adjusted(size * 0.15, size * 0.15, -size * 0.15, -size * 0.15)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 240, 150, 190), max(0.6, size * 0.04)))
        painter.drawEllipse(ring)

    def _build_gm_pixmap(self, key: str) -> QPixmap:
        """Композитная картинка слота ЗМ: количество мандаринов читается с первого взгляда."""
        side = float(CASINO_ICON_SIZE)
        dpr = max(1.0, float(self.devicePixelRatioF()))
        pm = QPixmap(int(round(side * dpr)), int(round(side * dpr)))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)

        painter = QPainter(pm)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
            | QPainter.RenderHint.TextAntialiasing
        )
        if key == "+1 ЗМ":
            s = 36.0
            self._draw_gm_icon(painter, (side - s) / 2, (side - s) / 2, s)
        elif key == "+2 ЗМ":
            s = 21.0
            y = (side - s) / 2
            self._draw_gm_icon(painter, 0.5, y, s)
            self._draw_gm_icon(painter, side - s - 0.5, y, s)
        elif key == "+5 ЗМ":
            s, gap = 14.0, 1.0
            top_x = (side - (3 * s + 2 * gap)) / 2
            for i in range(3):
                self._draw_gm_icon(painter, top_x + i * (s + gap), 7.0, s)
            bot_x = (side - (2 * s + gap)) / 2
            for i in range(2):
                self._draw_gm_icon(painter, bot_x + i * (s + gap), 7.0 + s + gap, s)
        else:  # джекпот +10 ЗМ: 5 иконок + золотая надпись «×10»
            s, gap = 13.0, 1.0
            top_x = (side - (3 * s + 2 * gap)) / 2
            for i in range(3):
                self._draw_gm_icon(painter, top_x + i * (s + gap), 1.0, s)
            bot_x = (side - (2 * s + gap)) / 2
            for i in range(2):
                self._draw_gm_icon(painter, bot_x + i * (s + gap), 1.0 + s + gap, s)

            font = QFont()
            font.setPixelSize(16)
            font.setBold(True)
            fm = QFontMetricsF(font)
            text = "×10"
            tx = (side - fm.horizontalAdvance(text)) / 2
            area_top, area_h = 28.0, side - 28.0
            ty = area_top + (area_h + fm.ascent() - fm.descent()) / 2
            path = QPainterPath()
            path.addText(tx, ty, font, text)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#3A2A00"), 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawPath(path)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#FFD700"))
            painter.drawPath(path)
        painter.end()
        return pm

    def _set_slot(self, lbl: QLabel, emoji: str, key: str) -> None:
        """Картинка для слотов ЗМ, обычный эмодзи-текст (с очисткой pixmap) для остальных."""
        pm = self._gm_pixmaps.get(key)
        if pm is not None:
            lbl.setText("")
            lbl.setPixmap(pm)
        else:
            lbl.setPixmap(QPixmap())
            lbl.setText(emoji)

    # --- Интерфейс ---

    def _set_result(self, text: str, color: str, size: int = 18) -> None:
        # Единые размеры шрифта: обычный 18, джекпоты 20 (чтобы текст не обрезался).
        if size > 16:
            size = 20 if size >= 26 else 18
        themes.sset(self.result_lbl, 
            f"font-size: {size}px; font-weight: bold; color: {color}; padding: 4px;"
        )
        self.result_lbl.setText(text)

    def refresh_header(self) -> None:
        if not self.spinning:
            self.pet.check_casino_time_bonus()
        spins = self.pet.casino_spins_left
        self.spins_lbl.setText(f"🎟 Спинов: {spins}")
        if self.spinning:
            return
        if spins > 0:
            self.btn_spin.setEnabled(True)
            self.btn_spin.setText("🎲 Крутить ещё!" if self.spun_once else "🎲 Крутить!")
            self.next_lbl.setText("")
        else:
            self.btn_spin.setEnabled(False)
            self.btn_spin.setText("🎲 Спинов нет")
            self.next_lbl.setText(f"Спинов не осталось! {self.pet.next_casino_bonus_label()}")

    def _render_reel(self, center_idx: int) -> None:
        for i, offset in enumerate((-2, -1, 0, 1, 2)):
            emoji, text, key = CASINO_REEL[(center_idx + offset) % self.reel_len]
            self._set_slot(self.slot_labels[i], emoji, key)
            if offset == 0:
                self.pointer_lbl.setText(f"Наведено: {text}")

    def start_spin(self) -> None:
        if self.spinning or self.pet.casino_spins_left <= 0:
            return
        speed = self._resolve_spin_speed()
        if speed is None:
            return

        self._spin_speed = speed
        self._active_intervals = self._build_intervals_for_speed(speed)

        # Спин списывается и приз определяется сразу: закрытие окна не даёт «переролла».
        self.pet.casino_spins_left -= 1
        self.pet.stat_casino_spins += 1
        if not self._quest_counted:  # квест «сыграть в мини-игру»: казино засчитывается за первый спин
            self._quest_counted = True
            self.pet.quest_event("play", game="casino")
        # Скин-приз: шанс 2,3% x (неполученные / весь дроп-пул); иначе — обычная таблица призов.
        won_skin = pick_casino_skin(self.pet.owned_skins)
        if won_skin is not None:
            self.prize = "скин"
            self.skin_prize_id = won_skin.skin_id
        else:
            self.prize = random.choices(CASINO_PRIZES, weights=CASINO_WEIGHTS, k=1)[0]
            self.skin_prize_id = None
        self.pet.mp_status = "играет в Казино 🎰"  # новый спин: прошлый выигрыш больше не показываем
        self.games.controller.save_state()

        # Барабан заранее «подгоняется» так, чтобы последний шаг остановил ленту
        # ровно на слоте выпавшего приза (никаких скачков в конце).
        matching = [i for i, (_, _, key) in enumerate(CASINO_REEL) if key == self.prize]
        self.target_idx = random.choice(matching) if matching else 0
        self.tick_no = 0
        self.reel_idx = (self.target_idx - len(self._active_intervals)) % self.reel_len
        self._render_reel(self.reel_idx)

        self.spinning = True
        self.spun_once = True
        self._set_speed_controls_enabled(False)
        self.btn_spin.setEnabled(False)
        self.next_lbl.setText("")
        self.spins_lbl.setText(f"🎟 Спинов: {self.pet.casino_spins_left}")
        self._set_result(f"🎰 Крутим (х{speed})...", "#FFE680", 18)
        self.spin_timer.start(self._active_intervals[0])

    def _on_spin_tick(self) -> None:
        if not self.spinning:
            self.spin_timer.stop()
            return
        self.reel_idx = (self.reel_idx + 1) % self.reel_len
        self._render_reel(self.reel_idx)
        self.tick_no += 1
        if self.tick_no >= len(self._active_intervals):
            self._finish_spin()  # reel_idx сейчас == target_idx
            return
        self.spin_timer.setInterval(self._active_intervals[self.tick_no])

    def _show_final_reel(self) -> None:
        self.reel_idx = self.target_idx
        self._render_reel(self.reel_idx)

    def _apply_prize(self) -> tuple[str, str, int]:
        """Начисляет приз; возвращает (текст, цвет, размер шрифта) для результата."""
        pet = self.pet
        prize = self.prize

        if prize == "ничего":
            text, color, size = "😢 Не повезло... В следующий раз!", "#FF6B6B", 18
        elif prize in CASINO_BOOSTERS:
            mult, secs = CASINO_BOOSTERS[prize]
            had = pet.booster_timer.isActive()
            pet.activate_booster(mult, secs)  # бустеры складываются: время не теряется
            if prize == "джекпот x6 опыт (5 мин)":
                text = "👑🌠 ДЖЕКПОТ! БУСТЕР x6 на 5 минут!! 🌠👑"
                color, size = "#FF3CF7", 28
            else:
                text = f"БУСТЕР x{mult} на {secs // 60} мин! Зарабатывай XP!"
                color, size = "#00E5FF", 18
            if had:
                text += "\n(объединён с текущим бустером)"
        elif prize in CASINO_XP_REWARD:
            xp = CASINO_XP_REWARD[prize]
            pet.add_xp(xp)
            if prize == "джекпот +1000 XP":
                text, color, size = "💎 ДЖЕКПОТ! +1000 XP!! 💎", "#FF3CF7", 28
            elif xp >= 100:
                text, color, size = f"🏆 Огромный выигрыш! +{xp} XP", "#FF9F1C", 26
            elif xp >= 50:
                text, color, size = f"🚀 Отличный выигрыш! +{xp} XP", "#FFA500", 24
            elif xp >= 20:
                text, color, size = f"🔥 Хороший выигрыш! +{xp} XP", "#FFB347", 22
            elif xp >= 10:
                text, color, size = f"💰 Неплохо! +{xp} XP", "#7CFC00", 21
            else:
                text, color, size = f"⭐ Небольшой выигрыш! +{xp} XP", "#7CFC00", 20
            text = pet.with_xp_progress(text)
        elif prize == "заморозка":
            pet.add_streak_freeze()
            text = f"🧊 ЗАМОРОЗКА СЕРИИ! +1\nЗаморозок: {pet.streak_freezes} (прощает один пропуск дня)"
            color, size = "#7FDBFF", 22
            if pet.on_stats_refresh:
                pet.on_stats_refresh()
            if pet.on_toast:
                pet.on_toast("🧊 Из казино выпала заморозка серии!")
        elif prize == "кейс":
            pet.cases += CASINO_CASE_REWARD
            if pet.on_stats_refresh:
                pet.on_stats_refresh()
            text = f"📦 КЕЙС! Открой его в «Кейсы и квесты»\nКейсов: {pet.cases} шт."
            color, size = "#4FC3F7", 22
            if pet.on_toast:
                pet.on_toast("📦 Из казино выпал Кейс!")
        elif prize in CASINO_GM_REWARD:
            gm = CASINO_GM_REWARD[prize]
            pet.golden_tangerines += gm
            pet.stat_casino_gm += gm
            total = pet.golden_tangerines
            if pet.on_stats_refresh:  # обновить счётчик ЗМ в интерфейсе Георга
                pet.on_stats_refresh()
            if prize == "джекпот +10 ЗМ":
                text = f"👑🍊 ДЖЕКПОТ! +10 ЗМ!! 🍊👑\nВсего: {total} шт."
                color, size = "#FFD700", 28
            elif prize == "+5 ЗМ":
                text = f"🍊✨ Золотые мандарины: +5 ЗМ!! ✨🍊\nВсего: {total} шт."
                color, size = "#FFD700", 24
            elif prize == "+2 ЗМ":
                text = f"🍊🍊 +2 Золотых мандарина!\nВсего: {total} шт."
                color, size = "#FFD700", 22
            else:
                text = f"🍊 +1 Золотой мандарин!\nВсего: {total} шт."
                color, size = "#FFD700", 20
        elif prize == "скин" and self.skin_prize_id in SKINS_BY_ID:
            skin = SKINS_BY_ID[self.skin_prize_id]
            rarity = RARITIES[skin.rarity]
            if pet.grant_skin(skin.skin_id):
                text = f"🎁 СКИН! {skin.emoji} «{skin.title}» ({rarity.title})\nОн уже в «Выбрать скин»!"
                color, size = rarity.color2, 24
                if pet.on_toast:
                    pet.on_toast(f"🎁 Выпал скин «{skin.title}» ({rarity.title}) из казино!")
            else:  # на случай гонки: скин уже появился (например, ивент) — не теряем приз молча
                text, color, size = "🎁 Скин уже был у тебя... Повезёт в другой раз!", "#C8C8E0", 18
        else:
            text, color, size = "🎰 Странный приз...", "#C8C8E0", 16

        self.pet.mp_status = self._casino_status(prize, self.skin_prize_id)  # друзья видят, что ты выиграл
        self.games.controller.save_state()
        return text, color, size

    @staticmethod
    def _casino_status(prize: str, skin_id: str | None = None) -> str:
        """Статус для мультиплеера после спина: «выиграл … в казино» (на любой исход)."""
        if prize == "ничего":
            return "не повезло в казино 😢"
        if prize == "кейс":
            return "выиграл Кейс в казино 📦"
        if prize == "заморозка":
            return "выиграл заморозку серии в казино 🧊"
        if prize == "скин" and skin_id in SKINS_BY_ID:
            skin = SKINS_BY_ID[skin_id]
            return f"выиграл скин «{skin.title}» ({RARITIES[skin.rarity].title}) в казино 🎁"
        if prize in CASINO_BOOSTERS:
            mult, secs = CASINO_BOOSTERS[prize]
            if "джекпот" in prize:
                return f"выиграл ДЖЕКПОТ: бустер x{mult} на {secs // 60} мин в казино 👑"
            return f"выиграл бустер x{mult} на {secs // 60} мин в казино 🎰"
        if prize in CASINO_XP_REWARD:
            xp = CASINO_XP_REWARD[prize]
            if "джекпот" in prize:
                return f"выиграл ДЖЕКПОТ +{xp} XP в казино 👑"
            return f"выиграл +{xp} XP в казино 🎰"
        if prize in CASINO_GM_REWARD:
            gm = CASINO_GM_REWARD[prize]
            if "джекпот" in prize:
                return f"выиграл ДЖЕКПОТ +{gm} ЗМ в казино 👑"
            return f"выиграл +{gm} ЗМ в казино 🍊"
        return "играет в Казино 🎰"

    def _finish_spin(self) -> None:
        self.spin_timer.stop()
        self.spinning = False
        self._set_speed_controls_enabled(True)
        self._show_final_reel()
        text, color, size = self._apply_prize()
        self._set_result(text, color, size)

        name = self.pet.user_name
        total = self.pet.golden_tangerines
        bubble_line = ""
        if self.prize == "джекпот x6 опыт (5 мин)":
            bubble_line = f"👑🌠 ДЖЕКПОТ! Бустер x6 на 5 минут, {name}!!!"
        elif self.prize == "джекпот +1000 XP":
            bubble_line = self.pet.with_xp_progress(
                f"💎 ДЖЕКПОТ! +1000 XP!! Ты невероятно удачлив, {name}!!!"
            )
        elif self.prize == "джекпот +10 ЗМ":
            bubble_line = (
                f"👑🍊 ДЖЕКПОТ ЗОЛОТЫХ МАНДАРИНОВ!! +10 ЗМ!! "
                f"Невероятная удача, {name}!!! (Всего: {total} шт.)"
            )
        elif self.prize == "+5 ЗМ":
            bubble_line = (
                f"🍊✨ Целых 5 Золотых мандаринов, {name}! +5 ЗМ! (Всего: {total} шт.)"
            )
        if bubble_line:
            self.games.ui.show_bubble(bubble_line, duration_ms=5_000)

        self.refresh_header()

    def closeEvent(self, event) -> None:
        self.spin_timer.stop()
        self.refresh_timer.stop()
        if self.spinning:  # спин уже списан — приз не должен пропасть
            self.spinning = False
            self._apply_prize()
        super().closeEvent(event)


# --- Контроллер игр ---


class GameController(QObject):
    """Управляет запуском и логикой мини-игр, кооп-слов и казино."""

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

        self.word_game_active: bool = False
        self._voice_word_callback: Callable[[str], None] | None = None

        self.chase_active: bool = False  # идёт погоня/охота (Георга нельзя таскать)
        self.round_game: _RoundGame | None = None
        self.fruit_window: FruitGameWindow | None = None
        self.word_game: SoloWordGame | None = None
        self.lobby_game: "WordLobbyGame | None" = None  # слова в мультиплеере (лобби, до 5 игроков + Георг)
        self.casino_window: CasinoWindow | None = None
        self.rps_game: RpsGame | None = None  # «Камень, ножницы, бумага»
        self.cases_window: "CasesWindow | None" = None  # окно «Кейсы и квесты» (cases.py)
        self.case_open_window: "CaseOpenWindow | None" = None  # открытие кейса (cases.py)
        self.invite_popup: "WordInvitePopup | None" = None
        self.coop_game: "CoopHuntGame | None" = None  # совместная ловля Георгов (только мультиплеер)
        self.pvp: "PvpDuel | None" = None  # ПВП-дуэль (только мультиплеер)
        self._pvp_out: dict[str, str] | None = None  # наш исходящий вызов, ждём ответ
        # Настройки лобби слов (помним между партиями, пока запущен Георг).
        self.word_lobby_settings: dict[str, object] = {
            "turn_timeout": 60,  # секунд на ход; 0 — без таймера
            "georg": True,
            "less_thinking": False,
            "max": 5,
            "template": "georg_last",
            "banned": set(),
        }

    # --- Общее ---

    def is_busy(self) -> bool:
        return self.pet.is_speaking or self.pet.sleeping

    def is_playing(self) -> bool:
        """Идёт ли сейчас какая-нибудь игра с Георгом (игра = взаимодействие для «непрерывной сессии»)."""
        if self.round_game is not None or self.fruit_window is not None:
            return True
        if self.rps_game is not None and not self.rps_game.finished:
            return True
        if self.casino_window is not None or self.pvp is not None or self.word_game_active:
            return True
        if self.coop_game is not None and not self.coop_game.finished:
            return True
        if self.word_game is not None and not self.word_game.finished:
            return True
        return self.lobby_game is not None and not self.lobby_game.finished

    def submit_voice_word(self, word: str) -> None:
        if self.word_game_active and callable(self._voice_word_callback):
            self._voice_word_callback(word)

    @property
    def rps_active(self) -> bool:
        """Идёт отсчёт «Камень, ножницы, бумага» и ход ещё не сделан: голос принимает знак."""
        game = self.rps_game
        return game is not None and game.awaiting_move

    def submit_voice_rps(self, move: str) -> None:
        if self.rps_game is not None:
            self.rps_game.submit_move(move)

    def note_game_played(self, game: str = "") -> None:
        """Квесты «сыграть в игры»: засчитывается каждый запуск. game — id игры для квеста «N раз в одну игру»
        (fruit, words, catch, hunt, rps — одиночные; words_mp, coop, pvp, casino — только для «любых игр»)."""
        self.pet.quest_event("play", game=game)

    def shutdown(self) -> None:
        """Останавливает таймеры и закрывает окна всех игр (выход из приложения)."""
        if self.round_game is not None:
            self.round_game.finish()
        for win in (self.fruit_window, self.casino_window, self.cases_window, self.case_open_window):
            if win is not None:
                win.close()
        if self.rps_game is not None:
            self.rps_game.close()
        if self.word_game is not None:
            self.word_game.close()
        if self.lobby_game is not None:
            self.lobby_game.close()
        if self.coop_game is not None:
            self.coop_game.close()
        if self.invite_popup is not None:
            self.invite_popup.close()
        if self.pvp is not None:
            self.pvp.finish()

    @staticmethod
    def _raise(win: QWidget) -> None:
        win.show()
        win.raise_()
        win.activateWindow()

    # --- 1. Фрукты ---

    def start_fruit_game(self) -> None:
        if self.fruit_window is not None:
            self._raise(self.fruit_window)
            return
        if self.controller.speak_gate("ты зовёшь меня играть в фрукты", self.start_fruit_game):
            return
        if self.is_busy():
            return
        self.pet.set_speaking(True)
        self.pet.mp_status = "играет в Фрукты 🍎"
        win = FruitGameWindow(self)
        win.closed.connect(self._on_fruit_closed)
        self.fruit_window = win
        self.note_game_played("fruit")
        win.new_round()
        win.resize(win.sizeHint())
        place_near_pet(win, self.ui)
        win.show()
        win.edit.setFocus()

    def _on_fruit_closed(self) -> None:
        win = self.fruit_window
        self.fruit_window = None
        self.pet.mp_status = ""
        self.pet.set_speaking(False)
        if win is not None:
            win.deleteLater()

    # --- 2. Слова (соло) ---

    def start_word_game(self) -> None:
        for existing in (self.word_game, self.lobby_game):
            if existing is not None:
                if not existing.finished:
                    self._raise(existing.window)
                    return
                existing.close()  # старая партия закончена — закрываем и начинаем новую
        if self.is_busy():
            return
        if self.controller.speak_gate("ты зовёшь меня играть в слова", self.start_word_game):
            return

        words = load_word_list(self.pet.text_dir / "wg.txt")
        if not words:
            self.ui.show_bubble(
                "🎯 Слова: файл assets/text/wg.txt не найден или пуст.", duration_ms=4_000
            )
            return

        mp = self.controller.mp
        if mp.active and (mp.is_host or mp.connected):
            from wordlobby import WordLobbyGame  # локально: wordlobby импортирует games

            lobby = WordLobbyGame(self, words, role="host")
            self.lobby_game = lobby
            lobby.start()
            self.note_game_played("words_mp")
            return

        game = SoloWordGame(self, words)
        self.word_game = game
        game.start()
        self.note_game_played("words")

    def _on_word_game_closed(self, game: SoloWordGame) -> None:
        if self.word_game is game:
            self.word_game = None
        game.window.deleteLater()
        game.deleteLater()

    # --- 2b. Лобби слов (мультиплеер) ---

    def _on_lobby_game_closed(self, game: "WordLobbyGame") -> None:
        if self.lobby_game is game:
            self.lobby_game = None
        game.window.deleteLater()
        game.deleteLater()

    def word_lobby_state(self) -> str:
        """Для меню друга: '' — нет своего лобби слов; 'lobby' — можно звать; 'playing' — игра идёт."""
        g = self.lobby_game
        if g is None or g.finished or g.role != "host":
            return ""
        return "lobby" if g.phase == "lobby" else "playing"

    # --- 2c. Совместная ловля Георгов (только мультиплеер) ---

    def start_coop_hunt(self) -> None:
        mp = self.controller.mp
        if not (mp.active and (mp.is_host or mp.connected)):
            return  # в соло этой игры нет вообще
        if self.coop_game is not None:
            if not self.coop_game.finished:
                self._raise(self.coop_game.panel)
                return
            self.coop_game.close()  # старая партия закончена — закрываем и начинаем новую
        if self.is_busy() or self.is_busy_for_invite():
            return
        if self.controller.speak_gate("ты зовёшь меня ловить Георгов", self.start_coop_hunt):
            return
        from coophunt import CoopHuntGame  # локально: coophunt импортирует games

        game = CoopHuntGame(self, role="host")
        self.coop_game = game
        game.start()
        self.note_game_played("coop")

    def _on_coop_game_closed(self, game: "CoopHuntGame") -> None:
        if self.coop_game is game:
            self.coop_game = None
        game.panel.deleteLater()
        game.deleteLater()

    def coop_hunt_state(self) -> str:
        """Для меню друга: '' — нет своего лобби ловли; 'lobby' — можно звать; 'playing' — игра идёт."""
        g = self.coop_game
        if g is None or g.finished or g.role != "host":
            return ""
        return "lobby" if g.phase == "lobby" else "playing"

    def on_ch_packet(self, mtype: str, msg: dict, pid: str) -> None:
        """Пакеты совместной ловли (ch_invite, ch_state, ch_u, ch_hit, ...)."""
        from coophunt import handle_ch_packet

        handle_ch_packet(self, mtype, msg, pid)

    def is_busy_for_invite(self) -> bool:
        """Можно ли показать приглашение в слова (другая игра / сон / уже есть приглашение)."""
        if self.pet.sleeping or self.invite_popup is not None:
            return True
        if self.word_game is not None and not self.word_game.finished:
            return True
        if self.lobby_game is not None and not self.lobby_game.finished:
            return True
        if self.coop_game is not None and not self.coop_game.finished:
            return True
        if self.rps_game is not None:
            return True
        return self.round_game is not None or self.fruit_window is not None or self.pvp is not None

    def on_pvp_packet(self, mtype: str, msg: dict, pid: str) -> None:
        from pvp import handle_pvp_packet

        handle_pvp_packet(self, mtype, msg, pid)

    def on_wl_packet(self, mtype: str, msg: dict, pid: str) -> None:
        """Пакеты лобби слов от мультиплеера (wl_invite, wl_state, wl_word, ...)."""
        from wordlobby import handle_wl_packet

        handle_wl_packet(self, mtype, msg, pid)

    def on_peer_gone(self, pid: str) -> None:
        if self.coop_game is not None:
            self.coop_game.on_peer_gone(pid)
        if self.pvp is not None:
            self.pvp.on_peer_gone(pid)
        if self._pvp_out is not None and self._pvp_out["pid"] == pid:
            self._pvp_out = None
        if self.lobby_game is not None:
            self.lobby_game.on_peer_gone(pid)
        if self.invite_popup is not None and self.invite_popup.host_pid == pid:
            self.invite_popup.cancel()

    # --- 3/4. Погоня и охота ---

    def _start_round_game(self, game_cls: type[_RoundGame], quest_id: str = "") -> None:
        if self.round_game is not None or self.is_busy():
            return
        game = game_cls(self)
        self.round_game = game
        self.chase_active = True
        game.begin()
        self.note_game_played(quest_id)

    def start_catch_cursor(self) -> None:
        if self.round_game is None and not self.is_busy() and self.controller.speak_gate(
            "ты зовёшь меня играть в «Поймай курсор»", self.start_catch_cursor
        ):
            return
        self._start_round_game(CatchCursorGame, "catch")

    def start_catch_mandarins(self) -> None:
        if self.round_game is None and not self.is_busy() and self.controller.speak_gate(
            "ты зовёшь меня ловить мандарины", self.start_catch_mandarins
        ):
            return
        self._start_round_game(CatchMandarinsGame, "catch_mandarins")

    def start_hunt_game(self) -> None:
        if self.round_game is None and not self.is_busy() and self.controller.speak_gate(
            "ты зовёшь меня на охоту", self.start_hunt_game
        ):
            return
        self._start_round_game(HuntGame, "hunt")

    def _on_round_game_done(self, game: _RoundGame) -> None:
        if self.round_game is game:
            self.round_game = None
        self.chase_active = False

    # --- Камень, ножницы, бумага ---

    def start_rps_game(self) -> None:
        if self.rps_game is not None:
            self._raise(self.rps_game.window)
            return
        if self.controller.speak_gate("ты зовёшь меня играть в «Камень, ножницы, бумага»", self.start_rps_game):
            return
        if self.is_busy():
            return
        game = RpsGame(self)
        self.rps_game = game
        game.start()

    def _on_rps_closed(self, game: RpsGame) -> None:
        if self.rps_game is game:
            self.rps_game = None
        game.window.deleteLater()
        game.deleteLater()

    # --- Кейсы и квесты (окна — в cases.py; импорт локальный: cases импортирует games) ---

    def start_cases_window(self) -> None:
        if self.cases_window is not None:
            self._raise(self.cases_window)
            return
        from cases import CasesWindow

        win = CasesWindow(self)
        win.closed.connect(self._on_cases_window_closed)
        self.cases_window = win
        win.resize(win.sizeHint())
        place_near_pet(win, self.ui)
        win.show()

    def _on_cases_window_closed(self) -> None:
        win = self.cases_window
        self.cases_window = None
        if win is not None:
            win.deleteLater()

    def open_case(self, kind: str = "normal") -> bool:
        """Списывает 1 кейс (обычный или золотой) и открывает окно с наградами. False — кейса нет / окно уже открыто."""
        if self.case_open_window is not None:
            self._raise(self.case_open_window)
            return False
        gold = kind == "gold"
        if (self.pet.gold_cases if gold else self.pet.cases) <= 0:
            self.ui.show_bubble(
                "📦 Кейсов нет. Купи в магазине, выполни все квесты дня или испытай удачу в казино!", duration_ms=3_500
            )
            return False
        from cases import CaseOpenWindow

        win = CaseOpenWindow(self, kind)  # награды определяются сразу и пишутся в сохранение (ничего не потеряется)
        if gold:
            self.pet.gold_cases -= 1
        else:
            self.pet.cases -= 1
        self.controller.save_state()
        if self.pet.on_stats_refresh:
            self.pet.on_stats_refresh()
        win.closed.connect(self._on_case_open_closed)
        self.case_open_window = win
        win.resize(win.sizeHint())
        place_near_pet(win, self.ui)
        win.show()
        win.activateWindow()
        if self.cases_window is not None:
            self.cases_window.refresh()
        return True

    def recover_pending_case(self) -> None:
        """На старте: если прошлый кейс не открыли до конца (выход / вылет), выдаём оставшиеся награды."""
        if self.pet.pending_case and self.case_open_window is None:
            from cases import recover_pending

            recover_pending(self.pet, self.ui, self.controller)

    def _on_case_open_closed(self) -> None:
        win = self.case_open_window
        self.case_open_window = None
        self.controller.save_state()
        if win is not None:
            win.deleteLater()
        if self.cases_window is not None:
            self.cases_window.refresh()

    # --- Казино ---

    def start_casino_game(self) -> None:
        if self.casino_window is not None:
            self._raise(self.casino_window)
            return
        if self.is_busy():
            return
        self.pet.check_casino_time_bonus()
        self.pet.set_speaking(True)
        self.pet.mp_status = "играет в Казино 🎰"  # друзья видят это под Георгом
        win = CasinoWindow(self)
        win.closed.connect(self._on_casino_closed)
        self.casino_window = win
        win.resize(win.sizeHint())
        place_near_pet(win, self.ui)
        win.show()

    def _on_casino_closed(self) -> None:
        win = self.casino_window
        self.casino_window = None
        if "казино" in self.pet.mp_status.lower():  # «играет в Казино» / «выиграл … в казино»
            self.pet.mp_status = ""
        self.pet.set_speaking(False)
        self.controller.save_state()
        if win is not None:
            win.deleteLater()