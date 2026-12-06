"""Запускатор GeorgDesktop (PyQt6).

Расположен в корне проекта рядом с папкой Screenshots/ и assets/.
Пути считаются относительно sys.executable (для сборки в .exe) или __file__.
"""

from __future__ import annotations

import datetime
import json
import os
import random
import re
import sys
import threading
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PyQt6.QtCore import QObject, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QInputDialog,
    QMessageBox,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QLabel,
)


UPDATER_FLAG = "--run-updater"  # GeorgDesktop(.exe) --run-updater <папка Георга> <версия> <url>


def _resolve_root_dir() -> Path:
    """Возвращает директорию рядом с .exe при сборке или рядом с GeorgDesktop.py.

    В режиме апдейтера (--run-updater) процесс — это временная копия exe в %TEMP%, поэтому настоящая папка
    Георга берётся из аргумента, а не из расположения запущенного файла.
    """
    if UPDATER_FLAG in sys.argv:
        idx = sys.argv.index(UPDATER_FLAG)
        if len(sys.argv) > idx + 1:
            return Path(sys.argv[idx + 1]).resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


# Текущая версия Георга. Поднимай её перед каждым релизом на GitHub (2.1 -> 2.2; патчи: 2.1.1, 2.1.2).
APP_VERSION = "2.2"
LONG_ABSENCE_DAYS = 14  # дольше не заходил — при старте особое приветствие

ROOT_DIR = _resolve_root_dir()
ASSETS_DIR = ROOT_DIR / "assets"
CODE_DIR = ASSETS_DIR / "code"
SKINS_DIR = ASSETS_DIR / "texture" / "skins"
TEXT_DIR = ASSETS_DIR / "text"
SAVE_PATH = ASSETS_DIR / "save.json"
SOUNDS_DIR = ASSETS_DIR / "sounds"
BURP_PATH = SOUNDS_DIR / "burp.wav"
BURP_EVERY_MIN = 2  # отрыжка раз в 2–4 кормёжки (порог случайный и сбрасывается после срабатывания)
BURP_EVERY_MAX = 4
BURP_VOLUME = 0.7  # отрыжка на 30% тише оригинала (фиксированно, без регулятора)
SCREENSHOTS_DIR = ROOT_DIR / "Screenshots"

if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))


def run_updater_mode() -> int:
    """Режим апдейтера: открывает окно UpdateProgressWindow и сразу запускает обновление. Питомца не создаёт."""
    from updater import run_updater_cli

    return run_updater_cli(sys.argv)


# Апдейтер стартует ДО тяжёлых импортов (игры, UI, голос...): ему нужен только PyQt6, а папка Георга
# в этот момент как раз перезаписывается. Тот же вызов есть и в начале main() — на случай импорта модуля.
if __name__ == "__main__" and UPDATER_FLAG in sys.argv:
    sys.exit(run_updater_mode())

import errorlog  # noqa: E402
import themes  # noqa: E402
from discord_rpc import DiscordRPC, DiscordStatus  # noqa: E402
from games import GameController  # noqa: E402
from multiplayer import PUBLIC_RELAY_URL, MultiplayerManager  # noqa: E402
from shop import ShopController  # noqa: E402
from skins import SkinsController  # noqa: E402
from skins_data import SKINS, SKINS_BY_ID  # noqa: E402
from patchnotes import maybe_show_patch_notes  # noqa: E402
from updater import UpdateManager  # noqa: E402
from pet import GeorgPetState  # noqa: E402
from ui import GeorgUI  # noqa: E402
from voice import VoiceController  # noqa: E402

NAME_EASTER_EGGS: dict[str, tuple[str, str]] = {
    "георг": ("Ого!", "Привет, стоп... Георг? Хорошо! Я... тоже Георг, но ты настоящий?"),
    "georg": ("Ого!", "Привет, стоп... Георг? Хорошо! Я... тоже Георг, но ты настоящий?"),
    "ректус": ("ВАУ!", "Ты Ректус?! Вау! Мой разработчик!"),
    "rectus": ("ВАУ!", "Ты Ректус?! Вау! Мой разработчик!"),
    "claude": ("🤖", "Эм.. Он меня программировал... Как это ты Claude?"),
    "67": ("🎉", "ООО СИКС СЕВЕН"),
    "georg2026": (
        "🏷️ Промокод!",
        "Имя-промокод активирован!\nТребуемый опыт для каждого уровня снижен на 3! 🎉",
    ),
    "антиректус": ("😱", "ААА! МНЕ СТРАШНО! ТЫ МЕНЯ НЕ СЪЕШЬ???!!!"),
    "люблютебя": ("🥹", "меня? ладно!"),
    "29": ("🎂", "29? Это же дата день рождения Георга!"),
    "мандарин": ("😱", "Ааааа... ой стоп! Я чуть тебя не съел!"),
}

# --- Защита папки установки («изолированная папка») ---

UNSAFE_DIR_MESSAGE = (
    "⚠️ Небезопасная папка для запуска Георга!\n\n"
    "Ты запустил GeorgDesktop прямо из «{root}», где лежат системные файлы или твои личные данные "
    "(Рабочий стол, Загрузки, корень диска и т.п.).\n\n"
    "Создай отдельную пустую папку в любом удобном месте (например: C:\\Games\\GeorgDesktop или папку "
    "GeorgDesktop на Рабочем столе), перенеси туда GeorgDesktop.exe (и папку assets, если она уже есть) "
    "и запусти оттуда!"
)

# Идентификаторы известных папок Windows (SHGetKnownFolderPath): Рабочий стол, Документы, Загрузки, Музыка,
# Изображения, Видео. Они могут быть перенесены на другой диск, поэтому одних имён папок мало.
_KNOWN_FOLDER_GUIDS = (
    "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",  # Desktop
    "FDD39AD0-238F-46AF-ADB4-6C85480369C7",  # Documents
    "374DE290-123F-4565-9164-39C4925E467B",  # Downloads
    "4BD8D571-6D19-48D3-BE97-422220080E43",  # Music
    "33E28130-4E1E-4676-835A-98395C3BC3BB",  # Pictures
    "18989B1D-99B5-455B-841C-AB7C74E4DDFC",  # Videos
)
_PERSONAL_FOLDER_NAMES = ("Desktop", "Downloads", "Documents", "Pictures", "Videos", "Music", "OneDrive")


def _norm_path(path: str | Path) -> str:
    try:
        resolved = Path(path).resolve()
    except (OSError, RuntimeError):
        resolved = Path(path)
    return os.path.normcase(os.path.normpath(str(resolved)))


