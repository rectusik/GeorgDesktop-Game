"""Магазин Георга: покупки за Золотые мандарины (ЗМ).

Окно неблокирующее (без exec()), НЕ закрывается после покупки. Перед каждой
покупкой показывается панель подтверждения. Количество лота выбирается кнопками
«−» / «+» (можно зажать для быстрого набора) или «Макс».

Чтобы добавить новый лот, достаточно дописать ShopLot в список SHOP_LOTS.

Подключение (см. инструкцию в ответе):
  GeorgDesktop.py: self.shop = ShopController(controller=self, pet=self.pet, ui=self.ui)
  ui.py (меню):    menu.addAction("🏪 Магазин", ctrl.shop.open_shop)
"""

from __future__ import annotations

import themes

import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from pet import get_cached_sprite
from skins_data import RARITIES, SKINS
from ui import GoldenTangerineIconWidget, GoldShimmerLabel, available_geometry_for, clamp_to_screen

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController
    from pet import GeorgPetState
    from ui import GeorgUI

# --- Лоты ---

GALLERY_CARD_W = 214  # ширина плитки в режиме «Галерея»
SHOP_VIEWS = (
    ("gallery", "🖼 Галерея"),
    ("classic", "📜 Как в 2.1.1"),
    ("list", "📋 Список"),
)
SPINS_PER_ZM = 3  # 1 ЗМ = 3 спина казино

BOOSTER_MINUTES = 12  # длительность одной покупки бустера опыта (было 15: теперь бустеры складываются, поэтому короче)
CASE_PRICE_ZM = 9
GOLD_CASE_PRICE_ZM = 19
BOOSTER_MIN_MULT = 2
BOOSTER_MAX_MULT = 4


def plural(n: int, forms: tuple[str, str, str]) -> str:
    """Русское склонение: plural(2, ('спин', 'спина', 'спинов')) -> 'спина'."""
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return forms[1]
    return forms[2]


@dataclass(frozen=True)
class ShopLot:
    lot_id: str
    emoji: str
    title: str
    description: str
    price_zm: int  # цена за 1 штуку (в ЗМ); если есть options — берётся option_price
    price_text: str  # короткая строка про цену, например «1 ЗМ = 3 спина»
    reward_text: Callable[[int, int], str]  # (количество, вариант) -> «+15 спинов»
    grant: Callable[["GeorgPetState", int, int], None]  # выдать награду за qty штук (с вариантом)
    max_qty: int = 99  # 1 — количество не выбирается (скины)
    # Необязательный выбор варианта (например, множитель опыта x2…x4).
    options: tuple[int, ...] = ()
    option_caption: str = ""
    option_label: Callable[[int], str] | None = None
    option_price: Callable[[int], int] | None = None  # цена за 1 шт при данном варианте
    # Для разовых лотов (скины): уже куплено/получено?
    is_owned: Callable[["GeorgPetState"], bool] | None = None
    skin_id: str | None = None  # у скинов в иконке лота показывается georg_idle этого скина
    rarity_color: str | None = None  # цвет рамки иконки
    category: str = ""  # заголовок раздела магазина: «📦 Кейсы», «🎰 Казино», «🚀 Бустеры», «🎨 Скины»
    gold_shimmer: bool = False  # иконка на тёмно-золотом переливающемся фоне (золотой кейс)

    def unit_price(self, option: int = 0) -> int:
        if self.options and self.option_price is not None:
            return self.option_price(option)
        return self.price_zm


def _grant_spins(pet: "GeorgPetState", qty: int, option: int = 0) -> None:
    pet.casino_spins_left += SPINS_PER_ZM * qty


def _spins_reward_text(qty: int, option: int = 0) -> str:
    n = SPINS_PER_ZM * qty
    return f"+{n} {plural(n, ('спин', 'спина', 'спинов'))}"


def _booster_price(mult: int) -> int:
    return mult - 1  # x2 = 1 ЗМ, x3 = 2 ЗМ, x4 = 3 ЗМ


def _grant_booster(pet: "GeorgPetState", qty: int, mult: int) -> None:
    # Бустеры складываются: такой же множитель — время плюсуется, сильный включается сразу, слабый ждёт в запасе.
    pet.activate_booster(mult, BOOSTER_MINUTES * 60 * qty)


def _grant_cases(pet: "GeorgPetState", qty: int, option: int = 0) -> None:
    pet.cases += qty


def _grant_gold_cases(pet: "GeorgPetState", qty: int, option: int = 0) -> None:
    pet.gold_cases += qty


def _cases_reward_text(qty: int, option: int = 0) -> str:
    return f"+{qty} {plural(qty, ('кейс', 'кейса', 'кейсов'))}"


def _gold_cases_reward_text(qty: int, option: int = 0) -> str:
    return f"+{qty} {plural(qty, ('золотой кейс', 'золотых кейса', 'золотых кейсов'))}"


def _booster_reward_text(qty: int, mult: int) -> str:
    return f"Опыт x{mult} на {BOOSTER_MINUTES * qty} мин"


