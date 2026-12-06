"""Темы оформления Георга: «Системная», Чёрный, Белый, Серый, Мягко оранжевый, Aero (светлая и тёмная).

Тема меняет цвета всех окон (панели игр, магазин, кейсы, статистика, чат, галерея скинов, баблы, меню,
диалоги) и подбирает шрифт. Как это устроено:

  • Во всех модулях стили по-прежнему написаны «родными» цветами (кремовый #FFFFD8, тёмно-синий #1A1A2E,
    золото #FFD700 и т.д.). Вместо widget.setStyleSheet(qss) модули зовут themes.sset(widget, qss):
    цвета в qss автоматически подменяются на цвета выбранной темы (по смыслу: фон / текст / рамка).
  • Исходный qss запоминается, поэтому смена темы перекрашивает уже открытые окна «на лету».
  • Семантические цвета (красный/зелёный статусы, цвета редкостей, шкала опыта) тема не трогает.
  • themes.set_theme(key, app) — меняет тему целиком: шрифт, общий qss приложения (меню, диалоги), все окна.

Файл кладётся рядом с games.py / ui.py (assets/code/).
"""

from __future__ import annotations

import re
import sys
import weakref
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QEvent, QObject, QTimer, Qt
from PyQt6.QtGui import QColor, QFont, QPalette
from PyQt6.QtWidgets import QApplication, QWidget


def _mix(c1: str, c2: str, t: float) -> str:
    """Смешивает два цвета: t=0 -> c1, t=1 -> c2."""
    a, b = QColor(c1), QColor(c2)
    return QColor(
        round(a.red() + (b.red() - a.red()) * t),
        round(a.green() + (b.green() - a.green()) * t),
        round(a.blue() + (b.blue() - a.blue()) * t),
    ).name().upper()


def _lin(c: float) -> float:
    c /= 255.0
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def _lum(color: str) -> float:
    q = QColor(color)
    return 0.2126 * _lin(q.red()) + 0.7152 * _lin(q.green()) + 0.0722 * _lin(q.blue())


def contrast(a: str, b: str) -> float:
    """Контраст WCAG двух цветов: 1 (нет) ... 21 (чёрное на белом). Читаемый текст — от 4,5."""
    la, lb = _lum(a), _lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def ensure_contrast(fg: str, bgs: list[str], minimum: float) -> str:
    """Подтягивает цвет текста так, чтобы он читался на ВСЕХ фонах bgs (контраст >= minimum).
    Оттенок сохраняется, цвет сдвигается к белому или чёрному — в ту сторону, где достаточно меньшего сдвига."""
    fg = QColor(fg).name().upper()
    if min(contrast(fg, bg) for bg in bgs) >= minimum:
        return fg
    best: str | None = None
    for target in ("#000000", "#FFFFFF"):
        for step in range(1, 21):
            cand = _mix(fg, target, step / 20.0)
            if min(contrast(cand, bg) for bg in bgs) >= minimum:
                if best is None or abs(QColor(cand).lightness() - QColor(fg).lightness()) < abs(
                    QColor(best).lightness() - QColor(fg).lightness()
                ):
                    best = cand
                break
    if best is not None:
        return best
    return max(("#000000", "#FFFFFF"), key=lambda t: min(contrast(t, bg) for bg in bgs))


@dataclass(frozen=True)
class Theme:
    key: str
    title: str
    emoji: str
    fonts: tuple[str, ...]  # зарезервировано: () = системный шрифт (автоподбор шрифта по темам убран)
    font_pt: int  # 0 = размер системного шрифта
    window: str  # фон окон
    surface: str  # кнопки (может быть градиентом)
    surface2: str  # карточки и вторичные панели
    hover: str  # кнопка под курсором
    border: str
    text: str
    text_dim: str
    input_bg: str  # поля ввода, дорожки, тёмные «колодцы»
    accent: str  # заливка акцентных кнопок
    on_accent: str  # текст на акценте
    accent_text: str  # акцентные заголовки (золото в оригинале)
    bubble_bg: str
    bubble_fg: str

    @property
    def accent_hover(self) -> str:
        return _mix(self.accent, "#FFFFFF", 0.18)

    @property
    def accent_press(self) -> str:
        return _mix(self.accent, "#000000", 0.16)

    @property
    def streak_border(self) -> str:
        """Обводка плашки серии: чуть отличается от фона окна (на любой теме)."""
        return _mix(self.window, self.text, 0.24)

    @property
    def streak_bg(self) -> str:
        return _mix(self.window, self.text, 0.06)

    @property
    def accent_light(self) -> str:
        return _mix(self.accent, "#FFFFFF", 0.4)


