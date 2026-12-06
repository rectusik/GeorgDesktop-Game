"""Состояния Георга, загрузка спрайтов с хромакеем #00FF00 (с глобальным кэшем),
анимации, движение, сон, переедание, формулы XP/уровней, серия заходов и спины казино.
"""

from __future__ import annotations

import errorlog

import datetime
import math
import random
import time
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QObject, Qt, QTimer
from PyQt6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPixmap

from skins_data import (
    DEFAULT_SKIN_ID,
    SKINS,
    SKINS_BY_ID,
    event_active,
    normalize_skin_id,
)

SCALE_MIN_LEVEL: dict[str, int] = {
    "green": 1,
    "blue": 10,
    "orange": 20,
    "teal": 30,
    "red": 40,
    "grad50": 50,
    "grad60": 60,
    "grad70": 70,
    "grad80": 80,
    "grad90": 90,
    "rainbow": 100,
    "grad120": 120,
    "grad130": 130,
    "grad140": 140,
    "grad150": 150,
    "grad160": 160,
    "grad170": 170,
    "grad180": 180,
    "mythic200": 200,
}

STREAK_FREEZE_CAP = 99  # сколько заморозок серии можно хранить

SPRITE_MIN_SIZE = 16
SPRITE_MAX_SIZE = 512  # верхний лимит кэша (спрайты друзей из мультиплеера)

PET_MIN_SIZE = 64  # допустимый размер нашего питомца
PET_MAX_SIZE = 256
DEFAULT_PET_SIZE = 128
PET_SIZE_STEP = 16

# Все файлы спрайтов одного скина (15 штук)
SKIN_FRAME_FILES: tuple[str, ...] = (
    "georg_idle1.png",
    "georg_idle2.png",
    "georg_idle3.png",
    "georg_sleep1.png",
    "georg_sleep2.png",
    "georg_sleep3.png",
    "georg_eat.png",
    "georg_bye.png",
    "dizzinnes.png",
    "gtss.png",
    "georg_secret_1.png",
    "georg_secret_2.png",
    "georg_secret_3.png",
    "georg_secret_4.png",
    "georg_secret_5.png",
)

# Глобальный кэш: (skin_name, frame_name, size, dpr) -> готовый QPixmap.
_SPRITE_CACHE: dict[tuple[str, str, int, float], QPixmap] = {}


# Пассивный опыт за каждую минуту: базовый + бонус за каждого друга в мультиплеере.
PASSIVE_XP_ALONE = 1
PASSIVE_XP_PER_FRIEND = 1
PASSIVE_XP_MAX_FRIENDS = 4  # в лобби до 5 игроков: ты + 4 друга -> максимум +4 бонуса

# Уровни: максимум 200. С 100 уровня опыт больше не повышает уровень сам: он копится, а в окне статистики
# кнопка «Конвертировать опыт» меняет его либо на следующий уровень, либо на Золотые мандарины.
MAX_LEVEL = 200
LEGEND_LEVEL = 100
LEGEND_XP_PER_GM = 500  # 500 накопленного опыта = 1 ЗМ

# Авто-конвертация опыта (с 100 уровня), ключ "AutoConvert" в save.json.
AUTO_CONVERT_OFF = "off"  # ручное (по умолчанию): опыт копится, конвертируешь сам
AUTO_CONVERT_LEVEL = "level"  # опыта хватило на следующий уровень (до 200-го) -> уровень повышается сам
AUTO_CONVERT_GM = "gm"  # каждые 500 XP сами меняются на 1 ЗМ
AUTO_CONVERT_MODES = (AUTO_CONVERT_OFF, AUTO_CONVERT_LEVEL, AUTO_CONVERT_GM)

# Моргание: случайный интервал, общая длительность одного моргания, серия «3 раза».
BLINK_INTERVAL_MIN_MS = 5_000
BLINK_INTERVAL_MAX_MS = 10_000
BLINK_TOTAL_MS = 200  # все кадры одного моргания вместе
BLINK_GAP_MS = 120  # пауза между морганиями в серии
BLINK_TRIPLE_CHANCE = 0.12  # шанс, что моргание повторится три раза подряд
BLINK_RETRY_MS = 400  # через сколько повторить попытку, если сейчас не обычный кадр
BLINK_MAX_RETRIES = 25


