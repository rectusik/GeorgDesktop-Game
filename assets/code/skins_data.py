"""Реестр скинов Георга: редкости, цены, способы получения. Без Qt — чистые данные.

Чтобы добавить новый скин, достаточно дописать SkinDef в SKINS (и положить текстуры в
assets/texture/skins/<skin_id>/). Число «X / N» в галерее считается от длины SKINS.

unlock:
  "default" — выдан сразу;
  "event"   — приходит в дату события (event=...) ИЛИ покупается в магазине;
  "shop"    — только покупка в магазине (для будущих не-ивентовых скинов).
"""

from __future__ import annotations

import datetime
import random
from dataclasses import dataclass


@dataclass(frozen=True)
class Rarity:
    key: str
    title: str
    price_zm: int | None  # None — не продаётся
    color: str  # основной цвет рамки
    color2: str  # второй цвет градиента


RARITIES: dict[str, Rarity] = {
    "common": Rarity("common", "Обычный", None, "#8A8A94", "#8A8A94"),
    "rare": Rarity("rare", "Редкий", 4, "#2F7BFF", "#7FD0FF"),
    "epic": Rarity("epic", "Эпический", 7, "#9B3DFF", "#E08CFF"),
    "mythic": Rarity("mythic", "Мифический", 13, "#E02B3A", "#FF8A6B"),
    "legendary": Rarity("legendary", "Легендарный", 28, "#FF8C1A", "#FFD36B"),
    # Ультра: очень светлый сиреневый; вместо белого блика — почти белая радуга (рисуется в skins.py).
    "ultra": Rarity("ultra", "Ультра", 46, "#E4D4F6", "#F3EBFB"),
}


@dataclass(frozen=True)
class SkinDef:
    skin_id: str  # он же имя папки в assets/texture/skins
    title: str
    emoji: str
    rarity: str  # ключ из RARITIES
    unlock: str = "shop"  # "default" | "event" | "shop"
    event: str | None = None  # "christmas" | "easter" | "birthday"

    @property
    def price_zm(self) -> int | None:
        if self.unlock == "default":
            return None
        return RARITIES[self.rarity].price_zm


DEFAULT_SKIN_ID = "skin_classic"

# Порядок редкостей от худшей к лучшей: common -> rare -> epic -> mythic -> legendary -> ultra.
RARITY_ORDER: tuple[str, ...] = tuple(RARITIES)

# Список ниже можно дописывать в любом порядке: SKINS сортируется по редкости (внутри одной редкости порядок сохраняется).
_SKINS_RAW: tuple[SkinDef, ...] = (
    SkinDef("skin_classic", "Классический", "🎨", "common", unlock="default"),
    SkinDef("skin_christmas", "Новогодний", "🎄", "epic", unlock="event", event="christmas"),
    SkinDef("skin_easter", "Пасха", "🐣", "epic", unlock="event", event="easter"),
    SkinDef("skin_birthday", "День Рождения", "🎂", "mythic", unlock="event", event="birthday"),
    SkinDef("skin_tangerine", "Мандариновый Георг", "🍊", "mythic", unlock="shop"),  # не ивентовый
    SkinDef("skin_anonymous", "Анонимус", "🎭", "epic", unlock="shop"),
    SkinDef("skin_nb", "Без чёлки", "🕶️", "rare", unlock="shop"),
    SkinDef("skin_gold", "Золотой Георг", "👑", "legendary", unlock="shop"),
    SkinDef("skin_cyborg", "Георг-киборг", "🤖", "legendary", unlock="shop"),
)

# Порядок = порядок в галерее и в магазине: от худших скинов к лучшим (sorted стабилен).
SKINS: tuple[SkinDef, ...] = tuple(sorted(_SKINS_RAW, key=lambda s: RARITY_ORDER.index(s.rarity)))

SKINS_BY_ID: dict[str, SkinDef] = {s.skin_id: s for s in SKINS}

# Старые имена папок (сохранения и мультиплеер старых версий) -> новые.
LEGACY_SKIN_IDS: dict[str, str] = {
    "Classic": "skin_classic",
    "NY": "skin_christmas",
    "ES": "skin_easter",
    "BD": "skin_birthday",
}