_AERO_BTN = (
    "qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #FFFFFF, stop:0.48 #EAF3FC, "
    "stop:0.5 #D3E4F6, stop:1 #E4EFFA)"
)

_AERO_DARK_BTN = (
    "qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #5A6B7E, stop:0.48 #3E4D5F, "
    "stop:0.5 #324152, stop:1 #3B4A5C)"
)

BUILTIN: dict[str, Theme] = {
    "black": Theme(
        "black", "Чёрный", "⚫", (), 0,
        window="#101010", surface="#1E1E1E", surface2="#262626", hover="#333333", border="#454545",
        text="#EAEAEA", text_dim="#9A9A9A", input_bg="#0A0A0A",
        accent="#6E6E6E", on_accent="#FFFFFF", accent_text="#DADADA",
        bubble_bg="#232323", bubble_fg="#F0F0F0",
    ),
    "white": Theme(
        "white", "Белый", "⚪", (), 0,
        window="#FFFFFF", surface="#F2F2F2", surface2="#ECECEC", hover="#DDDDDD", border="#B8B8B8",
        text="#1A1A1A", text_dim="#666666", input_bg="#FFFFFF",
        accent="#1A73E8", on_accent="#FFFFFF", accent_text="#1558B0",
        bubble_bg="#FFFFFF", bubble_fg="#1A1A1A",
    ),
    "gray": Theme(
        "gray", "Серый", "🔘", (), 0,
        window="#3F4247", surface="#50545A", surface2="#494C52", hover="#5E636A", border="#7A7F87",
        text="#F4F4F4", text_dim="#CBCFD5", input_bg="#2F3236",
        accent="#D9DEE5", on_accent="#23272B", accent_text="#FFFFFF",
        bubble_bg="#50545A", bubble_fg="#FFFFFF",
    ),
    "orange": Theme(
        "orange", "Мягко оранжевый", "🟠", (), 0,
        window="#FFCA85", surface="#FFDDB0", surface2="#FFD39B", hover="#FFEACB", border="#D18B3F",
        text="#4A2A0E", text_dim="#7A4C1F", input_bg="#FFF4E4",
        accent="#E8791A", on_accent="#FFFFFF", accent_text="#8F4709",
        bubble_bg="#FFDDB0", bubble_fg="#4A2A0E",
    ),
    "aero_white": Theme(
        "aero_white", "Aero (светлая)", "🪟", (), 0,
        window="#F5F9FD", surface=_AERO_BTN, surface2="#EAF2FB", hover="#D4E6F8", border="#8FB0D2",
        text="#0F2540", text_dim="#46628A", input_bg="#FFFFFF",
        accent="#3B8EDB", on_accent="#FFFFFF", accent_text="#1B5CA8",
        bubble_bg="#FFFFFF", bubble_fg="#0F2540",
    ),
    "aero_dark": Theme(
        "aero_dark", "Aero (тёмная)", "🪟", (), 0,
        window="#1C2733", surface=_AERO_DARK_BTN, surface2="#263444", hover="#33516F", border="#5D7EA0",
        text="#EAF2FA", text_dim="#A9BDD3", input_bg="#121A23",
        accent="#3B8EDB", on_accent="#FFFFFF", accent_text="#8EC3F5",
        bubble_bg="#27384A", bubble_fg="#EAF2FA",
    ),
    "lime": Theme(
        "lime", "Лаймовая", "🍋", (), 0,
        window="#E8F8C8", surface="#C2E882", surface2="#D5F0A5", hover="#B6DF70", border="#83B94A",
        text="#162E08", text_dim="#3E5D27", input_bg="#F4FBE8",
        accent="#4CAF15", on_accent="#FFFFFF", accent_text="#347D0B",
        bubble_bg="#D5F0A5", bubble_fg="#162E08",
    ),
    "rainbow": Theme(
        "rainbow", "Радужная", "🌈", (), 0,
        window="#F8E8F5", surface="#F5DCEB", surface2="#F2E0F5", hover="#EED9F0", border="#C99FC7",
        text="#30152F", text_dim="#65445F", input_bg="#FFF9FD",
        accent="#D78CC8", on_accent="#241322", accent_text="#753D70",
        bubble_bg="#F2E0F5", bubble_fg="#30152F",
    ),
}