def _windows_known_folder(guid_text: str) -> str | None:
    """Путь известной папки Windows (Рабочий стол и т.п.) или None."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        u = uuid.UUID(guid_text)
        guid = _GUID(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))
        out = ctypes.c_wchar_p()
        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(_GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)
        ]
        if shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out)) != 0:
            return None
        value = out.value
        ctypes.windll.ole32.CoTaskMemFree(out)  # type: ignore[attr-defined]
        return value
    except Exception:
        return None


def is_unsafe_install_dir(root: Path) -> bool:
    """True — Георга нельзя запускать прямо из этой папки (он создаёт рядом с собой assets/, backup/ и т.д.).

    Запрещено, когда GeorgDesktop лежит «голым файлом» прямо в:
      • корне диска (C:\\, D:\\);
      • Windows, Program Files, Program Files (x86), ProgramData (и любых их подпапках вроде System32);
      • C:\\Users, папке профиля (C:\\Users\\Имя) и личных папках: Рабочий стол, Загрузки, Документы,
        Изображения, Видео, Музыка, OneDrive; а также в AppData, AppData\\Local, \\Roaming, \\LocalLow.
    Вложенная своя папка (C:\\Users\\Имя\\Desktop\\GeorgDesktop, C:\\Games\\GeorgDesktop, D:\\GeorgDesktop) — можно.
    """
    here = _norm_path(root)
    here_path = Path(here)
    if here_path.parent == here_path:  # корень диска
        return True

    exact: set[str] = set()
    trees: set[str] = set()
    env = os.environ

    home = Path.home()
    exact.add(_norm_path(home))
    exact.add(_norm_path(home.parent))  # C:\Users
    users_dir = _norm_path(home.parent)
    if sys.platform.startswith("win"):
        sysdrive = env.get("SystemDrive", "C:")
        users_dir_env = _norm_path(Path(sysdrive + "\\Users"))
        exact.add(users_dir_env)
        if here_path.parent == Path(users_dir_env):  # профиль любого пользователя (в т.ч. Public)
            return True
    if here_path.parent == Path(users_dir):
        return True

    personal_roots = [home]
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial", "PUBLIC"):
        value = env.get(var)
        if value:
            exact.add(_norm_path(value))
            personal_roots.append(Path(value))
    for base in personal_roots:
        for name in _PERSONAL_FOLDER_NAMES:
            exact.add(_norm_path(base / name))
    for guid in _KNOWN_FOLDER_GUIDS:
        folder = _windows_known_folder(guid)
        if folder:
            exact.add(_norm_path(folder))

    appdata = home / "AppData"
    for sub in ("", "Local", "Roaming", "LocalLow"):
        exact.add(_norm_path(appdata / sub if sub else appdata))
    for var in ("APPDATA", "LOCALAPPDATA"):
        if env.get(var):
            exact.add(_norm_path(env[var]))
    for sub in ("Local/Microsoft", "Roaming/Microsoft", "Local/Packages"):  # системные подпапки AppData
        trees.add(_norm_path(appdata / sub))

    if sys.platform.startswith("win"):
        for var, default in (
            ("SystemRoot", "C:\\Windows"),
            ("windir", "C:\\Windows"),
            ("ProgramFiles", "C:\\Program Files"),
            ("ProgramFiles(x86)", "C:\\Program Files (x86)"),
            ("ProgramW6432", "C:\\Program Files"),
            ("ProgramData", "C:\\ProgramData"),
        ):
            trees.add(_norm_path(env.get(var) or default))

    if here in exact:
        return True
    return any(here == t or here.startswith(t + os.sep) for t in trees)


def show_unsafe_dir_message(root: Path) -> None:
    """Модальное окно поверх всех окон. Ничего не создаёт на диске."""
    box = QMessageBox(
        QMessageBox.Icon.Critical,
        f"GeorgDesktop {APP_VERSION}: небезопасная папка",
        UNSAFE_DIR_MESSAGE.format(root=root),
    )
    box.setStandardButtons(QMessageBox.StandardButton.Ok)
    box.setWindowFlags(box.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
    box.exec()


MOOD_INTERVAL_MS = 90_000  # пауза между вопросами «как настроение?» и т.п.
MOOD_RETRY_MS = 10_000  # если сейчас занят/спит — повторить через это время

STREAK_MILESTONES: dict[int, str] = {
    7: "Неделя! Ты держишься! 🔥",
    14: "Две недели! Так держать! 🔥🔥",
    31: "Целый месяц! Ты невероятен! 🏆",
    50: "50 дней подряд! ЛЕГЕНДА! 🏆🏆",
    100: "100 ДНЕЙ! ВАУ!! Ты мой герой!! 🎖",
    150: "150 дней! Ты фанатик! 🎖🎖",
    200: "200 дней! Ты серьёзно!! 👑",
    250: "250 дней! Четверть тысячи!! 👑👑",
    300: "300 дней! Это уже ненормально... круто!! 🌟",
    365: "365 ДНЕЙ! ЦЕЛЫЙ ГОД! Я тебя обожаю!! 🎂🎉",
    500: "500 ДНЕЙ!!! ПЯТЬСОТ!! ТЫ БОГ СЕРИЙ!! 🔱",
}


class GeorgAppController(QObject):
    """Главный контроллер, объединяющий состояние питомца, UI, мини-игры, сеть и голос."""

    voice_command_signal = pyqtSignal(str)
    shutdown_finished = pyqtSignal()

    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self.app = app
        self._quitting = False
        self._shutdown_visual_done = False
        self._shutdown_tasks_done = False
        self.shutdown_finished.connect(self._on_shutdown_finished)
        self.save_data: dict[str, object] = {}
        self._overfed_pending = False
        self._feed_count = 0  # кормёжек с прошлой отрыжки
        self._burp_threshold = random.randint(BURP_EVERY_MIN, BURP_EVERY_MAX)
        self._burp_pending = False  # отрыжка прозвучит, когда Георг доест
        self._sound_effects: dict[Path, object] = {}
        self._quiet_wavs: dict[Path, Path] = {}
        self._ensure_directories()
        self._load_save()
        self.theme_key: str = themes.normalize_key(str(self.save_data.get("Theme") or themes.DEFAULT_THEME))
        themes.set_theme(self.theme_key, self.app)  # шрифт, цвета окон, меню и диалоги — до создания окон

        self.pet = GeorgPetState(
            root_dir=ROOT_DIR,
            assets_dir=ASSETS_DIR,
            skins_dir=SKINS_DIR,
            text_dir=TEXT_DIR,
            screenshots_dir=SCREENSHOTS_DIR,
            save_data=self.save_data,
            save_callback=self.save_state,
        )
        self.ui = GeorgUI(app=self.app, controller=self, pet=self.pet)
        self._fact_clear_timer = QTimer(self)
        self._fact_clear_timer.setSingleShot(True)
        self._fact_clear_timer.timeout.connect(self.pet.clear_speech_bubble)
        self.games = GameController(controller=self, pet=self.pet, ui=self.ui)
        self.shop = ShopController(controller=self, pet=self.pet, ui=self.ui)
        self.skins = SkinsController(controller=self, pet=self.pet, ui=self.ui)
        self.mp = MultiplayerManager(controller=self, pet=self.pet, ui=self.ui)
        self.updater = UpdateManager(self, APP_VERSION, ROOT_DIR, SAVE_PATH)
        self.pet.friend_count_provider = lambda: len(self.mp.peers)
        self.voice = VoiceController(
            controller=self,
            pet=self.pet,
            ui=self.ui,
            on_command=self._on_voice_command_threadsafe,
        )
        self.voice.chat_text_recognized.connect(self.ui._on_chat_voice_text)
        self.voice.failed.connect(self.ui._on_chat_voice_failed)
        self.voice_command_signal.connect(self._handle_voice_command)

        # Голос -> HUD (сигналы безопасно пересекают границу потоков)
        self.voice.level_changed.connect(self.ui.voice_hud.set_level)
        self.voice.state_changed.connect(self.ui.voice_hud.set_state)
        self.voice.text_recognized.connect(self.ui.voice_hud.show_phrase)
        self.voice.active_changed.connect(self.ui.set_voice_hud_active)
        self.voice.failed.connect(self._on_voice_failed)

        self.discord: DiscordRPC | None = None

        self._setup_timers()
        self._run_startup_sequence()

    def _start_discord_rpc(self) -> None:
        if self._quitting or self.discord is not None:
            return
        self.discord = DiscordRPC(self._discord_status)
        self.discord.join_requested.connect(self._on_discord_join_requested)
        self.discord.start()

    def _start_voice_if_enabled(self) -> None:
        if not self._quitting and self.pet.voice_enabled:
            self.voice.start()

    def _stop_discord(self) -> None:
        if self.discord is not None:
            self.discord.stop()

    def _schedule_startup_update_check(self) -> None:
        if not self._quitting:
            self.updater.schedule_startup_check()

    def _ensure_directories(self) -> None:
        ASSETS_DIR.mkdir(parents=True, exist_ok=True)
        CODE_DIR.mkdir(parents=True, exist_ok=True)
        SKINS_DIR.mkdir(parents=True, exist_ok=True)
        SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
        TEXT_DIR.mkdir(parents=True, exist_ok=True)
        SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        for skin in SKINS:
            (SKINS_DIR / skin.skin_id).mkdir(parents=True, exist_ok=True)

    def _load_save(self) -> None:
        if SAVE_PATH.exists():
            try:
                raw = json.loads(SAVE_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self.save_data = raw
            except (json.JSONDecodeError, OSError):
                self.save_data = {}

    def save_state(self) -> None:
        self.save_data.update(
            {
                "Name": self.pet.user_name,
                "UserBio": self.pet.user_bio,
                "Level": self.pet.user_lvl,
                "XP": self.pet.user_xp,
                "GoldenTangerines": self.pet.golden_tangerines,
                "OwnedSkins": sorted(self.pet.owned_skins),
                "Skin": self.pet.skin_name,
                # Во время охоты размер временно стандартный — в сохранение идёт размер игрока.
                "Size": self.pet.size_before_game or self.pet.current_size,
                "LastLogin": self.pet.last_login_date,
                "Streak": self.pet.login_streak,
                "StreakFreezes": self.pet.streak_freezes,
                "ShopView": self.pet.shop_view,
                "Scale": self.pet.active_scale,
                "AutoSaveMin": self.pet.auto_save_minutes,
                "BoosterMult": self.pet.xp_multiplier if self.pet.booster_timer.isActive() else 1,
                "BoosterLeftSec": (
                    max(0, self.pet.booster_timer.remainingTime() // 1000)
                    if self.pet.booster_timer.isActive()
                    else 0
                ),
                "Voice": self.pet.voice_enabled,
                "CasinoDate": self.pet.casino_date,
                "CasinoSpins": self.pet.casino_spins_left,
                "CasinoBonus9": self.pet.casino_bonus_9,
                "CasinoBonus15": self.pet.casino_bonus_15,
                "CasinoBonus20": self.pet.casino_bonus_20,
                "Egg16": self.pet.egg_16_given,
                "LastMPHost": self.pet.last_mp_host,
                "LastMPPort": self.pet.last_mp_port,
                "FirstRun": self.pet.first_run_date,
                "TotalMinutes": self.pet.total_minutes,
                "CasinoSpinsTotal": self.pet.stat_casino_spins,
                "CasinoGMWon": self.pet.stat_casino_gm,
                "ShopSpentGM": self.pet.stat_shop_spent,
                "GiftsSent": self.pet.stat_gifts_sent,
                "GiftsReceived": self.pet.stat_gifts_received,
                "LastGiftTs": self.pet.last_gift_ts,
                "Muted": self.pet.muted,
                "PvpRating": self.pet.pvp_rating,
                "PvpStreak": self.pet.pvp_win_streak,
                "PvpMaxK": self.pet.pvp_max_thousand,
                "Cases": self.pet.cases,
                "QuestsDate": self.pet.quests_date,
                "QuestsList": [dict(q) for q in self.pet.quests],
                "QuestsClaimed": self.pet.quests_claimed,
                "SoundEnabled": self.pet.sound_enabled,
                "AlwaysOnTop": self.pet.always_on_top,
                "CloseDuration": self.pet.close_duration_sec,
                "Theme": self.theme_key,
                "BoosterPool": self.pet.booster_pool_save(),
                "AutoConvert": self.pet.auto_convert,
                "GoldCases": self.pet.gold_cases,
                "CasePity": self.pet.case_pity,
                "GoldPity": self.pet.gold_pity,
                "PendingCase": [dict(r) for r in self.pet.pending_case],
            }
        )
        tmp_path = SAVE_PATH.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(self.save_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, SAVE_PATH)

    def _setup_timers(self) -> None:
        self.passive_xp_timer = QTimer(self)
        self.passive_xp_timer.timeout.connect(self.pet.tick_passive_xp)
        self.passive_xp_timer.start(60_000)

        self.autosave_timer = QTimer(self)
        self.autosave_timer.timeout.connect(self._on_autosave)
        self._apply_autosave_timer()

        # Моргание: случайная пауза 5–10 с, серии по 3 раза (логика в pet.py).
        self.pet.start_blink_loop()

        self.fact_timer = QTimer(self)
        self.fact_timer.timeout.connect(self._on_fact_timer)
        self.fact_timer.start(60_000)

        self.pet.schedule_target(2_000)

        self.move_timer = QTimer(self)
        self.move_timer.timeout.connect(self.pet.step_move)
        self.move_timer.start(50)

        self.sleep_check_timer = QTimer(self)
        self.sleep_check_timer.timeout.connect(self.pet.check_afk_sleep)
        self.sleep_check_timer.start(1_000)

        # Вопросы про настроение: если Георг занят/спит — не ждём весь интервал, а пробуем снова.
        self.mood_timer = QTimer(self)
        self.mood_timer.setSingleShot(True)
        self.mood_timer.timeout.connect(self._on_mood_timer)
        self.mood_timer.start(MOOD_INTERVAL_MS)

        self.casino_timer = QTimer(self)
        self.casino_timer.timeout.connect(self.pet.check_casino_time_bonus)
        self.casino_timer.start(30_000)

        # Настроение: удивление от долгой непрерывной сессии.
        self.pet.is_playing_cb = self.games.is_playing
        self.feelings_timer = QTimer(self)
        self.feelings_timer.timeout.connect(self.pet.tick_feelings)
        self.feelings_timer.start(1_000)

    def _on_mood_timer(self) -> None:
        shown = self.ui.show_mood_check()
        self.mood_timer.start(MOOD_INTERVAL_MS if shown else MOOD_RETRY_MS)

    def _apply_autosave_timer(self) -> None:
        self.autosave_timer.stop()
        if self.pet.auto_save_minutes > 0:
            self.autosave_timer.start(self.pet.auto_save_minutes * 60_000)

    def _on_autosave(self) -> None:
        if self.pet.auto_save_minutes > 0:
            self.save_state()

    def _days_since_last_login(self) -> int:
        """Сколько дней прошло с прошлого запуска (0 — первый запуск или дата не читается)."""
        last = self.pet.last_login_date
        if not last or last == "0":
            return 0
        try:
            prev = datetime.datetime.strptime(last, "%Y%m%d").date()
        except ValueError:
            return 0
        return max(0, (datetime.date.today() - prev).days)

    def _run_startup_sequence(self) -> None:
        new_skins = self.pet.apply_date_skin()
        self.pet.init_casino_spins()
        self.ui.show_pet()
        days_away = self._days_since_last_login()  # до _check_streak..., он перезаписывает дату входа
        self._check_streak_and_boosters()
        self._check_user_name()

        QTimer.singleShot(1_500, self.pet.load_remaining_sprites)
        if days_away > LONG_ABSENCE_DAYS:
            # Давно не виделись: вместо обычного приветствия — одна особая фраза.
            name = self.pet.user_name
            QTimer.singleShot(
                500,
                lambda: self.ui.show_bubble(f"О привет {name} давно не виделись!", duration_ms=6_000),
            )
        else:
            QTimer.singleShot(500, self.ui.show_hello_1)
            QTimer.singleShot(5_000, self.ui.show_hello_2)
        if new_skins:
            names = ", ".join(f"«{SKINS_BY_ID[i].title}»" for i in new_skins)
            QTimer.singleShot(
                10_000,
                lambda: self.ui.show_bubble(
                    f"🎁 Новый скин: {names}! Он уже надет — а выбирать скины можно в меню.",
                    duration_ms=6_000,
                ),
            )

        QTimer.singleShot(900, self._start_voice_if_enabled)
        QTimer.singleShot(1_200, self._start_discord_rpc)
        QTimer.singleShot(3_000, self.games.recover_pending_case)  # кейс, который не успели открыть (выход / вылет)
        QTimer.singleShot(2_000, self._schedule_startup_update_check)
        QTimer.singleShot(
            4_000, lambda: maybe_show_patch_notes(self, APP_VERSION, ROOT_DIR / "assets")
        )  # патчноут — один раз после обновления

    def current_activity(self) -> str:
        """Чем сейчас занят Георг (для Discord)."""
        try:
            if self.games.pvp is not None:
                return f"Играет в ПВП ⚔ · рейтинг {self.pet.pvp_rating}"  # только пока идёт дуэль
            if self.games.casino_window is not None:
                return "Играет в казино 🎰"
            if self.shop.window is not None:
                return "Ходит по магазину 🛒"
            status = (self.pet.mp_status or "").strip()  # «играет в Фрукты 🍎» и т.п.
            if status:
                return status[0].upper() + status[1:]
            if self.pet.sleeping:
                return "Спит 💤"
        except Exception:
            errorlog.silent()
        return "Ничего не делает"

    def _discord_status(self) -> DiscordStatus:
        """Состояние для Discord Rich Presence (читается из фонового потока)."""
        details = f"Уровень {self.pet.user_lvl} · Серия: {self.pet.login_streak} дн."
        state = self.current_activity()
        party_info = self.mp.get_discord_party_info() if hasattr(self, "mp") else None
        skin_id = self.pet.skin_name
        skin_def = SKINS_BY_ID.get(skin_id)
        # Маленькая иконка — текущий скин (картинка берётся прямо из репозитория игры на GitHub).
        small_image = f"https://raw.githubusercontent.com/rectusik/GeorgDesktop-Game/main/assets/texture/skins/{skin_id}/georg_idle1.png"
        small_text = f"Скин: {skin_def.title if skin_def else skin_id}"
        if not party_info:
            return DiscordStatus(details=details, state=state, small_image=small_image, small_text=small_text)

        party_id, join_secret = party_info
        current_players = len(self.mp.peers) + 1
        max_players = self.mp.max_players
        clamped_players = min(max(1, current_players), max_players)
        return DiscordStatus(
            details=details,
            state=state,
            party_id=party_id,
            party_size=(clamped_players, max_players),
            join_secret=join_secret if current_players < max_players else None,
            small_image=small_image,
            small_text=small_text,
        )

    def _is_busy_for_discord_join(self) -> str | None:
        if getattr(self.mp, "active", False):
            return "Вы уже находитесь в активном лобби."
        if getattr(self.games, "pvp", None) is not None and not getattr(self.games.pvp, "finished", False):
            return "Вы сейчас участвуете в дуэли ПВП."
        if self.games.is_playing():
            return "Вы сейчас заняты в мини-игре."
        return None

    def _on_discord_join_requested(self, secret: str) -> None:
        raw = secret.strip()
        if raw.lower().startswith("join:"):
            raw = raw[5:].strip()
        if raw.upper().startswith("GEORG-") or re.fullmatch(r"\d{4}", raw):
            if not PUBLIC_RELAY_URL.strip():
                self.ui.show_bubble(
                    "⚠️ Облачные комнаты не настроены в этой сборке.", duration_ms=5_000
                )
                return
            busy_reason = self._is_busy_for_discord_join()
            if busy_reason is not None:
                self.ui.show_bubble(
                    f"⚠️ Нельзя принять приглашение: {busy_reason}", duration_ms=5_000
                )
                return
            if self.mp.join_public_room(raw) is None:
                self.ui.show_bubble("⚠️ Неверный код онлайн-комнаты.", duration_ms=5_000)
            return
        if ":" not in raw:
            self.ui.show_bubble(
                "⚠️ Некорректное приглашение Discord. Проверьте Radmin VPN.",
                duration_ms=5_000,
            )
            return

        host_ip, _, port_part = raw.rpartition(":")
        host_ip = host_ip.strip()
        try:
            port = int(port_part.strip())
        except ValueError:
            self.ui.show_bubble(
                "⚠️ Некорректный порт в приглашении Discord. Проверьте Radmin VPN.",
                duration_ms=5_000,
            )
            return

        if not host_ip or not (1024 <= port <= 65535):
            self.ui.show_bubble(
                "⚠️ Неверный адрес или порт хоста. Проверьте Radmin VPN.",
                duration_ms=5_000,
            )
            return

        busy_reason = self._is_busy_for_discord_join()
        if busy_reason is not None:
            self.ui.show_bubble(
                f"⚠️ Нельзя принять приглашение: {busy_reason}",
                duration_ms=5_000,
            )
            return

        err = self.mp.connect_to_host(host_ip, port)
        if err:
            self.ui.show_bubble(
                f"⚠️ {err}. Проверьте Radmin VPN.",
                duration_ms=6_000,
            )

    @staticmethod
    def next_streak(last: str, today: str, streak: int, freezes: int) -> tuple[int, int, str]:
        """Серия на новый день. Возвращает (серия, заморозок осталось, исход: 'same'|'up'|'frozen'|'reset').

        Был вчера -> серия +1. Пропущен РОВНО один день: с заморозкой серия остаётся прежней (заморозка
        тратится), без неё — сброс в 0. Пропущено два дня и больше — сброс, заморозка не помогает.
        1 янв был, 2 пропуск, 3 янв: без заморозки серия 0, с заморозкой — то же число, а не сброс.
        """
        if not last or last == "0":
            return 0, freezes, "reset"
        if last == today:
            return streak, freezes, "same"
        try:
            gap = (datetime.datetime.strptime(today, "%Y%m%d").date() - datetime.datetime.strptime(last, "%Y%m%d").date()).days
        except ValueError:
            return 0, freezes, "reset"
        if gap <= 0:  # часы переведены назад: ничего не ломаем
            return streak, freezes, "same"
        if gap == 1:
            return streak + 1, freezes, "up"
        if gap == 2 and freezes > 0:
            return streak, freezes - 1, "frozen"
        return 0, freezes, "reset"

    def _check_streak_and_boosters(self) -> None:
        today = datetime.date.today().strftime("%Y%m%d")
        last = self.pet.last_login_date
        streak, freezes, outcome = self.next_streak(last, today, self.pet.login_streak, self.pet.streak_freezes)
        is_new_day = outcome in ("up", "frozen", "reset") and bool(last) and last != "0"

        self.pet.last_login_date = today
        self.pet.login_streak = streak
        self.pet.streak_freezes = freezes
        self.save_state()

        if outcome == "frozen":
            self.ui.show_bubble(
                f"🧊 Заморозка спасла серию! Ты пропустил день, но серия осталась: {streak} дн.\n"
                f"Заморозок осталось: {freezes}",
                duration_ms=6_000,
            )
            return  # за «спасённый» день бустер серии не даём

        if is_new_day and streak >= 3:
            if streak in STREAK_MILESTONES:
                self.pet.activate_booster(multiplier=9, duration_sec=1500)
                QMessageBox.information(
                    None,
                    f"🔱 ВЕХА! {streak} дней!",
                    f"{STREAK_MILESTONES[streak]}\n\n🚀 БУСТЕР x9 на 25 минут активирован!!",
                )
            elif streak >= 31:
                dur_sec = random.choice([1200, 600])
                self.pet.activate_booster(multiplier=4, duration_sec=dur_sec)
                QMessageBox.information(
                    None,
                    "🔥 БУСТЕР x4!",
                    f"Серия {streak} дней! Опыт x4 на {dur_sec // 60} минут! 🎉",
                )
            elif streak >= 7:
                self.pet.activate_booster(multiplier=3, duration_sec=600)
                QMessageBox.information(
                    None,
                    "🔥 БУСТЕР x3!",
                    f"Серия {streak} дней! Опыт x3 на 10 минут! 🎉",
                )
            else:
                self.pet.activate_booster(multiplier=2, duration_sec=300)
                QMessageBox.information(
                    None,
                    "🔥 БУСТЕР x2!",
                    f"Серия {streak} дней! Опыт x2 на 5 минут! 🎉",
                )

    def _check_user_name(self) -> None:
        if self.pet.user_name == "друг":
            name, ok = QInputDialog.getText(None, "Привет!", "Как тебя зовут?")
            name = name.strip() if ok else ""
            if not name:
                self.pet.user_name = "друг"
                self.save_state()
                return
            self._apply_name(name[:24], plain_greeting=True)
            self.save_state()

        if self.pet.user_name.lower() == "georg2026":
            self.pet.xp_discount = 3

    def _apply_name(self, name: str, plain_greeting: bool) -> None:
        """Ставит имя, промокод-скидку и показывает пасхалки (как при первом запуске)."""
        self.pet.user_name = name
        lower = name.lower()
        self.pet.xp_discount = 3 if lower == "georg2026" else 0
        if lower == "2.2":
            QMessageBox.information(None, "❗", "ДА КАК ТЫ НАШЁЛ ЭТУ ПАСХАЛКУ")
            if not self.pet.egg_16_given:
                self.pet.add_xp(5, raw=True)
                self.pet.egg_16_given = True
        elif lower in NAME_EASTER_EGGS:
            title, msg = NAME_EASTER_EGGS[lower]
            QMessageBox.information(None, title, msg)
        elif plain_greeting:
            QMessageBox.information(None, "Привет!", f"Рад тебя видеть, {name}!")

    def rename_user(self, new_name: str) -> bool:
        """Смена имени из окна статистики. False — имя некорректно (пустое)."""
        name = " ".join(new_name.split())[:24]
        if not name:
            return False
        if name != self.pet.user_name:
            self._apply_name(name, plain_greeting=False)
            self.save_state()
        self.ui.refresh_stats_window()
        return True

    # --- Мут ---

    def toggle_mute(self) -> None:
        self.pet.muted = not self.pet.muted
        self.pet.ignored_questions = 0
        self.save_state()
        if self.pet.muted:
            self.ui.show_bubble(
                "🔕 Не беспокоить: молчу — никаких фактов, вопросов и обид. "
                "Заговорю, только если сам попросишь.",
                duration_ms=4_500,
            )
        else:
            self.ui.show_bubble("🔊 Снова болтаю! Режим «Не беспокоить» выключен.", duration_ms=3_000)

    def speak_gate(self, reason: str, action) -> bool:
        """Если Георг замучен, а ты зовёшь его говорить (игра, факт, мандарин) — он сам размучивается
        и объясняет почему. True — действие отложено на пару секунд (пока читается объяснение)."""
        if not self.pet.muted:
            return False
        self.pet.muted = False
        self.save_state()
        self.ui.show_bubble(f"🔊 Я размучен: {reason}!", duration_ms=2_600)
        if getattr(self, "_menu_launching", False):
            action()
            return True
        QTimer.singleShot(2_800, action)
        return True

    def _on_fact_timer(self) -> None:
        if not self.pet.muted:
            self._say_fact()

    def show_fact_now(self) -> None:
        """Факт по запросу (меню / голос)."""
        self.pet.note_user_activity()
        if self.speak_gate("ты попросил факт", lambda: self._say_fact(by_request=True)):
            return
        self._say_fact(by_request=True)

    def _say_fact(self, by_request: bool = False) -> None:
        if self.pet.is_speaking or self.pet.sleeping:
            return
        fact = self.pet.random_fact()
        if not fact:
            return
        if by_request:
            self.pet.quest_event("fact")  # квесты «попросить факт» / «настроение или факт»
        self.pet.set_speaking(True)
        self.pet.mp_speech_bubble = fact
        self._fact_clear_timer.start(6_000)
        self.ui.show_bubble(fact, duration_ms=5_000, on_close=self._finish_speaking)

    def _finish_speaking(self) -> None:
        self.pet.set_speaking(False)

    def give_mandarin(self, from_name: str | None = None) -> str:
        """Накормить Георга. from_name — ник друга из мультиплеера (бесплатный мандарин от друга).

        Возвращает статус: ok | sleeping | busy | digesting (мандарин при этом не тратится).
        """
        if from_name is None:
            self.pet.note_user_activity()
        if from_name is None and self.speak_gate("ты дал мандарин", self.give_mandarin):
            return "busy"
        if self.pet.sleeping:
            return "sleeping"
        if self.pet.is_speaking and not self.pet.eating_now:
            if not self.ui.interrupt_text_bubble():
                return "busy"
            self._fact_clear_timer.stop()
            self.pet.clear_speech_bubble()
            self.pet.set_speaking(False)
        if self.pet.eating_now:
            return "busy"
        if self.pet.is_digesting:
            if from_name is None:
                self.ui.show_bubble(
                    f"Подожди, {self.pet.user_name}... Георг ещё переваривает! 😖", duration_ms=3_500
                )
            return "digesting"

        self.pet.fed_by = from_name
        self.pet.eating_now = True
        self.pet.mp_eating = True  # друзья видят, что Георг ест
        self.pet.mp_speech_bubble = random.choice(
            ["Ням-ням! 🍊", "Мандаринка! Вкуснятина 😋", "Ммм, сочный! 🍊", "Чав-чав-чав 😋"]
        )
        man_xp = 2 if self.pet.mandarin_bonus_active else 1
        self.pet.add_xp(man_xp)
        if from_name is None:
            self.pet.quest_event("feed")  # квест «покормить Георга мандарином» (кормим сами)
        self.pet.touch_interaction()
        self.pet.mandarin_count += 1
        self._feed_count += 1
        if self._feed_count >= self._burp_threshold:  # раз в 2–4 кормёжки
            self._feed_count = 0
            self._burp_threshold = random.randint(BURP_EVERY_MIN, BURP_EVERY_MAX)
            self._burp_pending = True
        self.pet.set_speaking(True)

        if self.pet.mandarin_count >= 10:
            self._overfed_pending = True
            self.pet.is_digesting = True
            self.pet.digest_timer.start(180_000)

        if random.randint(1, 5) == 3:
            self.pet.play_secret_anim(on_done=self._after_mandarin_anim)
        else:
            self.ui.set_frame(self.pet.eat_frame)
            QTimer.singleShot(3_000, self._after_mandarin_anim)
        return "ok"

    def feed_golden_mandarin(self) -> None:
        """Consume one golden mandarin only if the regular feeding action succeeds."""
        self.pet.note_user_activity()
        if self.pet.golden_tangerines <= 0:
            self.ui.show_bubble("У тебя нет золотых мандаринов.", duration_ms=2_500)
            return
        if self.speak_gate("ты дал золотой мандарин", self.feed_golden_mandarin):
            return
        if self.give_mandarin() != "ok":
            return
        self.pet.golden_tangerines -= 1
        self.save_state()
        self.ui.refresh_stats_window()

    # --- Звук ---

    def toggle_sound(self) -> None:
        """«🔇 Без звука» / «🔊 Вернуть звук»: настройка хранится в save.json (SoundEnabled)."""
        self.pet.sound_enabled = not self.pet.sound_enabled
        if not self.pet.sound_enabled:
            self._stop_sounds()
        self.save_state()
        self.ui.show_bubble(
            "🔊 Звук включён." if self.pet.sound_enabled else "🔇 Звук выключен.", duration_ms=2_500
        )

    def set_always_on_top(self, enabled: bool) -> None:
        self.pet.always_on_top = bool(enabled)
        self.ui.set_always_on_top(self.pet.always_on_top)
        self.save_state()

    def _stop_sounds(self) -> None:
        for effect in self._sound_effects.values():
            try:
                effect.stop()  # type: ignore[attr-defined]
            except Exception:
                errorlog.silent()

    def _play_burp(self) -> None:
        """Только звук (без бабла). Нет файла / нет звука / ошибка — тихо ничего не делаем."""
        if not self.pet.sound_enabled or not BURP_PATH.is_file():
            return
        try:
            self._play_sound_file(BURP_PATH, BURP_VOLUME)
        except Exception:
            errorlog.silent()

    def _play_sound_file(self, path: Path, volume: float = 1.0) -> None:
        """QSoundEffect (не блокирует UI); если недоступен или файл не открылся — winsound ASYNC."""
        try:
            from PyQt6.QtMultimedia import QSoundEffect
        except ImportError:
            self._winsound_fallback(path, volume)
            return
        effect = self._sound_effects.get(path)
        if effect is None:
            effect = QSoundEffect(self)
            effect.setSource(QUrl.fromLocalFile(str(path)))
            effect.setVolume(volume)
            self._sound_effects[path] = effect
        status = effect.status()
        if status == QSoundEffect.Status.Ready:
            effect.play()
        elif status == QSoundEffect.Status.Loading:  # первый запуск: играем, как только загрузится
            def on_status() -> None:
                st = effect.status()
                if st == QSoundEffect.Status.Loading:
                    return
                effect.statusChanged.disconnect(on_status)
                if st == QSoundEffect.Status.Ready and self.pet.sound_enabled:
                    effect.play()
                elif st == QSoundEffect.Status.Error:
                    self._winsound_fallback(path, volume)

            effect.statusChanged.connect(on_status)
        else:
            self._winsound_fallback(path, volume)

    def _quiet_copy(self, path: Path, volume: float) -> Path:
        """winsound не умеет менять громкость: делаем тихую копию 16-бит WAV во временной папке."""
        cached = self._quiet_wavs.get(path)
        if cached is not None and cached.is_file():
            return cached
        try:
            import array
            import tempfile
            import wave

            with wave.open(str(path), "rb") as src:
                params = src.getparams()
                frames = src.readframes(src.getnframes())
            if params.sampwidth != 2:
                return path  # нестандартный формат — играем как есть
            samples = array.array("h")
            samples.frombytes(frames)
            if sys.byteorder == "big":
                samples.byteswap()
            scaled = array.array("h", (int(v * volume) for v in samples))
            if sys.byteorder == "big":
                scaled.byteswap()
            out = Path(tempfile.gettempdir()) / f"georg_{path.stem}_quiet.wav"
            with wave.open(str(out), "wb") as dst:
                dst.setparams(params)
                dst.writeframes(scaled.tobytes())
            self._quiet_wavs[path] = out
            return out
        except Exception:
            return path

    def _winsound_fallback(self, path: Path, volume: float = 1.0) -> None:
        if sys.platform != "win32":
            return
        try:
            import winsound

            target = self._quiet_copy(path, volume) if volume < 1.0 else path
            winsound.PlaySound(str(target), winsound.SND_FILENAME | winsound.SND_ASYNC)
        except (ImportError, RuntimeError, OSError):
            errorlog.silent()

    def _after_mandarin_anim(self) -> None:
        if self._burp_pending:  # Георг доел — отрыжка (только звук)
            self._burp_pending = False
            self._play_burp()
        self.ui.set_frame(self.pet.idle_frame)
        self.pet.set_speaking(False)
        self.pet.eating_now = False
        self.pet.mp_eating = False
        QTimer.singleShot(1_500, self.pet.clear_speech_bubble)
        fed_by, self.pet.fed_by = self.pet.fed_by, None
        if fed_by and not self._overfed_pending:
            self.ui.show_bubble(f"🍊 Твоего Георга покормил {fed_by}!", duration_ms=4_500)
            return
        if self._overfed_pending:
            self._overfed_pending = False
            self.ui.show_bubble(
                f"Эээ, {self.pet.user_name}, ты меня перекармливаешь… *ик* "
                f"(Мандаринов: {self.pet.mandarin_count})",
                duration_ms=5_000,
            )
            return
        thanks = self.pet.random_thank()
        if thanks:
            self.ui.show_bubble(thanks, duration_ms=5_000)

    def set_theme(self, key: str) -> None:
        """Меняет тему и перекрашивает открытые окна, включая Лаймовую и Радужную."""
        key = themes.normalize_key(key)
        if key == self.theme_key:
            return
        self.theme_key = key
        themes.set_theme(key, self.app)
        self.save_state()
        self.ui.refresh_stats_window()
        self.ui.show_bubble(f"🎨 Тема: {themes.title_of(key)}", duration_ms=2_500)

    def configure_autosave(self) -> None:
        """Окошко «Настроить автосохранение»: каждые 2 / 5 / 10 / своё (1–29) мин или не сохранять."""
        dlg = QDialog(self.ui)
        dlg.setWindowTitle("💾 Автосохранение")
        dlg.setWindowFlags(
            Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTitleHint | Qt.WindowType.WindowCloseButtonHint
        )
        themes.sset(
            dlg,
            "QDialog { background: #FFFFD8; } QLabel, QRadioButton { color: #1E1E1E; } "
            "QSpinBox { background: #FFFFFF; color: #1E1E1E; border: 1px solid #999; padding: 2px 4px; }",
        )
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("Сохранять прогресс:"))
        current = self.pet.auto_save_minutes
        presets = [(2, "каждые 2 мин (по умолчанию)"), (5, "каждые 5 мин"), (10, "каждые 10 мин")]
        radios: list[tuple[int, QRadioButton]] = []
        for minutes, label in presets:
            rb = QRadioButton(label)
            rb.setChecked(current == minutes)
            lay.addWidget(rb)
            radios.append((minutes, rb))
        custom_row = QHBoxLayout()
        rb_custom = QRadioButton("своё:")
        spin = QSpinBox()
        spin.setRange(1, 29)
        spin.setSuffix(" мин")
        spin.setValue(current if current not in (0, 2, 5, 10) else 3)
        rb_custom.setChecked(current not in (0, 2, 5, 10))
        custom_row.addWidget(rb_custom)
        custom_row.addWidget(spin)
        custom_row.addStretch(1)
        lay.addLayout(custom_row)
        rb_off = QRadioButton("не сохранять")
        rb_off.setChecked(current == 0)
        lay.addWidget(rb_off)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        lay.addWidget(buttons)
        if not dlg.exec():
            return
        if rb_off.isChecked():
            minutes = 0
        elif rb_custom.isChecked():
            minutes = spin.value()
        else:
            minutes = next((m for m, rb in radios if rb.isChecked()), 2)
        self.pet.auto_save_minutes = minutes
        self._apply_autosave_timer()
        self.save_state()
        self.ui.refresh_stats_window()
        self.ui.show_bubble(
            "💾 Автосохранение выключено." if minutes == 0 else f"💾 Сохраняю каждые {minutes} мин.",
            duration_ms=2_500,
        )

    def toggle_voice(self) -> None:
        self.pet.voice_enabled = not self.pet.voice_enabled
        self.save_state()
        if self.pet.voice_enabled:
            self.voice.start()
            self.ui.show_bubble(
                "🎤 Голосовые команды включены!\n"
                "Скажи: фрукты, слова, курсор, охота, цуефа, казино, мандарин, спать, факт, "
                "стоять, «Георг ходи», «Георг проснись».",
                duration_ms=5_000,
            )
        else:
            self.voice.stop()
            self.ui.show_bubble("🎤 Голосовые команды отключены.", duration_ms=3_000)

    def _on_voice_failed(self, message: str) -> None:
        self.voice.stop()
        if self.pet.voice_enabled:
            self.pet.voice_enabled = False
            self.save_state()
        self.ui.show_bubble(f"🎤 {message}", duration_ms=6_000)

    def _on_voice_command_threadsafe(self, cmd: str) -> None:
        self.voice_command_signal.emit(cmd)

    def _handle_voice_command(self, cmd: str) -> None:
        cmd = cmd.strip().lower()
        if not cmd:
            return
        self.pet.note_user_activity()
        if cmd.startswith("rps:"):  # ход в «Камень, ножницы, бумага»
            self.games.submit_voice_rps(cmd[4:])
            return
        if self.games.word_game_active and cmd.startswith("word:"):
            self.games.submit_voice_word(cmd[5:])
            return

        mapping = {
            "фрукты": self.games.start_fruit_game,
            "слова": self.games.start_word_game,
            "лови": self.games.start_catch_mandarins,
            "курсор": self.games.start_catch_cursor,
            "охота": self.games.start_hunt_game,
            "цуефа": self.games.start_rps_game,
            "мандарин": self.give_mandarin,
            "спать": self.pet.force_sleep_now,
            "факт": self.show_fact_now,
            "казино": self.games.start_casino_game,
            "стоять": self._voice_stand,
            "ходить": self._voice_walk,
            "проснуться": self._voice_wake,
        }
        if cmd in mapping:
            mapping[cmd]()
        elif cmd == "георг":
            if self.pet.sleeping:
                self.pet.wake_up(show_wug=True)
            else:
                self.ui.show_bubble("Что? 🤔", duration_ms=2_000)

    def _voice_wake(self) -> None:
        """«Георг проснись / подъём / вставай»: будит, если он спит."""
        if self.pet.sleeping:
            self.pet.wake_up(show_wug=True)

    def _voice_stand(self) -> None:
        """«Стоять»: Георг замирает, если ещё не стоял."""
        if self.pet.is_standing:
            return
        self.pet.pause_walking(None)
        self.ui.show_bubble("Хорошо, стою! 🧍", duration_ms=2_000)

    def _voice_walk(self) -> None:
        """«Георг ходи / иди»: снова гуляет, если стоял."""
        if not self.pet.is_standing:
            return
        self.pet.resume_walking()
        self.ui.show_bubble("Пошёл гулять! 🚶", duration_ms=2_000)

    def quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self.pet.is_leaving = True
        self.ui.prepare_for_shutdown()
        self.pet.blink_loop_timer.stop()
        self.pet.blink_step_timer.stop()
        self.pet.clear_speech_bubble()
        self.ui.set_frame(self.pet.bye_frame)

        self._shutdown_visual_done = False
        self._shutdown_tasks_done = False
        name = self.pet.user_name.strip() or "друг"
        farewell = random.choice(
            (
                f"До свидания, {name}! Береги себя, увидимся! 👋",
                f"Пока, {name}! Было здорово провести время вместе! 👋",
                f"Пока-пока, {name}! До скорой встречи! 👋",
            )
        )
        self.ui.show_bubble(
            farewell,
            duration_ms=2_800,
            on_close=self._finish_visual_shutdown,
            allow_leaving=True,
        )
        try:
            self.save_state()
        except Exception as exc:
            errorlog.note("shutdown: save", exc)
        self._fact_clear_timer.stop()
        for timer in self.findChildren(QTimer):
            timer.stop()
        for timer in self.pet.findChildren(QTimer):
            timer.stop()
        QTimer.singleShot(0, self._run_shutdown_tasks)

    def _finish_visual_shutdown(self) -> None:
        self.ui.hide()
        self._shutdown_visual_done = True
        self._maybe_finish_shutdown()

    def _run_shutdown_tasks(self) -> None:
        steps = (
            ("multiplayer", lambda: self.mp.close_lobby(silent=True)),
            ("voice", self.voice.stop),
            ("discord", self._stop_discord),
            ("games", self.games.shutdown),
            ("shop", self.shop.shutdown),
            ("skins", self.skins.shutdown),
        )
        for name, step in steps:
            try:
                step()
            except Exception as exc:
                errorlog.note(f"shutdown: {name}", exc)

        workers = (
            self.mp._recv_thread,
            self.voice._thread,
            self.discord._thread if self.discord is not None else None,
        )

        def wait_for_workers() -> None:
            for worker in workers:
                if worker is not None and worker is not threading.current_thread():
                    worker.join(timeout=4.0)
            errorlog.finish()
            self.shutdown_finished.emit()

        threading.Thread(target=wait_for_workers, name="GeorgShutdown", daemon=True).start()

    def _on_shutdown_finished(self) -> None:
        self._shutdown_tasks_done = True
        self._maybe_finish_shutdown()

    def _maybe_finish_shutdown(self) -> None:
        if self._shutdown_visual_done and self._shutdown_tasks_done:
            self.app.quit()

    def quit_for_update(self) -> None:
        """Апдейтер уже запущен отдельным процессом: без прощаний сохраняемся и немедленно закрываем Георга."""
        shutdown_steps = (
            lambda: self.mp.close_lobby(silent=True),
            self.voice.stop,
            self._stop_discord,
            self.games.shutdown,
            self.shop.shutdown,
            self.skins.shutdown,
            self.save_state,
            errorlog.finish,
        )
        for step in shutdown_steps:
            try:
                step()
            except Exception:
                errorlog.silent()
        for widget in self.app.topLevelWidgets():  # Георг исчезает сразу
            widget.hide()
        self.app.quit()
        failsafe = threading.Timer(1.5, lambda: os._exit(0))  # если цикл событий завис — всё равно уходим
        failsafe.daemon = True
        failsafe.start()


def _join_code_from_args(args: list[str]) -> str | None:
    for index, argument in enumerate(args):
        if argument == "--join" and index + 1 < len(args):
            return args[index + 1].strip()
        if argument.startswith("--join="):
            return argument.partition("=")[2].strip()
        parsed = urlsplit(argument)
        if parsed.scheme.lower() == "georgdesktop" and parsed.netloc.lower() == "join":
            return unquote(parsed.path.lstrip("/")).strip()
    return None


def main() -> int:
    if UPDATER_FLAG in sys.argv:  # режим апдейтера: сразу окно обновления, питомца и папки не трогаем
        return run_updater_mode()
    # Дробные масштабы Windows (125%/150%) — без округления, чтобы спрайты были чёткими.
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    icon_path = ASSETS_DIR / "texture" / "georg.ico"  # иконка окон и диалогов (в exe её вшивает build_release.bat)
    if icon_path.is_file():
        from PyQt6.QtGui import QIcon

        app.setWindowIcon(QIcon(str(icon_path)))
    # Защита папки: до errorlog.init (он создаёт Errors/) и до _ensure_directories (assets/, backup/, Screenshots/).
    if is_unsafe_install_dir(ROOT_DIR):
        show_unsafe_dir_message(ROOT_DIR)
        return 0
    errorlog.init(ROOT_DIR, APP_VERSION)  # журнал ошибок сессии: Errors/log(дата).txt, только если что-то пошло не так
    try:
        controller = GeorgAppController(app)  # noqa: F841 (держим ссылку, пока работает app)
        join_code = _join_code_from_args(sys.argv[1:])
        if join_code:
            QTimer.singleShot(0, lambda code=join_code: controller.mp.join_public_room(code))
        code = app.exec()
    except Exception as exc:  # жёсткий краш: пишем журнал сразу, потом пробрасываем дальше
        errorlog.mark_crash(exc, "main")
        raise
    errorlog.finish()
    return code


if __name__ == "__main__":
    os.chdir(ROOT_DIR)
    sys.exit(main())