# Окна выдачи ивентовых скинов.
EASTER_WINDOW_DAYS = 3  # Пасха и два следующих дня (и православная, и католическая)
BIRTHDAY_MONTH_DAY = (5, 29)
CHRISTMAS_START_MD = (12, 24)  # с 24 декабря ...
CHRISTMAS_END_MD = (1, 1)  # ... по 1 января включительно


def normalize_skin_id(value: object) -> str:
    """Любое имя (в т.ч. старое) -> актуальный id скина; мусор -> классический."""
    text = str(value)
    text = LEGACY_SKIN_IDS.get(text, text)
    return text if text in SKINS_BY_ID else DEFAULT_SKIN_ID


def obtain_hint(skin: SkinDef) -> str:
    """Реплика, когда игрок жмёт на неполученный скин."""
    if skin.unlock == "event":
        return "Купи в магазине или дождись получения."
    return "Купи в магазине"


def _easter_dates(year: int) -> list[datetime.date]:
    from pet import get_catholic_easter_md, get_orthodox_easter_md  # локально: без цикла импортов

    dates: list[datetime.date] = []
    for md in (get_orthodox_easter_md(year), get_catholic_easter_md(year)):
        dates.append(datetime.date(year, int(md[:2]), int(md[2:])))
    return dates


def event_active(event: str | None, today: datetime.date | None = None) -> bool:
    """Идёт ли сейчас окно выдачи события."""
    today = today or datetime.date.today()
    md = (today.month, today.day)
    if event == "birthday":
        return md == BIRTHDAY_MONTH_DAY
    if event == "christmas":
        return md >= CHRISTMAS_START_MD or md <= CHRISTMAS_END_MD
    if event == "easter":
        for start in _easter_dates(today.year):
            if 0 <= (today - start).days < EASTER_WINDOW_DAYS:
                return True
        return False
    return False


# --- Скины как приз казино ---
CASINO_SKIN_BASE_CHANCE = 0.023  # 2,3% при полном пуле; падает по мере получения скинов
# Веса редкости при выпадении скина (в процентах). Редкости без доступных скинов пропускаются.
CASINO_SKIN_RARITY_WEIGHTS: dict[str, int] = {
    "rare": 65,
    "epic": 15,
    "mythic": 10,
    "legendary": 7,
    "ultra": 3,
}


def casino_drop_pool() -> tuple[SkinDef, ...]:
    """Скины, которые вообще могут выпасть в казино: только купляемые (unlock == "shop")."""
    return tuple(s for s in SKINS if s.unlock == "shop")


def casino_skin_chance(owned: set[str] | frozenset[str]) -> float:
    """Шанс скина-приза: 2,3% x (ещё не полученные скины дроп-пула / весь дроп-пул)."""
    pool = casino_drop_pool()
    if not pool:
        return 0.0
    missing = sum(1 for s in pool if s.skin_id not in owned)
    return CASINO_SKIN_BASE_CHANCE * missing / len(pool)


def pick_casino_skin(owned: set[str] | frozenset[str], rng: random.Random | None = None) -> SkinDef | None:
    """Бросает кубик «выпал ли скин» и, если да, выбирает неполученный скин по весам редкости.

    None — скин не выпал (или дроп-пул пуст): остальные призы казино работают как обычно.
    """
    rng = rng or random
    if rng.random() >= casino_skin_chance(owned):
        return None
    candidates = [s for s in casino_drop_pool() if s.skin_id not in owned]
    by_rarity: dict[str, list[SkinDef]] = {}
    for skin in candidates:
        if skin.rarity in CASINO_SKIN_RARITY_WEIGHTS:
            by_rarity.setdefault(skin.rarity, []).append(skin)
    if not by_rarity:
        return None
    rarities = list(by_rarity)
    weights = [CASINO_SKIN_RARITY_WEIGHTS[r] for r in rarities]  # пересчёт на оставшиеся редкости
    rarity = rng.choices(rarities, weights=weights, k=1)[0]
    return rng.choice(by_rarity[rarity])