def _make_skin_lot(skin) -> ShopLot:  # type: ignore[no-untyped-def]
    rarity = RARITIES[skin.rarity]
    skin_id = skin.skin_id
    title = skin.title

    def grant(pet: "GeorgPetState", qty: int, option: int = 0) -> None:
        pet.grant_skin(skin_id)

    return ShopLot(
        lot_id=f"skin:{skin_id}",
        emoji=skin.emoji,
        title=f"Скин «{title}»",
        description=f"{rarity.title} скин для Георга. Появится в «Выбрать скин».",
        price_zm=int(skin.price_zm or 0),
        price_text=f"{skin.price_zm} ЗМ · {rarity.title}",
        reward_text=lambda qty, option=0, t=title: f"скин «{t}»",
        grant=grant,
        max_qty=1,
        is_owned=lambda pet, sid=skin_id: sid in pet.owned_skins,
        skin_id=skin_id,
        rarity_color=rarity.color2,
        category="🎨 Скины",
    )


SHOP_LOTS: list[ShopLot] = [
    ShopLot(
        lot_id="case_normal",
        emoji="📦",
        title="Кейс",
        description="Обычно 3 награды (редко 4–5): опыт, ЗМ, спины, бустеры, иногда скин. Редкая удача гарантирована.",
        price_zm=CASE_PRICE_ZM,
        price_text=f"{CASE_PRICE_ZM} ЗМ за кейс",
        reward_text=_cases_reward_text,
        grant=_grant_cases,
        category="📦 Кейсы",
    ),
    ShopLot(
        lot_id="case_gold",
        emoji="📦",
        title="Золотой кейс",
        description="4–6 наград (больше — реже). Последние 1–2 прокачаны сильнее первых, а после нескольких золотых без удачи следующий гарантирует легендарную награду.",
        price_zm=GOLD_CASE_PRICE_ZM,
        price_text=f"{GOLD_CASE_PRICE_ZM} ЗМ за кейс · чуть круче обычного",
        reward_text=_gold_cases_reward_text,
        grant=_grant_gold_cases,
        category="📦 Кейсы",
        rarity_color="#FFD36B",
        gold_shimmer=True,
    ),
    ShopLot(
        lot_id="casino_spins",
        emoji="🎟",
        title="Спины казино",
        description="Дополнительные прокрутки барабана в Казино Георга.",
        price_zm=1,
        price_text=f"1 ЗМ = {SPINS_PER_ZM} спина",
        reward_text=_spins_reward_text,
        grant=_grant_spins,
        category="🎰 Казино",
    ),
    ShopLot(
        lot_id="xp_booster",
        emoji="🚀",
        title=f"Бустер опыта ({BOOSTER_MINUTES} мин)",
        description=f"Множитель опыта на {BOOSTER_MINUTES} минут. Выбери x2, x3 или x4. Бустеры складываются: время не теряется.",
        price_zm=_booster_price(BOOSTER_MIN_MULT),
        price_text="x2 — 1 ЗМ · x3 — 2 ЗМ · x4 — 3 ЗМ",
        reward_text=_booster_reward_text,
        grant=_grant_booster,
        max_qty=20,
        options=tuple(range(BOOSTER_MIN_MULT, BOOSTER_MAX_MULT + 1)),
        option_caption="Множитель:",
        option_label=lambda m: f"x{m}",
        option_price=_booster_price,
        category="🚀 Бустеры",
    ),
]
# Скины: по лоту на каждый скин, у которого есть цена (классический выдан сразу).
SHOP_LOTS.extend(_make_skin_lot(skin) for skin in SKINS if skin.price_zm)

WINDOW_FLAGS = (
    Qt.WindowType.Window
    | Qt.WindowType.WindowStaysOnTopHint
    | Qt.WindowType.WindowTitleHint
    | Qt.WindowType.WindowCloseButtonHint
)

