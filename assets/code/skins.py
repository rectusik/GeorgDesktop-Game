"""Галерея скинов Георга: окно «Выбрать скин» с рамками по редкости.

Подключение:
  GeorgDesktop.py: self.skins = SkinsController(controller=self, pet=self.pet, ui=self.ui)
  ui.py (меню):    menu.addAction("🎨 Выбрать скин", ctrl.skins.open_gallery)
"""

from __future__ import annotations

import themes

import math
import random
import time
from typing import TYPE_CHECKING

from PyQt6.QtCore import QEvent, QObject, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt6.QtWidgets import QFrame, QGridLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from pet import get_cached_sprite
from skins_data import RARITIES, SKINS, SkinDef, obtain_hint
from ui import available_geometry_for, clamp_to_screen

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController
    from pet import GeorgPetState
    from ui import GeorgUI

BG_COLOR = "#121214"  # тёмно-тёмно-серый
CARD_W = 168
CARD_H = 214
FRAME_SIZE = 140  # квадрат рамки с картинкой внутри карточки
SPRITE_SIZE = 112
COLUMNS_MAX = 4  # адаптивная сетка: 4 колонки, если окно достаточно широкое, иначе 3
COLUMNS_MIN = 3
GRID_SPACING = 14
START_HEIGHT_RATIO = 0.8  # стартовая высота окна — не больше 80% от availableGeometry() экрана
PREVIEW_FRAME = "georg_idle1.png"  # georg_idle каждого скина

WINDOW_FLAGS = (
    Qt.WindowType.Window
    | Qt.WindowType.WindowStaysOnTopHint
    | Qt.WindowType.WindowTitleHint
    | Qt.WindowType.WindowCloseButtonHint
    | Qt.WindowType.WindowMaximizeButtonHint  # окно можно растянуть / развернуть
)


def grid_width(columns: int) -> int:
    """Ширина сетки из N карточек."""
    return columns * CARD_W + (columns - 1) * GRID_SPACING


