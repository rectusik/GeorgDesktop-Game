"""ПВП-дуэль Георгов (только мультиплеер, в соло не показывается нигде).

Правила:
  * 3 раунда, побеждает тот, кто первым взял 2 раунда. Победа в дуэли = +3 XP, за поражение — ничего.
  * HP Георга: 20 + 1 за каждые 5 уровней. 1 клик по Георгу соперника = 1 урон.
  * Если по Георгу не попадали 2 секунды, он лечится на 1 HP в секунду.
  * Сверху видно свой КПС (кликов в секунду).

Сеть (каждый клиент сам ведёт HP своего Георга, чужой HP приходит пакетами):
  pvp_invite / pvp_resp   вызов и ответ (у вызова на ответ 15 с, как у приглашения в слова)
  pvp_hit                 {rnd, total}  накопленное число моих попаданий за раунд (потеря пакета не страшна)
  pvp_hp                  {rnd, hp, max} текущее HP отправителя
  pvp_dead                {rnd}  мой Георг упал
  pvp_quit                соперник вышел (без XP обоим)
"""

from __future__ import annotations

import collections
import time
import uuid
from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, QTimer

from games import MiniGameHUD

if TYPE_CHECKING:
    from games import GameController

BASE_HP = 20
LEVELS_PER_HP = 5
ROUNDS_TOTAL = 3
WINS_NEEDED = 2
COUNTDOWN_S = 3.0
BETWEEN_S = 2.5
HEAL_AFTER_S = 2.0  # столько секунд по Георгу не попадали -> начинает лечиться
HEAL_EVERY_S = 1.0  # +1 HP раз в секунду
DEATH_WINDOW_S = 0.8  # ждём пакет соперника: вдруг оба упали одновременно (ничья раунда)
MAX_DRAWS = 2  # после стольких ничьих раунд всё равно засчитывается как сыгранный
WIN_XP = 3
INVITE_WAIT_S = 17.0


def max_hp_for_level(level: int) -> int:
    return BASE_HP + max(0, int(level)) // LEVELS_PER_HP