SHOP_STYLE = """
QWidget#ShopPanel { background-color: #1a1a2e; }
QLabel { color: #E8E8F4; }
QLabel#ShopTitle { font-size: 20px; font-weight: bold; color: #FFD700; }
QLabel#ShopSubtitle { font-size: 12px; color: #9999BB; }
QLabel#Chip {
    font-size: 14px; font-weight: bold; color: #FFFFFF; background-color: #2b2b52;
    border: 1px solid #FFD700; border-radius: 12px; padding: 4px 12px;
}
QLabel#ChipSpins {
    font-size: 14px; font-weight: bold; color: #FFFFFF; background-color: #2b2b52;
    border: 1px solid #5a5a9a; border-radius: 12px; padding: 4px 12px;
}
QFrame#ChipBox {
    background-color: #2b2b52; border: 1px solid #FFD700; border-radius: 12px;
}
QScrollArea { background: transparent; border: none; }
QScrollArea > QWidget > QWidget { background: transparent; }
QScrollBar:vertical { background: #141426; width: 10px; border-radius: 5px; }
QScrollBar::handle:vertical { background: #4a4a80; border-radius: 5px; min-height: 24px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }

QFrame#LotCard {
    background-color: #22223f; border: 1px solid #3d3d70; border-radius: 12px;
}
QFrame#LotCard:hover { border: 1px solid #6a6ab0; }
QFrame#LotCard[compact="true"] QLabel#LotTitle { font-size: 14px; }
QFrame#LotCard[compact="true"] QPushButton#StepBtn {
    min-width: 26px; max-width: 26px; min-height: 26px; max-height: 26px;
    border-radius: 13px; font-size: 15px;
}
QFrame#LotCard[compact="true"] QLabel#QtyValue {
    font-size: 14px; min-width: 34px; padding: 1px 4px;
}
QFrame#LotCard[compact="true"] QLabel#QtyValue[optionValue="true"] {
    font-size: 12px; min-width: 0px; padding: 1px 4px;
}
QFrame#LotCard[compact="true"] QPushButton#MaxBtn { padding: 3px 7px; font-size: 11px; }
QFrame#LotCard[mode="list"] QLabel#LotDesc { font-size: 11px; }
QFrame#LotCard[mode="list"] QLabel#Total,
QFrame#LotCard[mode="list"] QLabel#TotalBad,
QFrame#LotCard[mode="gallery"] QLabel#Total,
QFrame#LotCard[mode="gallery"] QLabel#TotalBad { font-size: 12px; }
QFrame#LotCard[mode="list"] QPushButton#BuyBtn { padding: 6px 10px; font-size: 13px; }
QFrame#LotCard[mode="list"] QLabel#LotIconSm { font-size: 21px; }
QFrame#LotCard[mode="gallery"] QLabel#LotIconSm { font-size: 29px; }
QFrame#LotCard QLabel#LotIconGold { font-size: 33px; }
QFrame#LotCard[mode="list"] QLabel#LotIconGold { font-size: 21px; }
QFrame#LotCard[mode="gallery"] QLabel#LotIconGold { font-size: 29px; }
QLabel#LotIcon {
    font-size: 34px; background-color: #2f2f5c; border: 2px solid #FFD700;
    border-radius: 12px; min-width: 64px; max-width: 64px; min-height: 64px; max-height: 64px;
}
QLabel#LotIconSm {
    font-size: 22px; background-color: #2f2f5c; border: 2px solid #FFD700; border-radius: 10px;
}
QLabel#LotIconGold { border: 2px solid #E0B040; border-radius: 12px; }
QPushButton#ModeBtn {
    font-size: 12px; font-weight: bold; color: #E8E8F4; background-color: #2b2b52;
    border: 1px solid #5a5a9a; border-radius: 10px; padding: 5px 12px;
}
QPushButton#ModeBtn:hover { background-color: #3a3a70; }
QPushButton#ModeBtn:checked { color: #1a1a2e; background-color: #FFD700; border: 1px solid #FFEE88; }
QLabel#LotTitle { font-size: 16px; font-weight: bold; color: #FFD700; }
QLabel#LotDesc { font-size: 12px; color: #B8B8D8; }
QLabel#PriceBadge {
    font-size: 12px; font-weight: bold; color: #1a1a2e; background-color: #FFD700;
    border-radius: 8px; padding: 2px 8px;
}
QFrame#Sep { background-color: #3d3d70; max-height: 1px; min-height: 1px; border: none; }
QLabel#QtyCaption { font-size: 12px; color: #B8B8D8; }
QLabel#QtyValue {
    font-size: 18px; font-weight: bold; color: #FFFFFF; background-color: #141426;
    border: 1px solid #4a4a80; border-radius: 8px; min-width: 56px; padding: 3px 6px;
}
QPushButton#StepBtn {
    font-size: 18px; font-weight: bold; color: #FFD700; background-color: #2b2b52;
    border: 1px solid #FFD700; border-radius: 16px;
    min-width: 32px; max-width: 32px; min-height: 32px; max-height: 32px; padding: 0;
}
QPushButton#StepBtn:hover { background-color: #3a3a70; }
QPushButton#StepBtn:pressed { background-color: #4a4a90; }
QPushButton#StepBtn:disabled { color: #666655; border-color: #444433; background-color: #20203a; }
QPushButton#MaxBtn {
    font-size: 12px; font-weight: bold; color: #FFD700; background-color: #2b2b52;
    border: 1px solid #FFD700; border-radius: 8px; padding: 6px 10px;
}
QPushButton#MaxBtn:hover { background-color: #3a3a70; }
QPushButton#MaxBtn:disabled { color: #666655; border-color: #444433; background-color: #20203a; }
QLabel#Total { font-size: 14px; font-weight: bold; color: #FFE680; }
QLabel#TotalBad { font-size: 14px; font-weight: bold; color: #FF7B7B; }
QPushButton#BuyBtn {
    font-size: 14px; font-weight: bold; color: #1a1a2e; background-color: #FFD700;
    border: 1px solid #FFEE88; border-radius: 8px; padding: 8px 18px;
}
QPushButton#BuyBtn:hover { background-color: #FFE64D; }
QPushButton#BuyBtn:pressed { background-color: #E6BE00; }
QPushButton#BuyBtn:disabled { color: #777766; background-color: #3a3a50; border-color: #4a4a60; }

QFrame#ConfirmBox {
    background-color: #2a2540; border: 2px solid #FFD700; border-radius: 12px;
}
QLabel#ConfirmTitle { font-size: 15px; font-weight: bold; color: #FFD700; }
QLabel#ConfirmText { font-size: 13px; color: #FFFFFF; }
QPushButton#YesBtn {
    font-size: 14px; font-weight: bold; color: #0d2b12; background-color: #6EE07A;
    border: 1px solid #A8F0B0; border-radius: 8px; padding: 8px 16px;
}
QPushButton#YesBtn:hover { background-color: #86EE91; }
QPushButton#NoBtn {
    font-size: 14px; font-weight: bold; color: #FFFFFF; background-color: #4a3a5a;
    border: 1px solid #8a7a9a; border-radius: 8px; padding: 8px 16px;
}
QPushButton#NoBtn:hover { background-color: #5a4a6a; }

QLabel#CategoryHeader {
    font-size: 15px; font-weight: bold; color: #FFD700; padding: 8px 2px 2px 2px;
    border-bottom: 1px solid #3d3d70;
}
QLabel#Status { font-size: 13px; font-weight: bold; padding: 2px 4px; }
QLabel#Hint { font-size: 11px; color: #77779A; }
"""