class SkinCard(QWidget):
    """Одна карточка галереи: рамка редкости, georg_idle скина и подпись."""

    clicked = pyqtSignal(str)

    def __init__(self, skin: SkinDef, pet: "GeorgPetState", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.skin = skin
        self.pet = pet
        self.owned = False
        self.equipped = False
        self._hover = False
        self._pix = QPixmap()
        self._pix_dpr = -1.0
        self._t = 0.0
        rarity = RARITIES[skin.rarity]
        self._c1 = QColor(rarity.color)
        self._c2 = QColor(rarity.color2)
        # Искры для эпического и выше: (угол позиции по периметру, скорость, фаза, размер)
        sparks = {"epic": 7, "mythic": 12, "legendary": 16, "ultra": 18}.get(skin.rarity, 0)
        rnd = random.Random(skin.skin_id)
        self._sparks = [
            (rnd.random(), 0.05 + rnd.random() * 0.12, rnd.random() * 6.28, 1.6 + rnd.random() * 2.2)
            for _ in range(sparks)
        ]
        self.setFixedSize(CARD_W, CARD_H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)

    def set_state(self, owned: bool, equipped: bool) -> None:
        self.owned = owned
        self.equipped = equipped
        self.update()

    def advance(self, dt: float) -> None:
        self._t += dt
        self.update()

    # --- Картинка ---

    def _ensure_pixmap(self) -> None:
        dpr = round(max(1.0, min(4.0, self.devicePixelRatioF())), 2)
        if dpr != self._pix_dpr or self._pix.isNull():
            self._pix = get_cached_sprite(
                self.pet.skins_dir, self.skin.skin_id, PREVIEW_FRAME, SPRITE_SIZE, dpr
            )
            self._pix_dpr = dpr

    # --- События ---

    def enterEvent(self, event) -> None:
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit(self.skin.skin_id)
        super().mouseReleaseEvent(event)

    # --- Рисование ---

    def _frame_rect(self) -> QRectF:
        return QRectF((CARD_W - FRAME_SIZE) / 2, 8, FRAME_SIZE, FRAME_SIZE)

    def paintEvent(self, event) -> None:
        self._ensure_pixmap()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rarity = self.skin.rarity
        fr = self._frame_rect()

        # Подложка карточки.
        card_bg = QColor("#1c1c20" if not self._hover else "#232329")
        p.setPen(QPen(QColor("#2a2a30"), 1))
        p.setBrush(card_bg)
        p.drawRoundedRect(QRectF(0.5, 0.5, CARD_W - 1, CARD_H - 1), 12, 12)

        # Фон «фотографии» внутри рамки.
        inner = fr.adjusted(4, 4, -4, -4)
        p.setPen(Qt.PenStyle.NoPen)
        bg = QLinearGradient(inner.topLeft(), inner.bottomRight())
        bg.setColorAt(0, QColor("#0c0c0e"))
        bg.setColorAt(1, QColor("#17171b"))
        p.setBrush(QBrush(bg))
        p.drawRoundedRect(inner, 8, 8)

        # Свечение вокруг рамки (мифик/легенда пульсируют сильнее).
        if rarity in ("mythic", "legendary", "epic") and self.owned:
            pulse = 0.5 + 0.5 * math.sin(self._t * (2.4 if rarity != "epic" else 1.6))
            strength = {"epic": 0.16, "mythic": 0.28, "legendary": 0.34}[rarity]
            glow = QRadialGradient(fr.center(), FRAME_SIZE * 0.78)
            gc = QColor(self._c1)
            gc.setAlphaF(strength * (0.55 + 0.45 * pulse))
            glow.setColorAt(0.6, gc)
            glow.setColorAt(1.0, QColor(0, 0, 0, 0))
            p.setBrush(QBrush(glow))
            p.drawRoundedRect(fr.adjusted(-14, -14, 14, 14), 22, 22)

        # Спрайт Георга (у неполученного — затемнён).
        if not self._pix.isNull():
            pw = self._pix.width() / self._pix.devicePixelRatio()
            ph = self._pix.height() / self._pix.devicePixelRatio()
            target = QPointF(fr.center().x() - pw / 2, fr.center().y() - ph / 2)
            p.setOpacity(1.0 if self.owned else 0.28)
            p.drawPixmap(target, self._pix)
            p.setOpacity(1.0)

        # Рамка по редкости.
        self._paint_frame(p, fr)

        # Замок и цена у неполученного.
        if not self.owned:
            p.setPen(QColor("#E8E8F4"))
            f = QFont(self.font())
            f.setPointSize(18)
            p.setFont(f)
            p.drawText(fr, Qt.AlignmentFlag.AlignCenter, "🔒")
            price = self.skin.price_zm
            if price:
                badge = QRectF(fr.center().x() - 34, fr.bottom() - 26, 68, 20)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#FFD700"))
                p.drawRoundedRect(badge, 9, 9)
                p.setPen(QColor("#1a1a2e"))
                f2 = QFont(self.font())
                f2.setPointSize(9)
                f2.setBold(True)
                p.setFont(f2)
                p.drawText(badge, Qt.AlignmentFlag.AlignCenter, f"{price} ЗМ")

        # Подпись и редкость.
        title_rect = QRectF(4, fr.bottom() + 8, CARD_W - 8, 22)
        tf = QFont(self.font())
        tf.setPointSize(11)
        tf.setBold(True)
        while tf.pointSize() > 7 and QFontMetrics(tf).horizontalAdvance(self.skin.title) > CARD_W - 12:
            tf.setPointSize(tf.pointSize() - 1)  # длинные названия уменьшаем, чтобы влезли
        p.setFont(tf)
        p.setPen(QColor("#F0F0F8" if self.owned else "#8E8E9C"))
        p.drawText(title_rect, Qt.AlignmentFlag.AlignCenter, self.skin.title)

        rr = RARITIES[rarity]
        rf = QFont(self.font())
        rf.setPointSize(9)
        p.setFont(rf)
        p.setPen(QColor(rr.color2 if rarity != "common" else "#A0A0AA"))
        p.drawText(
            QRectF(4, fr.bottom() + 30, CARD_W - 8, 18), Qt.AlignmentFlag.AlignCenter, rr.title
        )

        if self.equipped:
            tag = QRectF(CARD_W / 2 - 42, CARD_H - 22, 84, 16)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#2E8B57"))
            p.drawRoundedRect(tag, 8, 8)
            tf2 = QFont(self.font())
            tf2.setPointSize(8)
            tf2.setBold(True)
            p.setFont(tf2)
            p.setPen(QColor("#FFFFFF"))
            p.drawText(tag, Qt.AlignmentFlag.AlignCenter, "✓ Выбран")
        p.end()

    def _paint_frame(self, p: QPainter, fr: QRectF) -> None:
        rarity = self.skin.rarity
        width = 4.0
        path_rect = fr.adjusted(width / 2, width / 2, -width / 2, -width / 2)
        dim = 1.0 if self.owned else 0.45
        c1, c2 = QColor(self._c1), QColor(self._c2)
        c1.setAlphaF(dim)
        c2.setAlphaF(dim)

        if rarity == "common":
            # Сплошная серая рамка.
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(c1, width))
            p.drawRoundedRect(path_rect, 10, 10)
            return

        if rarity == "rare":
            # Синий градиент (статичный).
            g = QLinearGradient(fr.topLeft(), fr.bottomRight())
            g.setColorAt(0.0, c2)
            g.setColorAt(0.5, c1)
            g.setColorAt(1.0, c2)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QBrush(g), width))
            p.drawRoundedRect(path_rect, 10, 10)
            return

        # epic / mythic / legendary: вращающийся градиент + блёстки (+ спецэффекты у мифика/легенды).
        speed = {"epic": 40.0, "mythic": 70.0, "legendary": 95.0, "ultra": 95.0}[rarity]
        g = QConicalGradient(fr.center(), (self._t * speed) % 360.0)
        if rarity == "ultra":
            # Светло-сиреневая рамка, по которой бежит почти белая радуга (вместо простого белого блика).
            for i in range(9):
                pos = i / 8
                col = c1 if i % 2 == 0 else self._rainbow(pos)
                col.setAlphaF(dim)
                g.setColorAt(pos, col)
        else:
            g.setColorAt(0.0, c2)
            g.setColorAt(0.25, c1)
            g.setColorAt(0.5, c2)
            g.setColorAt(0.75, c1)
            g.setColorAt(1.0, c2)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QBrush(g), width + (1.0 if rarity != "epic" else 0.0)))
        p.drawRoundedRect(path_rect, 10, 10)

        if not self.owned:
            return

        # Блёстки, бегущие по периметру рамки.
        perim = QPainterPath()
        perim.addRoundedRect(path_rect, 10, 10)
        p.setPen(Qt.PenStyle.NoPen)
        for pos, spd, phase, size in self._sparks:
            t = (pos + self._t * spd) % 1.0
            pt = perim.pointAtPercent(t)
            twinkle = 0.5 + 0.5 * math.sin(self._t * 5.0 + phase)
            col = self._rainbow(t + self._t * 0.15) if rarity == "ultra" else QColor("#FFFFFF")
            col.setAlphaF(0.35 + 0.65 * twinkle)
            p.setBrush(col)
            r = size * (0.6 + 0.6 * twinkle)
            self._draw_star(p, pt, r)

        if rarity in ("mythic", "legendary", "ultra"):
            # Спецэффект: яркий «луч», пробегающий по рамке, и искры, улетающие наружу.
            sweep = (self._t * (0.45 if rarity == "mythic" else 0.6)) % 1.0
            for k in range(6):
                pt = perim.pointAtPercent((sweep - k * 0.008) % 1.0)
                col = self._rainbow(k / 6 + self._t * 0.2) if rarity == "ultra" else QColor(self._c2)
                col.setAlphaF(0.9 - k * 0.14)
                p.setBrush(col)
                p.drawEllipse(pt, 3.4 - k * 0.4, 3.4 - k * 0.4)
            n_out = 5 if rarity == "mythic" else 8
            for i in range(n_out):
                life = (self._t * 0.7 + i / n_out) % 1.0
                base = perim.pointAtPercent((i * 0.2137 + math.floor(self._t * 0.7 + i / n_out) * 0.37) % 1.0)
                cx, cy = fr.center().x(), fr.center().y()
                dx, dy = base.x() - cx, base.y() - cy
                norm = math.hypot(dx, dy) or 1.0
                off = life * 14.0
                pt = QPointF(base.x() + dx / norm * off, base.y() + dy / norm * off)
                col = self._rainbow(i / n_out + self._t * 0.2) if rarity == "ultra" else QColor(self._c2)
                col.setAlphaF(max(0.0, 0.9 * (1.0 - life)))
                p.setBrush(col)
                p.drawEllipse(pt, 2.0 * (1.0 - life) + 0.6, 2.0 * (1.0 - life) + 0.6)

    @staticmethod
    def _rainbow(phase: float) -> QColor:
        """Полная радуга, но очень светлая — почти белая (низкая насыщенность)."""
        return QColor.fromHsvF(phase % 1.0, 0.22, 1.0)

    @staticmethod
    def _draw_star(p: QPainter, c: QPointF, r: float) -> None:
        """Четырёхлучевая блёстка."""
        path = QPainterPath()
        inner = r * 0.28
        pts = []
        for i in range(8):
            ang = math.pi / 4 * i - math.pi / 2
            rad = r * 2.0 if i % 2 == 0 else inner * 2.0
            pts.append(QPointF(c.x() + math.cos(ang) * rad, c.y() + math.sin(ang) * rad))
        path.moveTo(pts[0])
        for pt in pts[1:]:
            path.lineTo(pt)
        path.closeSubpath()
        p.drawPath(path)