class PvpDuel(QObject):
    """Одна дуэль. Создаётся на обеих сторонах после принятия вызова."""

    def __init__(self, games: "GameController", opp_pid: str, opp_name: str, did: str, opp_max: int) -> None:
        super().__init__(games)
        self.games = games
        self.pet = games.pet
        self.mp = games.controller.mp
        self.opp_pid = opp_pid
        self.opp_name = opp_name
        self.did = did
        self.my_max = max_hp_for_level(self.pet.user_lvl)
        self.opp_max = max(1, int(opp_max))
        self.finished = False

        self.round_no = 1
        self.played = 0
        self.draws = 0
        self.my_wins = 0
        self.opp_wins = 0
        self.phase = "countdown"  # countdown | fight | between | over
        self.phase_until = 0.0

        self.my_hp = self.my_max
        self.opp_hp = self.opp_max
        self.hits_sent = 0
        self._hits_flushed = 0
        self.hits_seen = 0
        self.pending_damage = 0
        self.last_damage_at = 0.0
        self.last_heal_at = 0.0
        self.dead_me_at: float | None = None
        self.dead_opp_at: float | None = None
        self._sent_hp = -1
        self._last_resend = 0.0
        self._clicks: collections.deque[float] = collections.deque()
        self._result_text = ""

        self.hud = MiniGameHUD("⚔ ПВП")
        self.hud.btn_exit.setText("🏳 Сдаться и выйти")
        self.hud.closed.connect(self._on_hud_closed)
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self._tick)

    # --- Запуск ---

    def begin(self) -> None:
        self.pet.set_speaking(True)
        self.pet.pvp_move = True  # Георг медленно ходит по экрану: по нему надо целиться, а не просто кликать
        self.pet.target_paused = False
        self.pet.schedule_target(0)
        self.pet.mp_status = "играет в ПВП ⚔"
        self.games.note_game_played("pvp")  # квест «сыграть в мини-игру»
        self.games.ui.show_bubble(
            f"⚔ ПВП с {self.opp_name}! Кликай по его Георгу! HP: {self.my_max}",
            duration_ms=2_500,
        )
        self._start_round_countdown()
        self._refresh_hud()
        self.hud.place_top_center()
        self.hud.show()
        self.timer.start()

    def _start_round_countdown(self) -> None:
        self.phase = "countdown"
        self.phase_until = time.monotonic() + COUNTDOWN_S
        self.my_hp = self.my_max
        self.opp_hp = self.opp_max
        self.hits_sent = 0
        self._hits_flushed = 0
        self.hits_seen = 0
        self.pending_damage = 0
        self.dead_me_at = None
        self.dead_opp_at = None
        self._sent_hp = -1
        self._clicks.clear()
        self._result_text = ""

    # --- Клик по Георгу соперника (зовёт MultiplayerManager) ---

    def hit(self) -> None:
        if self.finished or self.phase != "fight" or self.dead_me_at is not None:
            return
        self.hits_sent += 1
        self._clicks.append(time.monotonic())

    def cps(self) -> int:
        now = time.monotonic()
        while self._clicks and now - self._clicks[0] > 1.0:
            self._clicks.popleft()
        return len(self._clicks)

    # --- Тик ---

    def _tick(self) -> None:
        if self.finished:
            return
        now = time.monotonic()

        if self.phase == "countdown":
            if now >= self.phase_until:
                self.phase = "fight"
                self.last_damage_at = now
                self.last_heal_at = now
                if self.pending_damage:  # удары, пришедшие до нашего «ДРАКА!»
                    self._take_damage(self.pending_damage, now)
                    self.pending_damage = 0
        elif self.phase == "fight":
            self._fight_tick(now)
        elif self.phase == "between":
            if now >= self.phase_until:
                self._after_between()
                return
        self._refresh_hud()

    def _fight_tick(self, now: float) -> None:
        # Лечение: по моему Георгу не попадали HEAL_AFTER_S секунд -> +1 HP/с
        if (
            self.dead_me_at is None
            and self.my_hp < self.my_max
            and now - self.last_damage_at >= HEAL_AFTER_S
            and now - self.last_heal_at >= HEAL_EVERY_S
        ):
            self.my_hp += 1
            self.last_heal_at = now

        # Отправка: мои попадания и моё HP (абсолютные значения — потери пакетов не страшны)
        if self.hits_sent != self._hits_flushed:
            self._hits_flushed = self.hits_sent
            self._send({"type": "pvp_hit", "rnd": self._rnd_key(), "total": self.hits_sent})
        if self.my_hp != self._sent_hp:
            self._sent_hp = self.my_hp
            self._send_hp()
        elif now - self._last_resend > 1.0:
            self._last_resend = now
            self._send_hp()
            if self.hits_sent:
                self._send({"type": "pvp_hit", "rnd": self._rnd_key(), "total": self.hits_sent})

        # Итог раунда: ждём DEATH_WINDOW_S после первого падения (вдруг упали оба)
        firsts = [t for t in (self.dead_me_at, self.dead_opp_at) if t is not None]
        if firsts and now - min(firsts) >= DEATH_WINDOW_S:
            self._resolve_round(now)

    def _rnd_key(self) -> int:
        return self.round_no * 10 + self.draws  # переигровка ничьей — новый «ключ» раунда

    def _send(self, payload: dict, burst: bool = False) -> None:
        payload = {**payload, "did": self.did}
        self.mp.send_to(self.opp_pid, payload, burst=burst)

    def _send_hp(self) -> None:
        self._send({"type": "pvp_hp", "rnd": self._rnd_key(), "hp": self.my_hp, "max": self.my_max})

    # --- Урон / смерть ---

    def _take_damage(self, dmg: int, now: float) -> None:
        if dmg <= 0 or self.dead_me_at is not None:
            return
        self.my_hp = max(0, self.my_hp - dmg)
        self.last_damage_at = now
        if self.my_hp <= 0:
            self.dead_me_at = now
            self._send_hp()
            self._send({"type": "pvp_dead", "rnd": self._rnd_key()}, burst=True)

    def _resolve_round(self, now: float) -> None:
        me_dead = self.dead_me_at is not None
        opp_dead = self.dead_opp_at is not None
        if me_dead and opp_dead:
            self.draws += 1
            if self.draws <= MAX_DRAWS:
                self._result_text = "🤝 Оба упали — раунд переигрываем!"
                self._enter_between(replay=True)
                return
            self.played += 1  # слишком много ничьих: раунд просто засчитан без очков
            self._result_text = "🤝 Снова ничья!"
        elif me_dead:
            self.played += 1
            self.opp_wins += 1
            self._result_text = f"💥 Раунд за {self.opp_name}!"
        else:
            self.played += 1
            self.my_wins += 1
            self._result_text = "🏆 Раунд за тобой!"
        self._enter_between(replay=False)

    def _enter_between(self, replay: bool) -> None:
        self.phase = "between"
        self.phase_until = time.monotonic() + BETWEEN_S
        self._replay = replay

    def _after_between(self) -> None:
        match_over = (
            self.my_wins >= WINS_NEEDED
            or self.opp_wins >= WINS_NEEDED
            or self.played >= ROUNDS_TOTAL
        )
        if match_over:
            self._finish_match()
            return
        if not getattr(self, "_replay", False):
            self.round_no += 1
        self._start_round_countdown()

    def _finish_match(self) -> None:
        self.phase = "over"
        ui = self.games.ui
        if self.my_wins > self.opp_wins:
            self.pet.add_xp(WIN_XP)
            gain, gm = self.pet.pvp_win()
            self.games.controller.save_state()
            text = (
                f"⚔ Победа над {self.opp_name}! {self.my_wins}:{self.opp_wins}  +{WIN_XP} XP\n"
                f"{self.pet.xp_progress_text()}\n"
                f"Рейтинг: +{gain} → {self.pet.pvp_rating}"
            )
            if self.pet.pvp_win_streak > 1:
                text += f" (побед подряд: {self.pet.pvp_win_streak})"
            if gm:
                text += f"\n🍊 Новая тысяча рейтинга: +{gm} ЗМ!"
                if self.pet.on_toast:
                    self.pet.on_toast(f"⚔ Рейтинг {self.pet.pvp_rating}!\n+{gm} ЗМ за новую тысячу")
        elif self.my_wins < self.opp_wins:
            delta = self.pet.pvp_loss()
            self.games.controller.save_state()
            text = (
                f"⚔ {self.opp_name} победил {self.opp_wins}:{self.my_wins}. В следующий раз повезёт!\n"
                f"Рейтинг: {delta if delta else 0} → {self.pet.pvp_rating}"
            )
        else:
            text = f"⚔ Ничья {self.my_wins}:{self.opp_wins}!"
        self._result_text = text
        self._refresh_hud()
        self.finish(bubble=text)

    # --- Пакеты ---

    def on_packet(self, mtype: str, msg: dict, pid: str) -> None:
        if self.finished or pid != self.opp_pid or str(msg.get("did", "")) != self.did:
            return
        if mtype == "pvp_quit":
            self.finish(bubble=f"⚔ {self.opp_name} вышел из ПВП. Без награды.")
            return
        try:
            rnd = int(msg.get("rnd", -1))
        except (TypeError, ValueError):
            return
        if rnd != self._rnd_key():
            return  # пакет из другого раунда
        now = time.monotonic()
        if mtype == "pvp_hit":
            try:
                total = int(msg.get("total", 0))
            except (TypeError, ValueError):
                return
            if total > self.hits_seen:
                dmg = total - self.hits_seen
                self.hits_seen = total
                if self.phase == "fight":
                    self._take_damage(dmg, now)
                elif self.phase == "countdown":
                    self.pending_damage += dmg
        elif mtype == "pvp_hp":
            try:
                self.opp_hp = max(0, min(int(msg.get("hp", 0)), 999))
                self.opp_max = max(1, min(int(msg.get("max", self.opp_max)), 999))
            except (TypeError, ValueError):
                return
        elif mtype == "pvp_dead":
            if self.dead_opp_at is None and self.phase == "fight":
                self.dead_opp_at = now
                self.opp_hp = 0

    def on_peer_gone(self, pid: str) -> None:
        if pid == self.opp_pid and not self.finished:
            self.finish(bubble=f"⚔ {self.opp_name} отключился. ПВП прервано.")

    # --- HUD / завершение ---

    def _refresh_hud(self) -> None:
        now = time.monotonic()
        if self.phase == "countdown":
            head = f"Раунд {self.round_no}/{ROUNDS_TOTAL} — приготовься: {max(0, int(self.phase_until - now) + 1)}"
        elif self.phase == "fight":
            head = f"Раунд {self.round_no}/{ROUNDS_TOTAL} — ДРАКА!"
        else:
            head = self._result_text
        self.hud.set_info(
            f"{head}\n"
            f"Счёт: {self.my_wins}:{self.opp_wins}\n"
            f"❤ Ты: {self.my_hp}/{self.my_max}   ·   {self.opp_name}: {self.opp_hp}/{self.opp_max}\n"
            f"⚡ КПС: {self.cps()}"
        )
        self.hud.adjustSize()

    def _on_hud_closed(self) -> None:
        if not self.finished:
            self._send({"type": "pvp_quit"}, burst=True)
            self.finish(bubble="⚔ Ты сдался. Без награды.")

    def finish(self, bubble: str = "") -> None:
        if self.finished:
            return
        self.finished = True
        self.timer.stop()
        self.pet.mp_status = ""
        self.pet.pvp_move = False
        self.pet.set_speaking(False)
        self.hud.hide()
        if self.games.pvp is self:
            self.games.pvp = None
        if bubble:
            self.games.ui.show_bubble(bubble, duration_ms=5_000)
        self.hud.deleteLater()
        self.deleteLater()


