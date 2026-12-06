"""Совместная ловля Георгов (только мультиплеер, в соло этой игры нет вообще).

Правила: 2-5 игроков. Каждый Георг убегает от курсоров остальных игроков (ИИ — games.hunt_pick_direction,
считается локально у владельца Георга), а остальные ловят его кликом по его окну на своём экране
(как удар в ПВП). Первые HUNT_SHIELD_S секунд у Георгов щит. Победа — все Георги пойманы за 20 секунд:
каждый участник получает +2 XP. Поражение — никто ничего не получает.

Архитектура (как у лобби слов): «хост партии» — единственный источник правды. Он принимает приглашения
и попадания, ведёт часы игры и рассылает всем снимок состояния (ch_state, с seq). Гости показывают снимок.
Сам бег Георга и положение курсора никто не проверяет — это просто быстрые пакеты ch_u.

Пакеты:
  ch_invite       хост -> гость   приглашение (15 с на ответ, окно WordInvitePopup)
  ch_invite_resp  гость -> хост   принял / отказался (reason: busy | timeout | "")
  ch_cancel       хост -> гость   приглашение отозвано
  ch_state        хост -> гости   снимок партии (лобби / игра / конец)
  ch_u            игрок -> игроки позиция моего Георга и моего курсора (доли экрана, ~15 раз в секунду)
  ch_hit          гость -> хост   я поймал Георга игрока target
  ch_leave        гость -> хост   гость вышел
"""

from __future__ import annotations

import themes

import html
import math
import time
import uuid
from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, QTimer
from PyQt6.QtGui import QCursor
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget

from games import (
    FriendInvitePanel,
    HUNT_SHIELD_S,
    HUNT_SPEED_PX_S,
    _PanelWindow,
    hunt_pick_direction,
    place_near_pet,
)
from ui import available_geometry_for
from wordlobby import INVITE_GRACE_S, INVITE_SECONDS, STATUS_TEXT, WordInvitePopup

if TYPE_CHECKING:
    from games import GameController

GAME_SECONDS = 20.0  # на всю ловлю
COUNTDOWN_S = 3.0  # отсчёт перед стартом
MIN_PLAYERS = 2
MAX_PLAYERS = 5
WIN_XP = 2  # каждому участнику за победу
HIT_GRACE_S = 0.25  # запас хоста на сетевую задержку при проверке щита
STATE_RESEND_S = 1.0  # хост повторяет последний снимок (лечит потерю UDP)
TICK_MS = 16
UPDATE_EVERY_TICKS = 4  # ch_u раз в 4 тика (~15 раз в секунду)
CURSOR_STALE_S = 1.0  # курсор, от которого давно нет пакетов, не пугает Георга
WATCHDOG_S = 6.0  # гость: нет итога хоста дольше этого после конца времени -> закрываем сами
FRIEND_SMOOTH = 0.4  # плавность движения окна друга между пакетами (доля пути за тик)
SPEED_MULT = 1.0  # скорость убегания относительно охоты (раунд 1)
STATUS = "играет в ловлю Георгов 🏹"
ROUNDS_MIN = 1
ROUNDS_MAX = 10
BETWEEN_ROUNDS_S = 3.0  # пауза между раундами серии


def _fractions(x: float, y: float) -> tuple[float, float]:
    """Точка экрана -> доли основного экрана (так позиции не зависят от разрешений у игроков)."""
    geo = available_geometry_for(None)
    return (x - geo.left()) / max(1, geo.width()), (y - geo.top()) / max(1, geo.height())


def _from_fractions(fx: float, fy: float) -> tuple[float, float]:
    geo = available_geometry_for(None)
    return geo.left() + fx * geo.width(), geo.top() + fy * geo.height()


