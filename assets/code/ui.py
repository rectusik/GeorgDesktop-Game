"""Прозрачное окно Георга поверх всех окон, перетаскивание, тряска (с реакцией
на переедание), неблокирующие баблы (в т.ч. с кнопками-ответами), контекстное меню
с подменю, окно статистики и оверлей голосового управления.
"""

from __future__ import annotations

import datetime
import math
import random
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable

try:  # реестр есть только на Windows
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

from PyQt6.QtCore import QPoint, QRect, QRectF, Qt, QTimer, pyqtSlot
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QCursor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMenu,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController
    from pet import GeorgPetState

PET_SIZE_MIN = 64  # дублируют pet.PET_MIN_SIZE/PET_MAX_SIZE (ui не импортирует pet в рантайме)
PET_SIZE_MAX = 256
PET_SIZE_STEP = 16
PET_SIZE_DEFAULT = 128

# Плашка бустера: собственный яркий фон (не зависит от темы), белый текст и контрастная рамка.
BOOSTER_STYLE = (
    "background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #FF2E93, stop:0.5 #FF7A00, stop:1 #FFD400); "
    "color: #FFFFFF; font-weight: bold; font-size: 10pt; padding: 3px 8px; "
    "border: 2px solid {border}; border-radius: 6px;"
)


def format_mmss(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"
MOVE_STEP_PX = 2.5  # шаг ходьбы за тик 50 мс (~50 px/сек)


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
        self.setFixedSize(width, height)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)  # ~30 FPS
        self._anim_timer.timeout.connect(self._tick_anim)
        if self.effect != "solid":
            self._anim_timer.start()

    def _tick_anim(self) -> None:
        self._t += 0.033
        self._phase = (self._phase + 0.014) % 1.0
        self._shine_pos += 0.022
        if self._shine_pos > 1.85:
            self._shine_pos = -0.45
        self.update()

    def set_fill(self, fill_ratio: float) -> None:
        ratio = max(0.0, min(1.0, fill_ratio))
        if ratio != self.fill_ratio:
            self.fill_ratio = ratio
            self.update()

    def set_colors(self, colors: list[str]) -> None:
        if colors and colors != self.colors:
            self.colors = colors
            self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = self.width()
        h = self.height()
        wf = float(w)
        hf = float(h)
        is_animated_50_plus = self.effect in ("grad50", "grad60", "grad70", "grad80", "grad90")

        # Фон капсулы
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#222226"))
        painter.drawRoundedRect(0, 0, w, h, 4, 4)

        fill_w = round(w * self.fill_ratio)
        if fill_w > 0:
            painter.save()
            painter.setClipRect(0, 0, fill_w, h)

            # 1. Базовая заливка (коническая для rainbow, бесшовная плывущая для 50+, статическая для <50)
            if self.effect == "rainbow":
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

        painter.end()


# --- Баблы ---