# Старый ключ «aero» (сохранения 2.1.1) -> светлая версия.
THEME_ALIASES = {"aero": "aero_white"}

THEME_ORDER: tuple[str, ...] = (
    "system", "black", "white", "gray", "orange", "aero_white", "aero_dark", "lime", "rainbow"
)
DEFAULT_THEME = "system"
SYSTEM_TITLE = "Системная"

_system_theme: Theme | None = None
_system_font: QFont | None = None
_current: Theme | None = None
_widgets: "weakref.WeakSet[QWidget]" = weakref.WeakSet()
_cache: dict[tuple[Theme, str], str] = {}
_theme_listeners: list[weakref.WeakMethod] = []
_rainbow_hue = 0
_rainbow_themes: tuple[Theme, ...] | None = None
_rainbow_timer: QTimer | None = None
_rainbow_watcher: QObject | None = None
_ASSET_DIR = (
    Path(sys.executable).resolve().parent / "assets"
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[1]
)
_ICON_DIR = _ASSET_DIR / "icons"


def _surfaces(t: Theme) -> list[str]:
    """Фоны, на которых может лежать текст темы (у градиентной кнопки — её светлая и тёмная точки)."""
    btn = _HEX_RE.findall(t.surface) if t.surface.startswith("q") else [t.surface]
    return [t.window, t.surface2, t.hover, t.input_bg, *btn]


def _finalize(t: Theme) -> Theme:
    """Гарантирует читаемость: основной текст >= 7:1, слабый и акцентный >= 4,8:1, текст на акценте >= 4,5:1."""
    bgs = _surfaces(t)
    text = ensure_contrast(t.text, bgs, 7.0)
    dim = ensure_contrast(t.text_dim, bgs, 4.8)
    accent_text = ensure_contrast(t.accent_text, [t.window, t.surface2, t.input_bg], 4.8)
    accent_bgs = [t.accent, _mix(t.accent, "#FFFFFF", 0.18)]
    on_accent = ensure_contrast(t.on_accent, accent_bgs, 4.5)
    bubble_fg = ensure_contrast(t.bubble_fg, [t.bubble_bg], 7.0)
    return replace(t, text=text, text_dim=dim, accent_text=accent_text, on_accent=on_accent, bubble_fg=bubble_fg)


def _build_system_theme() -> Theme:
    """Цвета берутся из системной палитры Windows (светлая / тёмная — как настроена у пользователя)."""
    pal = QApplication.palette()
    window = pal.color(QPalette.ColorRole.Window).name().upper()
    text = pal.color(QPalette.ColorRole.WindowText).name().upper()
    base = pal.color(QPalette.ColorRole.Base).name().upper()
    button = pal.color(QPalette.ColorRole.Button).name().upper()
    highlight = pal.color(QPalette.ColorRole.Highlight).name().upper()
    on_highlight = pal.color(QPalette.ColorRole.HighlightedText).name().upper()
    dark = QColor(window).lightness() < 128
    border = _mix(window, text, 0.35)
    return _finalize(Theme(
        "system", SYSTEM_TITLE, "🪟", (), 0,
        window=window,
        surface=_mix(button, text, 0.04),
        surface2=_mix(window, text, 0.06),
        hover=_mix(button, highlight, 0.25),
        border=border,
        text=text,
        text_dim=_mix(text, window, 0.4),
        input_bg=base,
        accent=highlight,
        on_accent=on_highlight,
        accent_text=_mix(highlight, "#FFFFFF" if dark else "#000000", 0.2),
        bubble_bg=_mix(window, "#FFFFFF", 0.5) if not dark else _mix(window, "#FFFFFF", 0.12),
        bubble_fg=text,
    ))


