"""Прозрачное окно Георга поверх всех окон, перетаскивание, тряска (с реакцией
на переедание), неблокирующие баблы (в т.ч. с кнопками-ответами), контекстное меню
с подменю, окно статистики и оверлей голосового управления.
"""

from __future__ import annotations

import datetime
import base64
import math
import random
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Callable

try:  # реестр есть только на Windows
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

from PyQt6.QtCore import (
    QBuffer,
    QByteArray,
    QEvent,
    QIODevice,
    QObject,
    QPoint,
    QRect,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QActionGroup,
    QBrush,
    QColor,
    QConicalGradient,
    QCursor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QIcon,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMenu,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSlider,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

import ai_chat
import themes

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController
    from pet import GeorgPetState

PET_SIZE_MIN = 64  # дублируют pet.PET_MIN_SIZE/PET_MAX_SIZE (ui не импортирует pet в рантайме)
PET_SIZE_MAX = 256
PET_SIZE_STEP = 16
PET_SIZE_DEFAULT = 128

# Плашка бустера: собственный яркий фон (не зависит от темы), белый текст и контрастная рамка.
# Цвета бустеров: x2 зелёный, x3 синий, x4 оранжевый, x6 фиолетовый, x9 розовый.
# Цвет шрифта подбирается по контрасту с самой плашкой (белый или почти чёрный), а не берётся из системы.
BOOSTER_PALETTES: dict[int, tuple[str, str]] = {
    2: ("#1F9D4C", "#57D68A"),
    3: ("#1B47A0", "#2F6BD0"),
    4: ("#D9680A", "#F5A04A"),
    6: ("#5E27AE", "#7C4FD6"),
    9: ("#F0599F", "#FFA3CC"),
}
BOOSTER_DEFAULT_PALETTE = ("#4A5568", "#7C8AA0")


def booster_palette(mult: int) -> tuple[str, str]:
    return BOOSTER_PALETTES.get(int(mult), BOOSTER_DEFAULT_PALETTE)


def booster_text_color(mult: int) -> str:
    """Читаемый цвет текста на плашке бустера: белый или почти чёрный, смотря что контрастнее с обоими краями."""
    c1, c2 = booster_palette(mult)
    best, best_score = "#FFFFFF", -1.0
    for cand in ("#FFFFFF", "#15151B"):
        score = min(themes.contrast(cand, c1), themes.contrast(cand, c2))
        if score > best_score:
            best, best_score = cand, score
    return best


class BoosterBadge(QLabel):
    """Плашка бустера: свой цвет под каждый множитель, без мигания. У x2 — мягкий блик и искорки (не молнии).

    Анимация крутится только у x2 и только пока плашка видна (showEvent/hideEvent), чтобы не жрать процессор.
    """

    def __init__(self, small: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mult = 0
        self._small = small
        self._phase = 0.0
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)

    def set_boost(self, mult: int, text: str) -> None:
        if mult != self._mult:
            self._mult = mult
            size = "8pt" if self._small else "10pt"
            self.setStyleSheet(
                f"color: {booster_text_color(mult)}; font-weight: bold; font-size: {size}; "
                "padding: 3px 10px; background: transparent; border: none;"
            )
        self.setText(text)
        self._sync_timer()

    def _animated(self) -> bool:
        return self._mult == 2 and self.isVisible()

    def _sync_timer(self) -> None:
        if self._animated():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.012) % 1.0
        self.update()

    def paintEvent(self, event) -> None:
        c1, c2 = booster_palette(self._mult)
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(rect, 8, 8)
        grad = QLinearGradient(rect.left(), 0, rect.right(), 0)
        grad.setColorAt(0.0, QColor(c1))
        grad.setColorAt(1.0, QColor(c2))
        painter.fillPath(path, QBrush(grad))
        if self._mult == 2:
            painter.save()
            painter.setClipPath(path)
            # Мягкий блик, медленно скользящий слева направо.
            cx = rect.left() - rect.width() * 0.3 + rect.width() * 1.6 * self._phase
            band = QLinearGradient(cx - 22, 0, cx + 22, 0)
            band.setColorAt(0.0, QColor(255, 255, 255, 0))
            band.setColorAt(0.5, QColor(255, 255, 255, 70))
            band.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.fillRect(rect, QBrush(band))
            # Искорки: четырёхлучевые звёздочки, мерцают по очереди.
            painter.setPen(Qt.PenStyle.NoPen)
            for i, (fx, fy) in enumerate(((0.12, 0.3), (0.34, 0.72), (0.58, 0.25), (0.78, 0.68), (0.92, 0.32))):
                alpha = 0.5 + 0.5 * math.sin((self._phase * 2.0 + i * 0.37) * 2 * math.pi)
                r = 2.0 + 2.0 * alpha
                x, y = rect.left() + rect.width() * fx, rect.top() + rect.height() * fy
                star = QPainterPath()
                star.moveTo(x, y - r)
                star.lineTo(x + r * 0.3, y - r * 0.3)
                star.lineTo(x + r, y)
                star.lineTo(x + r * 0.3, y + r * 0.3)
                star.lineTo(x, y + r)
                star.lineTo(x - r * 0.3, y + r * 0.3)
                star.lineTo(x - r, y)
                star.lineTo(x - r * 0.3, y - r * 0.3)
                star.closeSubpath()
                painter.fillPath(star, QColor(255, 255, 255, int(40 + 150 * alpha)))
            painter.restore()
        painter.setPen(QPen(QColor(c1).darker(125), 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.end()
        super().paintEvent(event)


class GoldShimmerLabel(QLabel):
    """Иконка золотого кейса: тот же эмодзи 📦, что у обычного, но на тёмно-золотом переливающемся фоне.

    Фон мягко переливается, пока виджет виден (таймер стартует в showEvent и останавливается в hideEvent).
    Рамка, размер и шрифт задаются обычным стилем (например, QLabel#LotIconGold { border: 2px solid ... }).
    """

    def __init__(self, text: str = "📦", radius: int = 12, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._radius = radius
        self._phase = 0.0
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.015) % 1.0
        self.update()

    def paintEvent(self, event) -> None:
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(rect, self._radius, self._radius)
        # Тёмно-золотая основа, цвет «перетекает» по диагонали.
        base = QLinearGradient(rect.topLeft(), rect.bottomRight())
        shift = 0.5 + 0.5 * math.sin(self._phase * 2 * math.pi)
        base.setColorAt(0.0, QColor("#4B3300"))
        base.setColorAt(max(0.05, min(0.95, 0.25 + 0.5 * shift)), QColor("#9A7410"))
        base.setColorAt(1.0, QColor("#3A2700"))
        painter.fillPath(path, QBrush(base))
        # Блик скользит по иконке.
        painter.save()
        painter.setClipPath(path)
        span = rect.width() + rect.height()
        pos = rect.left() - rect.height() + span * self._phase
        glint = QLinearGradient(pos, rect.top(), pos + rect.height() * 0.6, rect.bottom())
        glint.setColorAt(0.0, QColor(255, 224, 130, 0))
        glint.setColorAt(0.5, QColor(255, 224, 130, 85))
        glint.setColorAt(1.0, QColor(255, 224, 130, 0))
        painter.fillRect(rect, QBrush(glint))
        painter.restore()
        painter.end()
        super().paintEvent(event)  # рамка и эмодзи поверх фона


def format_mmss(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"
MOVE_STEP_PX = 2.5  # шаг ходьбы за тик 50 мс (~50 px/сек)
PVP_MOVE_STEP_PX = 4.0  # в ПВП Георг ходит чуть быстрее (~80 px/сек), но всё равно медленно: по нему надо целиться


# --- Геометрия экрана ---


def available_geometry_for(point: QPoint | None = None) -> QRect:
    """availableGeometry монитора, на котором лежит point (или основного)."""
    screen = QGuiApplication.screenAt(point) if point is not None else None
    if screen is None:
        screen = QGuiApplication.primaryScreen()
    return screen.availableGeometry() if screen else QRect(0, 0, 1280, 720)


def clamp_to_screen(x: int, y: int, w: int, h: int, ref: QPoint | None = None) -> QPoint:
    """Зажимает прямоугольник (x, y, w, h) внутрь availableGeometry экрана ref."""
    geo = available_geometry_for(ref if ref is not None else QPoint(x + w // 2, y + h // 2))
    nx = max(geo.left(), min(int(x), geo.right() - w + 1))
    ny = max(geo.top(), min(int(y), geo.bottom() - h + 1))
    return QPoint(nx, ny)


def make_floating_dialog(title: str) -> QDialog:
    """Create a modeless, top-level dialog that stays above the desktop pet."""
    dialog = QDialog(None)
    dialog.setWindowTitle(title)
    dialog.setWindowFlags(
        Qt.WindowType.Window
        | Qt.WindowType.WindowStaysOnTopHint
        | Qt.WindowType.WindowTitleHint
        | Qt.WindowType.WindowCloseButtonHint
    )
    dialog.setModal(False)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    return dialog


def show_floating_dialog(
    dialog: QDialog,
    anchor: QWidget,
    width: int | None = None,
    height: int | None = None,
) -> None:
    """Place and raise a modeless dialog beside its anchor without crossing screen bounds."""
    if width is not None and height is not None:
        dialog.resize(width, height)
    else:
        dialog.adjustSize()
    anchor_geo = anchor.frameGeometry()
    geometry = available_geometry_for(anchor_geo.center())
    dialog.resize(min(dialog.width(), geometry.width()), min(dialog.height(), geometry.height()))
    dialog_width, dialog_height = dialog.width(), dialog.height()
    x = anchor_geo.right() + 10
    if x + dialog_width - 1 > geometry.right():
        x = anchor_geo.left() - dialog_width - 10
    dialog.move(clamp_to_screen(x, anchor_geo.top(), dialog_width, dialog_height, anchor_geo.center()))
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()


def hsv_to_hex(hue: int) -> str:
    """Конвертирует оттенок HSV (0..359) в hex-строку RGB."""
    h = hue % 360
    hi = h // 60
    f = (h / 60.0) - hi
    if hi == 0:
        r, g, b = 255, round(f * 255), 0
    elif hi == 1:
        r, g, b = round((1 - f) * 255), 255, 0
    elif hi == 2:
        r, g, b = 0, 255, round(f * 255)
    elif hi == 3:
        r, g, b = 0, round((1 - f) * 255), 255
    elif hi == 4:
        r, g, b = round(f * 255), 0, 255
    else:
        r, g, b = 255, 0, round((1 - f) * 255)
    return f"#{r:02X}{g:02X}{b:02X}"


@lru_cache(maxsize=8)
def golden_tangerine_icon(texture_path: str) -> QIcon:
    """Load and scale the menu's golden-tangerine icon once per asset path."""
    pixmap = QPixmap(texture_path)
    if not pixmap.isNull():
        pixmap = pixmap.scaled(
            22,
            20,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    else:
        pixmap = QPixmap(22, 20)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        gradient = QRadialGradient(8, 6, 18)
        gradient.setColorAt(0.0, QColor(255, 248, 170))
        gradient.setColorAt(0.55, QColor(255, 195, 25))
        gradient.setColorAt(1.0, QColor(195, 125, 10))
        painter.setBrush(QBrush(gradient))
        painter.setPen(QPen(QColor(150, 90, 5), 1.2))
        painter.drawEllipse(QRectF(1.5, 1.0, 19, 18))
        painter.end()
    return QIcon(pixmap)


class GoldenTangerineIconWidget(QWidget):
    """Анимированная иконка золотого мандарина с бликами строго по альфа-каналу спрайта."""

    LOGICAL_W = 22
    LOGICAL_H = 20

    def __init__(self, texture_path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._texture_path = texture_path
        self._t = 0.0
        self._shine_pos = -0.55
        self._cached_dpr = -1.0
        self._base_pixmap = QPixmap()
        self.setFixedSize(self.LOGICAL_W, self.LOGICAL_H)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)  # ~30 FPS
        self._anim_timer.timeout.connect(self._tick)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._ensure_base_pixmap()
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    def hideEvent(self, event) -> None:
        self._anim_timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._t += 0.033
        self._shine_pos += 0.036
        if self._shine_pos > 1.75:
            self._shine_pos = -0.55
        self.update()

    def _ensure_base_pixmap(self) -> QPixmap:
        dpr = round(max(1.0, min(4.0, self.devicePixelRatioF())), 2)
        if not self._base_pixmap.isNull() and abs(dpr - self._cached_dpr) < 0.001:
            return self._base_pixmap

        self._cached_dpr = dpr
        phys_w = max(1, round(self.LOGICAL_W * dpr))
        phys_h = max(1, round(self.LOGICAL_H * dpr))

        if self._texture_path.exists():
            img = QImage(str(self._texture_path))
            if not img.isNull():
                scaled = img.scaled(
                    phys_w,
                    phys_h,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                canvas = QImage(phys_w, phys_h, QImage.Format.Format_ARGB32_Premultiplied)
                canvas.fill(QColor(0, 0, 0, 0))
                p = QPainter(canvas)
                p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                ox = (phys_w - scaled.width()) // 2
                oy = (phys_h - scaled.height()) // 2
                p.drawImage(ox, oy, scaled)
                p.end()
                pix = QPixmap.fromImage(canvas)
                pix.setDevicePixelRatio(dpr)
                self._base_pixmap = pix
                return self._base_pixmap

        # Запасная золотая монетка, если PNG не найден
        fallback = QPixmap(phys_w, phys_h)
        fallback.setDevicePixelRatio(dpr)
        fallback.fill(QColor(0, 0, 0, 0))
        p = QPainter(fallback)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        coin_rect = QRectF(1.5, 1.0, self.LOGICAL_W - 3.0, self.LOGICAL_H - 2.0)
        grad = QRadialGradient(
            self.LOGICAL_W * 0.35,
            self.LOGICAL_H * 0.32,
            max(self.LOGICAL_W, self.LOGICAL_H) * 0.75,
        )
        grad.setColorAt(0.0, QColor(255, 248, 170))
        grad.setColorAt(0.55, QColor(255, 195, 25))
        grad.setColorAt(1.0, QColor(195, 125, 10))
        p.setBrush(QBrush(grad))
        p.setPen(QPen(QColor(150, 90, 5), 1.2))
        p.drawEllipse(coin_rect)
        p.setPen(QPen(QColor(255, 235, 130, 190), 0.9))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(coin_rect.adjusted(2.2, 2.0, -2.2, -2.0))
        p.end()
        self._base_pixmap = fallback
        return self._base_pixmap

    def paintEvent(self, event) -> None:
        base = self._ensure_base_pixmap()
        dpr = self._cached_dpr if self._cached_dpr > 0 else 1.0
        phys_w = max(1, round(self.LOGICAL_W * dpr))
        phys_h = max(1, round(self.LOGICAL_H * dpr))

        frame = QImage(phys_w, phys_h, QImage.Format.Format_ARGB32_Premultiplied)
        frame.fill(QColor(0, 0, 0, 0))

        p = QPainter(frame)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        # 1. Рисуем исходный спрайт мандарина/монетки с его альфа-каналом
        p.drawPixmap(0, 0, base)

        # 2. Накладываем золотые блики строго по альфе спрайта (CompositionMode_SourceAtop)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
        p.setPen(Qt.PenStyle.NoPen)

        wf = float(phys_w)
        hf = float(phys_h)

        # Мягкое тёплое золотое мерцание по всей поверхности
        shimmer = 0.5 + 0.5 * math.sin(self._t * 4.2)
        glow = QRadialGradient(wf * 0.42, hf * 0.36, max(wf, hf) * 0.68)
        glow.setColorAt(0.0, QColor(255, 245, 175, int(40 + 65 * shimmer)))
        glow.setColorAt(0.6, QColor(255, 200, 55, int(20 + 35 * shimmer)))
        glow.setColorAt(1.0, QColor(255, 170, 0, 0))
        p.setBrush(QBrush(glow))
        p.drawRect(0, 0, phys_w, phys_h)

        # Пробегающий диагональный золотой луч блеска
        if -0.55 <= self._shine_pos <= 1.55:
            sx = self._shine_pos * wf
            beam_half = wf * 0.34
            shine = QLinearGradient(sx - beam_half, 0.0, sx + beam_half, hf)
            shine.setColorAt(0.0, QColor(255, 230, 110, 0))
            shine.setColorAt(0.32, QColor(255, 235, 130, 95))
            shine.setColorAt(0.5, QColor(255, 253, 215, 225))
            shine.setColorAt(0.68, QColor(255, 235, 130, 95))
            shine.setColorAt(1.0, QColor(255, 230, 110, 0))
            p.setBrush(QBrush(shine))
            p.drawRect(0, 0, phys_w, phys_h)

        p.end()

        out = QPainter(self)
        out.drawImage(0, 0, frame)
        out.end()


class GradientProgressBar(QWidget):
    """Анимированная полоса прогресса с плавными световыми градиент-шейдерами через QPainter."""

    OLD_FLOW = ("grad50", "grad60", "grad70", "grad80", "grad90")
    NEW_FLOW = ("grad120", "grad130", "grad140", "grad150", "grad160", "grad170", "grad180")
    PARTICLE_EFFECTS = ("grad130", "grad170", "grad180", "mythic200")

    def __init__(
        self,
        colors: list[str],
        fill_ratio: float,
        height: int = 15,
        width: int = 170,
        effect: str = "solid",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.colors = colors if colors else ["#00CC00", "#008800"]
        self.fill_ratio = max(0.0, min(1.0, fill_ratio))
        self.effect = effect
        self._phase = 0.0
        self._shine_pos = -0.45
        self._t = 0.0
        self._particles: list[list[float]] = []  # x, y, vx, vy, жизнь, макс. жизнь, размер, оттенок
        self._stars = [(random.random(), random.random(), random.random() * 6.28) for _ in range(16)]
        self._bolt: list[tuple[float, float]] = []  # молния (200 уровень): точки ломаной
        self._bolt_life = 0.0
        self.setFixedSize(width, height)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)  # ~30 FPS
        self._anim_timer.timeout.connect(self._tick_anim)
        # Таймер стартует только когда полоса реально показана (showEvent): пока окно статистики скрыто,
        # анимация не крутит процессор.

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.effect != "solid" and not self._anim_timer.isActive():
            self._anim_timer.start()

    def hideEvent(self, event) -> None:
        self._anim_timer.stop()
        super().hideEvent(event)

    def _tick_anim(self) -> None:
        self._t += 0.033
        self._phase = (self._phase + 0.014) % 1.0
        self._shine_pos += 0.022
        if self._shine_pos > 1.85:
            self._shine_pos = -0.45
        self._tick_particles(0.033)
        self.update()

    def _tick_particles(self, dt: float) -> None:
        w, h = float(self.width()), float(self.height())
        eff = self.effect
        if eff in self.PARTICLE_EFFECTS:
            rate = {"grad130": 0.55, "grad170": 0.4, "grad180": 0.6, "mythic200": 1.3}[eff]
            if random.random() < rate:
                fill_w = max(4.0, w * self.fill_ratio)
                if eff == "grad130":  # угольки поднимаются снизу
                    self._particles.append([random.uniform(0, fill_w), h, random.uniform(-4, 4), random.uniform(-26, -12),
                                            1.0, 1.0, random.uniform(1.0, 2.2), 30.0])
                elif eff == "grad170":  # золотые искры вспыхивают на месте
                    self._particles.append([random.uniform(0, fill_w), random.uniform(2, h - 2), 0.0, 0.0,
                                            0.5, 0.5, random.uniform(2.0, 4.0), 48.0])
                elif eff == "grad180":  # искры на переднем крае заливки
                    self._particles.append([fill_w - 1, random.uniform(1, h - 1), random.uniform(10, 40),
                                            random.uniform(-14, 14), 0.6, 0.6, random.uniform(1.0, 2.4), 45.0])
                else:  # mythic200: разноцветные искры поднимаются по всей полосе
                    self._particles.append([random.uniform(0, w), h, random.uniform(-10, 10), random.uniform(-40, -16),
                                            0.9, 0.9, random.uniform(1.2, 2.8), random.uniform(0, 359)])
        alive = []
        for part in self._particles:
            part[4] -= dt
            if part[4] <= 0:
                continue
            part[0] += part[2] * dt
            part[1] += part[3] * dt
            alive.append(part)
        self._particles = alive[:60]
        if eff == "mythic200":  # изредка бьёт молния через всю полосу
            if self._bolt_life > 0:
                self._bolt_life -= dt
            elif random.random() < 0.025:
                pts = []
                x = 0.0
                while x <= w:
                    pts.append((x, h * (0.5 + random.uniform(-0.38, 0.38))))
                    x += random.uniform(8, 18)
                self._bolt = pts
                self._bolt_life = 0.14

    def set_fill(self, fill_ratio: float) -> None:
        ratio = max(0.0, min(1.0, fill_ratio))
        if ratio != self.fill_ratio:
            self.fill_ratio = ratio
            self.update()

    def set_colors(self, colors: list[str]) -> None:
        if colors and colors != self.colors:
            self.colors = colors
            self.update()

    def _paint_particles(self, painter: QPainter, hsv_mode: bool) -> None:
        painter.setPen(Qt.PenStyle.NoPen)
        for x, y, _vx, _vy, life, max_life, size, hue in self._particles:
            k = max(0.0, min(1.0, life / max_life))
            alpha = int(230 * k)
            if hsv_mode:
                color = QColor.fromHsv(int(hue) % 360, 140, 255, alpha)
            elif hue < 40:  # угли
                color = QColor(255, int(150 + 90 * k), 40, alpha)
            else:  # золото
                color = QColor(255, 225, 110, alpha)
            painter.setBrush(color)
            painter.drawEllipse(QRectF(x - size / 2, y - size / 2, size, size))

    def _paint_epic_effects(self, painter: QPainter, w: int, h: int, wf: float, hf: float, fill_w: int) -> None:
        eff = self.effect
        t = self._t
        if eff == "grad120":  # Плазма: два ярких пятна плавают навстречу друг другу
            for sp, ph, col in ((1.7, 0.0, (255, 255, 255)), (2.3, 2.1, (255, 120, 255))):
                bx = wf * (0.5 + 0.42 * math.sin(t * sp + ph))
                by = hf * (0.5 + 0.3 * math.cos(t * sp * 1.3 + ph))
                g = QRadialGradient(bx, by, wf * 0.3)
                g.setColorAt(0.0, QColor(*col, 150))
                g.setColorAt(0.5, QColor(col[0], max(0, col[1] - 90), 255, 70))
                g.setColorAt(1.0, QColor(255, 0, 200, 0))
                painter.setBrush(QBrush(g))
                painter.drawRoundedRect(0, 0, w, h, 4, 4)
        elif eff == "grad130":  # Магма: мерцающий жар и поднимающиеся угли
            flicker = 0.5 + 0.5 * math.sin(t * 9.0) * math.sin(t * 3.7)
            heat = QLinearGradient(0.0, hf, 0.0, 0.0)
            heat.setColorAt(0.0, QColor(255, 120, 0, int(60 + 70 * flicker)))
            heat.setColorAt(1.0, QColor(255, 220, 90, 0))
            painter.setBrush(QBrush(heat))
            painter.drawRoundedRect(0, 0, w, h, 4, 4)
            self._paint_particles(painter, hsv_mode=False)
        elif eff == "grad140":  # Глубина: две волны-блика бегут по воде
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for amp, speed, alpha in ((hf * 0.22, 2.0, 140), (hf * 0.14, -3.1, 90)):
                path = QPainterPath()
                x = 0.0
                path.moveTo(0.0, hf * 0.5)
                while x <= wf:
                    path.lineTo(x, hf * 0.5 + amp * math.sin(x * 0.09 + t * speed))
                    x += 3.0
                painter.setPen(QPen(QColor(210, 255, 255, alpha), 1.4))
                painter.drawPath(path)
            painter.setPen(Qt.PenStyle.NoPen)
        elif eff == "grad150":  # Киберпанк: бегущие полосы-«сканлайны» и редкий глитч
            painter.setPen(Qt.PenStyle.NoPen)
            offset = (t * 36.0) % 12.0
            x = -12.0 + offset
            while x < wf:
                painter.setBrush(QColor(255, 255, 255, 38))
                painter.drawRect(QRectF(x, 0, 2.0, hf))
                x += 12.0
            if int(t * 4.0) % 9 == 0:  # короткая розово-голубая вспышка со сдвигом
                gx = (t * 140.0) % wf
                painter.setBrush(QColor(255, 0, 170, 120))
                painter.drawRect(QRectF(gx, 0, 16.0, hf * 0.45))
                painter.setBrush(QColor(0, 230, 255, 120))
                painter.drawRect(QRectF(gx + 6.0, hf * 0.5, 16.0, hf * 0.5))
        elif eff == "grad160":  # Космос: мерцающие звёзды
            painter.setPen(Qt.PenStyle.NoPen)
            for sx, sy, ph in self._stars:
                a = 0.5 + 0.5 * math.sin(t * 2.6 + ph)
                r = 0.7 + 1.5 * a
                painter.setBrush(QColor(255, 255, 255, int(70 + 185 * a)))
                painter.drawEllipse(QRectF(sx * wf - r, sy * hf - r, r * 2, r * 2))
        elif eff == "grad170":  # Изумруд и золото: золотые искры
            self._paint_particles(painter, hsv_mode=False)
        elif eff == "grad180":  # Солнечное ядро: пульс, горячий передний край, искры
            pulse = 0.5 + 0.5 * math.sin(t * 4.2)
            core = QRadialGradient(wf * 0.5, hf * 0.5, wf * (0.35 + 0.15 * pulse))
            core.setColorAt(0.0, QColor(255, 255, 235, int(120 + 90 * pulse)))
            core.setColorAt(1.0, QColor(255, 200, 60, 0))
            painter.setBrush(QBrush(core))
            painter.drawRoundedRect(0, 0, w, h, 4, 4)
            edge = QLinearGradient(fill_w - 26.0, 0.0, float(fill_w), 0.0)
            edge.setColorAt(0.0, QColor(255, 255, 255, 0))
            edge.setColorAt(1.0, QColor(255, 255, 255, int(150 + 80 * pulse)))
            painter.setBrush(QBrush(edge))
            painter.drawRect(QRectF(fill_w - 26.0, 0.0, 26.0, hf))
            self._paint_particles(painter, hsv_mode=False)
        elif eff == "mythic200":  # Хаос Георга: ядро, расходящиеся кольца, искры, молния, переливающаяся рамка
            pulse = 0.5 + 0.5 * math.sin(t * 5.0)
            core = QRadialGradient(wf * 0.5, hf * 0.5, wf * (0.30 + 0.12 * pulse))
            core.setColorAt(0.0, QColor(255, 255, 255, int(150 + 90 * pulse)))
            core.setColorAt(0.6, QColor(255, 255, 255, 40))
            core.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.setBrush(QBrush(core))
            painter.drawRoundedRect(0, 0, w, h, 4, 4)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for shift in (0.0, 0.5):  # кольца
                prog = (t * 0.7 + shift) % 1.0
                painter.setPen(QPen(QColor(255, 255, 255, int(170 * (1.0 - prog))), 1.3))
                rad = prog * wf * 0.55
                painter.drawEllipse(QRectF(wf * 0.5 - rad, hf * 0.5 - rad * 0.55, rad * 2, rad * 1.1))
            self._paint_particles(painter, hsv_mode=True)
            if self._bolt_life > 0 and len(self._bolt) > 1:  # молния
                painter.setBrush(Qt.BrushStyle.NoBrush)
                bolt = QPainterPath()
                bolt.moveTo(*self._bolt[0])
                for px, py in self._bolt[1:]:
                    bolt.lineTo(px, py)
                painter.setPen(QPen(QColor(150, 220, 255, 150), 3.2))
                painter.drawPath(bolt)
                painter.setPen(QPen(QColor(255, 255, 255, 240), 1.2))
                painter.drawPath(bolt)
            painter.setPen(Qt.PenStyle.NoPen)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = self.width()
        h = self.height()
        wf = float(w)
        hf = float(h)
        is_animated_50_plus = self.effect in self.OLD_FLOW or self.effect in self.NEW_FLOW or self.effect == "mythic200"
        conic = self.effect == "rainbow"

        # Фон капсулы
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#222226"))
        painter.drawRoundedRect(0, 0, w, h, 4, 4)

        fill_w = round(w * self.fill_ratio)
        if fill_w > 0:
            painter.save()
            painter.setClipRect(0, 0, fill_w, h)

            # 1. Базовая заливка (коническая для rainbow, бесшовная плывущая для 50+, статическая для <50)
            if conic:
                angle = (self._phase * 360.0) % 360.0
                grad = QConicalGradient(wf / 2.0, hf / 2.0, angle)
                ring = self.colors + [self.colors[0]]
                denom = max(1, len(ring) - 1)
                for idx, col in enumerate(ring):
                    grad.setColorAt(idx / denom, QColor(col))
                painter.setBrush(QBrush(grad))
            elif is_animated_50_plus and len(self.colors) > 1:
                loop_colors = self.colors + list(reversed(self.colors[1:-1])) + [self.colors[0]]
                shift = self._phase * wf
                grad = QLinearGradient(-wf + shift, 0.0, shift, 0.0)
                grad.setSpread(QLinearGradient.Spread.RepeatSpread)
                denom = max(1, len(loop_colors) - 1)
                for idx, col in enumerate(loop_colors):
                    grad.setColorAt(idx / denom, QColor(col))
                painter.setBrush(QBrush(grad))
            else:
                grad = QLinearGradient(0.0, 0.0, wf, 0.0)
                denom = max(1, len(self.colors) - 1)
                for idx, col in enumerate(self.colors):
                    grad.setColorAt(idx / denom, QColor(col))
                painter.setBrush(QBrush(grad))

            painter.drawRoundedRect(0, 0, w, h, 4, 4)

            # 2. Уникальные чисто световые эффекты для каждой ступени 50+
            if self.effect == "grad50":
                # Огненная: мягкое тёплое золотисто-янтарное дыхание по центру
                breath = 0.5 + 0.5 * math.sin(self._t * 3.2)
                radius = wf * (0.48 + 0.16 * breath)
                amber_glow = QRadialGradient(wf * 0.5, hf * 0.5, radius)
                amber_glow.setColorAt(0.0, QColor(255, 225, 110, int(75 + 115 * breath)))
                amber_glow.setColorAt(0.55, QColor(255, 155, 30, int(35 + 65 * breath)))
                amber_glow.setColorAt(1.0, QColor(255, 90, 0, 0))
                painter.setBrush(QBrush(amber_glow))
                painter.drawRoundedRect(0, 0, w, h, 4, 4)

            elif self.effect == "grad60":
                # Сине-зелёная: эффект северного сияния — плавно перекатывающееся изумрудно-голубое пятно
                aurora_x = wf * (0.5 + 0.38 * math.sin(self._t * 1.6))
                aurora_y = hf * (0.5 + 0.25 * math.cos(self._t * 2.1))
                aurora = QRadialGradient(aurora_x, aurora_y, wf * 0.42)
                aurora.setColorAt(0.0, QColor(140, 255, 225, 165))
                aurora.setColorAt(0.45, QColor(40, 235, 195, 95))
                aurora.setColorAt(0.8, QColor(0, 175, 255, 35))
                aurora.setColorAt(1.0, QColor(0, 140, 255, 0))
                painter.setBrush(QBrush(aurora))
                painter.drawRoundedRect(0, 0, w, h, 4, 4)

            elif self.effect == "grad70":
                # Розово-красная: перламутровый шёлк — мягкое переливающееся сияние по всей площади полосы
                shimmer_a = 0.5 + 0.5 * math.sin(self._t * 2.6)
                shimmer_b = 0.5 + 0.5 * math.cos(self._t * 2.1 + 1.1)
                silk = QLinearGradient(0.0, 0.0, wf, hf)
                silk.setColorAt(0.0, QColor(255, 215, 235, int(35 + 75 * shimmer_a)))
                silk.setColorAt(0.35, QColor(255, 245, 250, int(55 + 95 * shimmer_b)))
                silk.setColorAt(0.7, QColor(255, 185, 215, int(40 + 80 * (1.0 - shimmer_a))))
                silk.setColorAt(1.0, QColor(255, 235, 245, int(35 + 70 * (1.0 - shimmer_b))))
                painter.setBrush(QBrush(silk))
                painter.drawRoundedRect(0, 0, w, h, 4, 4)

            elif self.effect == "grad80":
                # Сине-фиолетовая: ультрафиолетовая аура — глубокое плавно дрейфующее неоновое свечение изнутри
                drift_x = wf * (0.5 + 0.32 * math.cos(self._t * 1.4))
                pulse_uv = 0.5 + 0.5 * math.sin(self._t * 2.8)
                uv_aura = QRadialGradient(drift_x, hf * 0.5, wf * (0.45 + 0.12 * pulse_uv))
                uv_aura.setColorAt(0.0, QColor(210, 165, 255, int(115 + 75 * pulse_uv)))
                uv_aura.setColorAt(0.45, QColor(135, 85, 255, int(75 + 55 * pulse_uv)))
                uv_aura.setColorAt(0.85, QColor(45, 95, 255, 30))
                uv_aura.setColorAt(1.0, QColor(25, 40, 220, 0))
                painter.setBrush(QBrush(uv_aura))
                painter.drawRoundedRect(0, 0, w, h, 4, 4)

            elif self.effect == "grad90":
                # Оранжево-фиолетовая: жидкое золото — второй широкий мягкий золотой блик навстречу основному
                counter_pos = 1.4 - self._shine_pos
                if -0.4 <= counter_pos <= 1.4:
                    gx = counter_pos * wf
                    liquid_gold = QLinearGradient(gx - 48.0, hf, gx + 48.0, 0.0)
                    liquid_gold.setColorAt(0.0, QColor(255, 200, 60, 0))
                    liquid_gold.setColorAt(0.3, QColor(255, 215, 80, 95))
                    liquid_gold.setColorAt(0.5, QColor(255, 240, 150, 175))
                    liquid_gold.setColorAt(0.7, QColor(255, 215, 80, 95))
                    liquid_gold.setColorAt(1.0, QColor(255, 200, 60, 0))
                    painter.setBrush(QBrush(liquid_gold))
                    painter.drawRoundedRect(0, 0, w, h, 4, 4)

            elif self.effect == "rainbow":
                # 100+ Легенда: пульсирующее световое ядро в центре и плавные световые волны к краям
                cx, cy = wf * 0.5, hf * 0.5
                pulse = 0.5 + 0.5 * math.sin(self._t * 3.8)

                # Мягкое пульсирующее световое ядро в центре
                core_r = wf * (0.24 + 0.12 * pulse)
                core = QRadialGradient(cx, cy, core_r)
                core.setColorAt(0.0, QColor(255, 255, 255, int(110 + 75 * pulse)))
                core.setColorAt(0.55, QColor(255, 255, 255, int(40 + 35 * pulse)))
                core.setColorAt(1.0, QColor(255, 255, 255, 0))
                painter.setBrush(QBrush(core))
                painter.drawRoundedRect(0, 0, w, h, 4, 4)

                # Плавные полупрозрачные световые волны, расходящиеся от центра к краям
                for phase_shift in (0.0, 0.5):
                    wave_prog = (self._t * 0.65 + phase_shift) % 1.0
                    fade = math.sin(wave_prog * math.pi)
                    alpha = int(130 * fade)
                    if alpha > 2:
                        offset = wave_prog * (wf * 0.58)
                        for direction in (-1.0, 1.0):
                            wx = cx + direction * offset
                            wave_grad = QLinearGradient(wx - 22.0, 0.0, wx + 22.0, 0.0)
                            wave_grad.setColorAt(0.0, QColor(255, 255, 255, 0))
                            wave_grad.setColorAt(0.5, QColor(255, 255, 255, alpha))
                            wave_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
                            painter.setBrush(QBrush(wave_grad))
                            painter.drawRoundedRect(0, 0, w, h, 4, 4)

            self._paint_epic_effects(painter, w, h, wf, hf, fill_w)

            # 3. Стеклянный глянцевый объём сверху и снизу (для всех уровней, включая < 50)
            glass = QLinearGradient(0.0, 0.0, 0.0, hf)
            glass.setColorAt(0.0, QColor(255, 255, 255, 105))
            glass.setColorAt(0.45, QColor(255, 255, 255, 22))
            glass.setColorAt(0.5, QColor(0, 0, 0, 28))
            glass.setColorAt(1.0, QColor(0, 0, 0, 65))
            painter.setBrush(QBrush(glass))
            painter.drawRoundedRect(0, 0, w, h, 4, 4)

            # 4. Мягкий пробегающий диагональный солнечный блик (для всех шкал 50+)
            if self.effect != "solid" and -0.25 <= self._shine_pos <= 1.35:
                sx = self._shine_pos * wf
                shine = QLinearGradient(sx - 36.0, 0.0, sx + 36.0, hf)
                shine.setColorAt(0.0, QColor(255, 255, 255, 0))
                shine.setColorAt(0.35, QColor(255, 255, 255, 75))
                shine.setColorAt(0.5, QColor(255, 255, 255, 175))
                shine.setColorAt(0.65, QColor(255, 255, 255, 75))
                shine.setColorAt(1.0, QColor(255, 255, 255, 0))
                painter.setBrush(QBrush(shine))
                painter.drawRoundedRect(0, 0, w, h, 4, 4)

            painter.restore()

        if self.effect == "mythic200":  # рамка переливается всеми цветами и дышит
            hue = int(self._phase * 720.0) % 360
            glow = 0.5 + 0.5 * math.sin(self._t * 5.0)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor.fromHsv(hue, 120, 255, int(120 + 110 * glow)), 2.0))
            painter.drawRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), 5, 5)

        painter.end()


# --- Баблы ---

def bubble_font() -> QFont:
    """Шрифт баблов: основной шрифт выбранной темы, жирный."""
    return QFont(themes.font_family(), 10, QFont.Weight.Bold)


class LevelUpToast(QWidget):
    """Плашка «новый уровень» сверху экрана: не зависит от бабла Георга, поэтому её не перебить."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel()
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setStyleSheet(
            "background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #FFB300, stop:1 #FF6F00); "
            "color: #FFFFFF; font-size: 14pt; font-weight: bold; padding: 10px 22px; "
            "border: 3px solid #FFFFFF; border-radius: 12px;"
        )
        lay.addWidget(self.label)

    def present(self, text: str) -> None:
        self.label.setText(text)
        self.adjustSize()
        geo = available_geometry_for(None)
        self.move(geo.center().x() - self.width() // 2, geo.top() + 90)
        self.show()
        self.raise_()


class SpeechBubble(QWidget):
    """Неблокирующий бабл над Георгом. Может содержать кликабельные кнопки-ответы.

    Не крадёт фокус (WA_ShowWithoutActivating + WindowDoesNotAcceptFocus).
    on_close вызывается ровно один раз при любом закрытии (клик, таймаут, замена).
    """

    def __init__(
        self,
        text: str,
        bg: str = "#FFFFD0",
        fg: str = "#000000",
        options: list[tuple[str, Callable[[], None]]] | None = None,
        on_close: Callable[[], None] | None = None,
        max_text_width: int = 260,
    ) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

        self._on_close = on_close
        self._dismissed = False
        self._has_options = bool(options)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.dismiss)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)

        if bg == "#FFFFD0" and fg == "#000000":  # обычный бабл — цвета темы; особые (красный и т.п.) не трогаем
            theme = themes.current()
            bg, fg = theme.bubble_bg, theme.bubble_fg
        frame = QFrame(self)
        frame.setObjectName("BubbleFrame")
        frame.setStyleSheet(
            f"QFrame#BubbleFrame {{ background-color: {bg}; border: 1px solid {themes.current().border}; "
            f"border-radius: 6px; }} "
            f"QLabel {{ color: {fg}; background: transparent; border: none; }}"
        )
        outer.addWidget(frame)

        inner = QVBoxLayout(frame)
        inner.setContentsMargins(10, 8, 10, 8)
        inner.setSpacing(6)

        label = QLabel(text)
        bfont = bubble_font()
        label.setFont(bfont)
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        rect = QFontMetrics(bfont).boundingRect(
            0, 0, max_text_width, 10_000, int(Qt.TextFlag.TextWordWrap), text
        )
        label.setFixedSize(rect.width() + 8, rect.height() + 8)
        inner.addWidget(label, alignment=Qt.AlignmentFlag.AlignCenter)

        if options:
            grid = QGridLayout()
            grid.setSpacing(4)
            for idx, (btn_text, cb) in enumerate(options):
                btn = QPushButton(btn_text)
                btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.setStyleSheet(themes.recolor(
                    "QPushButton { background-color: #FFFDF0; color: #1E1E1E; "
                    "border: 1px solid #999; border-radius: 4px; padding: 4px 8px; "
                    "font-size: 9pt; } QPushButton:hover { background-color: #F3E7A3; }"
                ))
                btn.clicked.connect(lambda _c=False, f=cb: self._on_option(f))
                grid.addWidget(btn, idx // 2, idx % 2)
            inner.addLayout(grid)

    def _on_option(self, callback: Callable[[], None]) -> None:
        try:
            callback()
        finally:
            self.dismiss()

    def start(self, duration_ms: int) -> None:
        self._timer.start(max(100, duration_ms))

    def dismiss(self) -> None:
        if self._dismissed:
            return
        self._dismissed = True
        self._timer.stop()
        self.hide()
        callback, self._on_close = self._on_close, None
        self.deleteLater()
        if callback:
            callback()

    def closeEvent(self, event) -> None:
        self.dismiss()
        event.accept()


def populate_theme_menu(menu: QMenu, controller: "GeorgAppController") -> None:
    """Пункты выбора темы (с галочкой на текущей). Нужен и в контекстном меню, и в окне статистики."""
    group = QActionGroup(menu)
    group.setExclusive(True)
    for key in themes.THEME_ORDER:
        emoji = "🪟" if key == "system" else themes.BUILTIN[key].emoji
        act = menu.addAction(f"{emoji} {themes.title_of(key)}")
        act.setCheckable(True)
        act.setChecked(key == controller.theme_key)
        act.triggered.connect(lambda _checked=False, k=key: controller.set_theme(k))
        group.addAction(act)


# --- Окно статистики ---


class StatsWindow(QWidget):
    """Окно статистики: виджеты создаются один раз, XP обновляется через set_fill()."""

    _NAME_EDIT_QSS = (
        "QLineEdit { background: #FFFFFF; color: #000000; border: 1px solid #3E2723; "
        "border-radius: 4px; padding: 2px 4px; font-weight: bold; font-size: 11pt; }"
    )

    GRADIENTS: dict[str, list[str]] = {
        "grad50": ["#FF9900", "#FF6600", "#FF3300", "#FF1100", "#EE0000"],
        "grad60": ["#0055FF", "#0099CC", "#00BBAA", "#00DD77", "#00FF44"],
        "grad70": ["#FF99CC", "#FF6699", "#FF3366", "#FF1144", "#EE0033"],
        "grad80": ["#0099FF", "#3366FF", "#6633FF", "#9900FF", "#BB00EE"],
        "grad90": ["#FF9900", "#CC3366", "#9900CC", "#6600EE", "#4400FF"],
        # 120-180: «очень крутые» градиенты с собственными эффектами
        "grad120": ["#00F5FF", "#4D7CFF", "#9B4DFF", "#FF2EE6", "#FF5E8A"],  # Плазма
        "grad130": ["#3A0000", "#9A1200", "#FF4500", "#FF9A00", "#FFE066"],  # Магма
        "grad140": ["#00112E", "#004E8C", "#00A3C4", "#5CF2FF", "#D8FFFF"],  # Глубина
        "grad150": ["#FF00A8", "#8A00FF", "#2D6BFF", "#00D1FF", "#00FFC6"],  # Киберпанк
        "grad160": ["#070018", "#2B0A6B", "#6B2BE0", "#E01FA8", "#FFD6FF"],  # Космос
        "grad170": ["#00382B", "#00A86B", "#6EF5A8", "#FFE066", "#FFB800"],  # Изумруд и золото
        "grad180": ["#FFFFFF", "#FFEFB0", "#FFC53D", "#FF7A00", "#FFF2C2"],  # Солнечное ядро (последний градиент)
    }
    # Награда за 200 уровень: радужное ядро с эффектами (цвета — по кругу, плюс золото)
    MYTHIC_COLORS = ["#FF3B3B", "#FFB300", "#FFF200", "#38FF7A", "#00E5FF", "#6B5BFF", "#FF3CF7", "#FFD700"]
    SOLID: dict[str, str] = {
        "green": "#00CC00",
        "blue": "#0088FF",
        "orange": "#FF8800",
        "teal": "#00CCCC",
        "red": "#FF2222",
    }

    def __init__(self, pet: "GeorgPetState", controller: "GeorgAppController") -> None:
        super().__init__()
        self.pet = pet
        self.controller = controller
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setObjectName("StatsWindow")
        themes.sset(self, 
            "QWidget#StatsWindow { background-color: #FFFFD8; border: 1px solid #888; "
            "border-radius: 6px; } QLabel, QPushButton { color: #1E1E1E; }"
        )

        self.vbox = QVBoxLayout(self)
        self.vbox.setContentsMargins(10, 8, 10, 8)
        self.vbox.setSpacing(6)

        # Имя (жирным, над уровнем) + кнопка «править»: имя меняется прямо здесь.
        self._editing_name = False
        self.name_lbl = self._make_label("font-weight: bold; font-size: 13pt; color: #000000;")
        self.btn_name_edit = self._make_small_button("✎", "Править имя")
        self.btn_name_edit.clicked.connect(self._start_name_edit)
        self.name_edit = QLineEdit()
        self.name_edit.setMaxLength(24)
        self.name_edit.setPlaceholderText("Твоё имя")
        themes.sset(self.name_edit, self._NAME_EDIT_QSS)
        self.name_edit.returnPressed.connect(self._commit_name_edit)
        self.btn_name_ok = self._make_small_button("✔", "Сохранить имя")
        self.btn_name_ok.clicked.connect(self._commit_name_edit)
        self.btn_name_cancel = self._make_small_button("✖", "Отмена")
        self.btn_name_cancel.clicked.connect(self._cancel_name_edit)
        name_row = QHBoxLayout()
        name_row.setContentsMargins(0, 0, 0, 0)
        name_row.setSpacing(4)
        name_row.addStretch(1)
        name_row.addWidget(self.name_lbl)
        name_row.addWidget(self.btn_name_edit)
        name_row.addWidget(self.name_edit, 1)
        name_row.addWidget(self.btn_name_ok)
        name_row.addWidget(self.btn_name_cancel)
        name_row.addStretch(1)
        self.vbox.addLayout(name_row)
        self._set_name_editing(False)

        self.lvl_lbl = self._make_label("font-weight: bold; font-size: 11pt; color: #000000;")
        self.stage_lbl = self._make_label("font-size: 9pt; color: #000000;")
        self.vbox.addWidget(self.lvl_lbl)
        self.vbox.addWidget(self.stage_lbl)

        # Слот для полосы (виджет полосы пересоздаётся только при rebuild())
        self.bar_holder = QVBoxLayout()
        self.bar_holder.setContentsMargins(0, 0, 0, 0)
        self.vbox.addLayout(self.bar_holder)
        self.bar: GradientProgressBar | None = None
        # Независимые немодальные окна «Сменить шкалу» / «Конвертировать опыт» (parent=None, без exec()).
        self._scale_win: QDialog | None = None
        self._convert_win: QDialog | None = None
        self._convert_refresh: Callable[[], None] | None = None

        self.xp_lbl = self._make_label("font-size: 8pt; color: #000000;")
        self.promo_lbl = self._make_label("font-size: 7pt; color: #FF8800;")
        self.promo_lbl.setText("🏷️ промокод: -3 к цене уровня")
        self.streak_lbl = QLabel()  # плашка серии с обводкой чуть темнее/светлее фона (на любой теме)
        self.streak_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themes.sset(
            self.streak_lbl,
            "font-size: 8pt; color: #666666; border: 1px solid #A1B2C3; border-radius: 9px; "
            "padding: 2px 10px; background-color: #A1B2C4;",
        )
        self.vbox.addWidget(self.xp_lbl)
        self.vbox.addWidget(self.promo_lbl)
        self.vbox.addWidget(self.streak_lbl)

        # Бустер опыта: яркая мигающая плашка с таймером (видна на тёмной и светлой теме)
        self.booster_lbl = BoosterBadge()
        self.booster_lbl.hide()
        self.vbox.addWidget(self.booster_lbl)
        self._booster_ui_timer = QTimer(self)
        self._booster_ui_timer.setInterval(500)
        self._booster_ui_timer.timeout.connect(self._tick_booster)
        self._rainbow_on = False
        # Таймеры бустера и радужной шкалы работают только пока окно статистики видно (show/hideEvent ниже).

        # «История с Георгом»: накопленная статистика за всё время.
        self.hist_title = self._make_label("font-size: 9pt; font-weight: bold; color: #000000;")
        self.hist_title.setText("📖 История с Георгом")
        self.hist_lbl = QLabel()
        self.hist_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        themes.sset(self.hist_lbl, 
            "font-size: 8pt; color: #222222; background-color: #FFF6B8; "
            "border: 1px solid #D9C86A; border-radius: 5px; padding: 4px 8px;"
        )
        self.vbox.addWidget(self.hist_title)
        self.vbox.addWidget(self.hist_lbl)

        self.btn_hide = QPushButton("Скрыть")
        self.btn_hide.clicked.connect(self.hide)
        self.btn_auto = QPushButton()
        self.btn_auto.clicked.connect(self.controller.configure_autosave)
        self.btn_scale = QPushButton("🎨 Сменить шкалу")
        self.btn_scale.clicked.connect(self._open_scale_picker)
        self.btn_convert = QPushButton("🔁 Конвертировать опыт")
        self.btn_convert.clicked.connect(self._open_convert_dialog)
        self.btn_theme = QPushButton("⚙️ Параметры")
        self.btn_theme.clicked.connect(self.controller.ui.show_settings_window)
        self.btn_bio = QPushButton("📝 О себе")
        self.btn_bio.clicked.connect(self.controller.ui.show_bio_window)
        for btn in (
            self.btn_convert,
            self.btn_theme,
            self.btn_bio,
            self.btn_hide,
            self.btn_auto,
            self.btn_scale,
        ):
            self.vbox.addWidget(btn)

        self.rainbow_timer = QTimer(self)
        self.rainbow_timer.timeout.connect(self._cycle_rainbow)

        self._built_level = -1
        self._built_sig: tuple[str, str] = ("", "")

        self.rebuild()

    @staticmethod
    def _make_small_button(text: str, tip: str) -> QPushButton:
        btn = QPushButton(text)
        btn.setToolTip(tip)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedSize(24, 22)
        themes.sset(btn, 
            "QPushButton { background-color: #FFFDF0; color: #3E2723; border: 1px solid #3E2723; "
            "border-radius: 4px; font-weight: bold; font-size: 10pt; padding: 0px; } "
            "QPushButton:hover { background-color: #C5E1A5; } "
            "QPushButton:pressed { background-color: #93C572; }"
        )
        return btn

    # --- Имя: правка на месте ---

    def _set_name_editing(self, editing: bool) -> None:
        self._editing_name = editing
        self.name_lbl.setVisible(not editing)
        self.btn_name_edit.setVisible(not editing)
        self.name_edit.setVisible(editing)
        self.btn_name_ok.setVisible(editing)
        self.btn_name_cancel.setVisible(editing)

    def _start_name_edit(self) -> None:
        self.name_edit.setText(self.pet.user_name)
        themes.sset(self.name_edit, self._NAME_EDIT_QSS)
        self._set_name_editing(True)
        self.activateWindow()
        self.name_edit.setFocus()
        self.name_edit.selectAll()

    def _commit_name_edit(self) -> None:
        if self.controller.rename_user(self.name_edit.text()):
            self._set_name_editing(False)
            self._update_values()
        else:  # пустое имя: подсвечиваем поле красным и не закрываем правку
            themes.sset(self.name_edit, self._NAME_EDIT_QSS.replace("#3E2723", "#C62828"))

    def _cancel_name_edit(self) -> None:
        self._set_name_editing(False)
        self._update_values()

    def keyPressEvent(self, event) -> None:
        if self._editing_name and event.key() == Qt.Key.Key_Escape:
            self._cancel_name_edit()
            return
        super().keyPressEvent(event)

    # --- История с Георгом ---

    def _history_text(self) -> str:
        pet = self.pet
        try:
            first = datetime.datetime.strptime(pet.first_run_date, "%Y%m%d").date()
            days = max(1, (datetime.date.today() - first).days + 1)
            since = first.strftime("%d.%m.%Y")
            together = f"🗓 Вместе: {days} дн. (с {since})"
        except ValueError:
            together = "🗓 Вместе: —"
        hours, minutes = divmod(pet.total_minutes, 60)
        time_txt = f"{hours} ч {minutes:02d} мин" if hours else f"{minutes} мин"
        return "\n".join(
            [
                together,
                f"⏱ Время с Георгом: {time_txt}",
                f"🎰 Казино: {pet.stat_casino_spins} спинов · выиграно {pet.stat_casino_gm} ЗМ",
                f"🛍 Потрачено в магазине: {pet.stat_shop_spent} ЗМ",
                f"🎁 Подарки: отправлено {pet.stat_gifts_sent} · получено {pet.stat_gifts_received}",
                f"⚔ ПВП-рейтинг: {pet.pvp_rating} · побед подряд: {pet.pvp_win_streak}",
            ]
        )

    @staticmethod
    def _make_label(style: str) -> QLabel:
        lbl = QLabel()
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        themes.sset(lbl, style + " border: none;")
        return lbl

    # --- Вычисление вида шкалы ---

    def _stage_text(self) -> str:
        lvl = self.pet.user_lvl
        if lvl >= 200:
            return "Конец пути"
        if lvl >= 150:
            return "Миф"
        if lvl >= 100:
            return "Легенда"
        if lvl >= 75:
            return "Ветеран"
        if lvl >= 50:
            return "Олд"
        if lvl >= 25:
            return "Опытный"
        if lvl >= 10:
            return "Заинтересованный"
        return "Новичок"

    def _resolve_scale(self) -> str:
        if self.pet.active_scale != "auto":
            return self.pet.active_scale
        lvl = self.pet.user_lvl
        if lvl >= 200:
            return "mythic200"
        for need, key in ((180, "grad180"), (170, "grad170"), (160, "grad160"), (150, "grad150"),
                          (140, "grad140"), (130, "grad130"), (120, "grad120")):
            if lvl >= need:
                return key
        if lvl >= 100:
            return "rainbow"
        if lvl >= 90:
            return "grad90"
        if lvl >= 80:
            return "grad80"
        if lvl >= 70:
            return "grad70"
        if lvl >= 60:
            return "grad60"
        if lvl >= 50:
            return "grad50"
        if lvl >= 40:
            return "red"
        if lvl >= 30:
            return "teal"
        if lvl >= 20:
            return "orange"
        if lvl >= 10:
            return "blue"
        return "green"

    def _signature(self) -> tuple[str, str]:
        return ("scale", self._resolve_scale())

    def _bar_colors(self) -> list[str]:
        kind, scale = self._built_sig
        if scale == "rainbow":
            return self._rainbow_colors()
        if scale == "mythic200":
            return self.MYTHIC_COLORS
        if scale in self.GRADIENTS:
            return self.GRADIENTS[scale]
        col = self.SOLID.get(scale, "#00CC00")
        return [col, col]

    def _rainbow_colors(self) -> list[str]:
        hue = self.pet.rainbow_hue
        return [hsv_to_hex(hue + 60 * i) for i in range(6)]

    def _fill_ratio(self) -> float:
        pet = self.pet
        if pet.user_lvl >= 100:  # шкала показывает, сколько накоплено до следующего уровня (на 200-м — до +1 ЗМ)
            cost = pet.level_cost() or pet.LEGEND_XP_PER_GM
            return min(1.0, pet.user_xp / max(1, cost))
        threshold = max(1, pet.next_lvl_xp - pet.xp_discount)
        return min(1.0, pet.user_xp / threshold)

    # --- Обновления ---

    def rebuild(self) -> None:
        """Полная пересборка структуры: при смене уровня, шкалы или радуги."""
        self.rainbow_timer.stop()
        self._built_level = self.pet.user_lvl
        self._built_sig = self._signature()

        if self.bar is not None:
            self.bar_holder.removeWidget(self.bar)
            self.bar.deleteLater()

        kind, scale = self._built_sig
        is_rainbow = scale == "rainbow"
        if scale in ("rainbow", "mythic200") or scale in self.GRADIENTS:
            effect = scale
        else:
            effect = "solid"

        self.bar = GradientProgressBar(
            colors=self._bar_colors(),
            fill_ratio=self._fill_ratio(),
            height=20 if scale == "mythic200" else (16 if is_rainbow or scale in GradientProgressBar.NEW_FLOW else 15),
            width=170,
            effect=effect,
        )
        self.bar_holder.addWidget(self.bar, alignment=Qt.AlignmentFlag.AlignCenter)
        self._rainbow_on = is_rainbow
        if is_rainbow and self.isVisible():
            self.rainbow_timer.start(50)

        self.btn_scale.setVisible(self.pet.user_lvl >= 50)
        self.btn_convert.setVisible(self.pet.user_lvl >= 100)

        self._update_values()
        self.adjustSize()

    def refresh(self) -> None:
        """Лёгкое обновление (XP, серия, бустер): без пересоздания виджетов."""
        if self._built_level != self.pet.user_lvl or self._built_sig != self._signature():
            self.rebuild()
            return
        self._update_values()

    def _update_values(self) -> None:
        lvl = self.pet.user_lvl
        if not self._editing_name:
            self.name_lbl.setText(self.pet.user_name)
        self.hist_lbl.setText(self._history_text())
        self.lvl_lbl.setText(f"Уровень {lvl}")
        self.stage_lbl.setText(f'стаж "{self._stage_text()}"')

        if self.bar is not None:
            self.bar.set_fill(self._fill_ratio())

        show_xp = lvl < 100
        self.xp_lbl.setVisible(True)
        if show_xp:
            threshold = max(1, self.pet.next_lvl_xp - self.pet.xp_discount)
            self.xp_lbl.setText(f"{self.pet.user_xp} / {threshold} XP")
        else:  # 100+: XP копится, меняется на уровень или ЗМ кнопкой «Конвертировать опыт»
            cost = self.pet.level_cost()
            goal = f"{cost} XP до уровня {lvl + 1}" if cost else f"{self.pet.LEGEND_XP_PER_GM} XP = 1 ЗМ"
            self.xp_lbl.setText(f"{self.pet.user_xp} XP накоплено · {goal}")
        self.promo_lbl.setVisible(show_xp and self.pet.xp_discount > 0)

        streak_txt = (
            f"🔥 Серия: {self.pet.login_streak} дн."
            if self.pet.login_streak > 0
            else "Серия: 0 дн."
        )
        if self.pet.streak_freezes > 0:
            streak_txt += f" · 🧊 {self.pet.streak_freezes}"
        self.streak_lbl.setText(streak_txt)
        self._tick_booster()

        self.btn_auto.setText("💾 Настроить автосохранение")
        minutes = self.pet.auto_save_minutes
        self.btn_auto.setToolTip(
            "Сейчас: не сохранять" if minutes == 0 else f"Сейчас: каждые {minutes} мин"
        )

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._tick_booster()
        self._booster_ui_timer.start()
        if self._rainbow_on:
            self.rainbow_timer.start(50)

    def hideEvent(self, event) -> None:
        self._booster_ui_timer.stop()
        self.rainbow_timer.stop()
        super().hideEvent(event)

    def _tick_booster(self) -> None:
        """Таймер бустера: «БУСТЕР x3 — 4:32», плашка своего цвета (x2 зелёный ... x9 розовый)."""
        mult = self.pet.xp_multiplier
        left_ms = self.pet.booster_timer.remainingTime()
        active = mult > 1 and left_ms > 0
        if active != self.booster_lbl.isVisible():
            self.booster_lbl.setVisible(active)
            self.adjustSize()
        if not active:
            return
        pool = self.pet.booster_pool_total()
        extra = f"  (+{format_mmss(pool)} в запасе)" if pool > 0 else ""
        self.booster_lbl.set_boost(mult, f"БУСТЕР x{mult} — {format_mmss(left_ms // 1000)}{extra}")

    # --- Независимые окна (parent=None): не проваливаются под рабочий стол и не морозят Георга ---

    def _make_floating_dialog(self, title: str) -> QDialog:
        """Немодальное окно без родителя. Родитель StatsWindow (Qt.Tool) утаскивал диалог под рабочий стол."""
        dlg = QDialog(None)
        dlg.setWindowTitle(title)
        dlg.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        dlg.setModal(False)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        return dlg

    def _show_floating_dialog(self, dlg: QDialog, width: int | None = None, height: int | None = None) -> None:
        """Ставит окно рядом со статистикой (внутри экрана), показывает и выводит на передний план."""
        if width is not None and height is not None:
            dlg.resize(width, height)
        else:
            dlg.adjustSize()
        w, h = dlg.width(), dlg.height()
        ref = self.frameGeometry()
        geo = available_geometry_for(ref.center())
        x = ref.right() + 10
        if x + w - 1 > geo.right():
            x = ref.left() - w - 10
        dlg.move(clamp_to_screen(x, ref.top(), w, h, ref.center()))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def refresh_floating_windows(self) -> None:
        """Обновляет открытые независимые окна (опыт меняется, пока окно конвертации открыто)."""
        if self._convert_win is not None and self._convert_refresh is not None:
            try:
                self._convert_refresh()
            except RuntimeError:  # окно уже уничтожено Qt
                self._convert_win = None
                self._convert_refresh = None

    def _open_convert_dialog(self) -> None:
        """С 100 уровня: накопленный опыт -> следующий уровень или Золотые мандарины + авто-конвертация."""
        if self._convert_win is not None:
            try:
                self.refresh_floating_windows()
                self._convert_win.show()
                self._convert_win.raise_()
                self._convert_win.activateWindow()
                return
            except RuntimeError:
                self._convert_win = None
                self._convert_refresh = None

        pet = self.pet
        dlg = self._make_floating_dialog("🔁 Конвертация опыта")
        themes.sset(
            dlg,
            "QDialog { background-color: #FFFFD8; border: 1px solid #888; } "
            "QLabel, QRadioButton { color: #1E1E1E; } "
            "QPushButton { background-color: #FFFDF0; color: #1E1E1E; border: 1px solid #999; "
            "border-radius: 4px; padding: 6px 10px; } "
            "QPushButton:hover { background-color: #F3E7A3; } QPushButton:disabled { color: #888888; }",
        )
        dlg.setMinimumWidth(380)
        lay = QVBoxLayout(dlg)
        info = QLabel()
        info.setWordWrap(True)
        result = QLabel("")
        result.setWordWrap(True)
        themes.sset(result, "font-weight: bold; color: #1E8E3E;")
        btn_level = QPushButton()
        btn_gm1 = QPushButton()
        btn_gm_all = QPushButton()
        for w in (info, btn_level, btn_gm1, btn_gm_all):
            lay.addWidget(w)

        # --- Авто-конвертация (с 100 уровня): режим хранится в save.json под ключом "AutoConvert" ---
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        lay.addWidget(sep)
        auto_title = QLabel("Авто-конвертация (с 100 уровня)")
        themes.sset(auto_title, "font-weight: bold;")
        lay.addWidget(auto_title)
        auto_modes = (
            (pet.AUTO_CONVERT_OFF, "Ручное (ничего)", "Опыт копится, конвертируешь сам."),
            (
                pet.AUTO_CONVERT_LEVEL,
                "Автоматически в уровень",
                "Как только опыта хватает на следующий уровень (до 200-го), уровень повышается сам.",
            ),
            (
                pet.AUTO_CONVERT_GM,
                "Автоматически в Золотые мандарины",
                f"Каждые {pet.LEGEND_XP_PER_GM} XP сами меняются на 1 ЗМ.",
            ),
        )
        radios: dict[str, QRadioButton] = {}
        for mode, label, hint in auto_modes:
            rb = QRadioButton(label)
            rb.setToolTip(hint)
            rb.setChecked(pet.auto_convert == mode)
            lay.addWidget(rb)
            hint_lbl = QLabel(hint)
            hint_lbl.setWordWrap(True)
            themes.sset(hint_lbl, "color: #555555; font-size: 8pt; margin-left: 22px;")
            lay.addWidget(hint_lbl)
            radios[mode] = rb

        lay.addWidget(result)
        btn_close = QPushButton("Закрыть")
        btn_close.clicked.connect(dlg.close)
        lay.addWidget(btn_close)

        def refresh() -> None:
            cost = pet.level_cost()
            gm_all = pet.gm_convertible()
            if pet.user_lvl >= 200:
                info.setText(f"Опыт накоплен: {pet.user_xp} XP\nУровень максимальный (200). Опыт можно менять на ЗМ: "
                             f"{pet.LEGEND_XP_PER_GM} XP = 1 ЗМ.")
                btn_level.setText("⬆ Уровень максимальный")
            else:
                info.setText(f"Опыт накоплен: {pet.user_xp} XP\nСледующий уровень ({pet.user_lvl + 1}) стоит {cost} XP, "
                             f"1 ЗМ стоит {pet.LEGEND_XP_PER_GM} XP.")
                btn_level.setText(f"⬆ В следующий уровень (−{cost} XP)")
            btn_level.setEnabled(pet.can_convert_to_level())
            btn_gm1.setText(f"🍊 В 1 ЗМ (−{pet.LEGEND_XP_PER_GM} XP)")
            btn_gm1.setEnabled(gm_all >= 1)
            btn_gm_all.setText(f"🍊 Всё в ЗМ (+{gm_all} ЗМ)")
            btn_gm_all.setEnabled(gm_all >= 1)
            for mode, rb in radios.items():  # режим мог поменяться в другом месте
                if rb.isChecked() != (pet.auto_convert == mode):
                    rb.blockSignals(True)
                    rb.setChecked(pet.auto_convert == mode)
                    rb.blockSignals(False)

        def do(action) -> None:
            text = action()  # pet сам обновит статистику (on_stats_refresh -> refresh() этого окна)
            if text:
                result.setText(text.replace("\n", " · "))
            refresh()

        def on_mode(mode: str, checked: bool) -> None:
            if not checked:
                return
            text = pet.set_auto_convert(mode)
            if text:
                result.setText(text.replace("\n", " · "))
            else:
                names = {m: lbl for m, lbl, _h in auto_modes}
                result.setText(f"Режим: {names[mode]}")
            refresh()

        for mode, rb in radios.items():
            rb.toggled.connect(lambda checked, m=mode: on_mode(m, checked))
        btn_level.clicked.connect(lambda: do(pet.convert_xp_to_level))
        btn_gm1.clicked.connect(lambda: do(lambda: pet.convert_xp_to_gm(1)))
        btn_gm_all.clicked.connect(lambda: do(lambda: pet.convert_xp_to_gm(None)))

        def on_finished(_code: int = 0) -> None:
            self._convert_win = None
            self._convert_refresh = None

        dlg.finished.connect(on_finished)
        self._convert_win = dlg
        self._convert_refresh = refresh
        refresh()
        self._show_floating_dialog(dlg)

    def _cycle_rainbow(self) -> None:
        if self.bar is None or self._built_sig[1] != "rainbow":
            return
        self.pet.rainbow_hue = (self.pet.rainbow_hue + 10) % 360
        self.bar.set_colors(self._rainbow_colors())

    def _open_scale_picker(self) -> None:
        if self._scale_win is not None:
            try:
                self._scale_win.show()
                self._scale_win.raise_()
                self._scale_win.activateWindow()
                return
            except RuntimeError:
                self._scale_win = None

        dlg = self._make_floating_dialog("🎨 Шкала прогресса")
        themes.sset(dlg,
            "QDialog { background-color: #FFFFD8; border: 1px solid #888; } "
            "QLabel { color: #1E1E1E; font-weight: bold; } "
            "QScrollArea { border: none; background: transparent; } "
            "QWidget#ScaleList { background: transparent; } "
            "QPushButton { background-color: #FFFDF0; color: #1E1E1E; border: 1px solid #999; "
            "border-radius: 4px; padding: 5px 10px; text-align: left; font-size: 9pt; } "
            "QPushButton:hover { background-color: #F3E7A3; }"
        )
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)

        # Список шкал в прокручиваемой области: на низких экранах окно не вылезает за край.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        inner.setObjectName("ScaleList")
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(0, 0, 4, 0)
        layout.setSpacing(4)
        scales = [
            ("Авто (по уровню)", "auto", 1),
            ("Зелёная (1-9)", "green", 1),
            ("Синяя (10-19)", "blue", 10),
            ("Оранжевая (20-29)", "orange", 20),
            ("Бирюзовая (30-39)", "teal", 30),
            ("Красная (40-49)", "red", 40),
            ("Оранжево-красная (50-59)", "grad50", 50),
            ("Сине-зелёная (60-69)", "grad60", 60),
            ("Розово-красная (70-79)", "grad70", 70),
            ("Сине-фиолетовая (80-89)", "grad80", 80),
            ("Оранжево-фиолетовая (90-99)", "grad90", 90),
            ("🌈 Радуга (100+)", "rainbow", 100),
            ("Плазма (120+)", "grad120", 120),
            ("Магма (130+)", "grad130", 130),
            ("Глубина (140+)", "grad140", 140),
            ("Киберпанк (150+)", "grad150", 150),
            ("Космос (160+)", "grad160", 160),
            ("Изумруд и золото (170+)", "grad170", 170),
            ("Солнечное ядро (180+)", "grad180", 180),
            ("👑 Хаос Георга (200)", "mythic200", 200),
        ]
        buttons: dict[str, tuple[QPushButton, str]] = {}

        def mark_current() -> None:
            for key, (btn, label) in buttons.items():
                btn.setText(f"✔ {label}" if key == self.pet.active_scale else label)

        def pick(key: str) -> None:
            self._select_scale(key)
            mark_current()

        for label, key, min_lvl in scales:
            if self.pet.user_lvl >= min_lvl:
                b = QPushButton(label)
                b.clicked.connect(lambda _c=False, k=key: pick(k))
                layout.addWidget(b)
                buttons[key] = (b, label)
        layout.addStretch(1)
        mark_current()
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

        btn_done = QPushButton("✅ Готово")
        themes.sset(btn_done,
            "QPushButton { background-color: #C5E1A5; color: #1E1E1E; border: 1px solid #3E2723; "
            "border-radius: 4px; padding: 6px; text-align: center; font-weight: bold; } "
            "QPushButton:hover { background-color: #AED581; }"
        )
        btn_done.clicked.connect(dlg.close)
        outer.addWidget(btn_done)

        def on_finished(_code: int = 0) -> None:
            self._scale_win = None

        dlg.finished.connect(on_finished)
        self._scale_win = dlg

        # Размер: по содержимому, но не выше 80% высоты экрана (дальше — вертикальная прокрутка).
        inner.adjustSize()
        ref = self.frameGeometry()
        geo = available_geometry_for(ref.center())
        want_w = max(260, inner.sizeHint().width() + 16 + 24)  # поля + полоса прокрутки
        want_h = inner.sizeHint().height() + btn_done.sizeHint().height() + 16 + 6 + 8
        max_h = int(geo.height() * 0.8)
        self._show_floating_dialog(dlg, min(want_w, geo.width() - 40), min(want_h, max_h))

    def _select_scale(self, key: str) -> None:
        self.pet.active_scale = key
        self.controller.save_state()
        self.rebuild()


# --- HUD голосового управления ---


class VoiceHUDWidget(QWidget):
    """Полупрозрачный клик-сквозной оверлей: эквалайзер + строка распознавания."""

    BAR_COUNT = 7
    TEXT_HOLD_S = 3.0
    FADE_S = 0.6

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFixedSize(210, 64)

        self._levels = [0.0] * self.BAR_COUNT
        self._target = 0.0
        self._last_level_t = 0.0
        self._state = "listening"
        self._phrase = ""
        self._phrase_ok = True
        self._phrase_t = -1_000.0
        self._phase = 0.0

        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        self._phrase = ""
        self._phrase_t = -1_000.0
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    @pyqtSlot(float)
    def set_level(self, level: float) -> None:
        self._target = max(0.0, min(1.0, float(level)))
        self._last_level_t = time.monotonic()

    @pyqtSlot(str)
    def set_state(self, state: str) -> None:
        self._state = state

    @pyqtSlot(str, bool)
    def show_phrase(self, text: str, ok: bool) -> None:
        self._phrase = text
        self._phrase_ok = ok
        self._phrase_t = time.monotonic()

    def _tick(self) -> None:
        now = time.monotonic()
        real = (now - self._last_level_t) < 0.4
        processing = self._state == "processing"
        for i in range(self.BAR_COUNT):
            if real:
                wob = 0.65 + 0.35 * abs(math.sin(self._phase * 2.1 + i * 1.3))
                target = self._target * wob
            elif processing:
                target = 0.25 + 0.25 * (1 + math.sin(self._phase * 3.0 + i * 0.8)) / 2
            else:
                target = 0.10 + 0.10 * (1 + math.sin(self._phase * 1.2 + i * 0.7)) / 2
            self._levels[i] += (target - self._levels[i]) * 0.35
        self._phase += 0.12
        self.update()

    def _current_text(self) -> tuple[str, float, QColor]:
        age = time.monotonic() - self._phrase_t
        if self._phrase and age < self.TEXT_HOLD_S:
            alpha = 1.0
            if age > self.TEXT_HOLD_S - self.FADE_S:
                alpha = max(0.0, (self.TEXT_HOLD_S - age) / self.FADE_S)
            mark = "✅" if self._phrase_ok else "❌"
            color = QColor("#FFFFFF") if self._phrase_ok else QColor("#FF9A8A")
            return f'🎤 "{self._phrase}" → {mark}', alpha, color
        base = "🎤 Распознаю..." if self._state == "processing" else "🎤 Слушаю..."
        alpha = 1.0
        since_hide = age - self.TEXT_HOLD_S
        if self._phrase and since_hide < 0.4:
            alpha = max(0.0, since_hide / 0.4)
        return base, alpha, QColor("#D0D0D0")

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(18, 18, 28, 170))
        painter.drawRoundedRect(0, 0, w, h, 10, 10)

        n = self.BAR_COUNT
        bar_w, gap, area_h = 14.0, 8.0, 28.0
        total = n * bar_w + (n - 1) * gap
        x0 = (w - total) / 2
        for i, lv in enumerate(self._levels):
            bh = 4.0 + max(0.0, min(1.0, lv)) * (area_h - 4.0)
            y = 8.0 + (area_h - bh) / 2
            if self._state == "processing":
                color = QColor(255, 175, 0, 220)
            else:
                color = QColor(int(40 + 80 * lv), int(210 - 40 * lv), int(150 + 90 * lv), 225)
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(x0 + i * (bar_w + gap), y, bar_w, bh), 3, 3)

        text, alpha, color = self._current_text()
        color.setAlphaF(max(0.0, min(1.0, alpha)))
        font = QFont("Segoe UI", 9)
        painter.setFont(font)
        painter.setPen(color)
        elided = QFontMetrics(font).elidedText(text, Qt.TextElideMode.ElideRight, w - 16)
        painter.drawText(
            QRectF(8, 40, w - 16, 20),
            int(Qt.AlignmentFlag.AlignCenter),
            elided,
        )
        painter.end()


# --- Значок удивления «❗» над головой Георга ---


class _SurpriseBadge(QWidget):
    """Прозрачный слой поверх спрайта: рисует «❗», который растёт с фазой удивления (1-7).

    Это дочерний слой, а не paintEvent самого GeorgUI: кадр лежит в дочернем QLabel и перекрыл бы
    рисунок родителя. Мыши слой не мешает (клики проходят сквозь него).
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.phase = 0

    def set_phase(self, phase: int) -> None:
        phase = max(0, min(7, int(phase)))
        if phase != self.phase:
            self.phase = phase
            self.setVisible(phase > 0)
            self.update()

    def paintEvent(self, event) -> None:
        if self.phase <= 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        marks = 1 if self.phase <= 3 else (2 if self.phase <= 6 else 3)  # ❗ / ❗❗ / ❗❗❗
        mh = h * (0.16 + 0.035 * (self.phase - 1))  # высота знака: от 16% до ~37% окна
        mw = mh * 0.30
        gap = mw * 0.9
        total = marks * mw + (marks - 1) * gap
        x0 = (w - total) / 2
        y0 = 2.0
        shade = max(0, 70 - self.phase * 8)
        fill = QColor(229, 57 + shade // 4, 53)
        p.setPen(QPen(QColor(255, 255, 255, 235), max(1.5, mh * 0.04)))
        p.setBrush(fill)
        for i in range(marks):
            x = x0 + i * (mw + gap)
            bar_h = mh * 0.66
            p.drawRoundedRect(QRectF(x, y0, mw, bar_h), mw * 0.45, mw * 0.45)
            d = mw * 1.05
            p.drawEllipse(QRectF(x + (mw - d) / 2, y0 + mh - d, d, d))
        p.end()


# --- Главное окно Георга ---


class _AIChatBridge(QObject):
    result = pyqtSignal(int, object, object)


class GeorgChatWindow(QDialog):
    submitted = pyqtSignal(str)
    stop_requested = pyqtSignal()
    voice_requested = pyqtSignal()
    screen_requested = pyqtSignal()
    closed = pyqtSignal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._applied_theme_key = ""
        self._message_bubbles: list[QFrame] = []
        self._message_images: list[tuple[QFrame, QLabel, QPixmap]] = []
        self._system_notes: list[QLabel] = []
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.setWindowTitle("💭 Поговорить с Георгом")
        layout = QVBoxLayout(self)
        self.history_scroll = QScrollArea()
        self.history_scroll.setWidgetResizable(True)
        self.history_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.history_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.history_content = QWidget()
        self.history_content.setObjectName("ChatHistoryContent")
        self.history_content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.history_layout = QVBoxLayout(self.history_content)
        self.history_layout.setContentsMargins(8, 8, 8, 8)
        self.history_layout.setSpacing(7)
        self.history_layout.addStretch(1)
        self.history_scroll.setWidget(self.history_content)
        self.attachment_panel = QWidget()
        attachment_row = QHBoxLayout(self.attachment_panel)
        attachment_row.setContentsMargins(0, 0, 0, 0)
        attachment_row.setSpacing(7)
        self.attachment_preview = QLabel()
        self.attachment_preview.setFixedSize(50, 50)
        self.attachment_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.attachment_title = QLabel("Скриншот")
        self.attachment_remove = QPushButton("✖")
        self.attachment_remove.setFixedSize(26, 26)
        self.attachment_remove.setToolTip("Открепить скриншот")
        self.attachment_remove.clicked.connect(self.clear_screenshot_attachment)
        attachment_row.addWidget(self.attachment_preview)
        attachment_row.addWidget(self.attachment_title)
        attachment_row.addStretch(1)
        attachment_row.addWidget(self.attachment_remove)
        self.attachment_panel.hide()
        self.screenshot_data_url: str | None = None
        self.screenshot_bounds: tuple[int, int, int, int] | None = None
        self.screenshot_size: tuple[int, int] | None = None
        self.screenshot_tooltip = ""
        self.screenshot_image: QPixmap | None = None
        self.input = QLineEdit()
        self.input.setPlaceholderText("Сообщение...")
        self.input.returnPressed.connect(self._submit)
        self.send_button = QPushButton("Отправить")
        self.send_button.setAutoDefault(False)
        self.send_button.setDefault(False)
        self.send_button.clicked.connect(self._send_button_clicked)
        self.mic_button = QPushButton("🎤")
        self.mic_button.setToolTip("Продиктовать сообщение")
        self.mic_button.clicked.connect(self.voice_requested.emit)
        layout.addWidget(self.history_scroll, 1)
        layout.addWidget(self.attachment_panel)
        row = QHBoxLayout()
        row.addWidget(self.input, 1)
        row.addWidget(self.mic_button)
        row.addWidget(self.send_button)
        layout.addLayout(row)
        screen_row = QHBoxLayout()
        screen_row.addStretch(1)
        self.screen_button = QPushButton("🖥️ Показать экран")
        self.screen_button.clicked.connect(self.screen_requested.emit)
        screen_row.addWidget(self.screen_button)
        layout.addLayout(screen_row)
        self.pending = False
        self._pending_started_at = 0.0
        self._screen_cooldown = 0
        self.resize(360, 310)
        themes.register_theme_listener(self.apply_theme)
        self.apply_theme(force=True)

    def _submit(self) -> None:
        if self.pending:
            return
        self.submitted.emit(self.input.text())

    def _send_button_clicked(self) -> None:
        if self.pending:
            if time.monotonic() - self._pending_started_at < 0.25:
                return
            self.stop_requested.emit()
            return
        self._submit()

    def append_message(
        self,
        speaker: str,
        text: str,
        attachment_tooltip: str | None = None,
        attachment_preview: QPixmap | None = None,
    ) -> None:
        row = QWidget(self.history_content)
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(0)
        bubble = QFrame(row)
        bubble.setObjectName("ChatMessageBubble")
        bubble.setProperty("speaker", speaker)
        bubble.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        bubble.setMaximumWidth(self._max_bubble_width())
        bubble_layout = QVBoxLayout(bubble)
        bubble_layout.setContentsMargins(10, 7, 10, 7)
        bubble_layout.setSpacing(4)

        sender_label = QLabel(speaker, bubble)
        sender_label.setObjectName("ChatSender")
        sender_font = sender_label.font()
        sender_font.setBold(True)
        sender_font.setPointSize(max(7, sender_font.pointSize() - 1))
        sender_label.setFont(sender_font)
        bubble_layout.addWidget(sender_label)

        if attachment_preview is not None and not attachment_preview.isNull():
            screenshot_label = QLabel(bubble)
            screenshot_label.setToolTip(attachment_tooltip or "")
            bubble_layout.addWidget(screenshot_label, 0, Qt.AlignmentFlag.AlignLeft)
            self._message_images.append((bubble, screenshot_label, attachment_preview.copy()))
            self._scale_message_image(bubble, screenshot_label, attachment_preview)

        message_label = QLabel(text, bubble)
        message_label.setObjectName("ChatMessageText")
        message_label.setTextFormat(Qt.TextFormat.PlainText)
        message_label.setWordWrap(True)
        message_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if attachment_tooltip:
            message_label.setToolTip(attachment_tooltip)
        bubble_layout.addWidget(message_label)

        is_user = speaker.strip().casefold() in {"ты", "you"}
        if is_user:
            row_layout.addStretch(1)
            row_layout.addWidget(bubble, 0, Qt.AlignmentFlag.AlignRight)
        else:
            row_layout.addWidget(bubble, 0, Qt.AlignmentFlag.AlignLeft)
            row_layout.addStretch(1)
        self.history_layout.addWidget(row)
        self._message_bubbles.append(bubble)
        self._style_message_bubble(bubble)
        QTimer.singleShot(10, self._scroll_to_bottom)

    def set_screenshot_attachment(
        self,
        data_url: str,
        preview: QPixmap,
        bounds: tuple[int, int, int, int],
    ) -> None:
        width, height = preview.width(), preview.height()
        self.screenshot_data_url = data_url
        self.screenshot_bounds = bounds
        self.screenshot_size = (width, height)
        self.screenshot_image = preview.copy()
        self.screenshot_tooltip = (
            f"Скриншот {width}×{height}; Георг на снимке: "
            f"x={bounds[0]}, y={bounds[1]}, w={bounds[2]}, h={bounds[3]}."
        )
        rounded = QPixmap(50, 50)
        rounded.fill(Qt.GlobalColor.transparent)
        scaled = preview.scaled(
            50,
            50,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        x = (50 - scaled.width()) // 2
        y = (50 - scaled.height()) // 2
        painter = QPainter(rounded)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, 50, 50), 6, 6)
        painter.setClipPath(clip)
        painter.drawPixmap(x, y, scaled)
        painter.end()
        self.attachment_preview.setPixmap(rounded)
        self.attachment_preview.setToolTip(self.screenshot_tooltip)
        self.attachment_panel.show()

    def clear_screenshot_attachment(self) -> None:
        self.screenshot_data_url = None
        self.screenshot_bounds = None
        self.screenshot_size = None
        self.screenshot_tooltip = ""
        self.screenshot_image = None
        self.attachment_preview.clear()
        self.attachment_preview.setToolTip("")
        self.attachment_panel.hide()

    def append_system_note(self, text: str) -> None:
        row = QWidget(self.history_content)
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.addStretch(1)
        note = QLabel(text, row)
        note.setObjectName("ChatSystemNote")
        note.setTextFormat(Qt.TextFormat.PlainText)
        note.setWordWrap(True)
        note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        note.setMaximumWidth(self._max_bubble_width())
        row_layout.addWidget(note)
        row_layout.addStretch(1)
        self.history_layout.addWidget(row)
        self._system_notes.append(note)
        self._style_system_note(note)
        QTimer.singleShot(10, self._scroll_to_bottom)

    def _max_bubble_width(self) -> int:
        width = self.history_scroll.viewport().width()
        if width <= 0:
            width = self.width()
        return max(120, round(width * 0.72))

    def _scroll_to_bottom(self) -> None:
        scrollbar = self.history_scroll.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _style_message_bubble(self, bubble: QFrame) -> None:
        theme = themes.current()
        if theme.key == "rainbow":
            is_user = str(bubble.property("speaker")).strip().casefold() in {"ты", "you"}
            background, foreground, border = (
                (theme.surface2, theme.text, theme.border)
                if is_user
                else (theme.bubble_bg, theme.bubble_fg, theme.border)
            )
            bubble.setStyleSheet(
                f"""
QFrame#ChatMessageBubble {{
    background-color: {background};
    color: {foreground};
    border: 1px solid {border};
    border-radius: 12px;
}}
QFrame#ChatMessageBubble QLabel {{
    background: transparent;
    color: {foreground};
    border: none;
}}
"""
            )
            return
        dark = QColor(theme.window).lightness() < 128
        is_user = str(bubble.property("speaker")).strip().casefold() in {"ты", "you"}
        if is_user:
            background, foreground, border = (
                ("#23415E", "#EAF4FF", "#355C80")
                if dark
                else ("#DCEEFF", "#102436", "#BBD9F5")
            )
        else:
            background, foreground, border = (
                ("#264222", "#E8F8E5", "#3A6334")
                if dark
                else ("#DFF7C8", "#142612", "#B8E396")
            )
        bubble.setStyleSheet(
            f"""
QFrame#ChatMessageBubble {{
    background-color: {background};
    color: {foreground};
    border: 1px solid {border};
    border-radius: 12px;
}}
QFrame#ChatMessageBubble QLabel {{
    background: transparent;
    color: {foreground};
    border: none;
}}
"""
        )

    def _style_system_note(self, note: QLabel) -> None:
        note.setStyleSheet(f"color: {themes.current().text_dim}; background: transparent;")

    def _scale_message_image(
        self,
        bubble: QFrame,
        label: QLabel,
        source: QPixmap,
    ) -> None:
        width = max(80, bubble.maximumWidth() - 24)
        scaled = source.scaled(
            min(220, width),
            150,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        label.setPixmap(scaled)
        label.setFixedSize(scaled.size())

    def _update_bubble_widths(self) -> None:
        maximum = self._max_bubble_width()
        for bubble in self._message_bubbles:
            bubble.setMaximumWidth(maximum)
            bubble.updateGeometry()
        for bubble, label, source in self._message_images:
            self._scale_message_image(bubble, label, source)
        for note in self._system_notes:
            note.setMaximumWidth(maximum)
            note.updateGeometry()

    def apply_theme(self, force: bool = False) -> None:
        if not hasattr(self, "history_scroll"):
            return
        theme = themes.current()
        if not force and self._applied_theme_key == theme:
            return
        self._applied_theme_key = theme
        self.setStyleSheet(
            f"""
QDialog {{ background-color: {theme.window}; color: {theme.text}; }}
QDialog QLineEdit {{
    background-color: {theme.input_bg};
    color: {theme.text};
    border: 1px solid {theme.border};
    border-radius: 5px;
    padding: 5px;
}}
QDialog QScrollArea {{ background-color: {theme.window}; border: none; }}
QDialog QScrollArea QWidget#qt_scrollarea_viewport,
QDialog QWidget#ChatHistoryContent {{ background-color: {theme.window}; }}
"""
        )
        for bubble in self._message_bubbles:
            self._style_message_bubble(bubble)
        for note in self._system_notes:
            self._style_system_note(note)

    def set_pending(self, pending: bool) -> None:
        self.pending = pending
        self._pending_started_at = time.monotonic() if pending else 0.0
        self.input.setEnabled(not pending)
        self.send_button.setEnabled(True)
        self.send_button.setText("⏹ Остановить" if pending else "Отправить")
        self.mic_button.setEnabled(not pending)
        self.screen_button.setEnabled(not pending and self._screen_cooldown == 0)

    def set_voice_listening(self, listening: bool) -> None:
        self.mic_button.setText("🔴" if listening else "🎤")
        self.mic_button.setToolTip("Слушаю..." if listening else "Продиктовать сообщение")
        self.mic_button.setEnabled(not listening and not self.pending)

    def set_screen_cooldown(self, seconds: int) -> None:
        self._screen_cooldown = max(0, seconds)
        cooling_down = self._screen_cooldown > 0
        self.screen_button.setEnabled(not cooling_down and not self.pending)
        self.screen_button.setText(
            f"🖥️ {self._screen_cooldown}с..." if cooling_down else "🖥️ Показать экран"
        )

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange:
            self.apply_theme()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "history_scroll"):
            QTimer.singleShot(0, self._update_bubble_widths)

    def closeEvent(self, event) -> None:
        self.closed.emit()
        super().closeEvent(event)


class ThemePreviewCard(QFrame):
    clicked = pyqtSignal(str)

    def __init__(self, key: str) -> None:
        super().__init__()
        self.key = key
        self.setObjectName("ThemePreviewCard")
        self.setMinimumSize(142, 88)
        self.setMaximumWidth(190)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 7)
        layout.setSpacing(5)
        self.title = QLabel()
        self.title.setObjectName("ThemeCardTitle")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.title)
        self.sample = QLabel("Выделенная кнопка")
        self.sample.setObjectName("ThemeCardSample")
        self.sample.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sample.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(self.sample)

    def update_theme(self, active_key: str) -> None:
        theme = themes.theme_by_key(self.key)
        emoji = "🪟" if self.key == "system" else themes.BUILTIN[self.key].emoji
        self.title.setText(f"{emoji} {themes.title_of(self.key)}")
        border = theme.accent if self.key == active_key else theme.border
        self.setStyleSheet(
            f"QFrame#ThemePreviewCard {{ background: {theme.window}; border: 2px solid {border}; "
            "border-radius: 8px; } "
            f"QLabel#ThemeCardTitle {{ color: {theme.text}; background: transparent; border: none; "
            "font-weight: bold; } "
            f"QLabel#ThemeCardSample {{ color: {theme.on_accent}; background: {theme.accent}; "
            f"border: 1px solid {theme.border}; border-radius: 5px; padding: 3px; }}"
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.key)
        super().mousePressEvent(event)


class SettingsWindow(QDialog):
    def __init__(self, ui: "GeorgUI") -> None:
        super().__init__(None)
        self.ui = ui
        self.controller = ui.controller
        self.pet = ui.pet
        self.setWindowTitle("⚙️ Параметры")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.setModal(False)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        outer = QVBoxLayout(self)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        self._settings_content = content
        content.setObjectName("SettingsContent")
        content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)
        self.scroll.setWidget(content)
        outer.addWidget(self.scroll, 1)

        self.topmost_check = QCheckBox("📌 Поверх всех окон")
        self.autostart_check = QCheckBox("Автозапуск")
        self.voice_check = QCheckBox("Голосовые команды")
        self.sound_muted_check = QCheckBox("🔇 Без звука")
        self.sound_muted_check.setToolTip("Выключить или включить звуковые эффекты Георга.")
        self.do_not_disturb_check = QCheckBox("🔕 Не беспокоить")
        self.do_not_disturb_check.setToolTip("Отключить или вернуть реплики и уведомления Георга.")
        for check in (
            self.topmost_check,
            self.autostart_check,
            self.voice_check,
            self.sound_muted_check,
            self.do_not_disturb_check,
        ):
            layout.addWidget(check)
        self.topmost_check.toggled.connect(self.controller.set_always_on_top)
        self.autostart_check.toggled.connect(self._set_autostart_enabled)
        self.voice_check.toggled.connect(self._set_voice_enabled)
        self.sound_muted_check.toggled.connect(self._set_sound_muted)
        self.do_not_disturb_check.toggled.connect(self._set_do_not_disturb)

        self.size_label = QLabel()
        layout.addWidget(self.size_label)
        size_row = QHBoxLayout()
        self.size_slider = QSlider(Qt.Orientation.Horizontal)
        self.size_slider.setRange(PET_SIZE_MIN, PET_SIZE_MAX)
        self.size_slider.setSingleStep(PET_SIZE_STEP)
        self.size_slider.setPageStep(PET_SIZE_STEP)
        self.size_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.size_slider.setTickInterval(PET_SIZE_STEP)
        self.size_slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        themes.sset_slider(self.size_slider)
        self.size_slider.valueChanged.connect(self._on_size_changed)
        self.size_slider.sliderReleased.connect(self._commit_size)
        size_row.addWidget(self.size_slider, 1)
        reset_size = QPushButton("↺")
        reset_size.setToolTip(f"Сбросить размер ({PET_SIZE_DEFAULT}×{PET_SIZE_DEFAULT})")
        reset_size.clicked.connect(self._reset_size)
        size_row.addWidget(reset_size)
        layout.addLayout(size_row)

        self.close_duration_label = QLabel()
        layout.addWidget(self.close_duration_label)
        self.close_duration_slider = QSlider(Qt.Orientation.Horizontal)
        self.close_duration_slider.setRange(0, 6)
        self.close_duration_slider.setSingleStep(1)
        self.close_duration_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.close_duration_slider.setTickInterval(1)
        self.close_duration_slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        themes.sset_slider(self.close_duration_slider)
        self.close_duration_slider.valueChanged.connect(self._on_close_duration_changed)
        self.close_duration_slider.sliderReleased.connect(self._save_close_duration)
        layout.addWidget(self.close_duration_slider)
        ticks = QHBoxLayout()
        ticks.setContentsMargins(5, 0, 5, 0)
        for value in ("0", "0.5", "1", "1.5", "2", "2.5", "3"):
            label = QLabel(value)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            ticks.addWidget(label, 1)
        layout.addLayout(ticks)

        theme_title = QLabel("🎨 Тема оформления")
        themes.sset(theme_title, "font-weight: bold;")
        layout.addWidget(theme_title)
        self.theme_cards_scroll = QScrollArea()
        self.theme_cards_scroll.setWidgetResizable(True)
        self.theme_cards_scroll.setMinimumHeight(190)
        self.theme_cards_scroll.setMaximumHeight(230)
        self.theme_cards_widget = QWidget()
        self.theme_grid = QGridLayout(self.theme_cards_widget)
        self.theme_grid.setContentsMargins(4, 4, 4, 4)
        self.theme_grid.setSpacing(8)
        self.theme_cards_scroll.setWidget(self.theme_cards_widget)
        layout.addWidget(self.theme_cards_scroll)
        self.theme_cards: list[ThemePreviewCard] = []
        for key in themes.THEME_ORDER:
            card = ThemePreviewCard(key)
            card.clicked.connect(self._select_theme)
            self.theme_cards.append(card)

        version_row = QHBoxLayout()
        self.version_label = QLabel(f"Версия: {self.controller.updater.version}")
        version_row.addWidget(self.version_label, 1)
        self.update_button = QPushButton("Проверить обновления")
        self.update_button.clicked.connect(self._on_update_button_clicked)
        version_row.addWidget(self.update_button)
        layout.addLayout(version_row)
        self.update_status_label = QLabel("")
        self.update_status_label.setWordWrap(True)
        layout.addWidget(self.update_status_label)
        self._update_timer = QTimer(self)
        self._update_timer.setInterval(400)
        self._update_timer.timeout.connect(self._refresh_update_button)

        close_button = QPushButton("Закрыть")
        close_button.clicked.connect(self.close)
        outer.addWidget(close_button)
        self.resize(520, 620)
        self._theme_columns = 0
        self._refresh_controls()
        self._layout_theme_cards()
        self._refresh_theme_styles()
        self._last_cards_theme_key = self.controller.theme_key
        themes.register_theme_listener(self._on_theme_changed)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh_controls()
        QTimer.singleShot(0, self._layout_theme_cards)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        QTimer.singleShot(0, self._layout_theme_cards)

    def _refresh_controls(self) -> None:
        for check, checked in (
            (self.topmost_check, self.pet.always_on_top),
            (self.autostart_check, self.ui._is_autostart_enabled()),
            (self.voice_check, self.pet.voice_enabled),
            (self.sound_muted_check, not self.pet.sound_enabled),
            (self.do_not_disturb_check, self.pet.muted),
        ):
            check.blockSignals(True)
            check.setChecked(checked)
            check.blockSignals(False)
        self.size_slider.setEnabled(self.pet.size_before_game is None)
        if not self.size_slider.isSliderDown():
            blocked = self.size_slider.blockSignals(True)
            self.size_slider.setValue(self.pet.current_size)
            self.size_slider.blockSignals(blocked)
            self._update_size_label(self.pet.current_size)
        if not self.close_duration_slider.isSliderDown():
            blocked = self.close_duration_slider.blockSignals(True)
            self.close_duration_slider.setValue(round(self.pet.close_duration_sec * 2))
            self.close_duration_slider.blockSignals(blocked)
            self._update_close_duration_label()
        for card in self.theme_cards:
            card.update_theme(self.controller.theme_key)

    def _layout_theme_cards(self) -> None:
        if not self.theme_cards:
            return
        columns = max(1, self.theme_cards_scroll.viewport().width() // 158)
        if columns == self._theme_columns:
            return
        self._theme_columns = columns
        while self.theme_grid.count():
            self.theme_grid.takeAt(0)
        for index, card in enumerate(self.theme_cards):
            self.theme_grid.addWidget(card, index // columns, index % columns)
        for column in range(len(self.theme_cards) + 1):
            self.theme_grid.setColumnStretch(column, 0)
        self.theme_grid.setColumnStretch(columns, 1)

    def _select_theme(self, key: str) -> None:
        self.controller.set_theme(key)
        self._refresh_theme_styles()
        self._refresh_controls()

    def _on_theme_changed(self) -> None:
        if not hasattr(self, "theme_cards"):
            return
        if self._last_cards_theme_key != self.controller.theme_key:
            self._last_cards_theme_key = self.controller.theme_key
            for card in self.theme_cards:
                card.update_theme(self.controller.theme_key)
        elif self.controller.theme_key == "rainbow" and self.isVisible():
            for card in self.theme_cards:
                if card.key == "rainbow":
                    card.update_theme(self.controller.theme_key)

    def _refresh_theme_styles(self) -> None:
        theme = themes.current()
        themes.sset(
            self,
            themes.dialog_surface_qss()
            + f"""
QDialog QLineEdit, QDialog QSpinBox {{
    background-color: #FFFFFF;
    color: #1E1E1E;
    border: 1px solid #999999;
}}
QDialog QScrollArea {{ border: none; }}
""",
        )
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        for widget in (self, self._settings_content):
            palette = widget.palette()
            palette.setColor(QPalette.ColorRole.Window, QColor(theme.window))
            palette.setColor(QPalette.ColorRole.WindowText, QColor(theme.text))
            palette.setColor(QPalette.ColorRole.Base, QColor(theme.input_bg))
            palette.setColor(QPalette.ColorRole.Text, QColor(theme.text))
            palette.setColor(QPalette.ColorRole.Button, QColor(theme.surface))
            palette.setColor(QPalette.ColorRole.ButtonText, QColor(theme.text))
            widget.setPalette(palette)

    def _set_voice_enabled(self, enabled: bool) -> None:
        if self.pet.voice_enabled != enabled:
            self.controller.toggle_voice()
        self._refresh_controls()

    def _set_sound_muted(self, muted: bool) -> None:
        if self.pet.sound_enabled != (not muted):
            self.controller.toggle_sound()
        self._refresh_controls()

    def _set_do_not_disturb(self, enabled: bool) -> None:
        if self.pet.muted != enabled:
            self.controller.toggle_mute()
        self._refresh_controls()

    def _set_autostart_enabled(self, enabled: bool) -> None:
        self.ui.set_autostart_enabled(enabled)
        self._refresh_controls()

    def _update_size_label(self, size: int) -> None:
        self.size_label.setText(f"📏 Размер Георга: {size}×{size}")

    @staticmethod
    def _snap_size(value: int) -> int:
        snapped = round(value / PET_SIZE_STEP) * PET_SIZE_STEP
        return max(PET_SIZE_MIN, min(PET_SIZE_MAX, snapped))

    def _on_size_changed(self, value: int) -> None:
        if self.pet.size_before_game is not None:
            self.size_slider.setValue(self.pet.current_size)
            return
        snapped = self._snap_size(value)
        if snapped != value:
            self.size_slider.setValue(snapped)
        self._update_size_label(snapped)
        self.pet.set_size(snapped, preview_only=self.size_slider.isSliderDown())
        if not self.size_slider.isSliderDown():
            self.controller.save_state()

    def _commit_size(self) -> None:
        if self.pet.size_before_game is None:
            self.pet.set_size(self._snap_size(self.size_slider.value()), preview_only=False)
            self.controller.save_state()

    def _reset_size(self) -> None:
        if self.pet.size_before_game is not None:
            return
        self.size_slider.setValue(PET_SIZE_DEFAULT)
        self._commit_size()

    def _update_close_duration_label(self) -> None:
        self.close_duration_label.setText(
            f"Длительность закрытия Георга: {self.pet.close_duration_sec:g} сек"
        )

    def _on_close_duration_changed(self, value: int) -> None:
        self.pet.close_duration_sec = value / 2
        self._update_close_duration_label()
        if not self.close_duration_slider.isSliderDown():
            self.controller.save_state()

    def _save_close_duration(self) -> None:
        self.pet.close_duration_sec = self.close_duration_slider.value() / 2
        self.controller.save_state()

    def _check_updates(self) -> None:
        self.controller.updater.check_async()
        self.update_button.setEnabled(False)
        self.update_button.setText("Проверяю...")
        self.update_status_label.setText("Проверяю наличие новой версии…")
        self._update_timer.start()

    def _on_update_button_clicked(self) -> None:
        if self.controller.updater.available is not None:
            self.controller.updater.start_update()
            return
        self._check_updates()

    def _refresh_update_button(self) -> None:
        updater = self.controller.updater
        if updater.checking:
            return
        self._update_timer.stop()
        if updater.available is not None:
            version = str(updater.available["version"])
            self.update_button.setText(f"Обновить до {version}")
            self.update_status_label.setText(
                f"Доступно обновление до версии {version}. Нажми кнопку, чтобы обновиться."
            )
        elif updater.last_error:
            self.update_button.setText("Проверить снова")
            self.update_status_label.setText(
                f"Не удалось проверить обновления: {updater.last_error}"
            )
        else:
            self.update_button.setText("Проверить обновления")
            self.update_status_label.setText(
                f"У вас установлена актуальная версия {updater.version}!"
            )
        self.update_button.setEnabled(True)


class GeorgUI(QWidget):
    """Главное прозрачное окно Георга поверх всех окон."""

    def __init__(
        self,
        app: QApplication,
        controller: "GeorgAppController",
        pet: "GeorgPetState",
    ) -> None:
        super().__init__()
        self.app = app
        self.controller = controller
        self.pet = pet
        self._shield = False  # щит Георга в охоте (рисуется кольцом вокруг него)
        self._jump_animation: QVariantAnimation | None = None

        self.setWindowTitle("GeorgDesktop")
        window_flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self.pet.always_on_top:
            window_flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(window_flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.resize(self.pet.current_size, self.pet.current_size)

        self.vbox = QVBoxLayout(self)
        self.vbox.setContentsMargins(0, 0, 0, 0)
        self.pic_label = QLabel(self)
        self.pic_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pic_label.setScaledContents(False)  # спрайты уже масштабированы под size*dpr
        self.vbox.addWidget(self.pic_label)
        self._badge = _SurpriseBadge(self)  # значок удивления «❗» поверх спрайта
        self._badge.setGeometry(self.rect())
        self._badge.hide()

        # DPR монитора нужен ещё до первой загрузки спрайтов
        self.pet.dpr = round(max(1.0, min(4.0, self.devicePixelRatioF())), 2)

        self._drag_offset = QPoint()
        self._shake_start_time = 0.0
        self._shake_dist = 0.0
        self._last_shake_pos = QPoint()
        self._fpos: tuple[float, float] | None = None

        self._active_bubble: SpeechBubble | None = None
        self.stats_window: StatsWindow | None = None
        self.bio_window: QDialog | None = None
        self.settings_window: SettingsWindow | None = None
        self.stand_window: QDialog | None = None
        self.chat_window: GeorgChatWindow | None = None
        self._chat_history: list[dict[str, object]] = []
        self._chat_request_id = 0
        self._chat_pending_user: str | None = None
        self._chat_thinking_bubble: SpeechBubble | None = None
        self._pvp_invite_menu: QMenu | None = None
        self._chat_timeout = QTimer(self)
        self._chat_timeout.setSingleShot(True)
        self._chat_timeout.timeout.connect(self._on_chat_timeout)
        self._chat_voice_timeout = QTimer(self)
        self._chat_voice_timeout.setSingleShot(True)
        self._chat_voice_timeout.timeout.connect(self._on_chat_voice_timeout)
        self._screen_share_remaining = 0
        self._screen_share_timer = QTimer(self)
        self._screen_share_timer.setInterval(1_000)
        self._screen_share_timer.timeout.connect(self._tick_screen_share_cooldown)
        self._chat_bridge = _AIChatBridge(self)
        self._chat_bridge.result.connect(self._on_chat_response)
        self.voice_hud = VoiceHUDWidget()

        # Подключаем коллбэки состояния
        self.pet.on_frame_change = self.set_frame
        self.pet.on_size_change = self._on_pet_size_change
        self.pet.on_pos_change = self._move_step_toward
        self.pet.on_bubble_request = self.show_bubble
        self.pet.on_toast = self.show_toast
        self.pet.on_surprise_visual = self.set_surprise
        self._toast = LevelUpToast()
        self._toast_queue: list[str] = []
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(self._next_toast)
        self.pet.on_stats_refresh = self.refresh_stats_window

        self.sync_timer = QTimer(self)
        self.sync_timer.timeout.connect(self._sync_overlays)
        self.sync_timer.start(50)

    # --- Базовое ---

    def show_pet(self) -> None:
        self.set_frame(self.pet.idle_frame)
        self.move(100, 100)
        self.show()
        self._sync_dpr()

    def jump(self) -> None:
        if self.pet.is_leaving:
            return
        if self.pet.sleeping:
            self.pet.wake_up(show_wug=False)
        if self._jump_animation is not None:
            return
        origin = self.pos()
        animation = QVariantAnimation(self)
        animation.setDuration(480)
        animation.setStartValue(0.0)
        animation.setEndValue(1.0)

        def move_at(progress: float) -> None:
            height = round(52 * 4 * progress * (1 - progress))
            self.move(origin.x(), origin.y() - height)

        def finish() -> None:
            self.move(origin)
            self._jump_animation = None
            animation.deleteLater()

        animation.valueChanged.connect(lambda value: move_at(float(value)))
        animation.finished.connect(finish)
        self._jump_animation = animation
        animation.start()

    def set_frame(self, pixmap: QPixmap) -> None:
        if pixmap and not pixmap.isNull():
            self.pet.shown_frame_key = pixmap.cacheKey()
            self.pic_label.setPixmap(pixmap)

    # --- High-DPI и размер ---

    def _sync_dpr(self) -> None:
        """Если окно оказалось на мониторе с другим devicePixelRatio — перезагружаем спрайты."""
        dpr = round(max(1.0, min(4.0, self.devicePixelRatioF())), 2)
        if abs(dpr - self.pet.dpr) > 0.001:
            self.pet.set_dpr(dpr)

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._sync_dpr()

    def _on_pet_size_change(self, size: int) -> None:
        """Меняет размер окна Георга вокруг его центра и не выпускает за экран."""
        center = self.frameGeometry().center()
        self.setFixedSize(size, size)  # resize() упёрся бы в старый минимум лейаута при уменьшении
        target = clamp_to_screen(
            center.x() - size // 2, center.y() - size // 2, size, size, center
        )
        self.move(target)
        self._fpos = None
        if self.settings_window is not None:
            self.settings_window._refresh_controls()

    def _move_step_toward(self, tx: int, ty: int) -> None:
        """Плавное векторное движение к цели: ~2.5 px за тик (50 мс)."""
        pos = self.pos()
        if (
            self._fpos is None
            or abs(self._fpos[0] - pos.x()) > 1.5
            or abs(self._fpos[1] - pos.y()) > 1.5
        ):
            self._fpos = (float(pos.x()), float(pos.y()))
        fx, fy = self._fpos
        dx = tx - fx
        dy = ty - fy
        dist = math.hypot(dx, dy)
        step = PVP_MOVE_STEP_PX if self.pet.pvp_move else MOVE_STEP_PX
        if dist <= step:
            self.move(int(tx), int(ty))
            self._fpos = None
            self.pet.target_x = None
            self.pet.target_y = None
            self.pet.schedule_target(300 if self.pet.pvp_move else 3_000)
            return
        fx += dx / dist * step
        fy += dy / dist * step
        self._fpos = (fx, fy)
        self.move(round(fx), round(fy))
        self.pet.touch_interaction()

    # --- Баблы ---

    def show_bubble(
        self,
        text: str,
        duration_ms: int = 4_000,
        bg: str = "#FFFFD0",
        fg: str = "#000000",
        on_close: Callable[[], None] | None = None,
        allow_leaving: bool = False,
    ) -> None:
        if self.pet.is_leaving and not allow_leaving:
            return
        holder: dict[str, SpeechBubble] = {}
        bubble = SpeechBubble(
            text=text,
            bg=bg,
            fg=fg,
            on_close=lambda: self._bubble_closed(holder["b"], on_close),
        )
        holder["b"] = bubble
        self._install_bubble(bubble, duration_ms)

    def prepare_for_shutdown(self) -> None:
        self.sync_timer.stop()
        self._toast_timer.stop()
        self._toast.hide()
        if self._jump_animation is not None:
            self._jump_animation.stop()
            self._jump_animation = None
        self._chat_timeout.stop()
        self._chat_request_id += 1
        if self.chat_window is not None:
            self.chat_window.close()
            self.chat_window = None
        if self._active_bubble is not None:
            self._active_bubble.dismiss()
        popup = QApplication.activePopupWidget()
        if popup is not None:
            popup.close()
        for widget in self.app.topLevelWidgets():
            if widget is self:
                continue
            widget.close()
            widget.hide()
        self.voice_hud.stop()
        self.voice_hud.hide()
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, True)
        self.show()

    def show_choice_bubble(
        self,
        text: str,
        options: list[tuple[str, Callable[[], None]]],
        timeout_ms: int = 15_000,
        on_close: Callable[[], None] | None = None,
        bg: str = "#FFFFD0",
        fg: str = "#000000",
    ) -> None:
        """Интерактивный бабл с кнопками-ответами (не модальный, без кражи фокуса)."""
        holder: dict[str, SpeechBubble] = {}
        bubble = SpeechBubble(
            text=text,
            bg=bg,
            fg=fg,
            options=options,
            on_close=lambda: self._bubble_closed(holder["b"], on_close),
        )
        holder["b"] = bubble
        self._install_bubble(bubble, timeout_ms)

    def _install_bubble(self, bubble: SpeechBubble, duration_ms: int) -> None:
        old = self._active_bubble
        self._active_bubble = bubble
        if old is not None:
            old.dismiss()
        self._place_bubble(bubble)
        bubble.show()
        bubble.start(duration_ms)

    def _bubble_closed(self, bubble: SpeechBubble, user_cb: Callable[[], None] | None) -> None:
        if self._active_bubble is bubble:
            self._active_bubble = None
        if user_cb:
            user_cb()

    def interrupt_text_bubble(self) -> bool:
        """Dismiss a plain speech bubble; interactive choice bubbles remain protected."""
        bubble = self._active_bubble
        if bubble is None or bubble._has_options:
            return False
        bubble.dismiss()
        return True

    def _place_bubble(self, bubble: SpeechBubble) -> None:
        pet_geo = self.frameGeometry()
        bw, bh = bubble.width(), bubble.height()
        x = pet_geo.center().x() - bw // 2
        y = pet_geo.top() - bh - 8
        geo = available_geometry_for(pet_geo.center())
        if y < geo.top():  # сверху нет места — ставим под Георга
            y = pet_geo.bottom() + 8
        target = clamp_to_screen(x, y, bw, bh, pet_geo.center())
        if target != bubble.pos():
            bubble.move(target)

    def show_hello_1(self) -> None:
        self.show_bubble("Привет!", duration_ms=3_000)

    def show_hello_2(self) -> None:
        self.show_bubble(self.pet.random_hello(), duration_ms=5_000)

    # --- Статистика ---

    def show_stats_window(self) -> None:
        if self.stats_window is None:
            self.stats_window = StatsWindow(pet=self.pet, controller=self.controller)
        self.stats_window.rebuild()
        self._place_stats()
        self.stats_window.show()

    def show_bio_window(self) -> None:
        if self.bio_window is not None:
            try:
                self.bio_window.show()
                self.bio_window.raise_()
                self.bio_window.activateWindow()
                return
            except RuntimeError:
                self.bio_window = None

        dialog = make_floating_dialog("📝 О себе")
        themes.sset(
            dialog,
            themes.dialog_surface_qss()
            + """
QLineEdit { padding: 6px; }
QPushButton { padding: 6px 12px; }
""",
        )
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        hint = QLabel("Расскажи Георгу немного о себе:")
        layout.addWidget(hint)
        bio_input = QLineEdit()
        bio_input.setMaxLength(80)
        bio_input.setText(self.pet.user_bio)
        layout.addWidget(bio_input)
        count_label = QLabel(f"{len(bio_input.text())}/80")
        count_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        bio_input.textChanged.connect(lambda text: count_label.setText(f"{len(text)}/80"))
        layout.addWidget(count_label)
        save_button = QPushButton("Сохранить")
        save_button.clicked.connect(lambda: self._save_user_bio(dialog, bio_input))
        clear_button = QPushButton("Стереть всё")
        clear_button.clicked.connect(lambda: self._clear_user_bio(bio_input))
        buttons = QHBoxLayout()
        buttons.addWidget(save_button)
        buttons.addWidget(clear_button)
        layout.addLayout(buttons)

        dialog.finished.connect(lambda _result: setattr(self, "bio_window", None))
        self.bio_window = dialog
        show_floating_dialog(dialog, self, 360, 165)

    def _save_user_bio(self, dialog: QDialog, bio_input: QLineEdit) -> None:
        self.pet.user_bio = bio_input.text()[:80]
        self.controller.save_state()
        dialog.close()

    def _clear_user_bio(self, bio_input: QLineEdit) -> None:
        bio_input.clear()
        self.pet.user_bio = ""
        self.controller.save_state()

    def show_settings_window(self) -> None:
        if self.settings_window is not None:
            try:
                self.settings_window.show()
                self.settings_window.raise_()
                self.settings_window.activateWindow()
                return
            except RuntimeError:
                self.settings_window = None
        dialog = SettingsWindow(self)
        dialog.finished.connect(lambda _result: setattr(self, "settings_window", None))
        self.settings_window = dialog
        show_floating_dialog(dialog, self, 520, 620)

    def show_stand_window(self) -> None:
        if self.stand_window is not None:
            try:
                self.stand_window.show()
                self.stand_window.raise_()
                self.stand_window.activateWindow()
                return
            except RuntimeError:
                self.stand_window = None
        dialog = make_floating_dialog("⏸ Постоять")
        themes.sset(
            dialog,
            "QDialog { background-color: #FFFFD8; } QLabel { color: #1E1E1E; } "
            "QPushButton { padding: 7px 12px; }",
        )
        layout = QVBoxLayout(dialog)
        hint = QLabel("Выбери, как долго Георг будет стоять:")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        choices = (
            (60_000, "⏱ 1 минута"),
            (300_000, "⏱ 5 минут"),
            (600_000, "⏱ 10 минут"),
            (None, "♾ Пока не разрешишь"),
        )
        for duration_ms, label in choices:
            button = QPushButton(label)
            button.clicked.connect(
                lambda _checked=False, duration=duration_ms: self._set_standing(dialog, duration)
            )
            layout.addWidget(button)
        if self.pet.is_standing:
            resume = QPushButton("✅ Разрешить ходьбу")
            resume.clicked.connect(lambda: self._resume_walking(dialog))
            layout.addWidget(resume)
        dialog.finished.connect(lambda _result: setattr(self, "stand_window", None))
        self.stand_window = dialog
        show_floating_dialog(dialog, self, 300, 240 if self.pet.is_standing else 210)

    def _set_standing(self, dialog: QDialog, duration_ms: int | None) -> None:
        self.pet.pause_walking(duration_ms)
        self.show_bubble("Хорошо, стою! 🧍", duration_ms=2_000)
        dialog.close()

    def _resume_walking(self, dialog: QDialog) -> None:
        self.pet.resume_walking()
        self.show_bubble("Пошёл гулять! 🚶", duration_ms=2_000)
        dialog.close()

    def refresh_stats_window(self) -> None:
        if self.stats_window is None:
            return
        if self.stats_window.isVisible():
            self.stats_window.refresh()
        self.stats_window.refresh_floating_windows()  # окно конвертации живёт и при скрытой статистике

    def _place_stats(self) -> None:
        if self.stats_window is None:
            return
        pet_geo = self.frameGeometry()
        sw = self.stats_window
        w, h = sw.width(), sw.height()
        geo = available_geometry_for(pet_geo.center())
        x = pet_geo.right() + 5
        if x + w - 1 > geo.right():  # справа не помещается — слева от Георга
            x = pet_geo.left() - w - 5
        target = clamp_to_screen(x, pet_geo.top(), w, h, pet_geo.center())
        if target != sw.pos():
            sw.move(target)

    # --- Голосовой HUD ---

    @pyqtSlot(bool)
    def set_voice_hud_active(self, active: bool) -> None:
        if active:
            self._place_voice_hud()
            self.voice_hud.start()
            self.voice_hud.show()
        else:
            self.voice_hud.stop()
            self.voice_hud.hide()

    def _place_voice_hud(self) -> None:
        pet_geo = self.frameGeometry()
        hud = self.voice_hud
        x = pet_geo.center().x() - hud.width() // 2
        y = pet_geo.bottom() + 2
        target = clamp_to_screen(x, y, hud.width(), hud.height(), pet_geo.center())
        if target != hud.pos():
            hud.move(target)

    def _sync_overlays(self) -> None:
        """Следим, чтобы статистика, бабл и HUD ездили за Георгом и не уходили за экран."""
        if self.stats_window is not None and self.stats_window.isVisible():
            dragging_stats = bool(
                QGuiApplication.mouseButtons() & Qt.MouseButton.LeftButton
            ) and self.stats_window.geometry().contains(QCursor.pos())
            if not dragging_stats:
                self._place_stats()
        if self._active_bubble is not None:
            self._place_bubble(self._active_bubble)
        if self.voice_hud.isVisible():
            self._place_voice_hud()

    # --- Мышь: пробуждение, перетаскивание, тряска, контекстное меню ---

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.pet.note_user_activity()  # любой клик по Георгу — взаимодействие (радость, сессия)
        if event.button() == Qt.MouseButton.LeftButton:
            games = getattr(self.controller, "games", None)
            if games is not None and games.chase_active:
                return  # во время погони/охоты Георга не таскаем
            if self.pet.sleeping:
                self.pet.wake_up(show_wug=True)
                return

            self.pet.is_dragging = True
            self.pet.touch_interaction()
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
            self._shake_start_time = time.monotonic()
            self._shake_dist = 0.0
            self._last_shake_pos = event.globalPosition().toPoint()
        elif event.button() == Qt.MouseButton.RightButton:
            self._show_context_menu(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self.pet.is_dragging:
            return
        cur_global = event.globalPosition().toPoint()
        self._shake_dist += abs(cur_global.x() - self._last_shake_pos.x()) + abs(
            cur_global.y() - self._last_shake_pos.y()
        )
        self._last_shake_pos = cur_global

        self.move(cur_global - self._drag_offset)
        self.pet.touch_interaction()
        self.pet.note_user_activity()

        # Реакция на тряску (> 3 сек и > 2000 px)
        if (time.monotonic() - self._shake_start_time) > 3.0 and self._shake_dist > 2000.0:
            self.pet.is_dragging = False
            self.set_frame(self.pet.dizz_frame)
            if self.pet.is_digesting:
                self.pet.is_digesting = False
                self.pet.mandarin_count = 0
                self.pet.digest_timer.stop()
                self.show_bubble(
                    "Буууэээ... Я недоволен.. Но готов к мандаринам!", duration_ms=4_000
                )
            else:
                self.show_bubble(self.pet.random_dizzy(), duration_ms=5_000)
            QTimer.singleShot(
                1_200,
                lambda: self.set_frame(self.pet.idle_frame)
                if not self.pet.sleeping and not self.pet.is_leaving
                else None,
            )

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.pet.is_dragging = False
            self._sync_dpr()

    # --- Плашки уровня (очередь: каждая показывается полностью, ни одна не теряется) ---

    TOAST_MS = 4_500

    def show_toast(self, text: str) -> None:
        self._toast_queue.append(text)
        if not self._toast_timer.isActive():
            self._next_toast()

    def _next_toast(self) -> None:
        if not self._toast_queue:
            self._toast.hide()
            return
        self._toast.present(self._toast_queue.pop(0))
        self._toast_timer.start(self.TOAST_MS)

    # --- Удивление (значок «❗» растёт с фазой) ---

    def set_surprise(self, phase: int) -> None:
        self._badge.setGeometry(self.rect())
        self._badge.set_phase(phase)
        if phase > 0:
            self._badge.raise_()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        badge = getattr(self, "_badge", None)
        if badge is not None:
            badge.setGeometry(self.rect())

    # --- Щит (охота на Георга) ---

    def set_shield(self, on: bool) -> None:
        if self._shield != on:
            self._shield = on
            self.update()

    def paintEvent(self, event) -> None:
        if not self._shield:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(3, 3, -3, -3)
        p.setPen(QPen(QColor(80, 190, 255, 230), 3))
        p.setBrush(QColor(80, 190, 255, 45))
        p.drawEllipse(rect)
        p.end()

    def set_always_on_top(self, enabled: bool) -> None:
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, enabled)
        if visible:
            self.show()
            if enabled:
                self.raise_()

    # --- Контекстное меню (с подменю) ---

    def build_context_menu(self) -> QMenu:
        ctrl = self.controller
        pet = self.pet
        menu = QMenu(self)

        gold_icon = golden_tangerine_icon(
            str(self.pet.root_dir / "assets" / "texture" / "currency" / "golden_tangerine.png")
        )
        gold_action = menu.addAction(
            gold_icon, f"Золотые мандарины: {self.pet.golden_tangerines} шт."
        )
        menu.addAction(
            "🏪 Магазин", lambda: self._launch_menu_action(ctrl.shop.open_shop, wake_if_sleeping=False)
        )
        menu.addSeparator()

        menu.addAction("🍊 Дать мандарин", ctrl.give_mandarin)
        menu.addAction("💬 Сказать факт", ctrl.show_fact_now)
        menu.addAction("💭 Поговорить с Георгом", self.open_georg_chat)
        if ctrl.mp.active:
            menu.addAction(ctrl.mp.chat_menu_title(), ctrl.mp.open_chat)
        menu.addAction("📊 Статистика", self.show_stats_window)
        menu.addAction("🎨 Выбрать скин", ctrl.skins.open_gallery)
        menu.addAction(
            "🌐 Мультиплеер",
            lambda: self._launch_menu_action(ctrl.mp.open_multiplayer_window, wake_if_sleeping=False),
        )
        cases_title = f"📦 Кейсы и квесты ({pet.cases} шт."
        cases_title += f" + {pet.gold_cases} золот.)" if pet.gold_cases else ")"
        menu.addAction(
            cases_title,
            lambda: self._launch_menu_action(ctrl.games.start_cases_window, wake_if_sleeping=False),
        )
        games_menu = menu.addMenu("🎮 Мини-игры")
        games_menu.addAction("🍎 Фрукты", lambda: self._launch_menu_action(ctrl.games.start_fruit_game))
        games_menu.addAction("🎯 Слова", lambda: self._launch_menu_action(ctrl.games.start_word_game))
        games_menu.addAction("🖱 Поймай курсор", lambda: self._launch_menu_action(ctrl.games.start_catch_cursor))
        games_menu.addAction("🍊 Лови мандарины!", lambda: self._launch_menu_action(ctrl.games.start_catch_mandarins))
        games_menu.addAction("🏹 Охота на Георга", lambda: self._launch_menu_action(ctrl.games.start_hunt_game))
        games_menu.addAction("✂️ Камень, ножницы, бумага", lambda: self._launch_menu_action(ctrl.games.start_rps_game))
        if ctrl.mp.active and (ctrl.mp.is_host or ctrl.mp.connected):  # в соло пункта нет вообще
            games_menu.addAction(
                "🤝 Ловля Георгов (с друзьями)",
                lambda: self._launch_menu_action(ctrl.games.start_coop_hunt),
            )
            pvp_menu = games_menu.addMenu("⚔ Вызвать на ПВП")  # список друзей онлайн: клик по нику = вызов на дуэль
            friends_online = ctrl.mp.friend_pids()
            if friends_online:
                for friend_pid, friend_name in friends_online:
                    pvp_menu.addAction(friend_name, lambda p=friend_pid: ctrl.mp.invite_pvp_pid(p))
            else:
                pvp_menu.addAction("(никого нет онлайн)").setEnabled(False)
        games_menu.addAction(
            f"🎰 Казино ({pet.casino_spins_left} спинов)",
            lambda: self._launch_menu_action(ctrl.games.start_casino_game),
        )

        menu.addSeparator()
        if pet.sleeping:
            menu.addAction("☀️ Разбудить", lambda: pet.wake_up(show_wug=True))
        else:
            menu.addAction("💤 Уснуть", pet.force_sleep_now)

        if pet.is_standing:
            menu.addAction("🚶 Свободная ходьба", ctrl._voice_walk)
        else:
            menu.addAction("⏸ Постоять на время...", self.show_stand_window)
        menu.addAction("⚙️ Параметры", self.show_settings_window)

        menu.addSeparator()
        menu.addAction("🗙 Закрыть Георга", ctrl.quit_app)
        return menu

    def _show_context_menu(self, global_pos: QPoint) -> None:
        self.build_context_menu().exec(global_pos)

    def _launch_menu_action(
        self, action: Callable[[], None], wake_if_sleeping: bool = True
    ) -> None:
        if self._active_bubble is not None:
            self._active_bubble.dismiss()
        if self.pet.sleeping and wake_if_sleeping:
            self.pet.wake_up(show_wug=False)
            self.show_bubble("О! Уже проснулся. Погнали!", duration_ms=1_500)
        previous = getattr(self.controller, "_menu_launching", False)
        self.controller._menu_launching = True
        try:
            action()
        finally:
            self.controller._menu_launching = previous

    def open_georg_chat(self) -> None:
        if self.chat_window is None:
            self.chat_window = GeorgChatWindow(self)
            self.chat_window.submitted.connect(self._send_chat_message)
            self.chat_window.stop_requested.connect(self._cancel_chat_request)
            self.chat_window.voice_requested.connect(self._start_chat_voice_capture)
            self.chat_window.screen_requested.connect(self._show_screen_to_georg)
            self.chat_window.closed.connect(self._cancel_chat_voice_capture)
        self.chat_window.set_screen_cooldown(self._screen_share_remaining)
        self.chat_window.show()
        self.chat_window.raise_()
        self.chat_window.activateWindow()
        self.chat_window.input.setFocus()

    def _send_chat_message(self, text: str) -> None:
        if self.chat_window is None or self.chat_window.pending:
            return
        if self._chat_voice_timeout.isActive():
            self._cancel_chat_voice_capture()
        user_text = text.strip()
        image_data_url = self.chat_window.screenshot_data_url
        screenshot_bounds = self.chat_window.screenshot_bounds
        screenshot_tooltip = self.chat_window.screenshot_tooltip
        screenshot_preview = self.chat_window.screenshot_image
        if image_data_url and screenshot_bounds is not None:
            question = user_text or "Посмотри, пожалуйста, на мой экран."
            request_text = (
                f"{question}\n\nНа снимке область Георга: x={screenshot_bounds[0]}, "
                f"y={screenshot_bounds[1]}, w={screenshot_bounds[2]}, "
                f"h={screenshot_bounds[3]}. Георг — персонаж в стиле Minecraft "
                "в вертикально-полосатой радужной кофте/комбинезоне поверх экрана."
            )
            display_text = f"{user_text or 'Посмотри на мой экран'} [🖥️ Скриншот]"
            self.chat_window.clear_screenshot_attachment()
        else:
            if not user_text:
                return
            request_text = user_text
            display_text = user_text
            image_data_url = None
            screenshot_tooltip = None
        if not request_text:
            return
        self.chat_window.input.clear()
        self.chat_window.append_message(
            "Ты",
            display_text,
            attachment_tooltip=screenshot_tooltip,
            attachment_preview=screenshot_preview,
        )
        self._chat_history.append({"role": "user", "content": request_text})
        self._chat_history = self._chat_history[-ai_chat.MAX_HISTORY_MESSAGES :]
        self._chat_pending_user = request_text
        self.chat_window.set_pending(True)
        self.pet.note_user_activity()
        self.controller.save_state()
        self.show_bubble("🤔 Думаю...", duration_ms=ai_chat.CHAT_TIMEOUT_S * 1_000)
        self._chat_thinking_bubble = self._active_bubble

        self._chat_request_id += 1
        request_id = self._chat_request_id
        self._chat_timeout.start(ai_chat.CHAT_TIMEOUT_S * 1_000)
        history = list(self._chat_history)
        context = ai_chat.build_player_context(self.pet, self.controller)
        if image_data_url:
            operation = lambda: ai_chat.ask_georg_with_image(
                history, context, request_text, image_data_url
            )
        else:
            operation = lambda: ai_chat.ask_georg(history, context)
        ai_chat.run_async(
            operation,
            lambda answer, error: self._chat_bridge.result.emit(request_id, answer, error),
        )

    def _start_chat_voice_capture(self) -> None:
        if self.chat_window is None or self.chat_window.pending:
            return
        voice = getattr(self.controller, "voice", None)
        if voice is None or not callable(getattr(voice, "begin_chat_capture", None)):
            self.chat_window.append_system_note("Голосовой ввод сейчас недоступен.")
            return
        if not voice.begin_chat_capture():
            return
        self.chat_window.set_voice_listening(True)
        self._chat_voice_timeout.start(15_000)

    def _on_chat_voice_text(self, text: str) -> None:
        self._chat_voice_timeout.stop()
        if self.chat_window is None:
            return
        self.chat_window.set_voice_listening(False)
        if not self.chat_window.isVisible() or self.chat_window.pending:
            return
        recognized = text.strip()
        if recognized:
            self.chat_window.input.setText(recognized)
            self._send_chat_message(recognized)

    def _on_chat_voice_failed(self, message: str) -> None:
        if not self._chat_voice_timeout.isActive():
            return
        self._chat_voice_timeout.stop()
        voice = getattr(self.controller, "voice", None)
        if voice is not None:
            voice.cancel_chat_capture()
        if self.chat_window is not None:
            self.chat_window.set_voice_listening(False)
            self.chat_window.append_system_note(message or "Не удалось включить микрофон.")

    def _on_chat_voice_timeout(self) -> None:
        voice = getattr(self.controller, "voice", None)
        if voice is not None:
            voice.cancel_chat_capture()
        if self.chat_window is not None:
            self.chat_window.set_voice_listening(False)
            self.chat_window.append_system_note("Не расслышал фразу. Попробуй ещё раз.")

    def _cancel_chat_voice_capture(self) -> None:
        self._chat_voice_timeout.stop()
        voice = getattr(self.controller, "voice", None)
        if voice is not None:
            voice.cancel_chat_capture()
        if self.chat_window is not None:
            self.chat_window.set_voice_listening(False)

    def _show_screen_to_georg(self) -> None:
        if (
            self.chat_window is None
            or self.chat_window.pending
            or self._screen_share_remaining > 0
        ):
            return
        self._screen_share_remaining = 30
        self.chat_window.set_screen_cooldown(self._screen_share_remaining)
        self._screen_share_timer.start()
        try:
            image_data_url, bounds, preview = self._capture_screen_for_chat()
        except (RuntimeError, ValueError):
            self.chat_window.append_system_note("Не удалось сделать снимок экрана.")
            return
        self.chat_window.set_screenshot_attachment(image_data_url, preview, bounds)

    def _capture_screen_for_chat(
        self,
    ) -> tuple[str, tuple[int, int, int, int], QPixmap]:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            raise RuntimeError("Экран недоступен.")
        original = screen.grabWindow(0)
        if original.isNull() or original.width() <= 0 or original.height() <= 0:
            raise RuntimeError("Не удалось получить снимок экрана.")

        screen_geo = screen.geometry()
        pet_geo = self.frameGeometry().intersected(screen_geo)
        if screen_geo.width() <= 0 or screen_geo.height() <= 0:
            raise RuntimeError("Размер экрана недоступен.")
        pixel_scale_x = original.width() / screen_geo.width()
        pixel_scale_y = original.height() / screen_geo.height()
        x = round((pet_geo.x() - screen_geo.x()) * pixel_scale_x)
        y = round((pet_geo.y() - screen_geo.y()) * pixel_scale_y)
        width = round(pet_geo.width() * pixel_scale_x)
        height = round(pet_geo.height() * pixel_scale_y)

        image = (
            original.scaledToWidth(1280, Qt.TransformationMode.SmoothTransformation)
            if original.width() > 1280
            else original
        )
        scale = image.width() / original.width()
        bounds = (
            max(0, round(x * scale)),
            max(0, round(y * scale)),
            max(0, round(width * scale)),
            max(0, round(height * scale)),
        )
        image_buffer = QByteArray()
        buffer = QBuffer(image_buffer)
        if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
            raise RuntimeError("Не удалось подготовить JPEG.")
        if not image.save(buffer, "JPEG", 75):
            buffer.close()
            raise RuntimeError("Не удалось сжать снимок в JPEG.")
        encoded = base64.b64encode(bytes(buffer.data())).decode("ascii")
        buffer.close()
        return f"data:image/jpeg;base64,{encoded}", bounds, image

    def _tick_screen_share_cooldown(self) -> None:
        self._screen_share_remaining = max(0, self._screen_share_remaining - 1)
        if self.chat_window is not None:
            self.chat_window.set_screen_cooldown(self._screen_share_remaining)
        if self._screen_share_remaining == 0:
            self._screen_share_timer.stop()

    def _cancel_chat_request(self) -> None:
        if self.chat_window is None or not self.chat_window.pending:
            return
        self._chat_request_id += 1
        self._chat_timeout.stop()
        pending_user = self._chat_pending_user
        if (
            pending_user is not None
            and self._chat_history
            and self._chat_history[-1].get("role") == "user"
            and self._chat_history[-1].get("content") == pending_user
        ):
            self._chat_history.pop()
        self._chat_pending_user = None
        self.chat_window.set_pending(False)
        self.chat_window.append_system_note("(отменено)")
        self.chat_window.input.setFocus()
        bubble = self._chat_thinking_bubble
        self._chat_thinking_bubble = None
        if bubble is not None and self._active_bubble is bubble:
            bubble.dismiss()

    def _on_chat_response(self, request_id: int, answer: object, error: object) -> None:
        if request_id != self._chat_request_id:
            return
        self._chat_timeout.stop()
        self._chat_pending_user = None
        self._chat_thinking_bubble = None
        if self.chat_window is not None:
            self.chat_window.set_pending(False)
        if isinstance(answer, str) and answer:
            answer, commands = ai_chat.extract_chat_commands(answer)
            self._execute_chat_commands(commands)
            answer = answer or "Готово!"
            self._chat_history.append({"role": "assistant", "content": answer})
            self._chat_history = self._chat_history[-ai_chat.MAX_HISTORY_MESSAGES :]
            if self.chat_window is not None:
                self.chat_window.append_message("Георг", answer)
            self.show_bubble(answer, duration_ms=5_000)
        else:
            message = str(error or ai_chat.UNAVAILABLE_REPLY)
            if self.chat_window is not None:
                self.chat_window.append_message("Георг", message)
            self.show_bubble(message, duration_ms=4_000)

    def _execute_chat_commands(self, commands: list[str]) -> None:
        ctrl = self.controller
        jump_count = min(5, commands.count("JUMP"))
        for index in range(jump_count):
            QTimer.singleShot(index * 650, self.jump)
        actions: dict[str, Callable[[], None]] = {
            "WAKE": lambda: self.pet.wake_up(show_wug=True) if self.pet.sleeping else None,
            "SLEEP": self.pet.force_sleep_now,
            "FEED_MANDARIN": ctrl.give_mandarin,
            "FEED_GOLDEN": ctrl.feed_golden_mandarin,
            "SAY_FACT": ctrl.show_fact_now,
            "SCREENSHOT": self.take_screenshot,
            "OPEN_SHOP": lambda: self._launch_menu_action(ctrl.shop.open_shop),
            "OPEN_STATS": lambda: self._launch_menu_action(self.show_stats_window),
            "OPEN_QUESTS": lambda: self._launch_menu_action(ctrl.games.start_cases_window),
            "OPEN_SETTINGS": lambda: self._launch_menu_action(self.show_settings_window),
            "OPEN_MULTIPLAYER": lambda: self._launch_menu_action(ctrl.mp.open_multiplayer_window),
            "OPEN_BIO": self.show_bio_window,
            "OPEN_SKINS": ctrl.skins.open_gallery,
            "OPEN_STAND": self.show_stand_window,
            "OPEN_MP_CHAT": lambda: (
                self._launch_menu_action(ctrl.mp.open_chat, wake_if_sleeping=False)
                if ctrl.mp.active
                else self.show_bubble(
                    "Сначала подключись к мультиплееру.", duration_ms=2_500
                )
            ),
            "OPEN_PVP": self._open_pvp_invite_menu,
            "QUIT_APP": lambda: QTimer.singleShot(1_500, ctrl.quit_app),
            "GAME_FRUITS": lambda: self._launch_menu_action(ctrl.games.start_fruit_game),
            "GAME_WORDS": lambda: self._launch_menu_action(ctrl.games.start_word_game),
            "GAME_CURSOR": lambda: self._launch_menu_action(ctrl.games.start_catch_cursor),
            "GAME_CATCH": lambda: self._launch_menu_action(ctrl.games.start_catch_mandarins),
            "GAME_HUNT": lambda: self._launch_menu_action(ctrl.games.start_hunt_game),
            "GAME_RPS": lambda: self._launch_menu_action(ctrl.games.start_rps_game),
            "GAME_COOP_HUNT": lambda: (
                self._launch_menu_action(ctrl.games.start_coop_hunt)
                if ctrl.mp.active and (ctrl.mp.is_host or ctrl.mp.connected)
                else self.show_bubble(
                    "Для совместной ловли сначала подключись к мультиплееру.",
                    duration_ms=2_500,
                )
            ),
            "GAME_CASINO": lambda: self._launch_menu_action(ctrl.games.start_casino_game),
            "OPEN_CASE_COMMON": lambda: ctrl.games.open_case("normal"),
            "OPEN_CASE_RARE": lambda: ctrl.games.open_case("gold"),
            "OPEN_CASE_EPIC": lambda: ctrl.games.open_case("gold"),
            "MUTE_ON": lambda: ctrl.toggle_sound() if self.pet.sound_enabled else None,
            "MUTE_OFF": lambda: ctrl.toggle_sound() if not self.pet.sound_enabled else None,
            "DND_ON": lambda: ctrl.toggle_mute() if not self.pet.muted else None,
            "DND_OFF": lambda: ctrl.toggle_mute() if self.pet.muted else None,
            "WALK_OFF": ctrl._voice_stand,
            "WALK_ON": ctrl._voice_walk,
        }
        for command in dict.fromkeys(command for command in commands if command != "JUMP"):
            action = actions.get(command)
            if action is not None:
                action()

    def _open_pvp_invite_menu(self) -> None:
        mp = self.controller.mp
        if not (mp.active and (mp.is_host or mp.connected)):
            self.show_bubble("Сначала подключись к мультиплееру.", duration_ms=2_500)
            return
        friends = mp.friend_pids()
        if not friends:
            self.show_bubble("Сейчас нет друзей для вызова на ПВП.", duration_ms=2_500)
            return
        menu = QMenu(self)
        for friend_pid, friend_name in friends:
            menu.addAction(
                friend_name,
                lambda _checked=False, pid=friend_pid: mp.invite_pvp_pid(pid),
            )
        self._pvp_invite_menu = menu
        menu.aboutToHide.connect(menu.deleteLater)
        menu.aboutToHide.connect(lambda: setattr(self, "_pvp_invite_menu", None))
        menu.popup(QCursor.pos())

    def _on_chat_timeout(self) -> None:
        self._chat_request_id += 1
        self._chat_pending_user = None
        self._chat_thinking_bubble = None
        message = ai_chat.TIMEOUT_REPLY
        if self.chat_window is not None:
            self.chat_window.set_pending(False)
            self.chat_window.append_message("Георг", message)
        self.show_bubble(message, duration_ms=4_000)

    # --- Скриншоты экрана ---

    def take_screenshot(self) -> None:
        if self.pet.is_speaking or self.pet.sleeping:
            return
        self.pet.set_speaking(True)
        self.set_frame(self.pet.gtss_frame)

        def capture_now() -> None:
            screen = QGuiApplication.primaryScreen()
            if screen:
                pixmap = screen.grabWindow(0)
                ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                self.pet.screenshots_dir.mkdir(parents=True, exist_ok=True)
                out_path = self.pet.screenshots_dir / f"georg_screenshot_{ts}.png"
                pixmap.save(str(out_path), "PNG")
                QGuiApplication.clipboard().setPixmap(pixmap)
                self.set_frame(self.pet.idle_frame)
                self.pet.set_speaking(False)
                self.show_bubble(
                    f"📸 Готово! Скрин в буфере и в файле:\ngeorg_screenshot_{ts}.png",
                    duration_ms=4_000,
                )
            else:
                self.set_frame(self.pet.idle_frame)
                self.pet.set_speaking(False)

        QTimer.singleShot(2_000, capture_now)

    # --- Диалог настроения (неблокирующий бабл с кнопками) ---

    def show_mood_check(self) -> bool:
        """Показывает вопрос. False — сейчас нельзя (занят/спит), надо попробовать позже."""
        if self.pet.is_speaking or self.pet.sleeping or self.pet.muted:
            return False

        name = self.pet.user_name
        questions = [
            (f"Как настроение, {name}?", [("Хорошо", "Отлично, {name}!"), ("Не отвечать", "Хорошо, понял!"), ("Плохо", "Плохо? Надеюсь, Георг тебя подбодрит!")]),
            (f"Чем ты занят, {name}?", [("Играю", "Сигма :)))"), ("Читаю", "Хорошо, читай что надо!"), ("Отдыхаю", "Оооох... Я тоже люблю отдыхать!"), ("Работаю", "Оу! Хорошо, я могу заснуть если буду мешать!"), ("Залипаю", "Окей!"), ("Ни один вариант", "Эм.. Хорошо.")]),
            (f"Хочется поговорить — как ты, {name}?", [("Поболтаем", "ДА! Пообщаемся!"), ("Не сейчас", "Ну ладно, молчу.."), ("Ухожу", "Хорошо, {name}!")]),
            (f"Что пьёшь, {name}?", [("Чай", "Отлично, {name}!"), ("Воду", "Водичка — хороший выбор!"), ("Ничего", "Хорошо, понял!")]),
            (f"Как дела с едой, {name}?", [("Поел", "Отлично, {name}!"), ("Хочу есть", "Хорошо, понял!"), ("Не голоден", "Не голоден — и хорошо, {name}!")]),
            (f"Тебе жарко или холодно, {name}?", [("Жарко", "Жарко? Открой окно или включи вентилятор!"), ("Норм", "Идеально — ни жарко, ни холодно!"), ("Холодно", "Холодно? Оденься потеплее!")]),
        ]
        questions += [
            (f"Какой цвет любишь, {name}?", [
                ("Красный", "Красный — смело и ярко!"),
                ("Синий", "Синий — спокойно и глубоко"),
                ("Зелёный", "Зелёный! Как листик у мандарина"),
                ("Жёлтый", "Жёлтый — как солнышко, {name}!"),
                ("Оранжевый", "Цвет мандарина!! Мы точно подружимся, {name}!"),
                ("Фиолетовый", "Фиолетовый — загадочно и красиво"),
                ("Чёрный", "Чёрный — стильно. Как ночь за окном"),
            ]),
            (f"Как выспался, {name}?", [
                ("Отлично", "Вот это да! Тогда сегодня горы свернём!"),
                ("Нормально", "Нормально — уже неплохо. Бодрого дня!"),
                ("Плохо", "Плохо? Попей водички и не забывай отдыхать, {name}!"),
                ("Почти не спал", "Ой... Береги себя, {name}! Ночью лучше спать, а не сидеть за экраном"),
            ]),
            (f"Какая погода за окном, {name}?", [
                ("Солнечно", "Солнышко! Отличное настроение обеспечено"),
                ("Дождь", "Дождик... Уютно сидеть дома и слушать капли"),
                ("Снег", "Снег! Ура! Можно мечтать о снеговике"),
                ("Пасмурно", "Пасмурно, зато можно спокойно посидеть за компом"),
            ]),
            (f"Какое время суток любишь, {name}?", [
                ("Утро", "Утро — как чистый лист!"),
                ("День", "День — самое время для дел!"),
                ("Вечер", "Вечер — уютное время, согласен"),
                ("Ночь", "Ночь — для сов! Я бы тоже не против"),
            ]),
            (f"Кошки или собаки, {name}?", [
                ("Кошки", "Мяу! Хорошо, что не мандарины ловят"),
                ("Собаки", "Гав! Верные друзья"),
                ("Обоих!", "Любишь всех — молодец, {name}!"),
                ("Никого", "Ладно, главное — чтобы мандарины были"),
            ]),
            (f"Во что любишь играть, {name}?", [
                ("Шутеры", "Меткий глаз? Только не целься в Георга!"),
                ("Песочницы", "Строить и копать — это кайф!"),
                ("Инди", "Инди — там столько души!"),
                ("Не играю", "Тогда играй со мной в мини-игры!"),
            ]),
            (f"Любишь мандарины, {name}?", [
                ("Обожаю", "Одобряю! Только золотых мне побольше"),
                ("Нормально", "Нормально? Ну ладно... Я-то люблю!"),
                ("Не очень", "Что?! Ну... я постараюсь не обижаться"),
            ]),
            (f"Как энергия, {name}?", [
                ("Бодрый", "Заряд на максимуме! Так держать!"),
                ("Немного устал", "Передохни пару минут — это полезно!"),
                ("Совсем без сил", "Отдохни, {name}! Прилечь и выдохнуть — тоже дело"),
            ]),
            (f"Чай или кофе, {name}?", [
                ("Чай", "Чай — классика! Мандариновый — вообще лучший"),
                ("Кофе", "Кофе — топливо! Только не переборщи"),
                ("Какао", "Какао — это уютно!"),
                ("Ничего", "Ничего — тоже выбор"),
            ]),
            (f"Какое у тебя время года, {name}?", [
                ("Лето", "Лето — море, солнце, мандарины... хотя нет, это зима"),
                ("Зима", "Зима! Новый год, мандарины — идеально!"),
                ("Осень", "Осень — самое уютное время"),
                ("Весна", "Весна — всё оживает!"),
            ]),
            (f"Музыку слушаешь сейчас, {name}?", [
                ("Да, громко", "Громко! Надеюсь, соседи тоже рады"),
                ("Тихо", "Тихо и спокойно — я не против"),
                ("Тишина", "Тишина — тоже музыка"),
                ("Подкасты/видео", "Интересно! Главное — не засыпай"),
            ]),
            (f"Чем сегодня гордишься, {name}?", [
                ("Сделал дело", "Молодец! Заслужил мандаринку"),
                ("Пока ничем", "Ничего, день ещё не закончился!"),
                ("Просто живу", "Тоже достижение! Так держать"),
            ]),
        ]
        # «Мешок»: каждый вопрос выпадает по разу, прежде чем начнутся повторы.
        bag = getattr(self, "_mood_bag", [])
        bag = [q for q in bag if q in {t for t, _ in questions}]
        if not bag:
            bag = [t for t, _ in questions]
            random.shuffle(bag)
        q_text = bag.pop()
        self._mood_bag = bag
        options = next(opts for t, opts in questions if t == q_text)
        answered = {"v": False}

        def make_answer(template: str) -> Callable[[], None]:
            def _answer() -> None:
                answered["v"] = True
                self.pet.register_question_answered()
                self.pet.note_user_activity()
                self.pet.add_xp(1)
                self.pet.quest_event("mood")  # квест «ответить на вопрос настроения или попросить факт»
                self.controller.save_state()
                self.pet.touch_interaction()
                self.show_bubble(
                    self.pet.with_xp_progress(f"{template.format(name=name)}\n+1 XP"),
                    duration_ms=4_500,
                    on_close=lambda: self.pet.set_speaking(False),
                )

            return _answer

        def question_closed() -> None:
            if not answered["v"]:  # таймаут или замена другим баблом
                self.pet.set_speaking(False)
                if self.pet.register_question_ignored():
                    # Пять вопросов подряд без ответа: Георг злится (и так по кругу).
                    self.show_bubble(
                        "😠 Не игнорь!\n-1 XP за игнор!",
                        duration_ms=4_000,
                        on_close=lambda: self.pet.set_speaking(False),
                    )
                    self.pet.set_speaking(True)

        self.show_choice_bubble(
            q_text,
            [(txt, make_answer(tpl)) for txt, tpl in options],
            timeout_ms=15_000,
            on_close=question_closed,
        )
        # Ставим «занят» ПОСЛЕ показа: замена старого бабла могла сбросить флаг.
        self.pet.set_speaking(True)
        return True

    # --- Автозапуск ---

    _RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

    def _is_autostart_enabled(self) -> bool:
        if winreg is None:
            return False
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, self._RUN_KEY, 0, winreg.KEY_READ
            ) as key:
                val, _ = winreg.QueryValueEx(key, "GeorgDesktop")
                return bool(val)
        except OSError:
            return False

    def _toggle_autostart(self) -> None:
        self.set_autostart_enabled(not self._is_autostart_enabled())

    def set_autostart_enabled(self, enabled: bool) -> None:
        if winreg is None:
            self.show_bubble("Автозапуск доступен только в Windows.", duration_ms=3_000)
            return
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, self._RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                if enabled and not self._is_autostart_enabled():
                    if getattr(sys, "frozen", False):
                        cmd = f'"{sys.executable}"'
                    else:
                        cmd = f'"{sys.executable}" "{self.pet.root_dir / "GeorgDesktop.py"}"'
                    winreg.SetValueEx(key, "GeorgDesktop", 0, winreg.REG_SZ, cmd)
                    self.show_bubble(
                        "Автозапуск включён! Георг будет запускаться вместе с Windows. 🚀",
                        duration_ms=4_000,
                    )
                elif not enabled and self._is_autostart_enabled():
                    winreg.DeleteValue(key, "GeorgDesktop")
                    self.show_bubble(
                        "Автозапуск отключён. Георг не будет запускаться при старте Windows.",
                        duration_ms=4_000,
                    )
        except OSError as exc:
            self.show_bubble(f"Не удалось изменить реестр:\n{exc}", duration_ms=5_000)