BUBBLE_FONT = QFont("Segoe UI", 10, QFont.Weight.Bold)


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
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.dismiss)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)

        frame = QFrame(self)
        frame.setObjectName("BubbleFrame")
        frame.setStyleSheet(
            f"QFrame#BubbleFrame {{ background-color: {bg}; border: 1px solid #888; "
            f"border-radius: 6px; }} "
            f"QLabel {{ color: {fg}; background: transparent; border: none; }}"
        )
        outer.addWidget(frame)

        inner = QVBoxLayout(frame)
        inner.setContentsMargins(10, 8, 10, 8)
        inner.setSpacing(6)

        label = QLabel(text)
        label.setFont(BUBBLE_FONT)
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        rect = QFontMetrics(BUBBLE_FONT).boundingRect(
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
                btn.setStyleSheet(
                    "QPushButton { background-color: #FFFDF0; color: #1E1E1E; "
                    "border: 1px solid #999; border-radius: 4px; padding: 4px 8px; "
                    "font-size: 9pt; } QPushButton:hover { background-color: #F3E7A3; }"
                )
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


# --- Окно статистики ---


class StatsWindow(QWidget):
    """Окно статистики: виджеты создаются один раз, XP обновляется через set_fill()."""

    GRADIENTS: dict[str, list[str]] = {
        "grad50": ["#FF9900", "#FF6600", "#FF3300", "#FF1100", "#EE0000"],
        "grad60": ["#0055FF", "#0099CC", "#00BBAA", "#00DD77", "#00FF44"],
        "grad70": ["#FF99CC", "#FF6699", "#FF3366", "#FF1144", "#EE0033"],
        "grad80": ["#0099FF", "#3366FF", "#6633FF", "#9900FF", "#BB00EE"],
        "grad90": ["#FF9900", "#CC3366", "#9900CC", "#6600EE", "#4400FF"],
    }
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
        self.setStyleSheet(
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
        self.name_edit.setStyleSheet(
            "QLineEdit { background: #FFFFFF; color: #000000; border: 1px solid #3E2723; "
            "border-radius: 4px; padding: 2px 4px; font-weight: bold; font-size: 11pt; }"
        )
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

        self.xp_lbl = self._make_label("font-size: 8pt; color: #000000;")
        self.promo_lbl = self._make_label("font-size: 7pt; color: #FF8800;")
        self.promo_lbl.setText("🏷️ промокод: -3 к цене уровня")
        self.streak_lbl = self._make_label("font-size: 8pt; color: #666666;")
        self.vbox.addWidget(self.xp_lbl)
        self.vbox.addWidget(self.promo_lbl)
        self.vbox.addWidget(self.streak_lbl)

        # Бустер опыта: яркая мигающая плашка с таймером (видна на тёмной и светлой теме)
        self.booster_lbl = QLabel()
        self.booster_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.booster_lbl.hide()
        self.vbox.addWidget(self.booster_lbl)
        self._booster_blink = False
        self._booster_ui_timer = QTimer(self)
        self._booster_ui_timer.setInterval(500)
        self._booster_ui_timer.timeout.connect(self._tick_booster)
        self._booster_ui_timer.start()

        # «История с Георгом»: накопленная статистика за всё время.
        self.hist_title = self._make_label("font-size: 9pt; font-weight: bold; color: #000000;")
        self.hist_title.setText("📖 История с Георгом")
        self.hist_lbl = QLabel()
        self.hist_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.hist_lbl.setStyleSheet(
            "font-size: 8pt; color: #222222; background-color: #FFF6B8; "
            "border: 1px solid #D9C86A; border-radius: 5px; padding: 4px 8px;"
        )
        self.vbox.addWidget(self.hist_title)
        self.vbox.addWidget(self.hist_lbl)

        # Размер Георга: подпись + ползунок + сброс (preview при движении, финал при отпускании)
        self._updating_size = False
        self.size_lbl = self._make_label("font-size: 9pt; color: #000000;")
        self.size_slider = QSlider(Qt.Orientation.Horizontal)
        self.size_slider.setRange(PET_SIZE_MIN, PET_SIZE_MAX)
        self.size_slider.setSingleStep(PET_SIZE_STEP)
        self.size_slider.setPageStep(PET_SIZE_STEP)
        self.size_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.size_slider.setTickInterval(PET_SIZE_STEP)
        self.size_slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.size_slider.setStyleSheet("""
            QSlider::groove:horizontal {
                border: 1px solid #3E2723;
                height: 6px;
                background: #4E342E;
                border-radius: 3px;
            }
            QSlider::sub-page:horizontal {
                background: #93C572;
                border: 1px solid #689F38;
                height: 6px;
                border-radius: 3px;
            }
            QSlider::handle:horizontal {
                background: #C5E1A5;
                border: 2px solid #3E2723;
                width: 14px;
                height: 14px;
                margin: -5px 0;
                border-radius: 7px;
            }
            QSlider::handle:horizontal:hover {
                background: #AED581;
            }
        """)
        self.size_slider.valueChanged.connect(self._on_size_value_changed)
        self.size_slider.sliderReleased.connect(self._on_size_released)
        self.btn_size_reset = QPushButton("↺")
        self.btn_size_reset.setToolTip(f"Сбросить размер ({PET_SIZE_DEFAULT}×{PET_SIZE_DEFAULT})")
        self.btn_size_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_size_reset.setFixedSize(24, 22)
        self.btn_size_reset.setStyleSheet("""
            QPushButton {
                background-color: #FFFDF0;
                color: #3E2723;
                border: 1px solid #3E2723;
                border-radius: 4px;
                font-weight: bold;
                font-size: 11pt;
                padding: 0px;
            }
            QPushButton:hover {
                background-color: #C5E1A5;
            }
            QPushButton:pressed {
                background-color: #93C572;
            }
        """)
        self.btn_size_reset.clicked.connect(self._reset_size)

        size_row = QHBoxLayout()
        size_row.setContentsMargins(0, 0, 0, 0)
        size_row.addWidget(self.size_slider, 1)
        size_row.addWidget(self.btn_size_reset)
        self.vbox.addWidget(self.size_lbl)
        self.vbox.addLayout(size_row)

        self.btn_hide = QPushButton("Скрыть")
        self.btn_hide.clicked.connect(self.hide)
        self.btn_auto = QPushButton()
        self.btn_auto.clicked.connect(self.controller.configure_autosave)
        self.btn_scale = QPushButton("🎨 Сменить шкалу")
        self.btn_scale.clicked.connect(self._open_scale_picker)
        self.btn_rb = QPushButton()
        self.btn_rb.clicked.connect(self._toggle_rainbow)
        for btn in (self.btn_hide, self.btn_auto, self.btn_scale, self.btn_rb):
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
        btn.setStyleSheet(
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
        self.name_edit.setStyleSheet(self.name_edit.styleSheet().replace("#C62828", "#3E2723"))
        self._set_name_editing(True)
        self.activateWindow()
        self.name_edit.setFocus()
        self.name_edit.selectAll()

    def _commit_name_edit(self) -> None:
        if self.controller.rename_user(self.name_edit.text()):
            self._set_name_editing(False)
            self._update_values()
        else:  # пустое имя: подсвечиваем поле красным и не закрываем правку
            self.name_edit.setStyleSheet(self.name_edit.styleSheet().replace("#3E2723", "#C62828"))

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
        lbl.setStyleSheet(style + " border: none;")
        return lbl

    # --- Вычисление вида шкалы ---

    def _stage_text(self) -> str:
        lvl = self.pet.user_lvl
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
        if self.pet.user_lvl >= 100 and self.pet.rainbow_active:
            return ("rainbow", "")
        return ("scale", self._resolve_scale())

    def _bar_colors(self) -> list[str]:
        kind, scale = self._built_sig
        if kind == "rainbow":
            return self._rainbow_colors()
        if scale in self.GRADIENTS:
            return self.GRADIENTS[scale]
        col = self.SOLID.get(scale, "#00CC00")
        return [col, col]

    def _rainbow_colors(self) -> list[str]:
        hue = self.pet.rainbow_hue
        return [hsv_to_hex(hue + 60 * i) for i in range(6)]

    def _fill_ratio(self) -> float:
        if self.pet.user_lvl >= 100:
            return 1.0
        threshold = max(1, self.pet.next_lvl_xp - self.pet.xp_discount)
        return min(1.0, self.pet.user_xp / threshold)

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
        is_rainbow = kind == "rainbow"
        if is_rainbow:
            effect = "rainbow"
        elif scale in self.GRADIENTS:
            effect = scale
        else:
            effect = "solid"

        self.bar = GradientProgressBar(
            colors=self._bar_colors(),
            fill_ratio=self._fill_ratio(),
            height=16 if is_rainbow else 15,
            width=170,
            effect=effect,
        )
        self.bar_holder.addWidget(self.bar, alignment=Qt.AlignmentFlag.AlignCenter)
        if is_rainbow:
            self.rainbow_timer.start(50)

        self.btn_scale.setVisible(self.pet.user_lvl >= 60)
        self.btn_rb.setVisible(self.pet.user_lvl >= 100)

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
        else:  # 100+: шкала полная, а остаток XP копится до +1 ЗМ
            per_gm = self.pet.LEGEND_XP_PER_GM
            self.xp_lbl.setText(f"{self.pet.user_xp} / {per_gm} XP → +1 ЗМ")
        self.promo_lbl.setVisible(show_xp and self.pet.xp_discount > 0)

        streak_txt = (
            f"🔥 Серия: {self.pet.login_streak} дн."
            if self.pet.login_streak > 0
            else "Серия: 0 дн."
        )
        self.streak_lbl.setText(streak_txt)
        self._tick_booster()

        self.btn_auto.setText("💾 Настроить автосохранение")
        minutes = self.pet.auto_save_minutes
        self.btn_auto.setToolTip(
            "Сейчас: не сохранять" if minutes == 0 else f"Сейчас: каждые {minutes} мин"
        )
        self.btn_rb.setText("🌈 Радуга (вкл)" if self.pet.rainbow_active else "🌈 Радуга (выкл)")

        # Размер: не дёргаем ползунок, пока его тянет пользователь
        if not self.size_slider.isSliderDown():
            self._set_slider_silently(self.pet.current_size)
            self._update_size_label(self.pet.current_size)

    def _tick_booster(self) -> None:
        """Таймер бустера: «⚡ БУСТЕР x3 — 4:32», рамка мигает белым/жёлтым/чёрным."""
        mult = self.pet.xp_multiplier
        left_ms = self.pet.booster_timer.remainingTime()
        active = mult > 1 and left_ms > 0
        if active != self.booster_lbl.isVisible():
            self.booster_lbl.setVisible(active)
            self.adjustSize()
        if not active:
            return
        self._booster_blink = not self._booster_blink
        border = "#FFF200" if self._booster_blink else "#1E1E1E"
        self.booster_lbl.setStyleSheet(BOOSTER_STYLE.format(border=border))
        self.booster_lbl.setText(f"⚡ БУСТЕР x{mult} — {format_mmss(left_ms // 1000)}")

    # --- Размер Георга ---

    def _update_size_label(self, size: int) -> None:
        self.size_lbl.setText(f"📏 Размер: {size}×{size}")

    def _set_slider_silently(self, value: int) -> None:
        self._updating_size = True
        try:
            self.size_slider.setValue(value)
        finally:
            self._updating_size = False

    @staticmethod
    def _snap_size(value: int) -> int:
        snapped = round(value / PET_SIZE_STEP) * PET_SIZE_STEP
        return max(PET_SIZE_MIN, min(PET_SIZE_MAX, snapped))

    def _on_size_value_changed(self, value: int) -> None:
        if self._updating_size:
            return
        if self.pet.size_before_game is not None:  # идёт охота: размер зафиксирован
            self._set_slider_silently(self.pet.current_size)
            self._update_size_label(self.pet.current_size)
            return
        snapped = self._snap_size(value)
        if snapped != value:
            self._set_slider_silently(snapped)
        self._update_size_label(snapped)
        if self.size_slider.isSliderDown():
            self.pet.set_size(snapped, preview_only=True)  # лёгкий предпросмотр без перезагрузки всех спрайтов
        else:
            self._commit_size(snapped)  # клавиатура/колесо/клик по полосе — сразу финал

    def _on_size_released(self) -> None:
        self._commit_size(self._snap_size(self.size_slider.value()))

    def _reset_size(self) -> None:
        self._set_slider_silently(PET_SIZE_DEFAULT)
        self._update_size_label(PET_SIZE_DEFAULT)
        self._commit_size(PET_SIZE_DEFAULT)

    def _commit_size(self, size: int) -> None:
        if self.pet.size_before_game is not None:
            return
        self.pet.set_size(size, preview_only=False)
        self.controller.save_state()

    def _toggle_rainbow(self) -> None:
        self.pet.rainbow_active = not self.pet.rainbow_active
        self.controller.save_state()
        self.rebuild()

    def _cycle_rainbow(self) -> None:
        if self.bar is None or self._built_sig[0] != "rainbow":
            return
        self.pet.rainbow_hue = (self.pet.rainbow_hue + 10) % 360
        self.bar.set_colors(self._rainbow_colors())

    def _open_scale_picker(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("🎨 Шкала прогресса")
        dlg.setStyleSheet(
            "QDialog { background-color: #FFFFD8; border: 1px solid #888; } "
            "QLabel { color: #1E1E1E; font-weight: bold; } "
            "QPushButton { background-color: #FFFDF0; color: #1E1E1E; border: 1px solid #999; "
            "border-radius: 4px; padding: 5px 10px; text-align: left; font-size: 9pt; } "
            "QPushButton:hover { background-color: #F3E7A3; }"
        )
        layout = QVBoxLayout(dlg)
        scales = [
            ("Авто (по уровню)", "auto", 1),
            (" Зелёная (1-9)", "green", 1),
            ("Синяя (10-19)", "blue", 10),
            ("Оранжевая (20-29)", "orange", 20),
            ("Бирюзовая (30-39)", "teal", 30),
            ("Красная (40-49)", "red", 40),
            ("Оранжево-красная (50-59)", "grad50", 50),
            ("Сине-зелёная (60-69)", "grad60", 60),
            ("Розово-красная (70-79)", "grad70", 70),
            ("Сине-фиолетовая (80-89)", "grad80", 80),
            ("Оранжево-фиолетовая (90-99)", "grad90", 90),
        ]
        for label, key, min_lvl in scales:
            if self.pet.user_lvl >= min_lvl:
                b = QPushButton(label)
                b.clicked.connect(lambda _c=False, k=key: self._select_scale(k))
                layout.addWidget(b)

        btn_done = QPushButton("✅ Готово")
        btn_done.setStyleSheet(
            "QPushButton { background-color: #C5E1A5; color: #1E1E1E; border: 1px solid #3E2723; "
            "border-radius: 4px; padding: 6px; text-align: center; font-weight: bold; } "
            "QPushButton:hover { background-color: #AED581; }"
        )
        btn_done.clicked.connect(dlg.accept)
        layout.addWidget(btn_done)

        dlg.exec()

    def _select_scale(self, key: str) -> None:
        self.pet.active_scale = key
        if self.pet.user_lvl >= 100 and self.pet.rainbow_active:
            self.pet.rainbow_active = False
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

        self.setWindowTitle("GeorgDesktop")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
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
        self.stats_window = StatsWindow(pet=self.pet, controller=self.controller)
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
        if dist <= MOVE_STEP_PX:
            self.move(int(tx), int(ty))
            self._fpos = None
            self.pet.target_x = None
            self.pet.target_y = None
            self.pet.schedule_target(3_000)
            return
        fx += dx / dist * MOVE_STEP_PX
        fy += dy / dist * MOVE_STEP_PX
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
    ) -> None:
        holder: dict[str, SpeechBubble] = {}
        bubble = SpeechBubble(
            text=text,
            bg=bg,
            fg=fg,
            on_close=lambda: self._bubble_closed(holder["b"], on_close),
        )
        holder["b"] = bubble
        self._install_bubble(bubble, duration_ms)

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
        self.stats_window.rebuild()
        self._place_stats()
        self.stats_window.show()

    def refresh_stats_window(self) -> None:
        if self.stats_window.isVisible():
            self.stats_window.refresh()

    def _place_stats(self) -> None:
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
        if self.stats_window.isVisible():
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
            QTimer.singleShot(1_200, lambda: self.set_frame(self.pet.idle_frame))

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

    # --- Контекстное меню (с подменю) ---

    def _create_golden_tangerine_action(self, menu: QMenu) -> QWidgetAction:
        texture_path = (
            self.pet.root_dir / "assets" / "texture" / "currency" / "golden_tangerine.png"
        )
        container = QWidget(menu)
        row = QHBoxLayout(container)
        row.setContentsMargins(10, 5, 12, 5)
        row.setSpacing(7)

        icon_widget = GoldenTangerineIconWidget(texture_path, container)
        lbl = QLabel(f"Золотые мандарины: {self.pet.golden_tangerines} шт.", container)
        lbl.setStyleSheet("font-weight: bold;")

        row.addWidget(icon_widget)
        row.addWidget(lbl)
        row.addStretch(1)

        action = QWidgetAction(menu)
        action.setDefaultWidget(container)
        return action

    def build_context_menu(self) -> QMenu:
        ctrl = self.controller
        pet = self.pet
        menu = QMenu(self)

        menu.addAction(self._create_golden_tangerine_action(menu))
        menu.addAction("🏪 Магазин", ctrl.shop.open_shop)
        menu.addSeparator()

        menu.addAction("🍊 Дать мандарин", ctrl.give_mandarin)
        menu.addAction("💬 Сказать факт", ctrl.show_fact_now)
        menu.addAction("🔊 Размутить" if pet.muted else "🔕 Не беспокоить", ctrl.toggle_mute)
        if ctrl.mp.active:
            menu.addAction(ctrl.mp.chat_menu_title(), ctrl.mp.open_chat)
        menu.addAction("📊 Статистика", self.show_stats_window)
        menu.addAction("🎨 Выбрать скин", ctrl.skins.open_gallery)
        menu.addAction(f"📦 Кейсы и квесты ({pet.cases} шт.)", ctrl.games.start_cases_window)
        menu.addAction("🔇 Без звука" if pet.sound_enabled else "🔊 Вернуть звук", ctrl.toggle_sound)

        games_menu = menu.addMenu("🎮 Мини-игры")
        games_menu.addAction("🍎 Фрукты", ctrl.games.start_fruit_game)
        games_menu.addAction("🎯 Слова", ctrl.games.start_word_game)
        games_menu.addAction("🖱 Поймай курсор", ctrl.games.start_catch_cursor)
        games_menu.addAction("🏹 Охота на Георга", ctrl.games.start_hunt_game)
        games_menu.addAction("✂️ Камень, ножницы, бумага", ctrl.games.start_rps_game)
        if ctrl.mp.active and (ctrl.mp.is_host or ctrl.mp.connected):  # в соло пункта нет вообще
            games_menu.addAction("🤝 Ловля Георгов (с друзьями)", ctrl.games.start_coop_hunt)
        games_menu.addAction(
            f"🎰 Казино ({pet.casino_spins_left} спинов)", ctrl.games.start_casino_game
        )

        menu.addSeparator()
        if pet.sleeping:
            menu.addAction("☀️ Разбудить", lambda: pet.wake_up(show_wug=True))
        else:
            menu.addAction("💤 Уснуть", pet.force_sleep_now)

        if pet.is_standing:
            menu.addAction("✅ Разрешить ходьбу", pet.resume_walking)
        else:
            walk_menu = menu.addMenu("⏸ Постоять")
            walk_menu.addAction("⏱ 1 минута", lambda: pet.pause_walking(60_000))
            walk_menu.addAction("⏱ 5 минут", lambda: pet.pause_walking(300_000))
            walk_menu.addAction("⏱ 10 минут", lambda: pet.pause_walking(600_000))
            walk_menu.addAction("♾ Пока не разрешишь", lambda: pet.pause_walking(None))

        sys_menu = menu.addMenu("⚙️ Система и сеть")
        mp_menu = sys_menu.addMenu("🌐 Мультиплеер")
        ctrl.mp.populate_menu(mp_menu)
        sys_menu.addAction("📸 Сфотографировать экран", self.take_screenshot)
        voice_lbl = (
            "✅ Голосовые команды (вкл)"
            if pet.voice_enabled
            else "⬜ Голосовые команды (выкл)"
        )
        sys_menu.addAction(voice_lbl, ctrl.toggle_voice)
        auto_lbl = (
            "✅ Автозапуск (вкл)" if self._is_autostart_enabled() else "⬜ Автозапуск (выкл)"
        )
        sys_menu.addAction(auto_lbl, self._toggle_autostart)
        sys_menu.addSeparator()
        ctrl.updater.populate_menu(sys_menu)

        menu.addSeparator()
        menu.addAction("🗙 Закрыть Георга", ctrl.quit_app)
        return menu

    def _show_context_menu(self, global_pos: QPoint) -> None:
        self.build_context_menu().exec(global_pos)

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
        if winreg is None:
            self.show_bubble("Автозапуск доступен только в Windows.", duration_ms=3_000)
            return
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, self._RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                if self._is_autostart_enabled():
                    winreg.DeleteValue(key, "GeorgDesktop")
                    self.show_bubble(
                        "Автозапуск отключён. Георг не будет запускаться при старте Windows.",
                        duration_ms=4_000,
                    )
                else:
                    if getattr(sys, "frozen", False):
                        cmd = f'"{sys.executable}"'
                    else:
                        cmd = f'"{sys.executable}" "{self.pet.root_dir / "GeorgDesktop.py"}"'
                    winreg.SetValueEx(key, "GeorgDesktop", 0, winreg.REG_SZ, cmd)
                    self.show_bubble(
                        "Автозапуск включён! Георг будет запускаться вместе с Windows. 🚀",
                        duration_ms=4_000,
                    )
        except OSError as exc:
            self.show_bubble(f"Не удалось изменить реестр:\n{exc}", duration_ms=5_000)