# --- Карта «исходный цвет -> роль темы» (в зависимости от свойства qss) ---

_ROLES: dict[str, dict[str, tuple[str, ...]]] = {
    "text": {
        "text": ("#1E1E1E", "#000000", "#3E2723", "#4E342E", "#222222", "#FFFFFF", "#E8E8F4", "#DBDEE1",
                 "#F0F0F8", "#C8C8E0"),
        "text_dim": ("#555555", "#666666", "#777777", "#888888", "#8888AA", "#9999BB", "#B8B8D8", "#777799",
                     "#77779A", "#7A7AB0", "#777788", "#80848E", "#B5BAC1", "#A0A0AA", "#8E8E9C", "#666655", "#777766"),
        "accent_text": ("#FFD700", "#FFE680", "#FFF6B0", "#FFF2A0", "#B8860B", "#8A7A2A", "#7A6A00", "#8A6508",
                        "#FFE64D", "#FFEE88", "#F2C94C"),
        "on_accent": ("#1A1A2E",),
    },
    "bg": {
        "window": ("#FFFFD8", "#1A1A2E", "#121214", "#313338"),
        "surface": ("#FFFDF0", "#F5F5FF"),
        "input_bg": ("#FFFFFF", "#141426", "#18182C", "#1E1F22", "#FFF6B0"),
        "surface2": ("#22223F", "#2B2B52", "#2F2F5C", "#2A2540", "#20203A", "#2B2D31", "#383A40", "#35373C",
                     "#404249", "#FFFFE8", "#FFF6B8"),
        "hover": ("#F3E7A3", "#3A3A70", "#C5E1A5"),
        "streak_bg": ("#A1B2C4",),
        "accent": ("#FFD700", "#5865F2", "#93C572"),
        "accent_hover": ("#FFE64D", "#4752C4", "#AED581"),
        "accent_press": ("#E6BE00", "#4A4A90"),
        "bubble_bg": ("#FFFFD0",),
        "border": ("#999999", "#888888", "#3D3D70", "#4A4A80", "#4E342E"),
    },
    "border": {
        "border": ("#999999", "#888888", "#BBBBBB", "#CFC58A", "#D9C86A", "#8A7A9A", "#3D3D70", "#4A4A80",
                   "#5A5A9A", "#6A6AB0", "#444433", "#444466", "#333355", "#1E1F22", "#555544", "#3E2723"),
        "streak_border": ("#A1B2C3",),
        "accent": ("#FFD700", "#5865F2", "#689F38"),
        "accent_light": ("#FFEE88",),
    },
}


def _expand(hex_color: str) -> str:
    c = hex_color.upper()
    if len(c) == 4:
        c = "#" + "".join(ch * 2 for ch in c[1:])
    return c


_LOOKUP: dict[str, dict[str, str]] = {
    kind: {_expand(col): role for role, cols in roles.items() for col in cols}
    for kind, roles in _ROLES.items()
}

_NO_NUDGE = {"#0D2B12"}  # тёмный текст на зелёной кнопке «Подтвердить»: фон у него свой, не фон темы
_DECL_RE = re.compile(r"(?P<prop>[A-Za-z-]+)(?P<sep>\s*:\s*)(?P<val>[^;{}]*)")
_HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}\b|#[0-9A-Fa-f]{3}\b")


def _kind_of(prop: str) -> str | None:
    p = prop.lower()
    if p in ("color", "selection-color"):
        return "text"
    if p.startswith("background") or p == "selection-background-color":
        return "bg"
    if p.startswith("border"):
        return "border"
    return None


def current() -> Theme:
    global _current
    if _current is None:
        _current = theme_by_key(DEFAULT_THEME)
    return _current


def _get_system_theme() -> Theme:
    global _system_theme
    if _system_theme is None:
        _system_theme = _build_system_theme()
    return _system_theme