def _int_or_zero(value: object) -> int:
    try:
        return max(0, int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


# ПВП-рейтинг: старт, награда за победу (+бонус серии), штраф за поражение, шаг «тысячи» для ЗМ.
PVP_RATING_START = 500
PVP_WIN_BASE = 100
PVP_WIN_STREAK_BONUS = 20  # за каждую победу подряд сверх первой
PVP_LOSS_PENALTY = 50
PVP_THOUSAND = 1000


# Настроение: удивление от долгой непрерывной сессии (радости больше нет).
# «Непрерывная сессия»: Георг запущен, а перерыв без взаимодействия с ним больше
# MOOD_BREAK_S сбрасывает счёт. Фаза 1 — с 30:00, дальше раз в час (фазы 2-7 — на 1ч ... 6ч).
MOOD_BREAK_S = 600.0
SURPRISE_FIRST_S = 1_800.0
SURPRISE_STEP_S = 3_600.0
SURPRISE_MAX_PHASE = 7
SURPRISE_BADGE_S = 9.0  # сколько секунд светится значок «❗» после входа в фазу
SURPRISE_WAIT_S = 90.0  # сколько ждём, пока Георг проснётся/договорит, чтобы удивиться вслух

# Фразы удивления по фазам (время НЕ называем; чем выше фаза, тем сильнее реакция).
SURPRISE_LINES: dict[int, tuple[str, ...]] = {
    1: ("Ого, ты всё ещё со мной? Здорово! 😮", "О, а мы тут уже засиделись... Мне нравится! 😊"),
    2: ("Ого-го! Ты вообще собираешься вставать? 😲", "Ничего себе, ты снова со мной! Вот это упорство! 😯"),
    3: ("Подожди... ты правда всё ещё здесь?! Это уже серьёзно! 😳", "Эй, {name}, ты точно не прирос к стулу? 😳"),
    4: ("Я в шоке! Ты что, живёшь за этим компьютером?! 🤯", "Не может быть! Ты всё ещё тут?! Я потрясён! 🤯"),
    5: ("АААА! Это же рекорд какой-то! {name}, тебе точно не пора отдохнуть?! 😱", "Я не могу поверить! Ты ещё здесь?! Размяться бы тебе! 😱"),
    6: ("Я НЕ ВЕРЮ СВОИМ ГЛАЗАМ!!! Ты вообще человек?! 🙀", "ЭТО БЕЗУМИЕ!!! {name}, встань, попей воды, прошу! 🙀"),
    7: ("ЭТО НЕВОЗМОЖНО!!! Ты легенда, {name}!!! Но пожалей себя — отдохни!!! 😵", "ВСЁ, Я В ОТПАДЕ!!! Ты — абсолютный рекордсмен!!! Пожалуйста, отдохни!!! 🤯🤯"),
}


def surprise_phase_for(elapsed_s: float) -> int:
    """Фаза удивления по длине непрерывной сессии (0 — ещё не удивляется)."""
    if elapsed_s < SURPRISE_FIRST_S:
        return 0
    if elapsed_s < SURPRISE_STEP_S:
        return 1
    return min(SURPRISE_MAX_PHASE, 1 + int(elapsed_s // SURPRISE_STEP_S))


# Ежедневные квесты: каждый день случайный набор из 3 квестов (сохраняется в save.json, QuestsList).
# Мультиплеерных квестов нет. Все три выполнены -> +QUEST_REWARD_CASES кейса (один раз в день).
QUEST_REWARD_CASES = 3
QUEST_GOLD_CASE_CHANCE = 0.20  # каждый кейс за квесты дня с таким шансом золотой (например: 2 обычных + 1 золотой)
# Одиночные игры, на которые может выпасть квест «N раз именно в эту игру».
QUEST_SOLO_GAMES: dict[str, str] = {
    "fruit": "«Фрукты»",
    "words": "«Слова»",
    "catch": "«Поймай курсор»",
    "hunt": "«Охота на Георга»",
    "rps": "«Камень, ножницы, бумага»",
}
# Какие события засчитывает каждый вид квеста.
QUEST_ACCEPTS: dict[str, frozenset[str]] = {
    "feed": frozenset({"feed"}),  # покормить мандарином
    "play_any": frozenset({"play"}),  # любые игры (в т.ч. мультиплеерные, если уж сыграл)
    "play_one": frozenset({"play"}),  # только одна конкретная игра (поле game)
    "fact": frozenset({"fact"}),  # попросить факт
    "talk": frozenset({"mood", "fact", "talk"}),  # общение, вопрос настроения, факт или чат
    "sleep": frozenset({"sleep"}),  # поспать (события раз в минуту сна)
}
# Сложность квеста по шкале 0–100. Старые квесты (2.1.1) были примерно на 35. Теперь каждый день: лёгкий, средний, сложный.
QUEST_DIFF_EASY = 25
QUEST_DIFF_MEDIUM = 40  # чуть сложнее, чем было в 2.1.1
QUEST_DIFF_HARD = (80, 100)  # сложный: случайно от 80 до 100
QUEST_DIFF_LEGACY = 35  # квесты из старого сохранения без поля diff
# Сколько «баллов сложности» стоит одно действие. Цель квеста = сложность / баллы (округлённо, минимум 1).
# Подобрано так, чтобы средние цели 2.1.1 (кормить 3-4 раза, игры 3, факты 3, сон 6-7 минут) давали около 35.
QUEST_POINTS_PER_UNIT: dict[str, float] = {
    "feed": 10.0,
    "play_any": 12.0,
    "play_one": 14.0,
    "fact": 12.0,
    "talk": 14.0,
    "sleep": 5.5,  # за минуту сна
}


def quest_target_for(kind: str, difficulty: int) -> int:
    """Цель квеста (сколько раз / минут) под заданную сложность 0–100."""
    return max(1, int(difficulty / QUEST_POINTS_PER_UNIT[kind] + 0.5))


def quest_difficulty_tag(diff: int) -> str:
    emoji = "🟢" if diff <= 30 else "🟡" if diff <= 60 else "🔴"
    return f"{emoji} сложность {diff}/100"


def _count_word(n: int, one: str, few: str, many: str) -> str:
    if 11 <= n % 100 <= 14:
        return many
    last = n % 10
    return one if last == 1 else few if 2 <= last <= 4 else many


def quest_title(quest: dict) -> str:
    """Читаемое название квеста без приписки сложности."""
    return _quest_base_title(quest)
    # base = _quest_base_title(quest)
    # diff = int(quest.get("diff", QUEST_DIFF_LEGACY) or QUEST_DIFF_LEGACY)
    # return f"{base} ({quest_difficulty_tag(diff)})"



def _quest_base_title(quest: dict) -> str:
    kind, n, game = quest["kind"], int(quest["target"]), str(quest.get("game", ""))
    times = f"{n} {_count_word(n, 'раз', 'раза', 'раз')}"
    if kind == "feed":
        return f"🍊 Покормить Георга мандарином {times}"
    if kind == "play_any":
        return f"🎮 Сыграть в любые мини-игры {times}"
    if kind == "play_one":
        return f"🎯 Сыграть в {QUEST_SOLO_GAMES.get(game, game)} {times}"
    if kind == "fact":
        return f"📚 Попросить факт {times}"
    if kind == "talk":
        return f"💬 Ответить на вопрос настроения или попросить факт {times}"
    if kind == "sleep":
        return f"😴 Дать Георгу поспать {n} {_count_word(n, 'минуту', 'минуты', 'минут')}"
    return kind


def roll_daily_quests(rng: random.Random | None = None) -> list[dict]:
    """3 квеста из разных групп (еда / игры / общение / сон): лёгкий (25), средний (40) и сложный (80-100)."""
    rng = rng or random
    groups = rng.sample(["feed", "play", "talk", "sleep"], 3)
    diffs = [QUEST_DIFF_EASY, QUEST_DIFF_MEDIUM, rng.randint(*QUEST_DIFF_HARD)]
    rng.shuffle(diffs)  # какая группа получит какую сложность — случайно
    quests: list[dict] = []
    for group, diff in zip(groups, diffs):
        if group == "feed":
            kind, game = "feed", ""
        elif group == "play":
            if rng.random() < 0.5:  # «любая игра» или «одна конкретная несколько раз»
                kind, game = "play_any", ""
            else:
                kind, game = "play_one", rng.choice(list(QUEST_SOLO_GAMES))
        elif group == "talk":
            kind, game = ("fact" if rng.random() < 0.6 else "talk"), ""  # только факты или «настроение/факт»
        else:
            kind, game = "sleep", ""
        quests.append({"kind": kind, "game": game, "target": quest_target_for(kind, diff), "progress": 0, "diff": diff})
    quests.sort(key=lambda q: q["diff"])  # в окне: от лёгкого к сложному
    return quests


def _load_quests(raw: object) -> list[dict] | None:
    """Квесты из save.json; мусор / старый формат -> None (тогда выпадут новые)."""
    if not isinstance(raw, list) or len(raw) != 3:
        return None
    result: list[dict] = []
    for item in raw:
        if not isinstance(item, dict) or item.get("kind") not in QUEST_ACCEPTS:
            return None
        target = _int_or_zero(item.get("target", 0))
        game = str(item.get("game", "") or "")
        if target <= 0 or (item["kind"] == "play_one" and game not in QUEST_SOLO_GAMES):
            return None
        result.append(
            {
                "kind": str(item["kind"]),
                "game": game,
                "target": target,
                "progress": max(0, min(target, _int_or_zero(item.get("progress", 0)))),
                "diff": max(0, min(100, _int_or_zero(item.get("diff", QUEST_DIFF_LEGACY)) or QUEST_DIFF_LEGACY)),
            }
        )
    return result


# Множители роста требуемого опыта: уровни 1-30 / 31-49 / 50+.
XP_GROWTH_EARLY = 1.13
XP_GROWTH_MID = 1.055
XP_GROWTH_LATE = 1.015  # уровни 50-99 (не менялись)
XP_GROWTH_LEGEND = 1.00973  # уровни 100-199: к 200-му уровню нужно ~3000 опыта (на 100-м ~1140)


def calc_next_xp(lvl: int) -> int:
    """Формула XP до следующего уровня. Результат всегда целое число (округляем)."""
    xp = 5.0
    for idx in range(1, max(1, lvl)):
        if idx <= 30:
            xp *= XP_GROWTH_EARLY
        elif idx <= 49:
            xp *= XP_GROWTH_MID
        elif idx < LEGEND_LEVEL:
            xp *= XP_GROWTH_LATE
        else:
            xp *= XP_GROWTH_LEGEND
    return max(1, int(round(xp)))


def get_orthodox_easter_md(year: int) -> str:
    """Православная Пасха (юлианский календарь + динамический сдвиг в григорианский)."""
    a = year % 19
    b = year % 4
    c = year % 7
    d = (15 + 19 * a) % 30
    e = (6 + 2 * b + 4 * c + 6 * d) % 7
    jul_day = 22 + d + e
    jul_greg_shift = (year // 100) - (year // 400) - 2
    greg_day = jul_day + jul_greg_shift
    greg_mon = 3
    if greg_day > 31:
        greg_day -= 31
        greg_mon = 4
        if greg_day > 30:
            greg_day -= 30
            greg_mon = 5
    return f"{greg_mon:02d}{greg_day:02d}"


def get_catholic_easter_md(year: int) -> str:
    """Католическая Пасха (григорианский алгоритм Meeus/Jones/Butcher)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return f"{month:02d}{day:02d}"


def clamp_pet_size(value: object) -> int:
    """Зажимает размер питомца в [PET_MIN_SIZE, PET_MAX_SIZE]; мусор -> 128."""
    try:
        size = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_PET_SIZE
    return max(PET_MIN_SIZE, min(PET_MAX_SIZE, size))


def normalize_dpr(dpr: float) -> float:
    """devicePixelRatio в разумных пределах, округлённый до 2 знаков (для ключа кэша)."""
    try:
        value = float(dpr)
    except (TypeError, ValueError):
        return 1.0
    return round(max(1.0, min(4.0, value)), 2)


def load_sprite_pixmap(path: Path, size: int, dpr: float = 1.0) -> QPixmap:
    """Загружает PNG с альфа-каналом и масштабирует до физического размера size*dpr.

    Результат несёт devicePixelRatio, поэтому на экране занимает ровно size логических пикселей.
    """
    dpr = normalize_dpr(dpr)
    phys = max(1, round(size * dpr))

    if path.exists():
        image = QImage(str(path))
        if not image.isNull():
            image = image.scaled(
                phys,
                phys,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            pix = QPixmap.fromImage(image)
            pix.setDevicePixelRatio(dpr)
            return pix

    # Фоллбек, если текстура ещё не положена в папку скина
    fallback = QPixmap(phys, phys)
    fallback.setDevicePixelRatio(dpr)
    fallback.fill(QColor(0, 0, 0, 0))
    painter = QPainter(fallback)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor(255, 140, 0, 230))
    painter.setPen(QColor(180, 70, 0, 255))
    painter.drawEllipse(8, 8, max(1, size - 16), max(1, size - 16))
    painter.setPen(QColor(255, 255, 255, 255))
    painter.drawText(fallback.rect(), Qt.AlignmentFlag.AlignCenter, "🍊")
    painter.end()
    return fallback


def get_cached_sprite(
    skins_dir: Path, skin_name: str, frame_name: str, size: int, dpr: float = 1.0
) -> QPixmap:
    """Возвращает спрайт из глобального кэша; PNG грузится и масштабируется один раз на ключ."""
    size = max(SPRITE_MIN_SIZE, min(SPRITE_MAX_SIZE, int(size)))
    dpr = normalize_dpr(dpr)
    key = (skin_name, frame_name, size, dpr)
    pix = _SPRITE_CACHE.get(key)
    if pix is None:
        pix = load_sprite_pixmap(skins_dir / skin_name / frame_name, size, dpr)
        _SPRITE_CACHE[key] = pix
    return pix


def prune_sprite_cache(size: int, dpr: float) -> None:
    """Удаляет из кэша спрайты всех размеров/DPR, кроме актуальных (против утечек памяти)."""
    keep_size = max(SPRITE_MIN_SIZE, min(SPRITE_MAX_SIZE, int(size)))
    keep_dpr = normalize_dpr(dpr)
    for key in [k for k in _SPRITE_CACHE if k[2] != keep_size or k[3] != keep_dpr]:
        del _SPRITE_CACHE[key]


def clear_sprite_cache() -> None:
    _SPRITE_CACHE.clear()


class GeorgPetState(QObject):
    """Хранит состояние Георга, спрайты, анимации, логику сна, XP и казино."""

    LEGEND_XP_PER_GM = LEGEND_XP_PER_GM  # доступно как pet.LEGEND_XP_PER_GM (для окна статистики)
    AUTO_CONVERT_OFF = AUTO_CONVERT_OFF  # режимы авто-конвертации (для окна конвертации)
    AUTO_CONVERT_LEVEL = AUTO_CONVERT_LEVEL
    AUTO_CONVERT_GM = AUTO_CONVERT_GM

    def __init__(
        self,
        root_dir: Path,
        assets_dir: Path,
        skins_dir: Path,
        text_dir: Path,
        screenshots_dir: Path,
        save_data: dict[str, object],
        save_callback: Callable[[], None],
    ) -> None:
        super().__init__()
        self.root_dir = root_dir
        self.assets_dir = assets_dir
        self.skins_dir = skins_dir
        self.text_dir = text_dir
        self.screenshots_dir = screenshots_dir
        self.save_data = save_data
        self.save_callback = save_callback

        # Прогресс и профиль
        self.user_name: str = str(save_data.get("Name", "друг") or "друг")
        self.user_bio: str = str(save_data.get("UserBio", "") or "")[:80]
        # Лимит уровней строгий: 1..MAX_LEVEL (даже если в сохранении лежит больше).
        self.user_lvl: int = max(1, min(MAX_LEVEL, int(save_data.get("Level", 1) or 1)))
        self.user_xp: int = max(0, int(save_data.get("XP", 0) or 0))
        try:
            self.golden_tangerines: int = max(0, int(save_data.get("GoldenTangerines", 0) or 0))
        except (TypeError, ValueError):
            self.golden_tangerines = 0
        self.current_size: int = clamp_pet_size(save_data.get("Size", DEFAULT_PET_SIZE))
        try:
            close_duration = float(save_data.get("CloseDuration", 1.5))
        except (TypeError, ValueError):
            close_duration = 1.5
        self.close_duration_sec: float = (
            round(close_duration * 2) / 2 if 0.0 <= close_duration <= 3.0 else 1.5
        )
        self.dpr: float = 1.0  # devicePixelRatio монитора, на котором стоит Георг
        self.next_lvl_xp: int = calc_next_xp(self.user_lvl)
        self.xp_discount: int = 3 if self.user_name.lower() == "georg2026" else 0
        self.egg_16_given: bool = bool(save_data.get("Egg16", False))
        auto_mode = str(save_data.get("AutoConvert", AUTO_CONVERT_OFF) or AUTO_CONVERT_OFF)
        self.auto_convert: str = auto_mode if auto_mode in AUTO_CONVERT_MODES else AUTO_CONVERT_OFF

        # Серия и бустеры
        self.last_login_date: str = str(save_data.get("LastLogin", "0"))
        self.login_streak: int = int(save_data.get("Streak", 0) or 0)
        self.shop_view: str = str(save_data.get("ShopView", "gallery") or "gallery")  # gallery | classic | list
        self.streak_freezes: int = max(0, min(STREAK_FREEZE_CAP, _int_or_zero(save_data.get("StreakFreezes", 0))))
        self.xp_multiplier: int = 1
        self.booster_timer = QTimer(self)
        self.booster_timer.setSingleShot(True)
        self.booster_timer.timeout.connect(self._expire_booster)
        # Бустер переживает перезапуск: оставшееся время сохраняется и продолжается с того же места.
        try:
            saved_mult = int(save_data.get("BoosterMult", 1))
            saved_left = int(save_data.get("BoosterLeftSec", 0))
        except (TypeError, ValueError):
            saved_mult, saved_left = 1, 0
        if saved_mult > 1 and saved_left > 0:
            self.xp_multiplier = saved_mult
            self.booster_timer.start(saved_left * 1000)
        # Запас бустеров: пока работает сильный, слабые ждут своей очереди и время не теряют.
        self.booster_pool: dict[int, int] = {}
        raw_pool = save_data.get("BoosterPool")
        if isinstance(raw_pool, dict):
            for key, secs in raw_pool.items():
                try:
                    m, sc = int(key), int(secs)
                except (TypeError, ValueError):
                    continue
                if m > 1 and sc > 0:
                    self.booster_pool[m] = self.booster_pool.get(m, 0) + sc
        if self.booster_pool and not self.booster_timer.isActive():  # запас остался, а активного нет
            top = max(self.booster_pool)
            self.xp_multiplier = top
            self.booster_timer.start(self.booster_pool.pop(top) * 1000)

        # Шкала прогресса и радуга
        self.active_scale: str = str(save_data.get("Scale", "auto") or "auto")
        self.rainbow_hue: int = 0
        # Старый флаг «Радуга вкл» убран: у тех, у кого она была включена на 100+ уровне, радуга становится выбранной шкалой.
        if save_data.pop("RainbowOn", False) and self.user_lvl >= LEGEND_LEVEL and self.active_scale == "auto":
            self.active_scale = "rainbow"
        if self.active_scale != "auto" and self.active_scale in SCALE_MIN_LEVEL:
            if self.user_lvl < SCALE_MIN_LEVEL[self.active_scale]:
                self.active_scale = "auto"

        # Настройки
        # Автосохранение теперь всегда включено: раз в N минут (по умолчанию 2); 0 = не сохранять.
        try:
            minutes = int(save_data.get("AutoSaveMin", 2))
        except (TypeError, ValueError):
            minutes = 2
        self.auto_save_minutes: int = minutes if 0 <= minutes <= 29 else 2
        self.voice_enabled: bool = bool(save_data.get("Voice", False))
        self.muted: bool = bool(save_data.get("Muted", False))  # «Замутить»: Георг молчит сам по себе
        self.ignored_questions: int = 0  # вопросы подряд без ответа (сбрасывается ответом)
        self.last_mp_host: str = str(save_data.get("LastMPHost", "127.0.0.1"))
        self.last_mp_port: int = int(save_data.get("LastMPPort", 50555) or 50555)

        # Скины и спрайты
        # Классический выдан сразу; остальные — по датам или покупкой (хранятся в сохранении).
        self.owned_skins: set[str] = {DEFAULT_SKIN_ID}
        raw_owned = save_data.get("OwnedSkins", [])
        if isinstance(raw_owned, list):
            for raw in raw_owned:
                skin_id = normalize_skin_id(raw)
                if skin_id in SKINS_BY_ID:
                    self.owned_skins.add(skin_id)
        self.saved_skin: str = normalize_skin_id(save_data.get("Skin", DEFAULT_SKIN_ID))
        if self.saved_skin not in self.owned_skins:
            self.saved_skin = DEFAULT_SKIN_ID
        self.skin_name: str = DEFAULT_SKIN_ID
        self.skin_dir: Path = self.skins_dir / DEFAULT_SKIN_ID
        self.on_skins_changed: Callable[[], None] | None = None  # обновить окно галереи
        self.friend_count_provider: Callable[[], int] | None = None  # число друзей онлайн
        self.idle_frame: QPixmap = QPixmap()
        self.sleep_frames: list[QPixmap] = []
        self.blink_frames: list[QPixmap] = []
        self.eat_frame: QPixmap = QPixmap()
        self.bye_frame: QPixmap = QPixmap()
        self.dizz_frame: QPixmap = QPixmap()
        self.gtss_frame: QPixmap = QPixmap()
        self.secret_frames: list[QPixmap] = []
        self._frames_by_name: dict[str, QPixmap] = {}
        self._sprites_loaded: bool = False
        self._name_by_key: dict[int, str] = {}
        self.shown_frame_key: int = 0  # cacheKey() кадра, который сейчас показан в UI
        self._preview_key: int | None = None
        self._preview_dirty: bool = False

        # Состояния поведения и приоритеты анимаций
        self.is_blinking: bool = False
        self.is_leaving: bool = False  # «пока-пока»: приложение закрывается, моргать нельзя
        self._blinks_left: int = 0
        self._blink_retries: int = 0
        self._blink_retry_pending: bool = False
        self.is_speaking: bool = False
        self.is_dragging: bool = False
        self.is_standing: bool = False
        self.sleeping: bool = False
        self.sleep_forced: bool = False
        self.sleep_index: int = 0
        self.blink_index: int = 0
        self.secret_index: int = 0
        self.active_anim: str | None = None
        self._anim_done_cb: Callable[[], None] | None = None

        self.mandarin_count: int = 0
        self.is_digesting: bool = False
        self.mandarin_bonus_active: bool = False
        self.eating_now: bool = False  # идёт анимация поедания мандарина
        self.mp_eating: bool = False  # Георг сейчас ест мандарин (друзья видят это в мультиплеере)
        self.fed_by: str | None = None  # ник друга, который кормит нас прямо сейчас

        # Размер до охоты на Георга: во время игры Георг стандартного размера, потом возвращаем.
        self.size_before_game: int | None = None

        self.last_interaction: float = time.monotonic()
        # Настроение: last_interaction обновляется и автономной ходьбой Георга, поэтому «живое»
        # взаимодействие пользователя отслеживаем отдельно (note_user_activity).
        _now = time.monotonic()
        self.last_user_activity: float = _now
        self.session_start: float = _now
        self.surprise_phase: int = 0  # высшая фаза, в которую Георг уже вошёл в этой сессии
        self.surprise_visual_phase: int = 0  # что сейчас рисует значок «❗» (0 — не рисует)
        self._surprise_badge_until: float = 0.0
        self._surprise_pending: dict[str, float] | None = None
        self.is_playing_cb: Callable[[], bool] | None = None  # «идёт ли игра» (ставит контроллер)
        self.on_surprise_visual: Callable[[int], None] | None = None  # значок «❗» (ставит ui)
        self.target_x: int | None = None
        self.target_y: int | None = None
        self.target_paused: bool = False

        # Мультиплеер статусы
        self.mp_status: str = ""
        self.mp_speech_bubble: str = ""

        # Казино
        self.casino_date: str = str(save_data.get("CasinoDate", "0"))
        self.casino_spins_left: int = int(save_data.get("CasinoSpins", 0) or 0)
        self.casino_bonus_9: bool = bool(save_data.get("CasinoBonus9", False))
        self.casino_bonus_15: bool = bool(save_data.get("CasinoBonus15", False))
        self.casino_bonus_20: bool = bool(save_data.get("CasinoBonus20", False))

        # Кейсы, ежедневные квесты и звук
        self.cases: int = _int_or_zero(save_data.get("Cases", 0))
        self.gold_cases: int = _int_or_zero(save_data.get("GoldCases", 0))
        self.case_pity: int = _int_or_zero(save_data.get("CasePity", 0))  # обычных кейсов подряд без эпика и выше
        self.gold_pity: int = _int_or_zero(save_data.get("GoldPity", 0))  # золотых кейсов подряд без «имбы»
        raw_pending = save_data.get("PendingCase")  # кейс, который открывали, но не открыли до конца (выход / вылет)
        self.pending_case: list[dict] = (
            [dict(r) for r in raw_pending if isinstance(r, dict)] if isinstance(raw_pending, list) else []
        )
        self.pvp_move: bool = False  # идёт ПВП: Георг ходит (медленно), чтобы по нему надо было целиться
        self.quests_date: str = str(save_data.get("QuestsDate", "0") or "0")
        self.quests: list[dict] = _load_quests(save_data.get("QuestsList")) or []
        if not self.quests:
            self.quests_date = "0"  # нет сохранённых квестов (первый запуск / старый save) — выпадут новые
        self.quests_claimed: bool = bool(save_data.get("QuestsClaimed", False))  # кейсы за сегодня уже выданы
        self.sound_enabled: bool = bool(save_data.get("SoundEnabled", True))
        self.always_on_top: bool = bool(save_data.get("AlwaysOnTop", True))
        self._last_feel_tick: float = time.monotonic()
        self._sleep_quest_s: float = 0.0  # накопленные секунды сна до полной минуты
        self.quests_check_day(save=False)  # save_callback ещё нельзя звать: контроллер не дособран

        # История с Георгом (для окна статистики) и подарки друзьям
        first_run = str(save_data.get("FirstRun", "") or "")
        self.first_run_date: str = first_run or datetime.date.today().strftime("%Y%m%d")
        self.total_minutes: int = _int_or_zero(save_data.get("TotalMinutes", 0))
        self.stat_casino_spins: int = _int_or_zero(save_data.get("CasinoSpinsTotal", 0))
        self.stat_casino_gm: int = _int_or_zero(save_data.get("CasinoGMWon", 0))
        self.stat_shop_spent: int = _int_or_zero(save_data.get("ShopSpentGM", 0))
        self.stat_gifts_sent: int = _int_or_zero(save_data.get("GiftsSent", 0))
        self.stat_gifts_received: int = _int_or_zero(save_data.get("GiftsReceived", 0))
        # ПВП-рейтинг: сам рейтинг, серия побед и высшая достигнутая тысяча (она же «пол» рейтинга)
        try:
            self.pvp_rating: int = max(0, int(save_data.get("PvpRating", PVP_RATING_START)))
        except (TypeError, ValueError):
            self.pvp_rating = PVP_RATING_START
        self.pvp_win_streak: int = _int_or_zero(save_data.get("PvpStreak", 0))
        self.pvp_max_thousand: int = max(
            _int_or_zero(save_data.get("PvpMaxK", 0)), self.pvp_rating // PVP_THOUSAND
        )
        try:
            self.last_gift_ts: float = float(save_data.get("LastGiftTs", 0) or 0)
        except (TypeError, ValueError):
            self.last_gift_ts = 0.0

        # Текстовые списки
        self.facts: list[str] = self._load_lines("facts.txt")
        self.thank_lines: list[str] = self._load_lines("thankyou.txt")
        self.hello_lines: list[str] = self._load_lines("hello.txt")
        self.dizzy_lines: list[str] = self._load_lines("dizzinnes.txt")
        self.wug_lines: list[str] = self._load_lines("wug.txt")

        # Таймеры анимаций
        self.blink_step_timer = QTimer(self)
        self.blink_step_timer.timeout.connect(self._step_blink)

        self.blink_loop_timer = QTimer(self)
        self.blink_loop_timer.setSingleShot(True)
        self.blink_loop_timer.timeout.connect(self._blink_loop_tick)

        self.sleep_blink_timer = QTimer(self)
        self.sleep_blink_timer.timeout.connect(self._step_sleep)

        self.afk_wake_timer = QTimer(self)
        self.afk_wake_timer.setSingleShot(True)
        self.afk_wake_timer.timeout.connect(self._on_afk_wake)

        self.secret_timer = QTimer(self)
        self.secret_timer.timeout.connect(self._step_secret_anim)
        self._secret_done_cb: Callable[[], None] | None = None

        self.anim_timer = QTimer(self)
        self.anim_timer.setSingleShot(True)
        self.anim_timer.timeout.connect(self._finish_special_anim)

        self.digest_timer = QTimer(self)
        self.digest_timer.setSingleShot(True)
        self.digest_timer.timeout.connect(self.end_digesting)

        self.crave_timer = QTimer(self)
        self.crave_timer.setSingleShot(True)
        self.crave_timer.timeout.connect(self.ask_for_mandarins)

        self.mandarin_bonus_timer = QTimer(self)
        self.mandarin_bonus_timer.setSingleShot(True)
        self.mandarin_bonus_timer.timeout.connect(self._end_mandarin_bonus)

        # Единственный отложенный выбор цели (без размножения цепочек singleShot)
        self._choose_timer = QTimer(self)
        self._choose_timer.setSingleShot(True)
        self._choose_timer.timeout.connect(self.choose_target)

        # Коллбэки обновления UI
        self.on_frame_change: Callable[[QPixmap], None] | None = None
        self.on_size_change: Callable[[int], None] | None = None
        self.on_pos_change: Callable[[int, int], None] | None = None
        self.on_bubble_request: Callable[[str, int], None] | None = None
        self.on_toast: Callable[[str], None] | None = None  # плашка, которую не перебьёт обычный бабл
        self.on_stats_refresh: Callable[[], None] | None = None

    def _load_lines(self, filename: str) -> list[str]:
        path = self.text_dir / filename
        if not path.exists():
            return []
        try:
            text = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            text = path.read_text(encoding="cp1251")
        except OSError:
            return []
        return [line.strip() for line in text.splitlines() if line.strip()]

    def _say(self, text: str, duration_ms: int = 4_000) -> None:
        if self.on_bubble_request:
            self.on_bubble_request(text, duration_ms)

    # --- Скины ---

    def apply_date_skin(self) -> list[str]:
        """На старте: выдаёт ивентовые скины, чьё окно сейчас идёт, и надевает нужный.

        Если выдан новый скин — он сразу надевается. Иначе надевается сохранённый выбор
        игрока (классический по умолчанию). Возвращает id только что выданных скинов.
        """
        fresh = self.unlock_event_skins()
        self.set_skin(fresh[-1] if fresh else self.saved_skin, persist=False, defer_secondary=True)
        return fresh

    def unlock_event_skins(self) -> list[str]:
        """Выдаёт (навсегда) ивентовые скины, у которых сейчас идёт окно даты."""
        today = datetime.date.today()
        fresh: list[str] = []
        for skin in SKINS:
            if skin.unlock != "event" or skin.skin_id in self.owned_skins:
                continue
            if event_active(skin.event, today):
                self.owned_skins.add(skin.skin_id)
                fresh.append(skin.skin_id)
        if fresh:
            self.save_callback()
            if self.on_skins_changed:
                self.on_skins_changed()
        return fresh

    def grant_skin(self, skin_id: str) -> bool:
        """Выдаёт скин (покупка). False — такого скина нет или он уже есть."""
        if skin_id not in SKINS_BY_ID or skin_id in self.owned_skins:
            return False
        self.owned_skins.add(skin_id)
        if self.on_skins_changed:
            self.on_skins_changed()
        return True

    def set_skin(
        self, skin_name: str, persist: bool = True, defer_secondary: bool = False
    ) -> bool:
        """Надевает скин. False — скина нет или он не получен."""
        skin_name = normalize_skin_id(skin_name)
        if skin_name not in self.owned_skins:
            return False
        self.blink_step_timer.stop()
        self.is_blinking = False
        self.secret_timer.stop()
        self.anim_timer.stop()
        self.active_anim = None
        self._secret_done_cb = None
        self._anim_done_cb = None

        self.skin_name = skin_name
        self.saved_skin = skin_name
        self.skin_dir = self.skins_dir / skin_name
        self._preview_key = None
        self._preview_dirty = False
        self._sprites_loaded = not defer_secondary
        self._reload_sprites(load_all=not defer_secondary)

        if self.on_frame_change and not self.sleeping:
            self._show_frame(self.idle_frame)
        if persist:
            self.save_callback()
        if self.on_skins_changed:
            self.on_skins_changed()
        return True

    def _reload_sprites(self, load_all: bool = True) -> None:
        """Загружает базовые кадры или все спрайты текущего скина (через кэш)."""
        names = SKIN_FRAME_FILES if load_all else SKIN_FRAME_FILES[:3]
        frames = {
            name: get_cached_sprite(self.skins_dir, self.skin_name, name, self.current_size, self.dpr)
            for name in names
        }
        self._frames_by_name = frames
        self._name_by_key = {pix.cacheKey(): name for name, pix in frames.items()}

        self.idle_frame = frames["georg_idle1.png"]
        self.sleep_frames = [frames[f"georg_sleep{i}.png"] for i in (1, 2, 3)] if load_all else []
        self.blink_frames = [
            frames["georg_idle2.png"],
            frames["georg_idle3.png"],
            frames["georg_idle1.png"],
        ]
        self.eat_frame = frames.get("georg_eat.png", QPixmap())
        self.bye_frame = frames.get("georg_bye.png", QPixmap())
        self.dizz_frame = frames.get("dizzinnes.png", QPixmap())
        self.gtss_frame = frames.get("gtss.png", QPixmap())
        self.secret_frames = [frames[f"georg_secret_{i}.png"] for i in range(1, 6)] if load_all else []

    def load_remaining_sprites(self) -> None:
        """Load non-idle frames after the pet has appeared."""
        if self._sprites_loaded:
            return
        current_name = self._current_frame_name()
        self._reload_sprites(load_all=True)
        self._sprites_loaded = True
        if self.sleeping and self.sleep_frames:
            self._show_frame(self.sleep_frames[0])
        else:
            self._show_frame(self._frames_by_name.get(current_name, self.idle_frame))

    def _show_frame(self, pix: QPixmap) -> None:
        if self.on_frame_change and pix and not pix.isNull():
            self.on_frame_change(pix)

    def _current_frame_name(self) -> str:
        return self._name_by_key.get(self.shown_frame_key, "georg_idle1.png")

    def _reload_and_reshow(self) -> None:
        """Перезагружает спрайты (новый размер/DPR) и показывает тот же кадр, что был на экране."""
        name = self._current_frame_name()
        self._reload_sprites(load_all=self._sprites_loaded)
        prune_sprite_cache(self.current_size, self.dpr)
        self._show_frame(self._frames_by_name.get(name) or self.idle_frame)

    def set_dpr(self, dpr: float) -> bool:
        """Обновляет devicePixelRatio (окно перетащили на другой монитор). True, если изменился."""
        new_dpr = normalize_dpr(dpr)
        if abs(new_dpr - self.dpr) < 0.001:
            return False
        self.dpr = new_dpr
        if self._frames_by_name:
            self._preview_key = None
            self._preview_dirty = False
            self._reload_and_reshow()
        return True

    def set_size(self, new_size: int, preview_only: bool = False) -> None:
        """Меняет размер Георга (64..256).

        preview_only=True — во время перетаскивания ползунка: перезагружается только
        текущий кадр (мимо кэша, чтобы не раздувать его). False — финальный размер:
        перезагружаются все спрайты скина и чистится кэш от старых размеров.
        """
        size = clamp_pet_size(new_size)

        if preview_only:
            if size == self.current_size:
                return
            self.current_size = size
            self._preview_dirty = True
            name = self._current_frame_name()
            pix = load_sprite_pixmap(self.skin_dir / name, size, self.dpr)
            if self._preview_key is not None:
                self._name_by_key.pop(self._preview_key, None)
            self._preview_key = pix.cacheKey()
            self._name_by_key[self._preview_key] = name
            self._show_frame(pix)
            if self.on_size_change:
                self.on_size_change(size)
            return

        if size == self.current_size and not self._preview_dirty:
            return
        self.current_size = size
        self._preview_dirty = False
        self._preview_key = None
        self._reload_and_reshow()
        if self.on_size_change:
            self.on_size_change(size)

    # --- XP, уровни, бустеры ---

    @staticmethod
    def _golden_reward_for_level(level: int) -> int:
        """ЗМ за новый уровень: 100 -> 15; каждый 10-й -> 3; каждый 5-й -> 1; остальные -> 0 (до 200 уровня)."""
        if level == 100:
            return 15
        if level % 10 == 0:
            return 3
        if level % 5 == 0:
            return 1
        return 0

    # --- Настроение: удивление ---

    def note_user_activity(self) -> None:
        """Пользователь что-то сделал с Георгом (клик, меню, мандарин, игра...)."""
        self.last_user_activity = time.monotonic()

    def _set_surprise_visual(self, phase: int) -> None:
        if phase != self.surprise_visual_phase:
            self.surprise_visual_phase = phase
            if self.on_surprise_visual:
                self.on_surprise_visual(phase)

    def tick_feelings(self) -> None:
        """Раз в секунду: длина непрерывной сессии и удивление."""
        now = time.monotonic()
        dt = min(2.0, max(0.0, now - self._last_feel_tick))
        self._last_feel_tick = now
        if self.sleeping:  # квест «дать поспать»: событие раз в полную минуту сна
            self._sleep_quest_s += dt
            if self._sleep_quest_s >= 60.0:
                self._sleep_quest_s -= 60.0
                self.quest_event("sleep")
        playing = bool(self.is_playing_cb and self.is_playing_cb())
        if playing:
            self.last_user_activity = now  # игра с Георгом = взаимодействие
        idle = now - self.last_user_activity

        # --- Непрерывная сессия: долгий перерыв сбрасывает счёт ---
        if idle > MOOD_BREAK_S:
            self.session_start = now
            self.surprise_phase = 0
            self._surprise_pending = None
            self._surprise_badge_until = 0.0
            self._set_surprise_visual(0)
        else:
            phase = surprise_phase_for(now - self.session_start)
            if phase > self.surprise_phase:  # вход в новую фазу — удивляемся ОДИН раз
                self.surprise_phase = phase
                self._surprise_pending = {"phase": float(phase), "deadline": now + SURPRISE_WAIT_S, "badge": 0.0}
        self._tick_surprise(now)

    def _tick_surprise(self, now: float) -> None:
        pend = self._surprise_pending
        if pend is not None:
            phase = int(pend["phase"])
            if now > pend["deadline"]:
                self._surprise_pending = None  # не дождались (спал/занят) — фаза просто пройдена
            elif not self.sleeping:
                if not pend["badge"]:  # значок появляется, как только Георг проснулся
                    pend["badge"] = 1.0
                    self._surprise_badge_until = now + SURPRISE_BADGE_S
                    self._set_surprise_visual(phase)
                if self.muted:
                    self._surprise_pending = None  # «Не беспокоить»: без слов, только значок
                elif not self.is_speaking:
                    self._surprise_pending = None
                    line = random.choice(SURPRISE_LINES[phase]).replace("{name}", self.user_name)
                    self._say(line, 5_000)
        if self.surprise_visual_phase and now >= self._surprise_badge_until:
            self._set_surprise_visual(0)

    # --- Ежедневные квесты и кейсы ---

    def quests_check_day(self, save: bool = True) -> bool:
        """Новая календарная дата -> выпадают новые 3 квеста, флаг награды сбрасывается. True — был сброс."""
        today = datetime.date.today().strftime("%Y%m%d")
        if self.quests_date == today and self.quests:
            return False
        self.quests_date = today
        self.quests = roll_daily_quests()
        self.quests_claimed = False
        if save:
            self.save_callback()
        return True

    def quest_rows(self) -> list[tuple[str, str, int, int]]:
        """[(ключ, название, прогресс, цель)] для окна квестов."""
        self.quests_check_day()
        return [
            (str(i), quest_title(q), min(q["target"], q["progress"]), q["target"])
            for i, q in enumerate(self.quests)
        ]

    def quests_all_done(self) -> bool:
        return all(done >= target for _key, _title, done, target in self.quest_rows())

    def quest_event(self, event: str, amount: int = 1, game: str = "") -> None:
        """Засчитывает действие («feed», «play» + id игры, «fact», «mood», «sleep») во все подходящие квесты.

        Все квесты дня выполнены -> +3 Кейса (с уведомлением).
        """
        self.quests_check_day()
        if self.quests_claimed:
            return  # награда за сегодня уже выдана — дальше считать нечего
        lines: list[str] = []
        changed = False
        for quest in self.quests:
            if quest["progress"] >= quest["target"] or event not in QUEST_ACCEPTS[quest["kind"]]:
                continue
            if quest["kind"] == "play_one" and quest["game"] != game:
                continue
            quest["progress"] = min(quest["target"], quest["progress"] + max(1, amount))
            changed = True
            if quest["progress"] >= quest["target"]:
                lines.append(f"✅ Квест выполнен: {quest_title(quest)}")
        if not changed:
            return
        if self.quests_all_done() and not self.quests_claimed:
            self.quests_claimed = True
            gold = sum(1 for _ in range(QUEST_REWARD_CASES) if random.random() < QUEST_GOLD_CASE_CHANCE)
            normal = QUEST_REWARD_CASES - gold
            self.cases += normal
            self.gold_cases += gold
            parts = []
            if normal:
                parts.append(f"{normal} {_count_word(normal, 'Кейс', 'Кейса', 'Кейсов')}")
            if gold:
                parts.append(f"🏆 {gold} {_count_word(gold, 'золотой', 'золотых', 'золотых')}")
            lines.append(
                f"📦 Все квесты дня выполнены! +{' и '.join(parts)} "
                f"(всего: {self.cases} обычн., {self.gold_cases} золот.)"
            )
        if lines and self.on_toast:
            self.on_toast("\n".join(lines))
        self.save_callback()
        if self.on_stats_refresh:
            self.on_stats_refresh()

    # --- ПВП-рейтинг ---

    @property
    def pvp_floor(self) -> int:
        """«Пол» рейтинга: достигнутая тысяча, ниже которой он уже не падает."""
        return self.pvp_max_thousand * PVP_THOUSAND

    def pvp_win(self) -> tuple[int, int]:
        """Победа в дуэли: +100 и +20 за каждую победу подряд сверх первой (без ограничения).

        Возвращает (изменение рейтинга, ЗМ за новые тысячи). ЗМ — только за тысячу выше
        максимальной когда-либо достигнутой.
        """
        gain = PVP_WIN_BASE + PVP_WIN_STREAK_BONUS * self.pvp_win_streak  # 1-я: 100, 2-я: 120, ...
        self.pvp_win_streak += 1
        self.pvp_rating += gain
        thousand = self.pvp_rating // PVP_THOUSAND
        gm = 0
        if thousand > self.pvp_max_thousand:
            gm = thousand - self.pvp_max_thousand  # перескочили сразу несколько тысяч — платим за каждую
            self.pvp_max_thousand = thousand
            self.golden_tangerines += gm
        self.save_callback()
        if self.on_stats_refresh:
            self.on_stats_refresh()
        return gain, gm

    def pvp_loss(self) -> int:
        """Поражение: −50, серия побед обнуляется; ниже достигнутой тысячи не падаем.

        Возвращает фактическое изменение рейтинга (≤ 0).
        """
        before = self.pvp_rating
        self.pvp_rating = max(self.pvp_floor, self.pvp_rating - PVP_LOSS_PENALTY, 0)
        self.pvp_win_streak = 0
        self.save_callback()
        if self.on_stats_refresh:
            self.on_stats_refresh()
        return self.pvp_rating - before

    def xp_progress_text(self) -> str:
        """Строка прогресса: до следующего уровня, а с 100-го — сколько опыта накоплено для конвертации."""
        if self.user_lvl >= LEGEND_LEVEL:
            return f"{self.user_xp} XP накоплено (конвертируй в статистике)"
        threshold = max(1, self.next_lvl_xp - self.xp_discount)
        return f"{self.user_xp}/{threshold} опыта до {self.user_lvl + 1}-го уровня"

    def with_xp_progress(self, text: str) -> str:
        """Дописывает к любому сообщению о получении опыта строку текущего прогресса."""
        return f"{text}\n{self.xp_progress_text()}"

    def add_xp(self, amount: int, raw: bool = False) -> None:
        old_lvl = self.user_lvl
        gain = max(0, amount if raw else round(amount * self.xp_multiplier))
        self.user_xp += gain
        earned_gm = self.check_level_up()

        lines: list[str] = []
        leveled = self.user_lvl > old_lvl
        if leveled:
            self.golden_tangerines += earned_gm
            if self.user_lvl == old_lvl + 1:
                lvl_text = f"🎉 Новый уровень: {self.user_lvl}!"
            else:
                lvl_text = f"🎉 Уровень повышен: {old_lvl} → {self.user_lvl}!"
            lines.append(f"{lvl_text}\n+{earned_gm} ЗМ" if earned_gm > 0 else lvl_text)

        # С 100 уровня: выбранный режим авто-конвертации (ручное / в уровень / в ЗМ).
        auto_text, auto_leveled = self._apply_auto_convert()
        if auto_text:
            lines.append(auto_text)
            leveled = leveled or auto_leveled

        if lines:
            self.save_callback()
            text = "\n".join(lines)
            if earned_gm > 0:
                text += f"\n(всего: {self.golden_tangerines} шт.)"
            text = self.with_xp_progress(text)
            self._say(text, 4_500)
            if leveled and self.on_toast:
                # Страховка: бабл Георга может перебить другой бабл/игра, а плашка — нет (100% видно).
                self.on_toast(text)

        if self.on_stats_refresh:
            self.on_stats_refresh()

    def add_word_xp(self) -> None:
        """+1 XP за своё слово. Бустер действует вдвое слабее: x1=1, x2=1, x4=2, x6=3 (то есть max(1, x // 2))."""
        mult = self.xp_multiplier if self.booster_timer.isActive() else 1
        self.add_xp(max(1, mult // 2), raw=True)

    # --- Конвертация опыта (с 100 уровня) ---

    def level_cost(self) -> int:
        """Сколько опыта стоит следующий уровень (0 — уровень максимальный)."""
        if self.user_lvl >= MAX_LEVEL:
            return 0
        return max(1, calc_next_xp(self.user_lvl) - self.xp_discount)

    def can_convert_to_level(self) -> bool:
        return LEGEND_LEVEL <= self.user_lvl < MAX_LEVEL and self.user_xp >= self.level_cost()

    def add_streak_freeze(self, n: int = 1) -> None:
        """Заморозка серии (из кейса или казино): всегда 1 шт, прощает ровно один пропущенный день."""
        self.streak_freezes = min(STREAK_FREEZE_CAP, self.streak_freezes + max(0, n))

    def _wrap_max_level(self, text: str) -> str:
        """Поздравление с 200 уровнем вокруг обычного текста конвертации."""
        return (
            f"👑 ТЫ ДОСТИГ КОНЦА, {self.user_name}, ВАААУ ПОЗДРАВЛЯЮ!\n"
            + text
            + "\n🎁 Тебе подарена шкала «Хаос Георга» (она уже включена)!"
        )

    def _convert_one_level(self) -> tuple[int, int]:
        """Меняет опыт на ОДИН уровень (без сообщений). Возвращает (потрачено XP, получено ЗМ)."""
        cost = self.level_cost()
        self.user_xp -= cost
        self.user_lvl = min(MAX_LEVEL, self.user_lvl + 1)
        gm = self._golden_reward_for_level(self.user_lvl)
        self.golden_tangerines += gm
        self.next_lvl_xp = calc_next_xp(self.user_lvl) if self.user_lvl < MAX_LEVEL else 999999
        if self.user_lvl >= MAX_LEVEL:
            self.active_scale = "mythic200"  # подарок за 200 уровень: шкала «Хаос Георга»
        return cost, gm

    def convert_xp_to_level(self) -> str:
        """Меняет накопленный опыт на следующий уровень. Возвращает текст результата ('' — нельзя)."""
        if not self.can_convert_to_level():
            return ""
        cost, gm = self._convert_one_level()
        text = f"🎉 Уровень {self.user_lvl}! (−{cost} XP)"
        if gm:
            text += f"\n+{gm} ЗМ"
        if self.user_lvl >= MAX_LEVEL:
            text = self._wrap_max_level(text)
            if self.on_toast:
                self.on_toast(text)
        auto_text, _ = self._apply_auto_convert()  # остаток опыта мог попасть под выбранный авто-режим
        if auto_text:
            text += "\n" + auto_text
        self._finish_conversion(text)
        return text

    def gm_convertible(self) -> int:
        """Сколько ЗМ можно получить за накопленный опыт (с 100 уровня)."""
        if self.user_lvl < LEGEND_LEVEL:
            return 0
        return self.user_xp // LEGEND_XP_PER_GM

    def convert_xp_to_gm(self, amount: int | None = None) -> str:
        """Меняет опыт на ЗМ (500 XP = 1 ЗМ). amount=None — максимум. Возвращает текст ('' — нельзя)."""
        n = self.gm_convertible()
        if amount is not None:
            n = min(n, max(0, int(amount)))
        if n <= 0:
            return ""
        self.user_xp -= n * LEGEND_XP_PER_GM
        self.golden_tangerines += n
        text = f"🍊 +{n} ЗМ (−{n * LEGEND_XP_PER_GM} XP)\nВсего: {self.golden_tangerines} шт."
        auto_text, _ = self._apply_auto_convert()
        if auto_text:
            text += "\n" + auto_text
        self._finish_conversion(text)
        return text

    # --- Авто-конвертация (с 100 уровня) ---

    def set_auto_convert(self, mode: str) -> str:
        """Выбирает режим авто-конвертации и сразу применяет его к накопленному опыту. Возвращает текст ('' — нечего)."""
        self.auto_convert = mode if mode in AUTO_CONVERT_MODES else AUTO_CONVERT_OFF
        text, _ = self._apply_auto_convert()
        self.save_callback()
        if text:
            self._finish_conversion(text)
        elif self.on_stats_refresh:
            self.on_stats_refresh()
        return text

    def _apply_auto_convert(self) -> tuple[str, bool]:
        """Применяет выбранный режим к накопленному опыту. Возвращает (текст, повысился ли уровень).

        Работает только с 100 уровня и только если режим не «ручное». Ничего не сохраняет и не говорит сам:
        этим занимается вызывающий код (add_xp / convert_xp_* / set_auto_convert).
        """
        if self.user_lvl < LEGEND_LEVEL or self.auto_convert == AUTO_CONVERT_OFF:
            return "", False

        if self.auto_convert == AUTO_CONVERT_LEVEL:
            levels = 0
            spent = 0
            gm_total = 0
            while self.user_lvl < MAX_LEVEL and self.user_xp >= self.level_cost():
                cost, gm = self._convert_one_level()
                levels += 1
                spent += cost
                gm_total += gm
            if levels <= 0:
                return "", False
            if levels == 1:
                text = f"🔁 Авто-конвертация: уровень {self.user_lvl}! (−{spent} XP)"
            else:
                text = f"🔁 Авто-конвертация: +{levels} ур. → {self.user_lvl}! (−{spent} XP)"
            if gm_total:
                text += f"\n+{gm_total} ЗМ"
            if self.user_lvl >= MAX_LEVEL:
                text = self._wrap_max_level(text)
            return text, True

        # AUTO_CONVERT_GM
        n = self.user_xp // LEGEND_XP_PER_GM
        if n <= 0:
            return "", False
        self.user_xp -= n * LEGEND_XP_PER_GM
        self.golden_tangerines += n
        return f"🔁 Авто-конвертация: +{n} ЗМ (−{n * LEGEND_XP_PER_GM} XP)", False

    def _finish_conversion(self, text: str) -> None:
        self.save_callback()
        if self.on_stats_refresh:
            self.on_stats_refresh()
        self._say(text, 4_500)

    def check_level_up(self) -> int:
        """Автоматические повышения только до 100 уровня; дальше опыт копится (см. конвертацию)."""
        earned_gm = 0
        while self.user_lvl < LEGEND_LEVEL:
            threshold = max(1, self.next_lvl_xp - self.xp_discount)
            if self.user_xp >= threshold:
                self.user_xp -= threshold
                self.user_lvl += 1
                earned_gm += self._golden_reward_for_level(self.user_lvl)
                self.next_lvl_xp = calc_next_xp(self.user_lvl)
            else:
                break

        if self.user_lvl >= LEGEND_LEVEL:
            self.next_lvl_xp = calc_next_xp(self.user_lvl) if self.user_lvl < MAX_LEVEL else 999999
        return earned_gm

    def friend_count(self) -> int:
        """Сколько друзей сейчас в мультиплеере (провайдер ставит GeorgDesktop.py)."""
        try:
            n = int(self.friend_count_provider()) if self.friend_count_provider else 0
        except Exception:
            errorlog.silent()
            return 0
        return max(0, min(PASSIVE_XP_MAX_FRIENDS, n))

    IGNORE_LIMIT = 5  # столько вопросов подряд без ответа -> Георг злится и забирает 1 XP

    def register_question_answered(self) -> None:
        self.ignored_questions = 0

    def register_question_ignored(self) -> bool:
        """Учитывает проигнорированный вопрос. True — Георг разозлился (штраф применён)."""
        if self.muted:
            self.ignored_questions = 0
            return False
        self.ignored_questions += 1
        if self.ignored_questions < self.IGNORE_LIMIT:
            return False
        self.ignored_questions = 0  # и так по кругу: следующие 5 игноров — снова штраф
        self.user_xp = max(0, self.user_xp - 1)
        self.save_callback()
        if self.on_stats_refresh:
            self.on_stats_refresh()
        return True

    def tick_passive_xp(self) -> None:
        self.total_minutes += 1  # таймер срабатывает раз в минуту
        self.quests_check_day()  # полночь могла наступить, пока Георг запущен
        if not self.sleeping:
            # Минуты рядом с Георгом бустер НЕ умножает (raw=True), всё остальное — умножает.
            self.add_xp(PASSIVE_XP_ALONE + PASSIVE_XP_PER_FRIEND * self.friend_count(), raw=True)
        # Ночью дата может смениться, пока Георг запущен — выдаём ивентовые скины на лету.
        fresh = self.unlock_event_skins()
        if fresh:
            names = ", ".join(f"«{SKINS_BY_ID[i].title}»" for i in fresh)
            self._say(f"🎁 Новый скин: {names}! Загляни в «Выбрать скин».", 6_000)

    def activate_booster(self, multiplier: int, duration_sec: int) -> None:
        """Включает бустер. Время никогда не теряется:
        • такой же множитель — время складывается;
        • сильнее текущего — он включается сразу, а остаток текущего уходит в запас;
        • слабее текущего — уходит в запас и включится, когда закончится сильный.
        """
        multiplier = int(multiplier)
        duration_sec = max(0, int(duration_sec))
        if multiplier <= 1 or duration_sec <= 0:
            return
        if not self.booster_timer.isActive():
            self.xp_multiplier = multiplier
            self.booster_timer.start(duration_sec * 1000)
        else:
            left = max(0, math.ceil(self.booster_timer.remainingTime() / 1000))
            cur = self.xp_multiplier
            if multiplier == cur:
                self.booster_timer.start((left + duration_sec) * 1000)
            elif multiplier > cur:
                self._pool_booster(cur, left)
                self.xp_multiplier = multiplier
                self.booster_timer.start(duration_sec * 1000)
            else:
                self._pool_booster(multiplier, duration_sec)
        if self.on_stats_refresh:
            self.on_stats_refresh()

    def _pool_booster(self, multiplier: int, seconds: int) -> None:
        if multiplier > 1 and seconds > 0:
            self.booster_pool[multiplier] = self.booster_pool.get(multiplier, 0) + seconds

    def booster_pool_total(self) -> int:
        """Секунд бустеров в запасе (ждут своей очереди)."""
        return sum(self.booster_pool.values())

    def booster_pool_save(self) -> dict[str, int]:
        return {str(m): int(sec) for m, sec in self.booster_pool.items() if sec > 0}

    def _expire_booster(self) -> None:
        self.xp_multiplier = 1
        if self.booster_pool:
            top = max(self.booster_pool)
            secs = self.booster_pool.pop(top)
            self.xp_multiplier = top
            self.booster_timer.start(secs * 1000)
            self._say(f"Бустер закончился — включаю запас: x{top} на {secs // 60}:{secs % 60:02d}!", 4_000)
        else:
            self._say("Бустер опыта закончился. До следующей серии!", 4_000)
        if self.on_stats_refresh:
            self.on_stats_refresh()

    # --- Анимации, движение, сон ---

    def touch_interaction(self) -> None:
        self.last_interaction = time.monotonic()

    def set_speaking(self, value: bool) -> None:
        self.is_speaking = value
        self.touch_interaction()

    def clear_speech_bubble(self) -> None:
        self.mp_speech_bubble = ""

    def random_fact(self) -> str:
        return random.choice(self.facts) if self.facts else "Мандарины заряжают энергией! 🍊"

    def random_thank(self) -> str:
        return random.choice(self.thank_lines) if self.thank_lines else "Спасибо за мандарин! 🍊"

    def random_hello(self) -> str:
        if self.hello_lines:
            return random.choice(self.hello_lines).replace("{name}", self.user_name)
        return f"Рад тебя видеть, {self.user_name}! Я — Георг :)"

    def random_dizzy(self) -> str:
        return random.choice(self.dizzy_lines) if self.dizzy_lines else "Ух... голова кругом! 💫"

    def random_wug(self) -> str:
        return random.choice(self.wug_lines) if self.wug_lines else "Ммм... кто меня разбудил? 😴"

    def _start_single_frame_anim(
        self,
        anim_name: str,
        frame: QPixmap,
        duration_ms: int,
        on_done: Callable[[], None] | None = None,
    ) -> None:
        if self.sleeping:
            return
        self.blink_step_timer.stop()
        self.is_blinking = False
        self.secret_timer.stop()
        self._secret_done_cb = None

        self.active_anim = anim_name
        self._anim_done_cb = on_done
        if self.on_frame_change and frame and not frame.isNull():
            self.on_frame_change(frame)
        self.anim_timer.start(max(50, duration_ms))

    def _finish_special_anim(self) -> None:
        cb = self._anim_done_cb
        self._anim_done_cb = None
        self.active_anim = None
        if self.on_frame_change and not self.sleeping:
            self.on_frame_change(self.idle_frame)
        if cb:
            cb()

    def play_eat_anim(
        self, duration_ms: int = 1_500, on_done: Callable[[], None] | None = None
    ) -> None:
        self._start_single_frame_anim("eat", self.eat_frame, duration_ms, on_done)

    def play_bye_anim(
        self, duration_ms: int = 1_500, on_done: Callable[[], None] | None = None
    ) -> None:
        self._start_single_frame_anim("bye", self.bye_frame, duration_ms, on_done)

    def play_dizz_anim(
        self, duration_ms: int = 1_200, on_done: Callable[[], None] | None = None
    ) -> None:
        self._start_single_frame_anim("dizz", self.dizz_frame, duration_ms, on_done)

    def play_gtss_anim(
        self, duration_ms: int = 2_000, on_done: Callable[[], None] | None = None
    ) -> None:
        self._start_single_frame_anim("gtss", self.gtss_frame, duration_ms, on_done)

    def start_blink_loop(self) -> None:
        """Запускает бесконечный цикл морганий со случайной паузой 5–10 секунд."""
        self.blink_loop_timer.start(random.randint(BLINK_INTERVAL_MIN_MS, BLINK_INTERVAL_MAX_MS))

    def _blink_loop_tick(self) -> None:
        self.trigger_blink()
        self.blink_loop_timer.start(random.randint(BLINK_INTERVAL_MIN_MS, BLINK_INTERVAL_MAX_MS))

    def trigger_blink(self) -> None:
        """Моргание: обычно 1 раз, с шансом 12% — 3 раза подряд.

        Приоритет высокий: моргаем даже когда Георг говорит или открыты окна игр.
        Не моргаем только во сне и при прощании, а спец-анимации (еда, «пока-пока»,
        головокружение...) не перебиваем: пока на экране не обычный кадр, ждём.
        """
        if self.is_leaving or self.sleeping or not self.blink_frames or self.is_blinking:
            return
        self._blinks_left = 3 if random.random() < BLINK_TRIPLE_CHANCE else 1
        self._blink_retries = 0
        self._begin_blink()

    def _begin_blink(self) -> None:
        if self._blinks_left <= 0:
            return
        if self.is_leaving or self.sleeping or self.is_blinking:
            self._blinks_left = 0
            return
        if self.active_anim is not None or self.shown_frame_key != self.idle_frame.cacheKey():
            # Сейчас показан не обычный кадр — попробуем чуть позже.
            self._blink_retries += 1
            if self._blink_retries > BLINK_MAX_RETRIES:
                self._blinks_left = 0
            elif not self._blink_retry_pending:
                self._blink_retry_pending = True
                QTimer.singleShot(BLINK_RETRY_MS, self._retry_blink)
            return
        self.is_blinking = True
        self.blink_index = 0
        # Все кадры моргания укладываются в BLINK_TOTAL_MS.
        self.blink_step_timer.start(max(10, round(BLINK_TOTAL_MS / len(self.blink_frames))))

    def _retry_blink(self) -> None:
        self._blink_retry_pending = False
        self._begin_blink()

    def _step_blink(self) -> None:
        if self.is_leaving or self.sleeping or self.active_anim is not None:
            self.blink_step_timer.stop()
            self.is_blinking = False
            self._blinks_left = 0
            return

        if self.blink_index < len(self.blink_frames):
            if self.on_frame_change:
                self.on_frame_change(self.blink_frames[self.blink_index])
            self.blink_index += 1
        else:
            self.blink_step_timer.stop()
            self.is_blinking = False
            if self.on_frame_change:
                self.on_frame_change(self.idle_frame)
            self._blinks_left -= 1
            if self._blinks_left > 0:  # серия: следующее моргание после короткой паузы
                QTimer.singleShot(BLINK_GAP_MS, self._begin_blink)

    def play_secret_anim(self, on_done: Callable[[], None] | None = None) -> None:
        if self.sleeping:
            return
        self.blink_step_timer.stop()
        self.is_blinking = False
        self.anim_timer.stop()
        self._anim_done_cb = None

        self.active_anim = "secret"
        self._secret_done_cb = on_done
        self.secret_index = 0
        self.secret_timer.start(300)

    def _step_secret_anim(self) -> None:
        if self.sleeping:
            self.secret_timer.stop()
            self.active_anim = None
            self._secret_done_cb = None
            return

        if self.secret_index < len(self.secret_frames):
            if self.on_frame_change:
                self.on_frame_change(self.secret_frames[self.secret_index])
            self.secret_index += 1
        else:
            self.secret_timer.stop()
            self.active_anim = None
            cb = self._secret_done_cb
            self._secret_done_cb = None
            if self.on_frame_change and not self.sleeping:
                self.on_frame_change(self.idle_frame)
            if cb:
                cb()

    def end_digesting(self) -> None:
        self.digest_timer.stop()
        self.is_digesting = False
        self.mandarin_count = 0
        self._say("Фух... Я снова готов к новым мандаринам! 🍊", 4_000)
        self.crave_timer.start(120_000)

    def ask_for_mandarins(self) -> None:
        self.mandarin_bonus_active = True
        self.mandarin_bonus_timer.start(25_000)
        self._say(f"{self.user_name}, я проголодался... Дай 3 мандарина! 🍊🍊🍊", 6_000)

    def _end_mandarin_bonus(self) -> None:
        self.mandarin_bonus_active = False

    # --- Выбор цели и ходьба ---

    def schedule_target(self, delay_ms: int) -> None:
        """Единственный отложенный выбор цели: повторный вызов заменяет предыдущий."""
        self._choose_timer.start(max(0, delay_ms))

    def choose_target(self) -> None:
        if self.is_standing:
            return  # продолжит resume_walking()
        if self.sleeping or (self.is_speaking and not self.pvp_move) or self.is_dragging:
            self.schedule_target(2_000)  # не теряем цепочку ходьбы, пробуем позже
            return
        if random.randint(1, 100) <= 20 and not self.pvp_move:
            self.target_paused = True
            self.target_x = None
            self.target_y = None
            self.schedule_target(3_000)
            return

        self.target_paused = False
        screen = QGuiApplication.primaryScreen()
        geo = screen.availableGeometry() if screen else None
        max_w = (geo.width() - self.current_size - 50) if geo else 1200
        max_h = (geo.height() - self.current_size - 50) if geo else 800
        self.target_x = random.randint(50, max(60, max_w))
        self.target_y = random.randint(50, max(60, max_h))

    def step_move(self) -> None:
        if (
            self.sleeping
            or (self.is_speaking and not self.pvp_move)
            or self.is_dragging
            or self.is_standing
            or self.target_paused
            or self.target_x is None
            or self.target_y is None
        ):
            return

        if self.on_pos_change:
            self.on_pos_change(self.target_x, self.target_y)

    def pause_walking(self, duration_ms: int | None) -> None:
        self.is_standing = True
        self.target_x = None
        self.target_y = None
        self._choose_timer.stop()
        if duration_ms is not None:
            QTimer.singleShot(duration_ms, self.resume_walking)

    def resume_walking(self) -> None:
        self.is_standing = False
        self.schedule_target(1_000)

    # --- Сон ---

    def check_afk_sleep(self) -> None:
        if not self.sleeping and (time.monotonic() - self.last_interaction) > 120.0:
            self.sleeping = True
            self.sleep_forced = False
            self.sleep_index = 0
            self.active_anim = "sleep"
            self.blink_step_timer.stop()
            self.is_blinking = False
            self.anim_timer.stop()
            self.secret_timer.stop()
            self.sleep_blink_timer.start(500)
            wake_delay_ms = random.randint(300_000, 600_000)
            self.afk_wake_timer.start(wake_delay_ms)

    def force_sleep_now(self) -> None:
        if not self.sleeping:
            self.sleeping = True
            self.sleep_forced = True
            self.sleep_index = 0
            self.active_anim = "sleep"
            self.blink_step_timer.stop()
            self.is_blinking = False
            self.anim_timer.stop()
            self.secret_timer.stop()
            self.afk_wake_timer.stop()
            self.sleep_blink_timer.start(500)

    def _on_afk_wake(self) -> None:
        if self.sleeping and not self.sleep_forced:
            self.wake_up(show_wug=False)

    def wake_up(self, show_wug: bool = True) -> None:
        if not self.sleeping:
            return
        self.sleeping = False
        self.sleep_forced = False
        self.active_anim = None
        self.sleep_blink_timer.stop()
        self.afk_wake_timer.stop()
        self.touch_interaction()
        if self.on_frame_change:
            self.on_frame_change(self.idle_frame)
        if show_wug:
            self._say(self.random_wug(), 3_000)

    def _step_sleep(self) -> None:
        if not self.sleeping or not self.sleep_frames:
            self.sleep_blink_timer.stop()
            return
        frame = self.sleep_frames[self.sleep_index % len(self.sleep_frames)]
        self.sleep_index = (self.sleep_index + 1) % len(self.sleep_frames)
        if self.on_frame_change:
            self.on_frame_change(frame)

    # --- Казино: спины по расписанию (9:00, 15:00, 20:00) ---

    def init_casino_spins(self) -> None:
        now = datetime.datetime.now()
        today = now.strftime("%Y%m%d")
        hour = now.hour

        if self.casino_date != today:
            self.casino_date = today
            self.casino_bonus_9 = False
            self.casino_bonus_15 = False
            self.casino_bonus_20 = False
            if hour >= 9:
                self.casino_spins_left += 1
                self.casino_bonus_9 = True
            if hour >= 15:
                self.casino_spins_left += 1
                self.casino_bonus_15 = True
            if hour >= 20:
                self.casino_spins_left += 1
                self.casino_bonus_20 = True
            self.save_callback()

    def check_casino_time_bonus(self) -> None:
        now = datetime.datetime.now()
        today = now.strftime("%Y%m%d")
        hour = now.hour

        if self.casino_date != today:
            self.casino_date = today
            self.casino_bonus_9 = False
            self.casino_bonus_15 = False
            self.casino_bonus_20 = False

        added = 0
        msg = ""
        if hour >= 9 and not self.casino_bonus_9:
            self.casino_spins_left += 1
            self.casino_bonus_9 = True
            added += 1
            msg = "☀️ 9:00 — +1 спин казино!"
        if hour >= 15 and not self.casino_bonus_15:
            self.casino_spins_left += 1
            self.casino_bonus_15 = True
            added += 1
            msg = "🌆 15:00 — +1 спин казино!"
        if hour >= 20 and not self.casino_bonus_20:
            self.casino_spins_left += 1
            self.casino_bonus_20 = True
            added += 1
            msg = "🌙 20:00 — +1 спин казино!"

        if added > 0:
            self.save_callback()
            self._say(f"{msg} Спинов: {self.casino_spins_left}", 4_000)

    def next_casino_bonus_label(self) -> str:
        """Текст про ближайший бонусный спин (для окна казино без спинов)."""
        now_h = datetime.datetime.now().hour
        if now_h < 9 and not self.casino_bonus_9:
            return "Следующий спин в 9:00 🕐"
        if now_h < 15 and not self.casino_bonus_15:
            return "Следующий спин в 15:00 🕐"
        if now_h < 20 and not self.casino_bonus_20:
            return "Следующий спин в 20:00 🕐"
        return "Новые спины завтра в 9:00 🕐"