def new_did() -> str:
    return uuid.uuid4().hex[:8]


# --- Вызовы и входящие пакеты ПВП (их зовут MultiplayerManager и GameController) ---

_seen_duels: list[str] = []


def send_pvp_invite(games: "GameController", pid: str) -> str:
    """Вызвать друга на ПВП. Возвращает текст ошибки или "" при успехе."""
    mp = games.controller.mp
    name = mp.peer_name(pid)
    if not mp.active or not mp.has_peer(pid):
        return f"{name} сейчас не в сети"
    if games.pvp is not None:
        return "Ты уже в ПВП"
    if games.is_busy_for_invite():
        return "Сейчас ты занят другой игрой"
    if games._pvp_out is not None:
        return "Вызов уже отправлен — подожди ответа"
    did = new_did()
    games._pvp_out = {"did": did, "pid": pid, "name": name}
    mp.send_to(
        pid,
        {"type": "pvp_invite", "did": did, "maxhp": max_hp_for_level(games.pet.user_lvl)},
        burst=True,
    )

    def expire() -> None:
        out = games._pvp_out
        if out is not None and out["did"] == did:
            games._pvp_out = None
            games.ui.show_bubble(f"⚔ {name} не ответил на вызов.", duration_ms=3_000)

    QTimer.singleShot(int(INVITE_WAIT_S * 1000), expire)
    return ""


