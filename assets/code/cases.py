"""Кейсы и ежедневные квесты Георга.

• CasesWindow — окно «📦 Кейсы и квесты»: 3 ежедневных квеста с прогрессом и кнопка «Открыть кейс».
• CaseOpenWindow — открытие кейса в стиле Brawl Stars: ящик (QPainter) трясётся, светится цветом
  редкости текущей награды, обводится рамкой редкости и раскрывается по клику. Обычно 3 награды,
  редко 4, очень редко 5 (счётчик убывает). Перед мощной наградой (эпик и выше) ящик мигает белым.

Всё неблокирующее: анимации — только QTimer (16 мс, работает лишь пока окно видно), без exec()/sleep.
Награды определяются сразу при открытии кейса (кейс уже списан): закрытие окна не даёт «переролла» —
нераскрытые награды выдаются при закрытии. Прогресс квестов и счётчик кейсов хранит pet.py (save.json).

Файл кладётся рядом с games.py / ui.py (assets/code/).
"""

from __future__ import annotations

import themes
from ui import GoldShimmerLabel

import math
import random
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPen,
    QPolygonF,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

import errorlog
from games import _PanelWindow
from pet import MAX_LEVEL, QUEST_REWARD_CASES, calc_next_xp
from skins_data import CASINO_SKIN_RARITY_WEIGHTS, RARITIES, SKINS_BY_ID, casino_drop_pool

if TYPE_CHECKING:
    from games import GameController
    from pet import GeorgPetState

# --- Таблица наград ---

CASE_NORMAL = "normal"
CASE_GOLD = "gold"
CASE_REWARDS_PER_CASE = 3  # обычное число наград
# Сколько наград в обычном кейсе: обычно 3, редко 4, очень редко 5.
CASE_COUNT_WEIGHTS: dict[int, int] = {3: 88, 4: 10, 5: 2}
# Золотой кейс: 4-6 предметов, чем больше — тем реже (чуть щедрее обычного, но без «имбы» каждый раз).
GOLD_COUNT_WEIGHTS: dict[int, int] = {4: 58, 5: 31, 6: 11}
# Шанс, что вместо опыта в ячейке выпадет «особая» награда (особенно в 3-й и дальше).
CASE_EXTRA_CHANCE: tuple[float, ...] = (0.06, 0.12, 0.30, 0.32, 0.34)
# «Мощность» награды для белых вспышек перед раскрытием (0 — без вспышек).
POWER_BY_RARITY: dict[str, int] = {"epic": 1, "mythic": 2, "legendary": 3, "ultra": 3}
RARITY_RANK: dict[str, int] = {"common": 0, "rare": 1, "epic": 2, "mythic": 3, "legendary": 4, "ultra": 5}
# Скорость открытия ОДНОЙ награды относительно версии 2.1 (там тряска 1,0 с + вспышка 1,0 с у любой редкости):
# простая — быстро, синяя — чуть дольше, эпик x0,75, мифик x1 (как в 2.1), легенда x1,2.
OPEN_SPEED_BY_RARITY: dict[str, float] = {
    "common": 0.35, "rare": 0.55, "epic": 0.75, "mythic": 1.0, "legendary": 1.2, "ultra": 1.2,
}
# Какая именно особая награда (скин участвует, только если есть неполученные скины дроп-пула).
CASE_EXTRA_WEIGHTS: dict[str, int] = {"gm": 43, "spins": 26, "booster": 24, "skin": 5, "freeze": 2}
CASE_GM_WEIGHTS: dict[int, int] = {1: 50, 2: 28, 3: 14, 4: 6, 5: 2}  # ЗМ: 1–5
CASE_SPIN_WEIGHTS: dict[int, int] = {1: 80, 2: 20}  # спины казино
CASE_BOOSTER_WEIGHTS: dict[tuple[int, int], int] = {(2, 240): 60, (3, 240): 28, (4, 240): 12}  # (x, секунд)
# Опыт 1–100: вес ~ x^-1.5 — чем больше XP, тем реже (+100 XP стало реже, чем в 2.1).
CASE_XP_EXPONENT = 1.5
_XP_VALUES = list(range(1, 101))
_XP_WEIGHTS = [x ** -CASE_XP_EXPONENT for x in _XP_VALUES]
# «Защита от невезения»: после стольких обычных кейсов подряд без эпика и выше следующий гарантированно даст эпик+.
PITY_NORMAL_LIMIT = 5
# Максимум опыта в одной награде (после умножения на уровень): кейсы не должны «перепрыгивать» десятки уровней.
XP_REWARD_CAP = 1400
XP_BIG_CAP_RANGE = (1200, 1400)  # у крупного опыта золотого кейса потолок плавает в этих пределах
# Золотой кейс (19 ЗМ): 4–6 наград. Первые — крепкие «обычные», а последние 1–3 заметно прокачаны.
GOLD_PREMIUM_COUNT: dict[int, int] = {4: 1, 5: 1, 6: 2}  # сколько ПОСЛЕДНИХ наград прокачано
GOLD_JACKPOT_CHANCE = 0.02  # шанс, что самая последняя награда золотого кейса — джекпот
# «Пити» золотого кейса: после стольких золотых подряд без «имбы» (легендарка и выше) следующий её гарантирует.
GOLD_PITY_LIMIT = 3
GOLD_IMBA_RANK = 4  # RARITY_RANK["legendary"]
# Обычный кейс: последняя награда чуть лучше (лучшая из двух бросков).
NORMAL_LAST_REROLLS = 1


@dataclass
class CaseReward:
    kind: str  # "xp" | "gm" | "spins" | "booster" | "skin" | "freeze"
    rarity: str  # ключ из skins_data.RARITIES — цвет свечения ящика
    emoji: str
    amount: int = 0  # XP / ЗМ / спины
    mult: int = 0  # бустер: множитель
    secs: int = 0  # бустер: длительность
    skin_id: str | None = None
    granted: bool = False
    summary: str = ""  # короткая строка «⭐ +12 XP» (заполняется при выдаче)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "rarity": self.rarity, "emoji": self.emoji, "amount": self.amount,
                "mult": self.mult, "secs": self.secs, "skin_id": self.skin_id, "granted": self.granted}

    @staticmethod
    def from_dict(d: dict) -> "CaseReward | None":
        try:
            kind = str(d["kind"])
            if kind not in ("xp", "gm", "spins", "booster", "skin", "freeze"):
                return None
            rarity = str(d.get("rarity", "common"))
            if rarity not in RARITIES:
                rarity = "common"
            return CaseReward(
                kind, rarity, str(d.get("emoji", "🎁")), int(d.get("amount", 0) or 0), int(d.get("mult", 0) or 0),
                int(d.get("secs", 0) or 0), d.get("skin_id") if isinstance(d.get("skin_id"), str) else None,
                bool(d.get("granted", False)),
            )
        except (KeyError, TypeError, ValueError):
            return None