_final_cache: dict[str, Theme] = {}


def normalize_key(key: str) -> str:
    """Старые ключи тем -> актуальные; незнакомый ключ -> системная тема."""
    key = THEME_ALIASES.get(key, key)
    return key if key == "system" or key in BUILTIN else DEFAULT_THEME


def theme_by_key(key: str) -> Theme:
    key = THEME_ALIASES.get(key, key)
    if key == "system" or key not in BUILTIN:
        return _get_system_theme()
    if key == "rainbow":
        return _rainbow_theme(_rainbow_hue)
    if key not in _final_cache:
        _final_cache[key] = _finalize(BUILTIN[key])
    return _final_cache[key]


def _hsv_hex(hue: int, saturation: int, value: int) -> str:
    return QColor.fromHsv(hue % 360, saturation, value).name().upper()


def _build_rainbow_theme(hue: int) -> Theme:
    window = _hsv_hex(hue, 68, 255)
    surface = _hsv_hex(hue + 18, 60, 250)
    surface2 = _hsv_hex(hue + 8, 78, 244)
    hover = _hsv_hex(hue + 30, 82, 240)
    input_bg = _hsv_hex(hue + 4, 28, 255)
    bubble_bg = _hsv_hex(hue + 58, 64, 248)
    text_seed = _hsv_hex(hue + 180, 218, 56)
    text = ensure_contrast(text_seed, [window, surface, surface2, hover, input_bg, bubble_bg], 7.0)
    text_dim = ensure_contrast(_hsv_hex(hue + 180, 150, 100), [window, surface2, input_bg], 4.8)
    accent = _hsv_hex(hue, 150, 214)
    accent_text = ensure_contrast(text_seed, [window, surface2, input_bg], 7.0)
    on_accent = ensure_contrast("#FFFFFF", [accent, _mix(accent, "#FFFFFF", 0.18)], 4.5)
    bubble_fg = ensure_contrast(text_seed, [bubble_bg], 7.0)
    return Theme(
        "rainbow", "Радужная", "🌈", (), 0,
        window, surface, surface2, hover, _hsv_hex(hue + 180, 50, 165),
        text, text_dim, input_bg, accent, on_accent, accent_text, bubble_bg, bubble_fg,
    )


def _rainbow_palette() -> tuple[Theme, ...]:
    global _rainbow_themes
    if _rainbow_themes is None:
        _rainbow_themes = tuple(_build_rainbow_theme(hue) for hue in range(0, 360, 4))
    return _rainbow_themes