def _num(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


class CoopHuntPanel(_PanelWindow):
    """Светлое окно ловли: список игроков, ход игры и кнопки (стиль — LIGHT_PANEL_STYLE)."""

    def __init__(self, title: str) -> None:
        super().__init__(title)
        lay = QVBoxLayout(self)
        self.head = QLabel("")
        self.head.setWordWrap(True)
        themes.sset(self.head, "font-weight: bold; font-size: 11pt;")
        lay.addWidget(self.head)
        self.roster = QLabel("")
        self.roster.setWordWrap(True)
        lay.addWidget(self.roster)
        self.invites = FriendInvitePanel()  # друзья онлайн + «➕ Пригласить» (только хосту в лобби)
        lay.addWidget(self.invites)
        self.invites.hide()
        self.rounds_row = QWidget()
        rr = QHBoxLayout(self.rounds_row)
        rr.setContentsMargins(0, 0, 0, 0)
        rr.addWidget(QLabel("Раундов подряд:"))
        self.spin_rounds = QSpinBox()
        self.spin_rounds.setRange(ROUNDS_MIN, ROUNDS_MAX)
        self.spin_rounds.setValue(1)
        rr.addWidget(self.spin_rounds)
        rr.addStretch(1)
        lay.addWidget(self.rounds_row)
        self.rounds_row.hide()
        self.info = QLabel("")
        self.info.setWordWrap(True)
        self.info.setMinimumHeight(40)
        lay.addWidget(self.info)
        row = QHBoxLayout()
        self.btn_start = QPushButton("▶ Начать")
        self.btn_replay = QPushButton("🔁 Играть ещё")
        self.btn_replay.hide()
        self.btn_exit = QPushButton("✖ Закрыть")
        row.addWidget(self.btn_start)
        row.addWidget(self.btn_replay)
        row.addWidget(self.btn_exit)
        lay.addLayout(row)
        self.btn_exit.clicked.connect(self.close)
        self.setMinimumWidth(380)


class CoopHuntGame(QObject):
    """Одна партия. role: "host" (ведёт партию) или "guest"."""

    def __init__(
        self,
        games: "GameController",
        role: str,
        session: str | None = None,
        host_pid: str = "",
        host_name: str = "",
    ) -> None:
        super().__init__(games)
        self.games = games
        self.pet = games.pet
        self.ui = games.ui
        self.mp = games.controller.mp
        self.role = role
        self.session = session or uuid.uuid4().hex[:8]
        self.my_pid = self.mp.my_pid
        self.host_pid = self.my_pid if role == "host" else host_pid
        self.host_name = host_name or self.pet.user_name
        self.finished = False
        self.phase = "lobby"  # lobby | playing | between (пауза серии) | over

        # Состояние хоста (источник правды)
        self.players: list[dict] = []
        if role == "host":
            self.players.append({"pid": self.my_pid, "name": self.pet.user_name, "status": "host"})
        self.order: list[str] = []  # кто участвует (после старта)
        self.caught: set[str] = set()
        self.seq = 0
        self.t0 = 0.0  # когда у хоста начинается ловля (после отсчёта)
        self.rounds_total = 1  # серия раундов (настройка хоста)
        self.round_no = 0
        self.wins = 0
        self.losses = 0
        self._handled_round = 0  # у какого раунда уже показан итог
        self._invites_at = 0.0
        self.result = ""  # win | lose | aborted
        self.end_reason = ""
        self.event_text = ""
        self._last_state_sent = 0.0

        # Вид (и у хоста, и у гостей)
        self.view: dict = {}
        self.last_seq = -1
        self._in: list[str] = []
        self._caught_view: set[str] = set()
        self._t0_local: float | None = None  # когда началась ловля по нашим часам (t < 0 — отсчёт)
        self._playing = False
        self._over_handled = False
        self._rewarded = False
        self._shield_hint_at = 0.0

        # Бег моего Георга и чужие курсоры / положения окон друзей
        self._fx = 0.0
        self._fy = 0.0
        self._dir = (0.0, 0.0)
        self._cursors: dict[str, tuple[float, float, float, float, float]] = {}  # pid -> (t, x, y, vx, vy)
        self._targets: dict[str, tuple[float, float]] = {}  # pid -> куда двигать окно друга
        self._last_tick = time.monotonic()
        self._tick_no = 0
        self._shield_on = False

        title = "🏹 Ловля Георгов (лобби)" if role == "host" else f"🏹 Ловля Георгов — {self.host_name}"
        self.panel = CoopHuntPanel(title)
        self.panel.btn_exit.setText("✖ Закрыть лобби" if role == "host" else "🚪 Выйти")
        self.panel.btn_start.setVisible(role == "host")
        self.panel.btn_start.clicked.connect(self.start_game)
        self.panel.btn_replay.clicked.connect(self.replay)
        self.panel.invites.invite_requested.connect(self._on_invite_click)
        self.panel.closed.connect(self._on_panel_closed)

        self.timer = QTimer(self)
        self.timer.setInterval(TICK_MS)
        self.timer.timeout.connect(self._on_tick)

    # --- Запуск / закрытие ---

    def start(self) -> None:
        self.pet.set_speaking(True)
        self.pet.mp_status = STATUS
        if self.role != "host":
            self.games.note_game_played("coop")  # у хоста засчитывает GameController.start_coop_hunt
        self._last_tick = time.monotonic()
        self.timer.start()
        if self.role == "host":
            self._publish()
        else:
            self.panel.head.setText("Ждём начала игры...")
        self.panel.resize(self.panel.sizeHint())
        place_near_pet(self.panel, self.ui)
        self.panel.show()

    def close(self) -> None:
        self.panel.close()

    def _on_panel_closed(self) -> None:
        if not self.finished:
            if self.role == "host":
                self._end_game("aborted", "host_closed", "Хост закрыл игру.")
            else:
                self.mp.send_to(self.host_pid, {"type": "ch_leave", "session": self.session}, burst=True)
        self._finish_local()
        self.games._on_coop_game_closed(self)

    def _finish_local(self) -> None:
        if self.finished:
            return
        self.finished = True
        self.timer.stop()
        self._stop_play()
        self.pet.mp_status = ""
        self.pet.set_speaking(False)
        self.panel.btn_start.hide()
        self.panel.btn_exit.setText("Закрыть")

    def _stop_play(self) -> None:
        """Снимает всё, что игра навесила на экран: щит, запрет таскать Георга, окна друзей."""
        if self._playing:
            self._playing = False
            self.games.chase_active = False
        self.ui.set_shield(False)
        self._shield_on = False
        self.mp.coop_release_friends()
        self._targets.clear()

    # --- Вспомогательное ---

    def _player(self, pid: str) -> dict | None:
        return next((p for p in self.players if p["pid"] == pid), None)

    def _name_of(self, pid: str) -> str:
        if pid == self.my_pid:
            return self.pet.user_name
        for row in self.view.get("players", []):
            if row[0] == pid:
                return str(row[1])
        p = self._player(pid)
        return str(p["name"]) if p else "игрок"

    def _slots_taken(self) -> int:
        return sum(1 for p in self.players if p["status"] in ("host", "joined", "pending"))

    def _guest_pids(self) -> list[str]:
        return [p["pid"] for p in self.players if p["status"] == "joined"]

    def elapsed(self) -> float | None:
        """Секунды ловли по нашим часам (отрицательные — идёт отсчёт); None — ловля ещё не началась."""
        if self._t0_local is None:
            return None
        return time.monotonic() - self._t0_local

    # --- Снимок состояния ---

    def _snapshot(self) -> dict:
        t = (time.monotonic() - self.t0) if self.phase == "playing" else 0.0
        return {
            "seq": self.seq,
            "phase": self.phase,
            "players": [[p["pid"], p["name"], p["status"]] for p in self.players],
            "in": list(self.order) if self.phase != "lobby" else [],
            "caught": sorted(self.caught),
            "t": round(t, 3),
            "rounds": self.rounds_total,
            "round": self.round_no,
            "wins": self.wins,
            "losses": self.losses,
            "text": self.event_text,
            "result": self.result,
            "reason": self.end_reason,
        }

    def _publish(self, burst: bool = True) -> None:
        """Хост: новый снимок -> всем гостям и себе."""
        if self.role != "host":
            return
        self.seq += 1
        snap = self._snapshot()
        self._send_snapshot(snap, burst=burst)
        self.event_text = ""
        self._apply_view(snap)

    def _send_snapshot(self, snap: dict, burst: bool = True) -> None:
        payload = {"type": "ch_state", "session": self.session, **snap}
        for pid in self._guest_pids():
            self.mp.send_to(pid, payload, burst=burst)
        self._last_state_sent = time.monotonic()

    def _apply_view(self, v: dict) -> None:
        """Общая для хоста и гостей: применяет снимок к экрану и к нашему Георгу."""
        self.view = v
        phase = str(v.get("phase", "lobby"))
        self._in = [str(p) for p in v.get("in", [])]
        caught = {str(p) for p in v.get("caught", [])}
        text = str(v.get("text", ""))

        if phase == "playing":
            t = _num(v.get("t"), -COUNTDOWN_S)
            self._t0_local = time.monotonic() - t
            self.phase = "playing"
            if not self._playing and self.my_pid in self._in:
                self._begin_play()
            newly = caught - self._caught_view
            if self.my_pid in newly:
                self._on_me_caught()
            elif text and newly:
                self.ui.show_bubble(text, duration_ms=1_800)
        self._caught_view = caught

        if phase == "between":
            self.phase = "between"
            self._on_round_end(v)
        if phase == "over":
            self.phase = "over"
            self._on_over(v)
        self._refresh_panel()

    # --- Лобби (хост) ---

    def _invite_rows(self) -> list[tuple[str, str, str]]:
        rows = []
        for pid, name in self.mp.friend_pids():
            p = self._player(pid)
            if p is not None and p["status"] == "joined":
                state = "in"
            elif p is not None and p["status"] == "pending":
                state = "pending"
            else:
                state = "free"
            rows.append((pid, name, state))
        return rows

    def _refresh_invites(self) -> None:
        if self.role == "host" and self.panel.invites.isVisible():
            self.panel.invites.set_friends(self._invite_rows())

    def _on_invite_click(self, pid: str) -> None:
        err = self.invite(pid)
        if err:
            self.ui.show_bubble(f"🏹 {err}", duration_ms=3_000)
        self._refresh_invites()

    def invite(self, pid: str) -> str:
        """Пригласить друга. Возвращает текст ошибки или \"\" при успехе."""
        if self.role != "host" or self.finished:
            return "Ты не ведёшь эту игру"
        name = self.mp.peer_name(pid)
        if self.phase != "lobby":
            return "Игра уже идёт"
        if not self.mp.has_peer(pid):
            return f"{name} сейчас не в сети"
        p = self._player(pid)
        if p is not None and p["status"] == "joined":
            return f"{name} уже в лобби"
        if p is not None and p["status"] == "pending":
            return f"{name} уже приглашён"
        if self._slots_taken() >= MAX_PLAYERS:
            return f"Лобби заполнено (максимум {MAX_PLAYERS})"
        if p is None:
            p = {"pid": pid, "name": name, "status": "pending"}
            self.players.append(p)
        p["name"] = name
        p["status"] = "pending"
        p["expires"] = time.monotonic() + INVITE_SECONDS + INVITE_GRACE_S
        self.mp.send_to(
            pid, {"type": "ch_invite", "session": self.session, "iid": uuid.uuid4().hex[:8]}, burst=True
        )
        self._publish()
        return ""

    def _on_invite_resp(self, pid: str, accepted: bool, reason: str) -> None:
        p = self._player(pid)
        if p is None or p["status"] != "pending":
            return
        name = str(p["name"])
        if self.phase != "lobby":
            self.mp.send_to(pid, {"type": "ch_cancel", "session": self.session}, burst=True)
            self.players.remove(p)
            self._publish()
            return
        if accepted:
            p["status"] = "joined"
            self.ui.show_bubble(f"✅ {name} присоединился к ловле Георгов", duration_ms=2_500)
        elif reason == "busy":
            p["status"] = "busy"
            self.ui.show_bubble(f"{name} сейчас занят.", duration_ms=3_000)
        elif reason == "timeout":
            p["status"] = "timeout"
            self.ui.show_bubble(f"{name} не ответил на приглашение.", duration_ms=3_000)
        else:
            p["status"] = "declined"
            self.ui.show_bubble(f"{name} отказался от игры.", duration_ms=3_500)
        self._publish()

    def start_game(self) -> None:
        if self.role != "host" or self.phase != "lobby" or self.finished:
            return
        order = [self.my_pid] + self._guest_pids()
        if len(order) < MIN_PLAYERS:  # приглашения при этом не трогаем: друг ещё может принять
            self.ui.show_bubble(
                f"🏹 Нужно минимум {MIN_PLAYERS} игрока: пригласи друга (ПКМ по нему).", duration_ms=3_000
            )
            return
        for p in list(self.players):  # висящие приглашения отзываем: играем с теми, кто уже в лобби
            if p["status"] == "pending":
                self.mp.send_to(p["pid"], {"type": "ch_cancel", "session": self.session}, burst=True)
                self.players.remove(p)
        self.order = order
        self.caught = set()
        self.rounds_total = max(ROUNDS_MIN, min(ROUNDS_MAX, self.panel.spin_rounds.value()))
        self.round_no = 1
        self.wins = 0
        self.losses = 0
        self.phase = "playing"
        self.t0 = time.monotonic() + COUNTDOWN_S
        self._publish()

    # --- Ловля ---

    def _begin_play(self) -> None:
        self._playing = True
        self._over_handled = False
        self._rewarded = False  # награда за победу — отдельно за каждый раунд серии
        p = self.ui.pos()
        self._fx, self._fy = float(p.x()), float(p.y())
        self._dir = (0.0, 0.0)
        self._cursors.clear()
        self.games.chase_active = True  # во время ловли Георга не таскаем
        self.ui.set_shield(True)
        self._shield_on = True
        self.ui.show_bubble("🏹 Убегаю от всех! Лови друзей — кликай по их Георгам!", duration_ms=2_500)

    def _on_me_caught(self) -> None:
        self.ui.set_shield(False)
        self._shield_on = False
        self.ui.show_bubble("Поймали меня! 😵 Помогай ловить остальных!", duration_ms=2_500)

    def hit(self, pid: str) -> bool:
        """Клик по окну друга. True — клик поглощён игрой (друг не «здоровается» и не таскается)."""
        if self.finished or self.phase != "playing" or self.my_pid not in self._in or pid not in self._in:
            return False
        if pid == self.my_pid:
            return False
        t = self.elapsed()
        if t is None or t < 0:
            return True
        if t < HUNT_SHIELD_S:
            now = time.monotonic()
            if now - self._shield_hint_at > 1.0:
                self._shield_hint_at = now
                self.ui.show_bubble("🛡 Щит! Пока рано, догоняй!", duration_ms=1_000)
            return True
        if pid in self._caught_view:
            return True
        if self.role == "host":
            self._register_hit(self.my_pid, pid)
        else:
            self.mp.send_to(
                self.host_pid,
                {"type": "ch_hit", "session": self.session, "target": pid, "mid": uuid.uuid4().hex[:8]},
                burst=True,
            )
        return True

    def _register_hit(self, hitter: str, target: str) -> None:
        """Хост: засчитывает поимку (щит, участники, повтор — проверяются здесь)."""
        if self.phase != "playing":
            return
        if time.monotonic() - self.t0 < HUNT_SHIELD_S - HIT_GRACE_S:
            return
        if hitter not in self.order or target not in self.order or hitter == target:
            return
        if target in self.caught:
            return
        self.caught.add(target)
        self.event_text = f"🎯 {self._name_of(hitter)} поймал Георга {self._name_of(target)}!"
        if self.caught >= set(self.order):
            self._end_game("win", text="🏹 Все Георги пойманы!")
        else:
            self._publish()

    def _end_game(self, result: str, reason: str = "", text: str = "") -> None:
        if self.role != "host" or self.phase == "over":
            return
        if result == "win":
            self.wins += 1
        elif result == "lose":
            self.losses += 1
        if result in ("win", "lose") and self.round_no < self.rounds_total:
            self._end_round(result, text)  # серия продолжается: следующий раунд через 3 секунды
            return
        self.phase = "over"
        self.result = result
        self.end_reason = reason
        self.event_text = text
        self._publish()
        for delay in (1_500, 3_000):  # итог важен: ещё два повтора, если пакеты потерялись
            QTimer.singleShot(delay, self._resend_final)

    def _end_round(self, result: str, text: str) -> None:
        """Хост: раунд серии окончен (победа/время). Через BETWEEN_ROUNDS_S секунд стартует следующий."""
        self.phase = "between"
        self.result = result
        self.event_text = text
        self._publish()
        QTimer.singleShot(1_500, self._resend_between)
        QTimer.singleShot(int(BETWEEN_ROUNDS_S * 1000), self._next_round)

    def _resend_between(self) -> None:
        if self.role == "host" and self.phase == "between":
            self._send_snapshot(self._snapshot(), burst=False)

    def _next_round(self) -> None:
        if self.role != "host" or self.phase != "between" or self.finished:
            return
        self.round_no += 1
        self.caught = set()
        self.result = ""
        self.phase = "playing"
        self.t0 = time.monotonic() + COUNTDOWN_S
        self._publish()

    def _on_round_end(self, v: dict) -> None:
        """Итог раунда серии (все): без завершения игры — следующий раунд придёт сам."""
        rnd = int(_num(v.get("round"), 0))
        if rnd and rnd == self._handled_round:
            return
        self._handled_round = rnd
        result = str(v.get("result", ""))
        total = int(_num(v.get("rounds"), 1))
        wins, losses = int(_num(v.get("wins"), 0)), int(_num(v.get("losses"), 0))
        was_in = self.my_pid in self._in
        self._stop_play()
        if result == "win" and was_in and not self._rewarded:
            self._rewarded = True
            self.pet.add_xp(WIN_XP)
            self.games.controller.save_state()
            head = f"🏹 Раунд {rnd}/{total}: победа! +{WIN_XP} XP"
        elif result == "win":
            head = f"🏹 Раунд {rnd}/{total}: победа!"
        else:
            head = f"🏹 Раунд {rnd}/{total}: время вышло!"
        msg = f"{head}\nСчёт серии: {wins}:{losses}. Следующий раунд через {int(BETWEEN_ROUNDS_S)} с..."
        self.ui.show_bubble(msg, duration_ms=2_800)
        self.panel.info.setText(msg)

    def replay(self) -> None:
        """Хост: «🔁 Играть ещё» — все текущие участники возвращаются в лобби, приглашения слать заново не нужно."""
        if self.role != "host" or self.phase != "over":
            return
        self.finished = False
        self.phase = "lobby"
        self.order = []
        self.caught = set()
        self.result = ""
        self.end_reason = ""
        self.event_text = ""
        self.round_no = 0
        self.wins = 0
        self.losses = 0
        self._revive_local()
        self.panel.btn_replay.hide()
        self.panel.btn_start.show()
        self.panel.btn_exit.setText("✖ Закрыть лобби")
        self._publish()

    def _revive_local(self) -> None:
        """Снова в лобби после конца игры (и у хоста, и у гостей)."""
        self.finished = False
        self.phase = "lobby"
        self._over_handled = False
        self._rewarded = False
        self._handled_round = 0
        self._caught_view = set()
        self._in = []
        self._t0_local = None
        self._last_tick = time.monotonic()
        self.pet.set_speaking(True)
        self.pet.mp_status = STATUS
        if not self.timer.isActive():
            self.timer.start()

    def _resend_final(self) -> None:
        if self.role == "host" and self.phase == "over":
            self._send_snapshot(self._snapshot(), burst=False)

    def _on_over(self, v: dict) -> None:
        if self._over_handled:
            return
        self._over_handled = True
        self.phase = "over"
        result = str(v.get("result", ""))
        reason = str(v.get("reason", ""))
        text = str(v.get("text", ""))
        was_in = self.my_pid in self._in
        self._stop_play()
        if result == "win" and was_in and not self._rewarded:
            self._rewarded = True
            self.pet.add_xp(WIN_XP)
            self.games.controller.save_state()
            msg = self.pet.with_xp_progress(f"🏹 Победа! Все Георги пойманы! +{WIN_XP} XP каждому!")
        elif result == "lose":
            msg = "🏹 Время вышло — Георги ускользнули! В следующий раз получится!"
        else:
            msg = text or ("🏹 Игра прервана. Без награды." if reason else "🏹 Игра окончена.")
        total = int(_num(v.get("rounds"), 1))
        if total > 1 and result in ("win", "lose"):
            msg += f"\nСерия окончена: побед {int(_num(v.get('wins'), 0))}, поражений {int(_num(v.get('losses'), 0))} (раундов: {total})."
        self.ui.show_bubble(msg, duration_ms=5_000)
        self.panel.info.setText(msg)
        self._finish_local()
        self.panel.btn_replay.setVisible(self.role == "host" and bool(self._guest_pids()))

    # --- Таймер ---

    def _on_tick(self) -> None:
        if self.finished:
            return
        now = time.monotonic()
        dt = min(0.05, max(0.0, now - self._last_tick))
        self._last_tick = now
        self._tick_no += 1

        if self.role == "host" and self.phase == "lobby":
            self._host_lobby_tick(now)
            if now - self._invites_at > 1.0:  # друзья приходят и уходят
                self._invites_at = now
                self._refresh_invites()
        t = self.elapsed()
        if self.phase != "playing" or t is None:
            return

        if self.role == "host":
            self._host_play_tick(now)
        elif t > GAME_SECONDS + WATCHDOG_S:  # итог от хоста так и не дошёл
            self._on_over({"result": "lose", "text": "Хост не прислал итог. Игра завершена."})
            return

        if self._playing:
            if t >= 0 and self.my_pid not in self._caught_view:
                self._flee(now, dt)
            shield_now = t < HUNT_SHIELD_S and self.my_pid not in self._caught_view
            if shield_now != self._shield_on:
                self._shield_on = shield_now
                self.ui.set_shield(shield_now)
            if self._tick_no % UPDATE_EVERY_TICKS == 0:
                self._send_update()
        self._smooth_friends()
        if self._tick_no % 6 == 0:
            self._refresh_panel()

    def _host_lobby_tick(self, now: float) -> None:
        changed = False
        for p in self.players:
            if p["status"] == "pending" and now > float(p.get("expires", 0.0)):
                p["status"] = "timeout"
                self.ui.show_bubble(f"{p['name']} не ответил на приглашение.", duration_ms=3_000)
                self.mp.send_to(p["pid"], {"type": "ch_cancel", "session": self.session})
                changed = True
        if changed:
            self._publish()
        elif now - self._last_state_sent > 3.0:
            self._send_snapshot(self._snapshot())

    def _host_play_tick(self, now: float) -> None:
        if now - self.t0 >= GAME_SECONDS:
            self._end_game("lose", text="⏱ Время вышло!")
        elif now - self._last_state_sent > STATE_RESEND_S:
            self._send_snapshot(self._snapshot(), burst=False)  # тот же seq: догоняет потерянное

    # --- Бег Георга и обмен позициями ---

    def _bounds(self) -> tuple[float, float, float, float]:
        size = self.pet.current_size
        geo = available_geometry_for(self.ui.frameGeometry().center())
        return (
            float(geo.left()),
            float(geo.top()),
            float(geo.right() - size + 1),
            float(geo.bottom() - size + 1),
        )

    def _flee(self, now: float, dt: float) -> None:
        threats = [c for c in self._cursors.values() if now - c[0] < CURSOR_STALE_S]
        if not threats:
            return
        size = float(self.pet.current_size)
        cx, cy = self._fx + size / 2, self._fy + size / 2
        near = min(threats, key=lambda c: math.hypot(c[1] - cx, c[2] - cy))
        speed = HUNT_SPEED_PX_S * SPEED_MULT
        self._dir = hunt_pick_direction(
            self._fx, self._fy, size, (near[1], near[2]), (near[3], near[4]), self._dir, speed, self._bounds()
        )
        x0, y0, x1, y1 = self._bounds()
        self._fx = max(x0, min(x1, self._fx + self._dir[0] * speed * dt))
        self._fy = max(y0, min(y1, self._fy + self._dir[1] * speed * dt))
        self.ui.move(round(self._fx), round(self._fy))

    def _send_update(self) -> None:
        pos = self.ui.pos()
        cur = QCursor.pos()
        fx, fy = _fractions(pos.x(), pos.y())
        cfx, cfy = _fractions(cur.x(), cur.y())
        payload = {
            "type": "ch_u",
            "session": self.session,
            "fx": round(fx, 4),
            "fy": round(fy, 4),
            "cx": round(cfx, 4),
            "cy": round(cfy, 4),
        }
        for pid in self._in:
            if pid != self.my_pid:
                self.mp.send_to(pid, payload)

    def _on_update(self, pid: str, msg: dict) -> None:
        """Быстрый пакет: где Георг и курсор игрока pid (у нас на экране)."""
        if pid not in self._in or pid == self.my_pid:
            return
        now = time.monotonic()
        wx, wy = _from_fractions(_num(msg.get("fx")), _num(msg.get("fy")))
        self._targets[pid] = (wx, wy)
        kx, ky = _from_fractions(_num(msg.get("cx")), _num(msg.get("cy")))
        old = self._cursors.get(pid)
        vx = vy = 0.0
        if old is not None:
            span = max(1e-3, now - old[0])
            vx = old[3] * 0.6 + (kx - old[1]) / span * 0.4
            vy = old[4] * 0.6 + (ky - old[2]) / span * 0.4
        self._cursors[pid] = (now, kx, ky, vx, vy)

    def _smooth_friends(self) -> None:
        """Плавно подтягивает окна друзей к последнему присланному положению."""
        for pid, (tx, ty) in self._targets.items():
            cur = self.mp.coop_friend_pos(pid)
            if cur is None:
                continue
            dx, dy = tx - cur[0], ty - cur[1]
            if math.hypot(dx, dy) < 1.5:
                nx, ny = tx, ty
            else:
                nx, ny = cur[0] + dx * FRIEND_SMOOTH, cur[1] + dy * FRIEND_SMOOTH
            self.mp.coop_move_friend(pid, round(nx), round(ny))

    # --- Окно ---

    def _roster_html(self) -> str:
        rows = []
        for row in self.view.get("players", []):
            pid, name, status = str(row[0]), html.escape(str(row[1])), str(row[2])
            tmpl = STATUS_TEXT.get(status, "{n}")
            line = tmpl.format(n=name)
            if self.phase != "lobby" and pid in self._caught_view:
                line += " — 🎯 пойман"
            rows.append(line)
        return "<br>".join(rows)

    def _refresh_panel(self) -> None:
        v = self.view
        if not v:
            return
        panel = self.panel
        panel.roster.setText(self._roster_html())
        phase = self.phase
        host_lobby = self.role == "host" and phase == "lobby" and not self.finished
        panel.invites.setVisible(host_lobby)
        panel.rounds_row.setVisible(host_lobby)
        if host_lobby:
            panel.invites.set_friends(self._invite_rows())
        if phase == "lobby":
            if self.role == "host":
                joined = len(self._guest_pids())
                panel.head.setText("🏹 Лобби: пригласи друзей кнопкой «➕ Пригласить»")
                panel.info.setText(f"Игроков: {1 + joined}/{MAX_PLAYERS}. Для старта нужно минимум {MIN_PLAYERS}.")
                panel.btn_start.setEnabled(joined >= 1)
            else:
                panel.head.setText("Ждём начала игры...")
                panel.info.setText("Хост скоро начнёт. Приготовься кликать по Георгам друзей!")
        elif phase == "playing":
            t = self.elapsed()
            total = len(self._in)
            got = len(self._caught_view & set(self._in))
            panel.btn_start.setEnabled(False)
            if t is None or t < 0:
                panel.head.setText(f"Приготовься: {max(0, int(-(t or -COUNTDOWN_S)) + 1)}")
                panel.info.setText("Георги убегают от курсоров. Ловите друг друга — кликом по окну!")
            else:
                left = max(0.0, GAME_SECONDS - t)
                shield = f" • 🛡 {max(0.0, HUNT_SHIELD_S - t):0.1f} с" if t < HUNT_SHIELD_S else ""
                series = ""
                if int(_num(v.get("rounds"), 1)) > 1:
                    series = f" • Раунд {int(_num(v.get('round'), 1))}/{int(_num(v.get('rounds'), 1))} ({int(_num(v.get('wins'), 0))}:{int(_num(v.get('losses'), 0))})"
                panel.head.setText(f"⏱ {left:0.1f} с • Поймано: {got}/{total}{shield}{series}")
                panel.info.setText("Кликай по Георгам друзей — каждого нужно поймать!")
        panel.adjustSize()

    # --- Пакеты ---

    def on_packet(self, mtype: str, msg: dict, pid: str) -> None:
        if mtype == "ch_u":
            if not self.finished:
                self._on_update(pid, msg)
            return
        if self.finished and mtype != "ch_state":
            return
        if self.role == "host":
            if mtype == "ch_invite_resp":
                self._on_invite_resp(pid, bool(msg.get("accepted", False)), str(msg.get("reason", ""))[:12])
            elif mtype == "ch_hit":
                self._register_hit(pid, str(msg.get("target", ""))[:16])
            elif mtype == "ch_leave":
                self._remove_player(pid, "left")
            return
        if pid != self.host_pid or mtype != "ch_state":
            return
        raw_seq = str(msg.get("seq", ""))
        seq = int(raw_seq) if raw_seq.lstrip("-").isdigit() else -1
        if seq <= self.last_seq and str(msg.get("phase")) != "over":
            if seq == self.last_seq and str(msg.get("phase")) == "playing":
                self._resync_clock(msg)  # повтор того же снимка: подтягиваем только часы
            return
        self.last_seq = max(self.last_seq, seq)
        if self.finished and str(msg.get("phase")) == "lobby":  # хост нажал «Играть ещё»
            self._revive_local()
            self.panel.btn_exit.setText("🚪 Выйти")
            self.panel.btn_replay.hide()
        self._apply_view(
            {k: v for k, v in msg.items() if k not in ("type", "pid", "name", "host", "to", "session")}
        )

    def _resync_clock(self, msg: dict) -> None:
        self._t0_local = time.monotonic() - _num(msg.get("t"), -COUNTDOWN_S)

    def _remove_player(self, pid: str, reason: str) -> None:
        p = self._player(pid)
        if p is None or self.finished or pid == self.my_pid:
            return
        name = str(p["name"])
        if self.phase == "lobby":
            if p["status"] == "joined":
                p["status"] = "left"
                self.ui.show_bubble(f"🚪 {name} вышел из ловли Георгов", duration_ms=2_500)
            elif p["status"] == "pending":
                self.players.remove(p)
            self._publish()
            return
        if self.phase not in ("playing", "between"):
            return
        p["status"] = "left"
        if pid in self.order:
            self.order.remove(pid)
            self.caught.discard(pid)
        self.ui.show_bubble(f"🚪 {name} вышел из ловли Георгов", duration_ms=2_500)
        if len(self.order) < MIN_PLAYERS:
            self._end_game("aborted", "all_left", f"{name} вышел. Играть больше не с кем. Без награды.")
        elif self.phase == "between":
            self._publish()
        elif self.caught >= set(self.order):
            self._end_game("win", text="🏹 Все Георги пойманы!")
        else:
            self.event_text = f"🚪 {name} вышел из игры."
            self._publish()

    def on_peer_gone(self, pid: str) -> None:
        if self.finished:
            return
        if self.role == "host":
            self._remove_player(pid, "disconnected")
        elif pid == self.host_pid:
            self._on_over({"result": "aborted", "text": "Хост отключился. Игра прервана без награды."})


# --- Входящие пакеты ловли (вызывает GameController.on_ch_packet) ---


def handle_ch_packet(games: "GameController", mtype: str, msg: dict, pid: str) -> None:
    session = str(msg.get("session", ""))[:16]
    if mtype == "ch_invite":
        _on_invite(games, msg, pid, session)
        return
    if mtype == "ch_cancel":
        popup = games.invite_popup
        if popup is not None and popup.host_pid == pid and popup.session == session:
            popup.cancel()
        return
    game = games.coop_game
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
            {"type": "ch_invite_resp", "session": session, "accepted": accepted, "reason": reason},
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
        game = CoopHuntGame(games, role="guest", session=session, host_pid=pid, host_name=name)
        games.coop_game = game
        game.start()
        reply(True)

    popup = WordInvitePopup(
        pid, name, session, on_result, text=f"🏹 {name} зовёт тебя ловить Георгов вместе!"
    )
    games.invite_popup = popup
    popup.present()