class SkinGalleryWindow(QWidget):
    """Окно-галерея: тёмный фон, карточки скинов, счётчик и строка-подсказка."""

    closed = pyqtSignal()

    def __init__(self, ctrl: "SkinsController") -> None:
        super().__init__()
        self.ctrl = ctrl
        self.pet = ctrl.pet
        self._closed_emitted = False
        self.setWindowTitle("🎨 Выбрать скин")
        self.setWindowFlags(WINDOW_FLAGS)
        self.setObjectName("SkinGallery")
        themes.sset(self, 
            f"QWidget#SkinGallery {{ background-color: {BG_COLOR}; }} "
            "QLabel { color: #E8E8F4; background: transparent; }"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 12)
        root.setSpacing(10)

        title = QLabel("🎨 Выбор скина")
        themes.sset(title, "font-size: 20px; font-weight: bold; color: #FFD700;")
        root.addWidget(title)

        self.counter_lbl = QLabel("")
        themes.sset(self.counter_lbl, "font-size: 13px; font-weight: bold; color: #B8B8D8;")
        root.addWidget(self.counter_lbl)

        # Сетка карточек в области с вертикальной прокруткой (на маленьких экранах не вылезает за край).
        self._columns = COLUMNS_MAX
        self.grid = QGridLayout()
        self.grid.setHorizontalSpacing(GRID_SPACING)
        self.grid.setVerticalSpacing(GRID_SPACING)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        self.cards: list[SkinCard] = []
        grid_host = QWidget()
        grid_host.setObjectName("SkinGridHost")
        grid_host.setLayout(self.grid)
        for skin in SKINS:  # SKINS уже отсортирован: common -> rare -> epic -> mythic -> legendary -> ultra
            card = SkinCard(skin, self.pet, grid_host)
            card.clicked.connect(self._on_card_clicked)
            self.cards.append(card)
        self._layout_cards(self._columns)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        themes.sset(
            self.scroll,
            "QScrollArea { background: transparent; border: none; } "
            "QWidget#SkinGridHost { background: transparent; } "
            "QScrollBar:vertical { background: #1c1c20; width: 12px; margin: 0; } "
            "QScrollBar::handle:vertical { background: #4a4a56; border-radius: 5px; min-height: 30px; } "
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; } "
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }",
        )
        self.scroll.setWidget(grid_host)
        self.scroll.viewport().installEventFilter(self)  # ширина области прокрутки решает, 3 или 4 колонки
        root.addWidget(self.scroll, 1)

        self.status_lbl = QLabel("")
        self.status_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setMinimumHeight(24)
        root.addWidget(self.status_lbl)

        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self.status_lbl.setText(""))

        self._last_tick = time.monotonic()
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self._tick)

        self.refresh()
        self._apply_initial_geometry(root)

    # --- Адаптивная сетка и размер окна ---

    def _layout_cards(self, columns: int) -> None:
        """Раскладывает карточки по сетке в N колонок (перекладывает, если число колонок изменилось)."""
        for card in self.cards:
            self.grid.removeWidget(card)
        for i, card in enumerate(self.cards):
            self.grid.addWidget(card, i // columns, i % columns)
        self._columns = columns

    def _columns_for_width(self, viewport_w: int) -> int:
        return COLUMNS_MAX if viewport_w >= grid_width(COLUMNS_MAX) else COLUMNS_MIN

    def _apply_initial_geometry(self, root: QVBoxLayout) -> None:
        """Стартовый размер: все 4 колонки, высота — по содержимому, но не больше 80% высоты экрана."""
        geo = available_geometry_for(self.ctrl.ui.frameGeometry().center())
        margins = root.contentsMargins()
        scrollbar_w = 14  # запас под вертикальную полосу прокрутки
        min_w = grid_width(COLUMNS_MIN) + margins.left() + margins.right() + scrollbar_w
        full_w = grid_width(COLUMNS_MAX) + margins.left() + margins.right() + scrollbar_w
        width = min(full_w, max(min_w, geo.width() - 40))

        rows = -(-len(self.cards) // COLUMNS_MAX)
        content_h = rows * CARD_H + max(0, rows - 1) * GRID_SPACING
        chrome_h = (
            margins.top() + margins.bottom()
            + self.counter_lbl.sizeHint().height() + 28  # заголовок
            + self.status_lbl.minimumHeight()
            + root.spacing() * 3
        )
        title_bar = 40  # рамка и заголовок окна ОС: их высота тоже входит в 80%
        max_h = max(320, int(geo.height() * START_HEIGHT_RATIO) - title_bar)
        height = min(content_h + chrome_h, max_h)

        self.setMinimumSize(min(min_w, geo.width()), min(280, max_h))
        self.resize(width, height)

    def eventFilter(self, obj, event) -> bool:
        # Размер области прокрутки известен только после раскладки (и после появления полосы прокрутки),
        # поэтому колонки пересчитываем по её собственным событиям Resize, а не по resizeEvent окна.
        if obj is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            columns = self._columns_for_width(event.size().width())
            if columns != self._columns:
                self._layout_cards(columns)
        return super().eventFilter(obj, event)

    # --- Обновление ---

    def refresh(self) -> None:
        owned_count = 0
        for card in self.cards:
            owned = card.skin.skin_id in self.pet.owned_skins
            owned_count += 1 if owned else 0
            card.set_state(owned, owned and self.pet.skin_name == card.skin.skin_id)
        self.counter_lbl.setText(f"Разблокировано скинов: {owned_count} / {len(SKINS)}")

    def _tick(self) -> None:
        now = time.monotonic()
        dt = min(0.1, now - self._last_tick)
        self._last_tick = now
        for card in self.cards:
            card.advance(dt)

    def _set_status(self, text: str, color: str, ms: int = 4_000) -> None:
        themes.sset(self.status_lbl, f"font-size: 13px; font-weight: bold; color: {color};")
        self.status_lbl.setText(text)
        self._status_timer.start(ms)

    # --- Клики ---

    def _on_card_clicked(self, skin_id: str) -> None:
        skin = next(s for s in SKINS if s.skin_id == skin_id)
        if skin_id not in self.pet.owned_skins:
            self._set_status(obtain_hint(skin), "#FF9E9E")
            return
        if self.pet.skin_name == skin_id:
            self._set_status(f"«{skin.title}» уже надет", "#B8B8D8", 2_500)
            return
        self.pet.set_skin(skin_id)
        self.refresh()
        self._set_status(f"✅ Надет скин «{skin.title}»", "#7CFC8A", 3_000)

    # --- События окна ---

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._last_tick = time.monotonic()
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    def hideEvent(self, event) -> None:
        self._anim_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._anim_timer.stop()
        self._status_timer.stop()
        if not self._closed_emitted:
            self._closed_emitted = True
            self.closed.emit()
        super().closeEvent(event)


class SkinsController(QObject):
    """Открывает галерею и синхронизирует её с покупками/выдачей скинов."""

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
        self.window: SkinGalleryWindow | None = None
        self.pet.on_skins_changed = self.refresh

    def open_gallery(self) -> None:
        if self.window is not None:
            self.window.refresh()
            self.window.show()
            self.window.raise_()
            self.window.activateWindow()
            return
        win = SkinGalleryWindow(self)
        win.closed.connect(self._on_closed)
        self.window = win  # размер окна задаёт сама галерея (_apply_initial_geometry)
        self._place_near_pet(win)
        win.show()

    def refresh(self) -> None:
        if self.window is not None:
            self.window.refresh()

    def _on_closed(self) -> None:
        self.window = None

    def _place_near_pet(self, widget: QWidget) -> None:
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