def _rainbow_theme(hue: int) -> Theme:
    return _rainbow_palette()[(hue % 360) // 4]


def register_theme_listener(callback: Callable[[], None]) -> None:
    """Register a bound widget callback for theme changes without retaining its owner."""
    _theme_listeners.append(weakref.WeakMethod(callback))


def _notify_theme_listeners() -> None:
    alive: list[weakref.WeakMethod] = []
    for callback_ref in _theme_listeners:
        callback = callback_ref()
        if callback is not None:
            try:
                callback()
            except RuntimeError:
                continue
            alive.append(callback_ref)
    _theme_listeners[:] = alive


def _visible_top_level_widgets() -> list[QWidget]:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return []
    return [
        widget
        for widget in app.topLevelWidgets()
        if widget.isVisible()
        and not widget.windowFlags() & Qt.WindowType.FramelessWindowHint
        and widget.windowType() != Qt.WindowType.ToolTip
    ]


def _visible_widgets_exist() -> bool:
    return bool(_visible_top_level_widgets())


def _apply_rainbow_window_qss(widget: QWidget, theme: Theme) -> None:
    try:
        stylesheet = widget.styleSheet()
        previous_suffix = getattr(widget, "_theme_rainbow_qss_suffix", "")
        base_stylesheet = (
            stylesheet[:-len(previous_suffix)]
            if previous_suffix and stylesheet.endswith(previous_suffix)
            else stylesheet
        )
        suffix = (
            '\nQWidget[_themeRainbowRoot="true"] { '
            f"background-color: {theme.window}; color: {theme.text}; "
            "}\n"
        )
        widget.setProperty("_themeRainbowRoot", True)
        updated_stylesheet = base_stylesheet + suffix
        if stylesheet != updated_stylesheet:
            widget.setStyleSheet(updated_stylesheet)
        widget._theme_rainbow_qss_suffix = suffix  # type: ignore[attr-defined]
    except RuntimeError:
        return


def _clear_rainbow_window_qss() -> None:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return
    for widget in app.topLevelWidgets():
        suffix = getattr(widget, "_theme_rainbow_qss_suffix", "")
        if not suffix:
            continue
        try:
            stylesheet = widget.styleSheet()
            if stylesheet.endswith(suffix):
                widget.setStyleSheet(stylesheet[:-len(suffix)])
            widget.setProperty("_themeRainbowRoot", None)
            del widget._theme_rainbow_qss_suffix  # type: ignore[attr-defined]
        except RuntimeError:
            continue


def _advance_rainbow() -> None:
    global _current, _rainbow_hue
    widgets = _visible_top_level_widgets()
    if not widgets:
        if _rainbow_timer is not None:
            _rainbow_timer.stop()
        _clear_rainbow_window_qss()
        return
    _rainbow_hue = (_rainbow_hue + 4) % 360
    _current = _rainbow_theme(_rainbow_hue)
    for widget in widgets:
        _apply_rainbow_window_qss(widget, _current)
    _notify_theme_listeners()


def _sync_rainbow_timer() -> None:
    if _rainbow_timer is None:
        return
    if current_key() == "rainbow" and _visible_widgets_exist():
        if not _rainbow_timer.isActive():
            _rainbow_timer.start()
    else:
        _rainbow_timer.stop()
        _clear_rainbow_window_qss()


class _RainbowVisibilityWatcher(QObject):
    def eventFilter(self, watched, event) -> bool:
        if event.type() in (QEvent.Type.Show, QEvent.Type.Hide):
            QTimer.singleShot(0, _sync_rainbow_timer)
        return False


def _ensure_rainbow_timer(app: QApplication) -> None:
    global _rainbow_timer, _rainbow_watcher
    if _rainbow_timer is None:
        _rainbow_timer = QTimer(app)
        _rainbow_timer.setInterval(150)
        _rainbow_timer.timeout.connect(_advance_rainbow)
    if _rainbow_watcher is None:
        _rainbow_watcher = _RainbowVisibilityWatcher(app)
        app.installEventFilter(_rainbow_watcher)
    _sync_rainbow_timer()


def title_of(key: str) -> str:
    key = THEME_ALIASES.get(key, key)
    return SYSTEM_TITLE if key == "system" else BUILTIN[key].title if key in BUILTIN else SYSTEM_TITLE


def recolor(qss: str, theme: Theme | None = None) -> str:
    """Подменяет «родные» цвета в qss на цвета темы. Незнакомые цвета (статусы, редкости) не трогает."""
    theme = theme or current()
    cache_key = (theme, qss)
    hit = _cache.get(cache_key)
    if hit is not None:
        return hit

    def fix_decl(m: re.Match) -> str:
        kind = _kind_of(m.group("prop"))
        if kind is None:
            return m.group(0)
        table = _LOOKUP[kind]

        def fix_hex(hm: re.Match) -> str:
            hexv = _expand(hm.group(0))
            role = table.get(hexv)
            if role:
                return getattr(theme, role)
            if kind == "text" and hexv not in _NO_NUDGE:  # цветной текст (статусы) должен читаться на фоне темы
                return ensure_contrast(hexv, [theme.window, theme.surface2, theme.input_bg], 4.5)
            return hm.group(0)

        return m.group("prop") + m.group("sep") + _HEX_RE.sub(fix_hex, m.group("val"))

    out = _DECL_RE.sub(fix_decl, qss)
    if len(_cache) > 800:
        _cache.clear()
    _cache[cache_key] = out
    return out


def sset(widget: QWidget, qss: str) -> None:
    """Вместо widget.setStyleSheet(qss): красит в цвета текущей темы и запоминает исходный qss на виджете,
    чтобы перекрасить его при смене темы (окна, открытые в этот момент, перекрашиваются «на лету»)."""
    styled = recolor(qss)
    try:
        if getattr(widget, "_theme_qss", None) != qss or widget.styleSheet() != styled:
            widget.setStyleSheet(styled)
    except RuntimeError:  # окно уже удалено
        return
    widget._theme_qss = qss  # type: ignore[attr-defined]
    widget._theme_slider_style = False  # type: ignore[attr-defined]
    _widgets.add(widget)


def slider_qss(theme: Theme | None = None) -> str:
    """Return a slider style whose filled track and handle follow the active theme."""
    theme = theme or current()
    return f"""
QSlider::groove:horizontal {{
    border: 1px solid {theme.border};
    height: 6px;
    background: {theme.input_bg};
    border-radius: 3px;
}}
QSlider::sub-page:horizontal {{
    background: {theme.accent};
    border: 1px solid {theme.border};
    height: 6px;
    border-radius: 3px;
}}
QSlider::handle:horizontal {{
    background: {theme.accent};
    border: 2px solid {theme.border};
    width: 14px;
    height: 14px;
    margin: -5px 0;
    border-radius: 7px;
}}
QSlider::handle:horizontal:hover {{ background: {theme.accent_hover}; }}
"""


def sset_slider(widget: QWidget) -> None:
    """Register a QSlider for live theme-aware styling."""
    try:
        styled = slider_qss()
        if getattr(widget, "_theme_slider_style", False) is not True or widget.styleSheet() != styled:
            widget.setStyleSheet(styled)
    except RuntimeError:
        return
    widget._theme_qss = None  # type: ignore[attr-defined]
    widget._theme_slider_style = True  # type: ignore[attr-defined]
    _widgets.add(widget)


def spinbox_qss(theme: Theme | None = None) -> str:
    """Return visible, theme-colored spinbox arrows and button surfaces."""
    theme = theme or current()
    color = theme.text.lstrip("#").lower()
    up_path = _ICON_DIR / f"spinbox_up_{color}.svg"
    down_path = _ICON_DIR / f"spinbox_down_{color}.svg"
    if not up_path.is_file() or not down_path.is_file():
        color = "000000" if QColor(theme.text).lightness() < 128 else "ffffff"
        up_path = _ICON_DIR / f"spinbox_up_{color}.svg"
        down_path = _ICON_DIR / f"spinbox_down_{color}.svg"
    up = up_path.resolve().as_posix()
    down = down_path.resolve().as_posix()
    return f"""
QSpinBox::up-button, QSpinBox::down-button {{
    subcontrol-origin: border;
    width: 18px;
    background: {theme.surface};
    border-left: 1px solid {theme.border};
}}
QSpinBox::up-button {{ subcontrol-position: top right; border-bottom: 1px solid {theme.border}; }}
QSpinBox::down-button {{ subcontrol-position: bottom right; }}
QSpinBox::up-arrow {{ image: url("{up}"); width: 12px; height: 8px; }}
QSpinBox::down-arrow {{ image: url("{down}"); width: 12px; height: 8px; }}
"""


def dialog_surface_qss() -> str:
    """Theme-aware surfaces for modeless dialogs and their scroll/tab containers."""
    return """
QDialog { background-color: #FFFFD8; color: #1E1E1E; }
QDialog QLabel, QDialog QCheckBox, QDialog QRadioButton { color: #1E1E1E; }
QDialog QScrollArea { background-color: #FFFFD8; border: none; }
QDialog QScrollArea QWidget#qt_scrollarea_viewport { background-color: #FFFFD8; }
QDialog QWidget#SettingsContent, QDialog QWidget#MultiplayerOnlineTab,
QDialog QWidget#MultiplayerLocalTab { background-color: #FFFFD8; color: #1E1E1E; }
QDialog QTabWidget, QDialog QTabWidget::pane {
    background-color: #FFFFD8; color: #1E1E1E; border: 1px solid #999999;
}
QDialog QTabBar::tab {
    background-color: #FFFDF0; color: #1E1E1E; border: 1px solid #999999; padding: 5px 9px;
}
QDialog QTabBar::tab:selected { background-color: #FFFFD8; }
"""


def _retheme_widgets() -> None:
    for w in list(_widgets):
        qss = getattr(w, "_theme_qss", None)
        slider_style = getattr(w, "_theme_slider_style", False)
        if qss is None and not slider_style:
            continue
        try:
            w.setStyleSheet(slider_qss() if slider_style else recolor(qss))
        except RuntimeError:
            continue


def app_qss(theme: Theme) -> str:
    """Общий стиль приложения: контекстное меню, диалоги, подсказки, поля ввода."""
    dark = QColor(theme.window).lightness() < 128
    # Тёмные темы: выделение серое (а не жёлтое/акцентное), светлые — акцентное. Везде скруглённое.
    sel_bg = _mix(theme.window, "#FFFFFF", 0.20) if dark else theme.accent
    sel_fg = theme.text if dark else theme.on_accent
    return f"""
QMenu {{ background-color: {theme.window}; color: {theme.text}; border: 1px solid {theme.border}; padding: 4px;
    border-radius: 8px; }}
QMenu::item {{ padding: 5px 24px 5px 12px; background: transparent; border-radius: 6px; margin: 1px 2px; }}
QMenu::item:selected {{ background-color: {sel_bg}; color: {sel_fg}; border-radius: 6px; }}
QMenu::item:disabled {{ color: {theme.text_dim}; }}
QMenu::separator {{ height: 1px; background: {theme.border}; margin: 4px 8px; }}
QDialog, QMessageBox, QInputDialog {{ background-color: {theme.window}; }}
QDialog QLabel, QMessageBox QLabel, QInputDialog QLabel, QDialog QCheckBox, QDialog QRadioButton {{ color: {theme.text}; }}
QDialog QPushButton, QMessageBox QPushButton {{ background: {theme.surface}; color: {theme.text}; border: 1px solid {theme.border};
    border-radius: 8px; padding: 5px 14px; min-width: 70px; }}
QDialog QPushButton:hover, QMessageBox QPushButton:hover {{ background: {theme.hover}; }}
QDialog QLineEdit, QInputDialog QLineEdit, QDialog QSpinBox {{ background: {theme.input_bg}; color: {theme.text};
    border: 1px solid {theme.border}; border-radius: 3px; padding: 3px;
    selection-background-color: {theme.accent}; selection-color: {theme.on_accent}; }}
{spinbox_qss(theme)}
QPushButton {{ background: {theme.surface}; color: {theme.text}; border: 1px solid {theme.border};
    border-radius: 8px; padding: 4px 10px; }}
QPushButton:hover {{ background: {theme.hover}; }}
QPushButton:disabled {{ color: {theme.text_dim}; }}
QToolTip {{ background-color: {theme.surface2}; color: {theme.text}; border: 1px solid {theme.border}; padding: 3px; }}
"""


def apply_font(app: QApplication, theme: Theme) -> None:
    global _system_font
    if _system_font is None:
        _system_font = QFont(app.font())
    app.setFont(_system_font)  # шрифт один для всех тем — системный


def font_family() -> str:
    """Основной шрифт темы (для баблов и надписей, где шрифт задан в коде)."""
    return (_system_font or QFont()).family()


def set_theme(key: str, app: QApplication | None = None) -> Theme:
    """Включает тему: шрифт, общий qss, перекраска всех уже открытых окон."""
    global _current
    if _system_theme is None:
        _get_system_theme()  # снимаем палитру ДО того, как наш qss что-то поменял
    theme = _rainbow_theme(_rainbow_hue) if key == "rainbow" else theme_by_key(key)
    _current = theme
    _cache.clear()
    app = app or QApplication.instance()
    if isinstance(app, QApplication):
        apply_font(app, theme)
        app.setStyleSheet(app_qss(theme))
    _retheme_widgets()
    _notify_theme_listeners()
    if isinstance(app, QApplication):
        if key == "rainbow":
            _ensure_rainbow_timer(app)
        elif _rainbow_timer is not None:
            _rainbow_timer.stop()
    if key != "rainbow":
        _clear_rainbow_window_qss()
    return theme


def current_key() -> str:
    return current().key