def handle_pvp_packet(games: "GameController", mtype: str, msg: dict, pid: str) -> None:
    mp = games.controller.mp
    did = str(msg.get("did", ""))[:16]
    if not did:
        return

    if mtype == "pvp_invite":
        if did in _seen_duels:
            return
        _seen_duels.append(did)
        del _seen_duels[:-30]
        name = str(msg.get("name", "друг"))[:24] or "друг"
        try:
            opp_max = int(msg.get("maxhp", BASE_HP))
        except (TypeError, ValueError):
            opp_max = BASE_HP

        def reply(accepted: bool, reason: str = "") -> None:
            mp.send_to(
                pid,
                {
                    "type": "pvp_resp",
                    "did": did,
                    "accepted": accepted,
                    "reason": reason,
                    "maxhp": max_hp_for_level(games.pet.user_lvl),
                },
                burst=True,
            )

        if games.pvp is not None or games.is_busy_for_invite():
            reply(False, "busy")
            return

        def on_result(accepted, reason: str) -> None:
            games.invite_popup = None
            if accepted is None:
                return
            if not accepted:
                reply(False, reason)
                return
            if games.pvp is not None or games.is_busy_for_invite():
                reply(False, "busy")
                return
            duel = PvpDuel(games, pid, name, did, opp_max)
            games.pvp = duel
            reply(True)
            duel.begin()

        from wordlobby import WordInvitePopup  # локально: wordlobby импортирует games

        popup = WordInvitePopup(pid, name, did, on_result, text=f"⚔ {name} вызывает тебя на ПВП!")
        games.invite_popup = popup
        popup.present()
        return

    if mtype == "pvp_resp":
        out = games._pvp_out
        if out is None or out["did"] != did or out["pid"] != pid:
            return
        games._pvp_out = None
        name = str(out["name"])
        if not bool(msg.get("accepted", False)):
            reason = str(msg.get("reason", ""))
            if reason == "busy":
                games.ui.show_bubble(f"⚔ {name} сейчас занят.", duration_ms=3_000)
            elif reason == "timeout":
                games.ui.show_bubble(f"⚔ {name} не ответил на вызов.", duration_ms=3_000)
            else:
                games.ui.show_bubble(f"⚔ {name} отказался от ПВП.", duration_ms=3_500)
            return
        if games.pvp is not None or games.is_busy_for_invite():
            mp.send_to(pid, {"type": "pvp_quit", "did": did}, burst=True)
            return
        try:
            opp_max = int(msg.get("maxhp", BASE_HP))
        except (TypeError, ValueError):
            opp_max = BASE_HP
        duel = PvpDuel(games, pid, name, did, opp_max)
        games.pvp = duel
        duel.begin()
        return

    duel = games.pvp
    if duel is not None and duel.did == did:
        duel.on_packet(mtype, msg, pid)