def _plural(n: int, one: str, few: str, many: str) -> str:
    if 11 <= n % 100 <= 14:
        return many
    last = n % 10
    if last == 1:
        return one
    if 2 <= last <= 4:
        return few
    return many


def _xp_rarity(amount: int) -> str:
    if amount <= 20:
        return "common"
    if amount <= 50:
        return "rare"
    if amount <= 80:
        return "epic"
    return "mythic"


def xp_scale(pet: "GeorgPetState") -> float:
    """Опыт из кейса растёт вместе с ценой уровня: на 1-м уровне x1, на 100-м около x4,5, на 199-м около x8."""
    return 1.0 + calc_next_xp(max(1, min(pet.user_lvl, MAX_LEVEL - 1))) / 400.0


def _xp_reward(amount: int, scale: float = 1.0) -> CaseReward:
    """amount — «базовый» опыт 1–100 (по нему цвет редкости); выдаётся amount x scale, но не больше XP_REWARD_CAP."""
    return CaseReward(
        "xp", _xp_rarity(amount), "⭐" if amount <= 50 else "🌟", amount=max(1, min(XP_REWARD_CAP, round(amount * scale)))
    )


def _big_xp_reward(base: int, scale: float, rarity: str) -> CaseReward:
    """Крупный опыт золотого кейса: base x scale, но не больше XP_REWARD_CAP."""
    cap = random.randint(*XP_BIG_CAP_RANGE)
    return CaseReward("xp", rarity, "🌟", amount=max(1, min(cap, round(base * scale))))


def _roll_skin(pet: "GeorgPetState", rng: random.Random, reserved: set[str]) -> CaseReward | None:
    """Неполученный скин из дроп-пула (как в казино: только покупные), редкость — по весам."""
    candidates = [s for s in casino_drop_pool() if s.skin_id not in pet.owned_skins and s.skin_id not in reserved]
    by_rarity: dict[str, list] = {}
    for skin in candidates:
        if skin.rarity in CASINO_SKIN_RARITY_WEIGHTS:
            by_rarity.setdefault(skin.rarity, []).append(skin)
    if not by_rarity:
        return None
    rarities = list(by_rarity)
    rarity = rng.choices(rarities, weights=[CASINO_SKIN_RARITY_WEIGHTS[r] for r in rarities], k=1)[0]
    skin = rng.choice(by_rarity[rarity])
    reserved.add(skin.skin_id)  # один и тот же скин дважды за кейс не выпадет
    return CaseReward("skin", skin.rarity, skin.emoji, skin_id=skin.skin_id)


def _gm_reward(n: int) -> CaseReward:
    rarity = {1: "rare", 2: "epic", 3: "mythic"}.get(n, "legendary" if n < 12 else "ultra")
    return CaseReward("gm", rarity, "🍊", amount=n)


def _freeze_reward() -> CaseReward:
    """Заморозка серии: всегда 1 шт, в любом источнике."""
    return CaseReward("freeze", "legendary", "🧊", amount=1)


def _booster_reward(mult: int, secs: int) -> CaseReward:
    rarity = {2: "epic", 3: "mythic", 4: "legendary"}.get(mult, "ultra")
    return CaseReward("booster", rarity, "🚀", mult=mult, secs=secs)


def _roll_extra(pet: "GeorgPetState", rng: random.Random, reserved: set[str]) -> CaseReward:
    kinds = list(CASE_EXTRA_WEIGHTS)
    kind = rng.choices(kinds, weights=[CASE_EXTRA_WEIGHTS[k] for k in kinds], k=1)[0]
    if kind == "skin":
        skin_reward = _roll_skin(pet, rng, reserved)
        if skin_reward is not None:
            return skin_reward
        kind = "gm"  # скинов не осталось — вместо него ЗМ
    if kind == "freeze":
        return _freeze_reward()
    if kind == "spins":
        n = rng.choices(list(CASE_SPIN_WEIGHTS), weights=list(CASE_SPIN_WEIGHTS.values()), k=1)[0]
        return CaseReward("spins", "rare" if n == 1 else "epic", "🎟", amount=n)
    if kind == "booster":
        mult, secs = rng.choices(list(CASE_BOOSTER_WEIGHTS), weights=list(CASE_BOOSTER_WEIGHTS.values()), k=1)[0]
        return _booster_reward(mult, secs)
    n = rng.choices(list(CASE_GM_WEIGHTS), weights=list(CASE_GM_WEIGHTS.values()), k=1)[0]
    return _gm_reward(n)


def _roll_guaranteed_epic(pet: "GeorgPetState", rng: random.Random, reserved: set[str], scale: float) -> CaseReward:
    """Гарантированная награда эпик и выше (для «защиты от невезения»)."""
    kind = rng.choices(["gm", "booster", "xp", "skin"], weights=[40, 30, 20, 10], k=1)[0]
    if kind == "skin":
        skin_reward = _roll_skin(pet, rng, reserved)
        if skin_reward is not None and RARITY_RANK[skin_reward.rarity] >= 2:  # «синий» скин — не эпик
            return skin_reward
        if skin_reward is not None:
            reserved.discard(skin_reward.skin_id or "")
        kind = "gm"
    if kind == "booster":
        return _booster_reward(*rng.choice([(3, 240), (3, 240), (4, 240)]))
    if kind == "xp":
        return _xp_reward(rng.randint(51, 100), scale)
    return _gm_reward(rng.choice([3, 3, 4, 5]))