# --- Карточка лота ---


class LotCard(QFrame):
    """Карточка одного лота: описание, выбор количества, итог и кнопка «Купить»."""

    buy_requested = pyqtSignal(object, int, int)  # (ShopLot, количество, вариант)

    def __init__(
        self,
        lot: ShopLot,
        skins_dir: Path | None = None,
        parent: QWidget | None = None,
        mode: str = "classic",
    ) -> None:
        """mode: classic — как в 2.1.1 (крупная карточка), list — компактная строка, gallery — плитка для сетки."""
        super().__init__(parent)
        self.setObjectName("LotCard")
        self.lot = lot
        self.mode = mode
        compact = mode != "classic"
        self.setProperty("compact", compact)
        self.setProperty("mode", mode)
        self.qty = 1
        self.option = lot.options[0] if lot.options else 0
        self.balance = 0
        self.owned = False
        self._locked = False

        # --- Иконка ---
        icon_size = {"classic": 64, "list": 42, "gallery": 56}.get(mode, 64)
        if lot.gold_shimmer:  # золотой кейс: обычный 📦 на тёмно-золотом переливающемся фоне
            icon: QLabel = GoldShimmerLabel(lot.emoji, radius=12 if not compact else 10)
            icon.setObjectName("LotIconGold")
            icon.setFixedSize(icon_size, icon_size)
        else:
            icon = QLabel(lot.emoji)
            icon.setObjectName("LotIcon" if mode == "classic" else "LotIconSm")
            if compact:
                icon.setFixedSize(icon_size, icon_size)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if lot.skin_id and skins_dir is not None:
            sprite_path = Path(skins_dir) / lot.skin_id / "georg_idle1.png"
            if sprite_path.exists():
                screen = QGuiApplication.primaryScreen()
                dpr = screen.devicePixelRatio() if screen else 1.0
                icon.setText("")
                icon.setPixmap(get_cached_sprite(Path(skins_dir), lot.skin_id, "georg_idle1.png", min(56, icon_size - 6), dpr))
        if lot.rarity_color:
            obj = icon.objectName()
            themes.sset(icon, f"QLabel#{obj} {{ border: 2px solid {lot.rarity_color}; }}")

        # --- Текстовые блоки ---
        title = QLabel(lot.title)
        title.setObjectName("LotTitle")
        desc = QLabel(lot.description)
        desc.setObjectName("LotDesc")
        desc.setWordWrap(True)
        badge = QLabel(lot.price_text)
        badge.setObjectName("PriceBadge")
        if compact:
            self.setToolTip(lot.description)

        # --- Выбор варианта (множитель бустера и т.п.) ---
        self.opt_box: QWidget | None = None
        if lot.options:
            self.opt_box = QWidget()
            opt_row = QHBoxLayout(self.opt_box)
            opt_row.setContentsMargins(0, 0, 0, 0)
            opt_row.setSpacing(6 if compact else 8)
            self.btn_opt_minus = self._make_step_button("−")
            self.opt_lbl = QLabel("")
            self.opt_lbl.setObjectName("QtyValue")
            self.opt_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.btn_opt_plus = self._make_step_button("+")
            self.btn_opt_minus.clicked.connect(lambda: self._step_option(-1))
            self.btn_opt_plus.clicked.connect(lambda: self._step_option(+1))
            if not compact:
                opt_caption = QLabel(lot.option_caption or "Вариант:")
                opt_caption.setObjectName("QtyCaption")
                opt_row.addWidget(opt_caption)
                opt_row.addStretch(1)
            self.opt_lbl.setProperty("optionValue", True)
            opt_row.addWidget(self.btn_opt_minus)
            opt_row.addWidget(self.opt_lbl, 1 if compact else 0)
            opt_row.addWidget(self.btn_opt_plus)

        # --- Количество ---
        self.qty_box = QWidget()
        qty_row = QHBoxLayout(self.qty_box)
        qty_row.setContentsMargins(0, 0, 0, 0)
        qty_row.setSpacing(6 if compact else 8)
        self.btn_minus = self._make_step_button("−")
        self.qty_lbl = QLabel("1")
        self.qty_lbl.setObjectName("QtyValue")
        self.qty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.btn_plus = self._make_step_button("+")
        self.btn_max = QPushButton("Макс")
        self.btn_max.setObjectName("MaxBtn")
        self.btn_max.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_minus.clicked.connect(lambda: self._step(-1))
        self.btn_plus.clicked.connect(lambda: self._step(+1))
        self.btn_max.clicked.connect(self._set_max)
        if not compact:
            caption = QLabel("Количество:")
            caption.setObjectName("QtyCaption")
            qty_row.addWidget(caption)
            qty_row.addStretch(1)
        qty_row.addWidget(self.btn_minus)
        qty_row.addWidget(self.qty_lbl)
        qty_row.addWidget(self.btn_plus)
        qty_row.addWidget(self.btn_max)
        self.qty_box.setVisible(lot.max_qty > 1)  # у разовых лотов (скины) количества нет

        self.total_lbl = QLabel("")
        self.total_lbl.setObjectName("Total")
        self.total_lbl.setWordWrap(True)
        self.buy_btn = QPushButton("🛒 Купить")
        self.buy_btn.setObjectName("BuyBtn")
        self.buy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.buy_btn.clicked.connect(lambda: self.buy_requested.emit(self.lot, self.qty, self.option))

        # --- Раскладка по режиму ---
        if mode == "list":
            row = QHBoxLayout(self)
            row.setContentsMargins(10, 6, 10, 6)
            row.setSpacing(10)
            row.addWidget(icon)
            col = QVBoxLayout()
            col.setSpacing(2)
            col.addWidget(title)
            desc.setWordWrap(False)
            desc.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            col.addWidget(desc)
            if self.opt_box is not None:
                col.addWidget(self.opt_box)
            row.addLayout(col, 1)
            row.addWidget(self.qty_box)
            self.total_lbl.setMaximumWidth(170)
            row.addWidget(self.total_lbl)
            self.buy_btn.setMinimumWidth(96)
            row.addWidget(self.buy_btn)
        elif mode == "gallery":
            self.setFixedWidth(GALLERY_CARD_W)
            root = QVBoxLayout(self)
            root.setContentsMargins(10, 10, 10, 10)
            root.setSpacing(6)
            root.addWidget(icon, alignment=Qt.AlignmentFlag.AlignHCenter)
            title.setAlignment(Qt.AlignmentFlag.AlignCenter)
            title.setWordWrap(True)
            root.addWidget(title)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge.setWordWrap(True)
            root.addWidget(badge)
            if self.opt_box is not None:
                root.addWidget(self.opt_box)
            root.addWidget(self.qty_box)
            self.total_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            root.addWidget(self.total_lbl)
            root.addStretch(1)
            root.addWidget(self.buy_btn)
        else:  # classic — как в 2.1.1
            root = QVBoxLayout(self)
            root.setContentsMargins(14, 12, 14, 12)
            root.setSpacing(10)
            top = QHBoxLayout()
            top.setSpacing(12)
            top.addWidget(icon)
            info = QVBoxLayout()
            info.setSpacing(3)
            badge_row = QHBoxLayout()
            badge_row.addWidget(badge)
            badge_row.addStretch(1)
            info.addWidget(title)
            info.addWidget(desc)
            info.addLayout(badge_row)
            top.addLayout(info, 1)
            root.addLayout(top)
            sep = QFrame()
            sep.setObjectName("Sep")
            sep.setFrameShape(QFrame.Shape.HLine)
            root.addWidget(sep)
            if self.opt_box is not None:
                root.addWidget(self.opt_box)
            root.addWidget(self.qty_box)
            bottom = QHBoxLayout()
            bottom.setSpacing(10)
            bottom.addWidget(self.total_lbl, 1)
            bottom.addWidget(self.buy_btn)
            root.addLayout(bottom)

        self._refresh()

    @staticmethod
    def _make_step_button(text: str) -> QPushButton:
        btn = QPushButton(text)
        btn.setObjectName("StepBtn")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setAutoRepeat(True)  # зажал — число быстро меняется
        btn.setAutoRepeatDelay(350)
        btn.setAutoRepeatInterval(70)
        return btn

    def max_qty(self) -> int:
        """Максимум, который можно выбрать (не меньше 1, чтобы было что показывать)."""
        affordable = self.balance // max(1, self.lot.unit_price(self.option))
        return max(1, min(self.lot.max_qty, affordable))

    def total_price(self) -> int:
        return self.lot.unit_price(self.option) * self.qty

    def set_owned(self, owned: bool) -> None:
        if owned != self.owned:
            self.owned = owned
            self._refresh()

    def _step_option(self, delta: int) -> None:
        if self._locked or not self.lot.options:
            return
        opts = self.lot.options
        idx = max(0, min(len(opts) - 1, opts.index(self.option) + delta))
        self.option = opts[idx]
        self.qty = max(1, min(self.qty, self.max_qty()))
        self._refresh()

    def set_balance(self, balance: int) -> None:
        self.balance = balance
        self.qty = max(1, min(self.qty, self.max_qty()))
        self._refresh()

    def set_locked(self, locked: bool) -> None:
        self._locked = locked
        self._refresh()

    def reset_qty(self) -> None:
        self.qty = 1
        self._refresh()

    def _step(self, delta: int) -> None:
        if self._locked:
            return
        self.qty = max(1, min(self.max_qty(), self.qty + delta))
        self._refresh()

    def _set_max(self) -> None:
        if self._locked:
            return
        self.qty = self.max_qty()
        self._refresh()

    def _refresh(self) -> None:
        total = self.total_price()
        can_afford = self.balance >= total
        top = self.max_qty()
        self.qty_lbl.setText(str(self.qty))
        self.btn_minus.setEnabled(not self._locked and self.qty > 1)
        self.btn_plus.setEnabled(not self._locked and self.qty < top)
        self.btn_max.setEnabled(not self._locked and self.qty < top)
        if self.opt_box is not None:
            opts = self.lot.options
            label = self.lot.option_label(self.option) if self.lot.option_label else str(self.option)
            price = self.lot.unit_price(self.option)
            self.opt_lbl.setText(f"{label} · {price} ЗМ")
            self.btn_opt_minus.setEnabled(not self._locked and self.option != opts[0])
            self.btn_opt_plus.setEnabled(not self._locked and self.option != opts[-1])

        if self.owned:
            self.total_lbl.setObjectName("Total")
            self.total_lbl.setText("Уже куплено ✔")
            self.buy_btn.setEnabled(False)
            self.buy_btn.setText("✔ Куплено")
        else:
            reward = self.lot.reward_text(self.qty, self.option)
            if can_afford:
                self.total_lbl.setObjectName("Total")
                self.total_lbl.setText(f"Итого: {total} ЗМ → {reward}")
            else:
                self.total_lbl.setObjectName("TotalBad")
                self.total_lbl.setText(
                    f"Итого: {total} ЗМ → {reward}\nНе хватает: {total - self.balance} ЗМ"
                )
            self.buy_btn.setEnabled(not self._locked and can_afford)
            self.buy_btn.setText("🛒 Купить" if can_afford else "🔒 Не хватает ЗМ")
        # Смена objectName требует переприменения стиля.
        self.total_lbl.style().unpolish(self.total_lbl)
        self.total_lbl.style().polish(self.total_lbl)