def _roll_normal_case(pet: "GeorgPetState", rng: random.Random) -> list[CaseReward]:
    reserved: set[str] = set()
    scale = xp_scale(pet)
    rewards: list[CaseReward] = []
    count = rng.choices(list(CASE_COUNT_WEIGHTS), weights=list(CASE_COUNT_WEIGHTS.values()), k=1)[0]
    def roll_slot(slot: int) -> CaseReward:
        chance = CASE_EXTRA_CHANCE[min(slot, len(CASE_EXTRA_CHANCE) - 1)]
        if rng.random() < chance:
            return _roll_extra(pet, rng, reserved)
        return _xp_reward(rng.choices(_XP_VALUES, weights=_XP_WEIGHTS, k=1)[0], scale)

    for slot in range(count):
        reward = roll_slot(slot)
        if slot == count - 1:  # последняя награда чуть лучше: берём лучшую из нескольких бросков
            for _ in range(NORMAL_LAST_REROLLS):
                other = roll_slot(slot)
                if RARITY_RANK[other.rarity] > RARITY_RANK[reward.rarity]:
                    reward = other
        rewards.append(reward)
    if not any(r.kind == "xp" for r in rewards):  # в каждом кейсе есть опыт
        rewards[0] = _xp_reward(rng.choices(_XP_VALUES, weights=_XP_WEIGHTS, k=1)[0], scale)
    # Защита от невезения: PITY_NORMAL_LIMIT кейсов подряд без эпика+ -> в этом точно будет.
    if pet.case_pity >= PITY_NORMAL_LIMIT and not any(RARITY_RANK[r.rarity] >= 2 for r in rewards):
        xp_count = sum(1 for r in rewards if r.kind == "xp")
        replaceable = [i for i, r in enumerate(rewards) if not (r.kind == "xp" and xp_count == 1)]  # опыт остаётся
        weakest = min(replaceable, key=lambda i: RARITY_RANK[rewards[i].rarity])
        rewards[weakest] = _roll_guaranteed_epic(pet, rng, reserved, scale)
    pet.case_pity = 0 if any(RARITY_RANK[r.rarity] >= 2 for r in rewards) else pet.case_pity + 1
    return rewards


def _gold_base(pet: "GeorgPetState", rng: random.Random, reserved: set[str], scale: float) -> CaseReward:
    """Первые награды золотого кейса: чуть крепче обычных, но не главные."""
    kind = rng.choices(["xp", "gm", "spins", "booster"], weights=[48, 26, 14, 12], k=1)[0]
    if kind == "gm":
        return _gm_reward(rng.choices([1, 2, 3], weights=[60, 30, 10], k=1)[0])
    if kind == "spins":
        n = rng.choice([1, 2])
        return CaseReward("spins", "rare" if n == 1 else "epic", "🎟", amount=n)
    if kind == "booster":
        return _booster_reward(*rng.choice([(2, 300), (2, 300), (2, 300), (3, 240)]))
    return _big_xp_reward(rng.randint(40, 100), scale, "epic")


def _gold_premium(pet: "GeorgPetState", rng: random.Random, reserved: set[str], scale: float) -> CaseReward:
    """Финальные награды золотого кейса: заметно лучше первых (эпик-мифик, с шансом на легендарку)."""
    kind = rng.choices(["gm", "xp", "booster", "skin", "spins", "freeze"], weights=[38, 26, 18, 8, 6, 4], k=1)[0]
    if kind == "freeze":
        return _freeze_reward()
    if kind == "skin":
        skin_reward = _roll_skin(pet, rng, reserved)
        if skin_reward is not None and RARITY_RANK[skin_reward.rarity] >= 2:
            return skin_reward
        if skin_reward is not None:
            reserved.discard(skin_reward.skin_id or "")
        kind = "gm"
    if kind == "booster":
        return _booster_reward(*rng.choice([(3, 300), (3, 300), (4, 300)]))
    if kind == "xp":
        return _big_xp_reward(rng.randint(90, 200), scale, "mythic")
    if kind == "spins":
        return CaseReward("spins", "mythic", "🎟", amount=3)
    return _gm_reward(rng.choice([2, 3, 3, 4]))


def _gold_guaranteed(pet: "GeorgPetState", rng: random.Random, reserved: set[str], scale: float) -> CaseReward:
    """Гарантированная «имба» (легендарка) для пити золотого кейса."""
    kind = rng.choices(["gm", "booster", "xp"], weights=[50, 30, 20], k=1)[0]
    if kind == "booster":
        return _booster_reward(4, 300)
    if kind == "xp":
        return _big_xp_reward(rng.randint(150, 260), scale, "legendary")
    return _gm_reward(rng.choice([4, 4, 5]))


def _gold_jackpot(pet: "GeorgPetState", rng: random.Random, reserved: set[str], scale: float) -> CaseReward:
    """Редкий джекпот на самой последней награде."""
    kind = rng.choices(["gm", "booster", "skin"], weights=[50, 30, 20], k=1)[0]
    if kind == "skin":
        skin_reward = _roll_skin(pet, rng, reserved)
        if skin_reward is not None:
            return skin_reward
        kind = "gm"
    if kind == "booster":
        return _booster_reward(6, 300)
    return _gm_reward(rng.randint(6, 9))


def _roll_gold_case(pet: "GeorgPetState", rng: random.Random) -> list[CaseReward]:
    """Золотой кейс: 4–6 наград, последние 1–2 прокачаны; пити даёт «имбу», если давно не везло."""
    count = rng.choices(list(GOLD_COUNT_WEIGHTS), weights=list(GOLD_COUNT_WEIGHTS.values()), k=1)[0]
    premium_n = GOLD_PREMIUM_COUNT[count]
    reserved: set[str] = set()
    scale = xp_scale(pet)
    base = [_gold_base(pet, rng, reserved, scale) for _ in range(count - premium_n)]
    premium = [_gold_premium(pet, rng, reserved, scale) for _ in range(premium_n)]
    if rng.random() < GOLD_JACKPOT_CHANCE:
        premium[-1] = _gold_jackpot(pet, rng, reserved, scale)
    has_imba = any(RARITY_RANK[r.rarity] >= GOLD_IMBA_RANK for r in base + premium)
    if not has_imba and pet.gold_pity >= GOLD_PITY_LIMIT:  # «пити»: давно не везло — легендарка гарантирована
        premium[-1] = _gold_guaranteed(pet, rng, reserved, scale)
        has_imba = True
    pet.gold_pity = 0 if has_imba else pet.gold_pity + 1
    base.sort(key=lambda r: RARITY_RANK[r.rarity])
    premium.sort(key=lambda r: RARITY_RANK[r.rarity])
    return base + premium  # прокачанные всегда в конце


def roll_case_rewards(pet: "GeorgPetState", kind: str = CASE_NORMAL, rng: random.Random | None = None) -> list[CaseReward]:
    """Награды кейса. Раскрываются по нарастающей: лучшее — в конце (у золотого последние 1–3 прокачаны)."""
    rng = rng or random
    if kind == CASE_GOLD:
        return _roll_gold_case(pet, rng)  # уже упорядочен: слабые — первыми, прокачанные — в конце
    rewards = _roll_normal_case(pet, rng)
    rewards.sort(key=lambda r: RARITY_RANK[r.rarity])  # sort стабильный: порядок среди равных сохраняется
    return rewards


def grant_reward(pet: "GeorgPetState", reward: CaseReward) -> str:
    """Выдаёт награду и возвращает текст для окна (у опыта — со строкой прогресса до уровня)."""
    reward.granted = True
    if reward.kind == "xp":
        # Бустер умножает опыт из кейса, но итог одной награды никогда не больше XP_REWARD_CAP (иначе x3-x6 давали +3000-8000).
        boosted = round(reward.amount * pet.xp_multiplier)
        gain = min(XP_REWARD_CAP, boosted)
        pet.add_xp(gain, raw=True)  # raw: множитель уже учтён здесь; уровни и ЗМ за уровень работают как обычно
        boost = f" (бустер x{pet.xp_multiplier})" if pet.xp_multiplier > 1 and boosted <= XP_REWARD_CAP else (
            f" (бустер x{pet.xp_multiplier}, лимит {XP_REWARD_CAP})" if pet.xp_multiplier > 1 else ""
        )
        reward.summary = f"{reward.emoji} +{gain} XP{boost}"
        return pet.with_xp_progress(reward.summary)

    if reward.kind == "gm":
        n = reward.amount
        pet.golden_tangerines += n
        word = _plural(n, "Золотой мандарин", "Золотых мандарина", "Золотых мандаринов")
        reward.summary = f"🍊 +{n} {word}"
        if pet.on_stats_refresh:
            pet.on_stats_refresh()
        return f"{reward.summary}\nВсего: {pet.golden_tangerines} шт."

    if reward.kind == "spins":
        n = reward.amount
        pet.casino_spins_left += n
        reward.summary = f"🎟 +{n} {_plural(n, 'спин', 'спина', 'спинов')} казино"
        return f"{reward.summary}\nСпинов: {pet.casino_spins_left}"

    if reward.kind == "freeze":
        pet.add_streak_freeze(1)
        reward.summary = "🧊 +1 заморозка серии"
        if pet.on_stats_refresh:
            pet.on_stats_refresh()
        return f"{reward.summary}\nЗаморозок: {pet.streak_freezes} (прощает один пропуск дня)"

    if reward.kind == "booster":
        mult, secs = reward.mult, reward.secs
        had = pet.booster_timer.isActive()
        pet.activate_booster(mult, secs)  # бустеры складываются: ничего не пропадает
        reward.summary = f"Бустер опыта x{mult} на {secs // 60} мин"
        return reward.summary + ("\n(объединён с текущим бустером)" if had else "")

    skin = SKINS_BY_ID.get(reward.skin_id or "")
    if skin is not None and pet.grant_skin(skin.skin_id):
        rarity = RARITIES[skin.rarity]
        reward.summary = f"🎁 Скин {skin.emoji} «{skin.title}»"
        if pet.on_toast:
            pet.on_toast(f"🎁 Из кейса выпал скин «{skin.title}» ({rarity.title})!")
        return f"🎁 СКИН! {skin.emoji} «{skin.title}»\nОн уже в «Выбрать скин»!"
    # скин внезапно уже есть (например, ивент) — не теряем награду молча
    pet.golden_tangerines += 2
    reward.summary = "🍊 +2 Золотых мандарина (скин уже был)"
    if pet.on_stats_refresh:
        pet.on_stats_refresh()
    return f"{reward.summary}\nВсего: {pet.golden_tangerines} шт."


def recover_pending(pet: "GeorgPetState", ui, controller) -> None:
    """На старте: кейс был открыт, но награды не успели выдать (выход, вылет, сбой) — выдаём их сейчас."""
    rewards = [r for r in (CaseReward.from_dict(d) for d in pet.pending_case) if r is not None and not r.granted]
    pet.pending_case = []
    if not rewards:
        controller.save_state()
        return
    lines = []
    for reward in rewards:
        try:
            grant_reward(pet, reward)
            lines.append(reward.summary)
        except Exception:
            errorlog.silent()
    controller.save_state()
    if lines and pet.on_toast:
        pet.on_toast("📦 Кейс не был открыт до конца — награды выданы:\n" + "\n".join(lines))



# --- Ящик (QPainter) ---