# --- Окно магазина ---


class ShopWindow(QWidget):
    """Окно магазина. Не закрывается после покупки; покупка — только после подтверждения."""

    closed = pyqtSignal()

    def __init__(self, shop: "ShopController") -> None:
        super().__init__()
        self.shop = shop
        self.pet = shop.pet
        self.setObjectName("ShopPanel")
        self.setWindowTitle("🏪 Магазин Георга")
        self.setWindowFlags(WINDOW_FLAGS)
        themes.sset(self, SHOP_STYLE)
        self.setMinimumSize(470, 460)

        self._closed_emitted = False
        self._pending: tuple[ShopLot, int, int] | None = None
        self.cards: list[LotCard] = []
        view = str(getattr(self.pet, "shop_view", "gallery"))
        self.view_mode = view if view in dict(SHOP_VIEWS) else "gallery"
        self._items: list[tuple[str, QWidget]] = []  # ("header"|"card", виджет) в порядке показа
        self._grid_cols = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 12)
        root.setSpacing(10)

        # Шапка: название + баланс.
        head = QHBoxLayout()
        head.setSpacing(10)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        title = QLabel("🏪 Магазин Георга")
        title.setObjectName("ShopTitle")
        subtitle = QLabel("Все цены — в Золотых мандаринах")
        subtitle.setObjectName("ShopSubtitle")
        titles.addWidget(title)
        titles.addWidget(subtitle)
        head.addLayout(titles)
        head.addStretch(1)

        balance_box = QFrame()
        balance_box.setObjectName("ChipBox")
        bb = QHBoxLayout(balance_box)
        bb.setContentsMargins(10, 3, 12, 3)
        bb.setSpacing(6)
        texture = Path(self.pet.root_dir) / "assets" / "texture" / "currency" / "golden_tangerine.png"
        if texture.exists():
            bb.addWidget(GoldenTangerineIconWidget(texture, balance_box))
        else:
            fallback = QLabel("🍊")
            themes.sset(fallback, "font-size: 16px; background: transparent; border: none;")
            bb.addWidget(fallback)
        self.balance_lbl = QLabel("0 ЗМ")
        themes.sset(self.balance_lbl, 
            "font-size: 14px; font-weight: bold; color: #FFFFFF; background: transparent; border: none;"
        )
        bb.addWidget(self.balance_lbl)
        head.addWidget(balance_box)

        self.spins_lbl = QLabel("🎟 0")
        self.spins_lbl.setObjectName("ChipSpins")
        self.spins_lbl.setToolTip("Спинов казино у тебя сейчас")
        head.addWidget(self.spins_lbl)
        root.addLayout(head)

        # Режим показа товаров: галерея / как в 2.1.1 / список (запоминается).
        modes = QHBoxLayout()
        modes.setSpacing(6)
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        for key, label in SHOP_VIEWS:
            btn = QPushButton(label)
            btn.setObjectName("ModeBtn")
            btn.setCheckable(True)
            btn.setChecked(key == self.view_mode)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=key: self.set_view_mode(k))
            self._mode_group.addButton(btn)
            modes.addWidget(btn)
        modes.addStretch(1)
        root.addLayout(modes)

        # Лоты (с прокруткой). Раскладка зависит от режима: сетка плиток или столбец карточек.
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setMinimumHeight(250)
        self.scroll.viewport().installEventFilter(self)  # ширина области решает число колонок в галерее
        root.addWidget(self.scroll, 1)
        self._build_lots()

        # Панель подтверждения (появляется после нажатия «Купить»).
        self.confirm_box = QFrame()
        self.confirm_box.setObjectName("ConfirmBox")
        cb = QVBoxLayout(self.confirm_box)
        cb.setContentsMargins(14, 10, 14, 12)
        cb.setSpacing(8)
        confirm_title = QLabel("Подтвердить покупку?")
        confirm_title.setObjectName("ConfirmTitle")
        self.confirm_text = QLabel("")
        self.confirm_text.setObjectName("ConfirmText")
        self.confirm_text.setWordWrap(True)
        btns = QHBoxLayout()
        btns.setSpacing(10)
        self.btn_yes = QPushButton("✅ Подтвердить")
        self.btn_yes.setObjectName("YesBtn")
        self.btn_no = QPushButton("✖ Отмена")
        self.btn_no.setObjectName("NoBtn")
        for b in (self.btn_yes, self.btn_no):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_yes.clicked.connect(self._confirm_purchase)
        self.btn_no.clicked.connect(self._cancel_purchase)
        btns.addWidget(self.btn_yes, 1)
        btns.addWidget(self.btn_no, 1)
        cb.addWidget(confirm_title)
        cb.addWidget(self.confirm_text)
        cb.addLayout(btns)
        self.confirm_box.hide()
        root.addWidget(self.confirm_box)

        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("Status")
        self.status_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setMinimumHeight(24)
        root.addWidget(self.status_lbl)

        hint = QLabel("Зажми «+» или «−» для быстрого набора · Enter — подтвердить · Esc — отмена")
        hint.setObjectName("Hint")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setWordWrap(True)
        root.addWidget(hint)

        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self.status_lbl.setText(""))

        # Баланс может меняться снаружи (уровни, казино) — обновляем раз в секунду.
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(1_000)
        self._refresh_timer.timeout.connect(self.refresh)
        self._refresh_timer.start()

        self.refresh()

    # --- Режимы показа ---

    def set_view_mode(self, mode: str) -> None:
        if mode not in dict(SHOP_VIEWS) or mode == self.view_mode and self.cards:
            return
        self.view_mode = mode
        self.pet.shop_view = mode
        self.shop.controller.save_state()
        self._build_lots()
        self.refresh()
        if self._pending is not None:
            self._lock_cards(True)

    def _build_lots(self) -> None:
        """Пересоздаёт карточки под текущий режим (галерея — сетка, остальные — столбец)."""
        mode = self.view_mode
        self.cards.clear()
        self._items = []
        holder = QWidget()
        holder.setObjectName("LotsHolder")
        themes.sset(holder, "QWidget#LotsHolder { background: transparent; }")
        if mode == "gallery":
            self._lots_lay = QGridLayout(holder)
            self._lots_lay.setHorizontalSpacing(10)
            self._lots_lay.setVerticalSpacing(10)
            self._lots_lay.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        else:
            self._lots_lay = QVBoxLayout(holder)
            self._lots_lay.setSpacing(10 if mode == "classic" else 6)
        self._lots_lay.setContentsMargins(0, 0, 4, 0)
        last_category = None
        for lot in SHOP_LOTS:
            if lot.category and lot.category != last_category:
                last_category = lot.category
                header = QLabel(lot.category)
                header.setObjectName("CategoryHeader")
                self._items.append(("header", header))
            card = LotCard(lot, self.pet.skins_dir, mode=mode)
            card.buy_requested.connect(self._on_buy_requested)
            self.cards.append(card)
            self._items.append(("card", card))
        if mode == "gallery":
            self._grid_cols = 0
            self._relayout_gallery(self._columns_for_width(self.scroll.viewport().width()))
        else:
            for _kind, widget in self._items:
                self._lots_lay.addWidget(widget)
            self._lots_lay.addStretch(1)
        self.scroll.setWidget(holder)
        self.setMinimumWidth({"classic": 470, "list": 640, "gallery": 2 * GALLERY_CARD_W + 70}.get(mode, 470))
        if self.width() < self.minimumWidth():
            self.resize(self.minimumWidth(), self.height())

    @staticmethod
    def _columns_for_width(width: int) -> int:
        return max(2, min(4, (width + 10) // (GALLERY_CARD_W + 10)))

    def _relayout_gallery(self, cols: int) -> None:
        if cols == self._grid_cols or self.view_mode != "gallery":
            return
        self._grid_cols = cols
        lay = self._lots_lay
        for _kind, widget in self._items:
            lay.removeWidget(widget)
        row = col = 0
        for kind, widget in self._items:
            if kind == "header":
                if col:
                    row, col = row + 1, 0
                lay.addWidget(widget, row, 0, 1, cols)
                row += 1
            else:
                lay.addWidget(widget, row, col)
                col += 1
                if col >= cols:
                    row, col = row + 1, 0

    def eventFilter(self, obj, event) -> bool:
        if obj is self.scroll.viewport() and event.type() == QEvent.Type.Resize and self.view_mode == "gallery":
            self._relayout_gallery(self._columns_for_width(event.size().width()))
        return super().eventFilter(obj, event)

    # --- Обновление ---

    def refresh(self) -> None:
        balance = int(self.pet.golden_tangerines)
        self.balance_lbl.setText(f"{balance} ЗМ")
        self.spins_lbl.setText(f"🎟 {self.pet.casino_spins_left}")
        for card in self.cards:
            card.set_balance(balance)
            if card.lot.is_owned is not None:
                card.set_owned(card.lot.is_owned(self.pet))

    def _set_status(self, text: str, color: str, ms: int = 6_000) -> None:
        themes.sset(self.status_lbl, f"color: {color};")
        self.status_lbl.setText(text)
        self._status_timer.start(ms)

    def _lock_cards(self, locked: bool) -> None:
        for card in self.cards:
            card.set_locked(locked)

    # --- Покупка: запрос -> подтверждение -> выдача ---

    def _on_buy_requested(self, lot: ShopLot, qty: int, option: int) -> None:
        if self._pending is not None:
            return
        if lot.is_owned is not None and lot.is_owned(self.pet):
            self._set_status("✔ Это уже куплено", "#B8B8D8", 3_000)
            self.refresh()
            return
        price = lot.unit_price(option) * qty
        balance = int(self.pet.golden_tangerines)
        if balance < price:
            self._set_status("❌ Не хватает Золотых мандаринов", "#FF7B7B")
            self.refresh()
            return
        self._pending = (lot, qty, option)
        what = lot.title if lot.max_qty == 1 else f"{qty} × {lot.title}"
        self.confirm_text.setText(
            f"{what} ({lot.reward_text(qty, option)})\n"
            f"Цена: {price} ЗМ · после покупки останется: {balance - price} ЗМ"
        )
        self.status_lbl.setText("")
        self.confirm_box.show()
        self._lock_cards(True)
        self.btn_yes.setFocus()

    def _cancel_purchase(self) -> None:
        if self._pending is None:
            return
        self._pending = None
        self.confirm_box.hide()
        self._lock_cards(False)
        self._set_status("Покупка отменена", "#B8B8D8", 3_000)

    def _confirm_purchase(self) -> None:
        if self._pending is None:
            return
        lot, qty, option = self._pending
        self._pending = None
        self.confirm_box.hide()

        price = lot.unit_price(option) * qty
        pet = self.pet
        if lot.is_owned is not None and lot.is_owned(pet):  # успели получить, пока висело окно
            self._lock_cards(False)
            self._set_status("✔ Это уже куплено", "#B8B8D8", 3_000)
            self.refresh()
            return
        if pet.golden_tangerines < price:  # баланс мог измениться, пока висело подтверждение
            self._lock_cards(False)
            self._set_status("❌ Не хватает Золотых мандаринов", "#FF7B7B")
            self.refresh()
            return

        pet.golden_tangerines -= price
        pet.stat_shop_spent += price
        lot.grant(pet, qty, option)
        self.shop.after_purchase()

        for card in self.cards:
            if card.lot is lot:
                card.reset_qty()
        self._lock_cards(False)
        self.refresh()
        self._set_status(
            f"✅ Куплено: {lot.reward_text(qty, option)} за {price} ЗМ. Осталось: {pet.golden_tangerines} ЗМ",
            "#7CFC8A",
        )

    # --- События окна ---

    def keyPressEvent(self, event) -> None:
        if self._pending is not None:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._confirm_purchase()
                return
            if event.key() == Qt.Key.Key_Escape:
                self._cancel_purchase()
                return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        self._refresh_timer.stop()
        self._status_timer.stop()
        if not self._closed_emitted:
            self._closed_emitted = True
            self.closed.emit()
        super().closeEvent(event)


# --- Контроллер магазина ---


class ShopController(QObject):
    """Открывает окно магазина и применяет покупки (сохранение, обновление интерфейса)."""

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
        self.window: ShopWindow | None = None

    def open_shop(self) -> None:
        if self.window is not None:
            self.window.show()
            self.window.raise_()
            self.window.activateWindow()
            return
        self.pet.set_speaking(True)
        win = ShopWindow(self)
        win.closed.connect(self._on_closed)
        self.window = win
        win.resize(win.sizeHint())
        self._place_near_pet(win)
        win.show()

    def after_purchase(self) -> None:
        """Сохраняет прогресс и синхронизирует остальные части интерфейса."""
        self.controller.save_state()
        if self.pet.on_stats_refresh:  # счётчик ЗМ в окне статистики
            self.pet.on_stats_refresh()
        casino = getattr(self.controller.games, "casino_window", None)
        if casino is not None:  # если казино открыто — обновить число спинов
            casino.refresh_header()

    def _on_closed(self) -> None:
        self.window = None
        self.pet.set_speaking(False)

    def _place_near_pet(self, widget: QWidget) -> None:
        widget.adjustSize()
        w, h = widget.width(), widget.height()
        pet_geo = self.ui.frameGeometry()
        geo = available_geometry_for(pet_geo.center())
        x = pet_geo.right() + 12
        if x + w - 1 > geo.right():
            x = pet_geo.left() - w - 12
        widget.move(clamp_to_screen(x, pet_geo.top(), w, h, pet_geo.center()))

    def shutdown(self) -> None:
        if self.window is not None:
            self.window.close()