class CaseBoxWidget(QWidget):
    """Интерактивный ящик: покой -> тряска со свечением -> вспышка/раскрытие -> покой/готово."""

    opened = pyqtSignal()  # тряска закончилась: окно раскрывает следующую награду
    finished_all = pyqtSignal()  # последняя награда раскрыта и вспышка закончилась

    SHAKE_S = 1.0
    BURST_S = 1.0

    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(320, 300)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.phase = "idle"  # idle | shake | burst | done
        self.phase_t = 0.0
        self.remaining = CASE_REWARDS_PER_CASE
        self.glow = QColor(RARITIES["common"].color)
        self.glow2 = QColor(RARITIES["common"].color2)
        self._next_speed = 1.0  # множитель длительности для следующей награды (по её редкости)
        self.reward_emoji = ""
        self.power = 0  # 0..3: насколько мощная награда впереди (белые вспышки)
        self._particles: list[list[float]] = []  # x, y, vx, vy, жизнь, макс. жизнь, размер
        self._last = time.monotonic()
        self._clock = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    # --- Управление ---

    def set_glow(self, rarity_key: str) -> None:
        rarity = RARITIES[rarity_key]
        self.glow = QColor(rarity.color)
        self.glow2 = QColor(rarity.color2)
        self.power = POWER_BY_RARITY.get(rarity_key, 0)
        # Чем реже награда, тем дольше открытие: простая — быстро, легендарная — x1,2 от версии 2.1.
        self._next_speed = OPEN_SPEED_BY_RARITY.get(rarity_key, 1.0)
        if self.phase == "idle":
            self.SHAKE_S = self.BURST_S = self._next_speed

    def trigger(self) -> bool:
        """Клик: запускает тряску. False — сейчас нельзя (уже трясётся / награды кончились)."""
        if self.phase != "idle" or self.remaining <= 0:
            return False
        self.SHAKE_S = self.BURST_S = self._next_speed  # скорость фиксируется на всё открытие этой награды
        self.phase = "shake"
        self.phase_t = 0.0
        self.reward_emoji = ""
        return True

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.trigger()
        event.accept()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._last = time.monotonic()
        self._timer.start()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    # --- Анимация ---

    def _spawn_burst(self) -> None:
        cx, cy = self.width() / 2, self.height() * 0.52
        for _ in range(46):
            ang = random.uniform(0, math.tau)
            speed = random.uniform(120, 380)
            life = random.uniform(0.6, 1.1)
            self._particles.append(
                [cx, cy, math.cos(ang) * speed, math.sin(ang) * speed - 120, life, life, random.uniform(3, 7)]
            )

    def _tick(self) -> None:
        now = time.monotonic()
        dt = min(0.05, max(0.0, now - self._last))
        self._last = now
        self._clock += dt
        self.phase_t += dt

        if self.phase == "shake" and self.phase_t >= self.SHAKE_S:
            self.phase = "burst"
            self.phase_t = 0.0
            self._spawn_burst()
            self.opened.emit()
        elif self.phase == "burst" and self.phase_t >= self.BURST_S:
            self.phase_t = 0.0
            if self.remaining <= 0:
                self.phase = "done"
                self.finished_all.emit()
            else:
                self.phase = "idle"
                self.reward_emoji = ""

        alive: list[list[float]] = []
        for part in self._particles:
            part[4] -= dt
            if part[4] <= 0:
                continue
            part[3] += 520 * dt  # гравитация
            part[0] += part[2] * dt
            part[1] += part[3] * dt
            alive.append(part)
        self._particles = alive
        self.update()

    # --- Рисование ---

    def _glow_intensity(self) -> float:
        if self.phase == "shake":
            return min(1.0, self.phase_t / self.SHAKE_S)
        if self.phase == "burst":
            return max(0.35, 1.0 - 0.65 * self.phase_t / self.BURST_S)
        if self.phase == "done":
            return 0.25
        return 0.12 + 0.05 * math.sin(self._clock * 2.4)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        w, h = float(self.width()), float(self.height())
        cx, cy = w / 2, h * 0.58

        # Свечение цвета редкости текущей награды
        inten = self._glow_intensity()
        grad = QRadialGradient(QPointF(cx, cy - 10), 170.0)
        c1 = QColor(self.glow)
        c1.setAlpha(int(235 * inten))
        c2 = QColor(self.glow2)
        c2.setAlpha(int(110 * inten))
        c3 = QColor(self.glow)
        c3.setAlpha(0)
        grad.setColorAt(0.0, c1)
        grad.setColorAt(0.45, c2)
        grad.setColorAt(1.0, c3)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        p.drawEllipse(QPointF(cx, cy - 10), 170.0, 150.0)

        # Луч из ящика в момент раскрытия
        if self.phase == "burst":
            beam_a = max(0.0, 1.0 - self.phase_t / (self.BURST_S * 0.8))
            beam = QLinearGradient(QPointF(cx, cy - 40), QPointF(cx, 0))
            top = QColor(self.glow2)
            top.setAlpha(0)
            bot = QColor(self.glow2)
            bot.setAlpha(int(200 * beam_a))
            beam.setColorAt(0.0, bot)
            beam.setColorAt(1.0, top)
            p.setBrush(beam)
            p.drawPolygon(QPolygonF([QPointF(cx - 46, cy - 40), QPointF(cx + 46, cy - 40), QPointF(cx + 120, 0), QPointF(cx - 120, 0)]))

        # Сам ящик (тряска / подпрыгивание / лёгкое «дыхание»)
        p.save()
        p.translate(cx, cy)
        if self.phase == "shake":
            k = min(1.0, self.phase_t / self.SHAKE_S)
            p.translate(math.sin(self.phase_t * 85) * (2 + 6 * k), math.sin(self.phase_t * 61) * 2 * k)
            p.rotate(math.sin(self.phase_t * 56) * (3 + 9 * k))
            s = 1.0 + 0.05 * k * math.sin(self.phase_t * 30)
            p.scale(s, s)
        elif self.phase == "burst":
            pop = math.sin(min(1.0, self.phase_t / 0.3) * math.pi)
            p.scale(1.0 + 0.14 * pop, 1.0 + 0.14 * pop)
        else:
            p.translate(0.0, math.sin(self._clock * 2.2) * 3.0)
        self._draw_box(p)
        p.restore()

        # Белые вспышки («сейчас будет что-то мощное»): мигание в конце тряски и яркая вспышка при раскрытии
        flash = self._white_flash()
        if flash > 0.0:
            fg = QRadialGradient(QPointF(cx, cy - 10), 155.0)  # гаснет до краёв виджета
            fg.setColorAt(0.0, QColor(255, 255, 255, int(255 * min(1.0, flash))))
            fg.setColorAt(0.6, QColor(255, 255, 255, int(140 * min(1.0, flash))))
            fg.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(fg)
            p.drawRect(self.rect())

        # Выпавшая награда над ящиком
        if self.reward_emoji and self.phase == "burst":
            t = self.phase_t / self.BURST_S
            rise = 70 * (1 - (1 - min(1.0, t * 2.2)) ** 3)
            pop = 1.0 + 0.35 * math.sin(min(1.0, t * 2.5) * math.pi)
            font = QFont()
            font.setPointSizeF(40 * pop)
            p.setFont(font)
            p.setPen(QColor(255, 255, 255, int(255 * (1.0 - max(0.0, t - 0.75) * 4))))
            p.drawText(QRectF(0, cy - 150 - rise, w, 80), Qt.AlignmentFlag.AlignCenter, self.reward_emoji)

        # Частицы
        p.setPen(Qt.PenStyle.NoPen)
        for x, y, _vx, _vy, life, life_max, size in self._particles:
            col = QColor(self.glow2 if int(size) % 2 else self.glow)
            col.setAlpha(int(255 * max(0.0, life / life_max)))
            p.setBrush(col)
            p.drawEllipse(QPointF(x, y), size, size)

        # Счётчик оставшихся наград
        badge = QPointF(w - 40, 40)
        p.setBrush(QColor(20, 20, 40, 230))
        border = QColor(self.glow2 if self.remaining > 0 else QColor("#7CFC00"))
        p.setPen(QPen(border, 3))
        p.drawEllipse(badge, 26.0, 26.0)
        font = QFont()
        font.setBold(True)
        font.setPointSize(18)
        p.setFont(font)
        p.setPen(QColor("#FFFFFF"))
        p.drawText(QRectF(badge.x() - 26, badge.y() - 26, 52, 52), Qt.AlignmentFlag.AlignCenter, str(self.remaining) if self.remaining > 0 else "✓")
        p.end()

    def _white_flash(self) -> float:
        if self.power <= 0:
            return 0.0
        if self.phase == "shake":
            k = self.phase_t / self.SHAKE_S
            if k < 0.35:
                return 0.0
            x = (k - 0.35) / 0.65
            pulse = max(0.0, math.sin(x * (2 + self.power) * math.pi)) ** 2  # 3–5 морганий
            return pulse * (0.35 + 0.18 * self.power) * (0.5 + 0.5 * x)
        if self.phase == "burst":
            t = self.phase_t / 0.3
            if t < 1.0:
                return (1.0 - t) * min(1.0, 0.6 + 0.15 * self.power)
        return 0.0

    def _draw_outline(self, p: QPainter) -> None:
        """Обводка цвета редкости вокруг ящика (в тряске и при раскрытии)."""
        inten = self._glow_intensity()
        rect = QRectF(-90, -64, 180, 162)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for width, alpha in ((16, 40), (10, 75), (6, 130)):
            col = QColor(self.glow2)
            col.setAlpha(int(alpha * inten))
            pen = QPen(col, width)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.drawRoundedRect(rect, 20, 20)
        core = QColor(self.glow)
        core.setAlpha(int(255 * min(1.0, inten * 1.2)))
        p.setPen(QPen(core, 3))
        p.drawRoundedRect(rect, 20, 20)

    def _lid_open_amount(self) -> float:
        if self.phase != "burst":
            return 0.0
        t = self.phase_t / self.BURST_S
        if t < 0.15:
            return t / 0.15
        if t < 0.7:
            return 1.0
        return max(0.0, 1.0 - (t - 0.7) / 0.3)

    def _draw_box(self, p: QPainter) -> None:
        gold = QColor("#FFD36B")
        gold_dark = QColor("#B8860B")
        # корпус
        body = QRectF(-78, -6, 156, 92)
        g = QLinearGradient(body.topLeft(), body.bottomLeft())
        g.setColorAt(0.0, QColor("#7A46B8"))
        g.setColorAt(1.0, QColor("#3B2168"))
        p.setPen(QPen(gold_dark, 3))
        p.setBrush(g)
        p.drawRoundedRect(body, 10, 10)
        # золотые полосы
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(gold)
        for bx in (-60, 48):
            p.drawRoundedRect(QRectF(bx, -6, 12, 92), 3, 3)
        # знак вопроса на корпусе
        font = QFont()
        font.setBold(True)
        font.setPointSize(30)
        p.setFont(font)
        p.setPen(gold)
        p.drawText(QRectF(-40, 8, 80, 60), Qt.AlignmentFlag.AlignCenter, "?")

        # крышка: поворот вокруг задней кромки при раскрытии
        open_amt = self._lid_open_amount()
        p.save()
        p.translate(-78, -6)
        p.rotate(-38 * open_amt)
        p.translate(0, -2 * open_amt)
        lid = QRectF(-4, -46, 164, 46)
        lg = QLinearGradient(lid.topLeft(), lid.bottomLeft())
        lg.setColorAt(0.0, QColor("#9B5DE0"))
        lg.setColorAt(1.0, QColor("#5A2F96"))
        p.setPen(QPen(gold_dark, 3))
        p.setBrush(lg)
        p.drawRoundedRect(lid, 12, 12)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(gold)
        for bx in (12, 130):
            p.drawRoundedRect(QRectF(bx, -46, 12, 46), 3, 3)
        # замок
        p.setBrush(gold)
        p.setPen(QPen(gold_dark, 2))
        p.drawRoundedRect(QRectF(66, -16, 28, 26), 5, 5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#3B2168"))
        p.drawEllipse(QPointF(80, -4), 4.0, 4.0)
        p.restore()
        if self.phase in ("shake", "burst"):
            self._draw_outline(p)


# --- Окно открытия кейса ---

CASE_WINDOW_STYLE = (
    "QWidget#GamePanel { background-color: #1a1a2e; } "
    "QLabel { color: #E8E8F4; } "
    "QPushButton { background-color: #2b2b52; color: #FFD700; border: 1px solid #FFD700; "
    "border-radius: 6px; padding: 6px 12px; font-weight: bold; } "
    "QPushButton:hover { background-color: #3a3a70; } "
    "QPushButton:disabled { color: #777766; border-color: #555544; }"
)


class CaseOpenWindow(_PanelWindow):
    """Открытие одного кейса: клик по ящику -> тряска -> награда; так три раза."""

    def __init__(self, games: "GameController", kind: str = CASE_NORMAL) -> None:
        super().__init__("📦 Открытие золотого кейса" if kind == CASE_GOLD else "📦 Открытие кейса", light=False)
        self.games = games
        self.pet = games.pet
        self.kind = kind
        themes.sset(self, CASE_WINDOW_STYLE)
        self.rewards = roll_case_rewards(self.pet, kind)
        self.revealed = 0
        # Кейс уже списан, а награды живут только в памяти окна: записываем их в сохранение, чтобы они не пропали
        # при закрытии на середине, выходе или вылете (выдадутся при следующем запуске).
        self._sync_pending()

        lay = QVBoxLayout(self)
        title = QLabel("Золотой кейс Георга" if kind == CASE_GOLD else "📦 Кейс Георга")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themes.sset(title, "font-size: 16px; font-weight: bold; color: #FFD700;")
        if kind == CASE_GOLD:  # тот же 📦, но на тёмно-золотом переливающемся фоне
            title_row = QHBoxLayout()
            title_row.addStretch(1)
            gold_icon = GoldShimmerLabel("📦", radius=9)
            gold_icon.setFixedSize(34, 34)
            themes.sset(gold_icon, "QLabel { font-size: 18px; border: 2px solid #E0B040; border-radius: 9px; }")
            title_row.addWidget(gold_icon)
            title_row.addWidget(title)
            title_row.addStretch(1)
            lay.addLayout(title_row)
        else:
            lay.addWidget(title)

        self.box = CaseBoxWidget()
        self.box.remaining = len(self.rewards)
        self.box.set_glow(self.rewards[0].rarity)
        self.box.opened.connect(self._on_box_opened)
        self.box.finished_all.connect(self._on_all_done)
        lay.addWidget(self.box, alignment=Qt.AlignmentFlag.AlignCenter)

        self.info_lbl = QLabel("")
        self.info_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themes.sset(self.info_lbl, "font-size: 13px; font-weight: bold; color: #FFE680;")
        self.info_lbl.setMinimumHeight(40)
        lay.addWidget(self.info_lbl)

        self.reward_lbl = QLabel("")
        self.reward_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.reward_lbl.setWordWrap(True)
        self.reward_lbl.setMinimumHeight(84)
        lay.addWidget(self.reward_lbl)

        self.log_lbl = QLabel("")
        self.log_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.log_lbl.setWordWrap(True)
        themes.sset(self.log_lbl, "font-size: 11px; color: #9999BB;")
        self.log_lbl.setMinimumHeight(80)  # до 7 наград в строке-логе
        lay.addWidget(self.log_lbl)

        row = QHBoxLayout()
        self.btn_next = QPushButton("")
        self.btn_next.clicked.connect(self._open_next)
        self.btn_next.hide()
        self.btn_close = QPushButton("Закрыть")
        self.btn_close.clicked.connect(self.close)
        row.addWidget(self.btn_next)
        row.addWidget(self.btn_close)
        lay.addLayout(row)

        self._update_info()
        self.setMinimumWidth(360)

    # --- Клик по окну тоже открывает ящик ---

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.box.trigger()
        super().mousePressEvent(event)

    def _update_info(self) -> None:
        left = len(self.rewards) - self.revealed
        if left <= 0:
            self.info_lbl.setText("Все награды получены! 🎉")
        elif self.box.phase == "shake":
            self.info_lbl.setText("Открываем...")
        else:
            bonus = ""
            if self.kind == CASE_GOLD:
                if self.revealed == 0:
                    bonus = f"📦 Золотой кейс: {len(self.rewards)} наград!\n"
            elif self.revealed == 0 and len(self.rewards) > CASE_REWARDS_PER_CASE:
                bonus = f"🎉 Бонус! В кейсе {len(self.rewards)} награды!\n" if len(self.rewards) < 5 else "🎉🎉 ДЖЕКПОТ! В кейсе 5 наград!\n"
            self.info_lbl.setText(f"{bonus}Нажми на ящик! Осталось наград: {left}")

    def mouseReleaseEvent(self, event) -> None:
        super().mouseReleaseEvent(event)
        self._update_info()

    # --- Раскрытие наград ---

    def _on_box_opened(self) -> None:
        if self.revealed >= len(self.rewards):
            return
        reward = self.rewards[self.revealed]
        text = grant_reward(self.pet, reward)
        self.revealed += 1
        self.box.reward_emoji = reward.emoji
        self.box.remaining = len(self.rewards) - self.revealed
        if self.revealed < len(self.rewards):
            self.box.set_glow(self.rewards[self.revealed].rarity)  # свечение следующей награды

        rarity = RARITIES[reward.rarity]
        themes.sset(self.reward_lbl, 
            f"font-size: 17px; font-weight: bold; color: {rarity.color2}; padding: 4px;"
        )
        self.reward_lbl.setText(f"{text}\n— {rarity.title} —")
        self.log_lbl.setText("   ".join(r.summary for r in self.rewards if r.granted))
        self._update_info()
        self._sync_pending()
        self.games.controller.save_state()

    def _next_kind(self) -> str | None:
        """Какой кейс предложить дальше: такой же, а если кончились — другой."""
        order = [self.kind, CASE_GOLD if self.kind == CASE_NORMAL else CASE_NORMAL]
        for kind in order:
            if (self.pet.gold_cases if kind == CASE_GOLD else self.pet.cases) > 0:
                return kind
        return None

    def _on_all_done(self) -> None:
        self._update_info()
        self._sync_pending()
        nxt = self._next_kind()
        if nxt is not None:
            if nxt == CASE_GOLD:
                self.btn_next.setText(f"📦 Открыть золотой ({self.pet.gold_cases})")
            else:
                self.btn_next.setText(f"📦 Открыть ещё ({self.pet.cases})")
            self.btn_next.show()
        self.btn_close.setText("Забрать и закрыть")

    def _open_next(self) -> None:
        games = self.games
        nxt = self._next_kind() or CASE_NORMAL
        self.close()
        QTimer.singleShot(0, lambda: games.open_case(nxt))  # новое окно — после того, как это закрылось

    def _sync_pending(self) -> None:
        """Пишет в сохранение ещё не выданные награды этого кейса (пусто — всё выдано)."""
        self.pet.pending_case = [r.to_dict() for r in self.rewards if not r.granted]

    def closeEvent(self, event) -> None:
        # Кейс уже списан: нераскрытые награды выдаются при закрытии (никакого «переролла» и никаких потерь).
        self.box._timer.stop()
        pending = [r for r in self.rewards if not r.granted]
        granted_now: list[CaseReward] = []
        for reward in pending:
            try:
                grant_reward(self.pet, reward)
                granted_now.append(reward)
            except Exception:  # награда не должна потеряться из-за сбоя одной из них
                errorlog.silent()
                reward.granted = False
        self._sync_pending()
        if granted_now and self.pet.on_toast:
            self.pet.on_toast("📦 Кейс закрыт досрочно — награды выданы:\n" + "\n".join(r.summary for r in granted_now))
        self.games.controller.save_state()
        super().closeEvent(event)


# --- Окно «Кейсы и квесты» ---

QUEST_BAR_STYLE = (
    "QProgressBar { border: 1px solid #999; border-radius: 4px; background: #FFFDF0; "
    "color: #1E1E1E; text-align: center; min-height: 16px; } "
    "QProgressBar::chunk { background-color: #F2A33A; border-radius: 3px; }"
)
QUEST_BAR_DONE_STYLE = QUEST_BAR_STYLE.replace("#F2A33A", "#5CB85C")


class CasesWindow(_PanelWindow):
    """Список из 3 ежедневных квестов, счётчик кейсов и кнопка «Открыть кейс»."""

    def __init__(self, games: "GameController") -> None:
        super().__init__("📦 Кейсы и квесты")
        self.games = games
        self.pet = games.pet

        lay = QVBoxLayout(self)
        self.cases_lbl = QLabel("")
        self.cases_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themes.sset(self.cases_lbl, "font-size: 14pt; font-weight: bold;")
        lay.addWidget(self.cases_lbl)

        head = QLabel("Ежедневные квесты")
        themes.sset(head, "font-weight: bold; font-size: 11pt;")
        lay.addWidget(head)

        self._quest_titles: dict[str, QLabel] = {}
        self._quest_bars: dict[str, QProgressBar] = {}
        self._quest_sig: tuple = ()
        self.quest_box = QVBoxLayout()  # строки квестов (набор меняется каждый день)
        lay.addLayout(self.quest_box)

        self.hint_lbl = QLabel("")
        self.hint_lbl.setWordWrap(True)
        themes.sset(self.hint_lbl, "color: #555555; font-size: 9pt;")
        lay.addWidget(self.hint_lbl)

        row = QHBoxLayout()
        self.btn_open = QPushButton("📦 Открыть кейс")
        self.btn_open.clicked.connect(lambda: self._on_open_clicked(CASE_NORMAL))
        self.btn_open_gold = QPushButton("📦 Золотой кейс")
        themes.sset(
            self.btn_open_gold,
            "QPushButton { color: #FFF1C2; border: 1px solid #E0B040; border-radius: 8px; padding: 5px 10px; "
            "background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #4B3300, stop:0.5 #8A6508, stop:1 #3A2700); } "
            "QPushButton:hover { border: 1px solid #FFD36B; } QPushButton:disabled { color: #A89A70; }",
        )
        self.btn_open_gold.clicked.connect(lambda: self._on_open_clicked(CASE_GOLD))
        btn_close = QPushButton("Закрыть")
        btn_close.clicked.connect(self.close)
        row.addWidget(self.btn_open)
        row.addWidget(self.btn_open_gold)
        row.addWidget(btn_close)
        lay.addLayout(row)
        shop_hint = QLabel("Кейсы продаются в магазине: обычный — 9 ЗМ, золотой — 19 ЗМ (4–6 наград, последние 1–2 прокачаны).")
        shop_hint.setWordWrap(True)
        themes.sset(shop_hint, "color: #555555; font-size: 8pt;")
        lay.addWidget(shop_hint)

        self.setMinimumWidth(360)
        self._timer = QTimer(self)
        self._timer.setInterval(1_000)  # подхватывает смену даты и прогресс, пока окно открыто
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self.refresh()

    def _on_open_clicked(self, kind: str = CASE_NORMAL) -> None:
        self.games.open_case(kind)
        self.refresh()

    def _rebuild_quests(self, rows: list[tuple[str, str, int, int]]) -> None:
        """Перерисовывает список квестов (при первом показе и когда после полуночи выпал новый набор)."""
        while self.quest_box.count():
            item = self.quest_box.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._quest_titles.clear()
        self._quest_bars.clear()
        for key, title, _done, target in rows:
            lbl = QLabel(title)
            lbl.setWordWrap(True)
            bar = QProgressBar()
            bar.setRange(0, target)
            bar.setFormat("%v / %m")
            themes.sset(bar, QUEST_BAR_STYLE)
            self.quest_box.addWidget(lbl)
            self.quest_box.addWidget(bar)
            self._quest_titles[key] = lbl
            self._quest_bars[key] = bar
        self._quest_sig = tuple((key, title, target) for key, title, _d, target in rows)

    def refresh(self) -> None:
        pet = self.pet
        self.cases_lbl.setText(f"📦 Кейсов: {pet.cases} шт.   📦 Золотых: {pet.gold_cases} шт.")
        rows = pet.quest_rows()
        if tuple((k, t, n) for k, t, _d, n in rows) != self._quest_sig:
            self._rebuild_quests(rows)
            self.adjustSize()
        for key, title, done, target in rows:
            bar = self._quest_bars.get(key)
            lbl = self._quest_titles.get(key)
            if bar is None or lbl is None:
                continue
            bar.setValue(done)
            finished = done >= target
            themes.sset(bar, QUEST_BAR_DONE_STYLE if finished else QUEST_BAR_STYLE)
            lbl.setText(("✅ " if finished else "") + title)
        if pet.quests_claimed:
            self.hint_lbl.setText(
                f"🎁 Награда за сегодня получена (+{QUEST_REWARD_CASES} Кейса). Новые квесты — после полуночи."
            )
        else:
            self.hint_lbl.setText(
                f"Выполни все 3 квеста за день — получишь +{QUEST_REWARD_CASES} Кейса (каждый с шансом 20% "
                "золотой). Квесты обновляются в полночь. Кейс также может выпасть в казино (5%)."
            )
        free = self.games.case_open_window is None
        self.btn_open.setEnabled(pet.cases > 0 and free)
        self.btn_open.setText(f"📦 Открыть кейс ({pet.cases})" if pet.cases > 0 else "📦 Открыть кейс")
        self.btn_open_gold.setEnabled(pet.gold_cases > 0 and free)
        self.btn_open_gold.setText(f"📦 Золотой кейс ({pet.gold_cases})" if pet.gold_cases > 0 else "📦 Золотой кейс")

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)
