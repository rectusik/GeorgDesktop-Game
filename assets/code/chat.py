"""Чат мультиплеера в стиле Дискорда: слева каналы («Все» + каждый друг), справа переписка.

Аватарка друга — его текущий скин Георга. Общий чат — канал «Все» с иконкой земли.
Сетевая часть (пакеты chat, история, непрочитанные) живёт в MultiplayerManager; здесь только окно.
"""

from __future__ import annotations

import themes

import html
import time
from typing import TYPE_CHECKING

from PyQt6.QtCore import QPoint, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from pet import get_cached_sprite

if TYPE_CHECKING:
    from multiplayer import MultiplayerManager

AVATAR = 32
ALL = "all"

STYLE = """
QWidget#ChatRoot { background: #313338; border: 1px solid #1E1F22; border-radius: 6px; }
QWidget#ChatHeader { background: #1E1F22; border-top-left-radius: 6px; border-top-right-radius: 6px; }
QLabel { color: #DBDEE1; }
QListWidget { background: #2B2D31; color: #DBDEE1; border: none; outline: none; font-size: 10pt; }
QListWidget::item { padding: 4px 6px; border-radius: 4px; }
QListWidget::item:hover { background: #35373C; }
QListWidget::item:selected { background: #404249; color: #FFFFFF; }
QTextBrowser { background: #313338; color: #DBDEE1; border: none; font-size: 10pt; }
QLineEdit { background: #383A40; color: #DBDEE1; border: none; border-radius: 6px; padding: 8px; }
QPushButton { background: #5865F2; color: #FFFFFF; border: none; border-radius: 6px; padding: 7px 14px; }
QPushButton:hover { background: #4752C4; }
QPushButton#CloseBtn { background: transparent; color: #B5BAC1; font-size: 12pt; padding: 2px 10px; }
QPushButton#CloseBtn:hover { background: #E81123; color: #FFFFFF; }
"""


def _globe_icon() -> QIcon:
    pix = QPixmap(AVATAR, AVATAR)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#5865F2"))
    p.drawEllipse(0, 0, AVATAR, AVATAR)
    font = QFont()
    font.setPixelSize(20)
    p.setFont(font)
    p.setPen(QColor("#FFFFFF"))
    p.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, "🌍")
    p.end()
    return QIcon(pix)


class ChatWindow(QWidget):
    def __init__(self, manager: "MultiplayerManager") -> None:
        super().__init__()
        self.manager = manager
        self.current_channel = ALL
        self._drag: QPoint | None = None
        self._globe = _globe_icon()

        self.setObjectName("ChatRoot")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        themes.sset(self, STYLE)
        self.resize(680, 440)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Шапка с крестиком (окно без рамки: перетаскивается за шапку)
        self.header = QWidget()
        self.header.setObjectName("ChatHeader")
        hl = QHBoxLayout(self.header)
        hl.setContentsMargins(12, 4, 4, 4)
        self.title = QLabel("💬 Чат")
        themes.sset(self.title, "font-weight: bold; color: #FFFFFF;")
        hl.addWidget(self.title)
        hl.addStretch(1)
        self.btn_close = QPushButton("✖")
        self.btn_close.setObjectName("CloseBtn")
        self.btn_close.setToolTip("Закрыть чат")
        self.btn_close.clicked.connect(self.close)
        hl.addWidget(self.btn_close)
        root.addWidget(self.header)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        self.channels = QListWidget()
        self.channels.setIconSize(QSize(AVATAR, AVATAR))
        self.channels.setFixedWidth(190)
        self.channels.currentItemChanged.connect(self._on_channel_changed)
        body.addWidget(self.channels)

        right = QVBoxLayout()
        right.setContentsMargins(10, 8, 10, 10)
        self.channel_title = QLabel("")
        themes.sset(self.channel_title, "font-weight: bold; font-size: 11pt; color: #FFFFFF;")
        right.addWidget(self.channel_title)
        self.view = QTextBrowser()
        right.addWidget(self.view, 1)
        row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setMaxLength(300)
        self.input.returnPressed.connect(self._send)
        self.btn_send = QPushButton("Отправить")
        self.btn_send.clicked.connect(self._send)
        row.addWidget(self.input, 1)
        row.addWidget(self.btn_send)
        right.addLayout(row)
        body.addLayout(right, 1)
        root.addLayout(body, 1)

    # --- Показ ---

    def present(self) -> None:
        self.refresh_channels()
        if not self.isVisible():
            from ui import available_geometry_for

            geo = available_geometry_for(None)
            self.move(geo.center().x() - self.width() // 2, geo.center().y() - self.height() // 2)
        self.show()
        self.raise_()
        self.activateWindow()
        self.input.setFocus()

    def _avatar_for(self, pid: str) -> QIcon:
        pet = self.manager.pet
        skin = self.manager.peer_skin(pid)
        pix = get_cached_sprite(pet.skins_dir, skin, "georg_idle1.png", AVATAR, pet.dpr)
        return QIcon(pix)

    def _unread(self, channel: str) -> int:
        return int(self.manager.chat_unread.get(channel, 0))

    def refresh_channels(self) -> None:
        """Пересобирает список каналов: «Все» + друзья, которые сейчас в лобби."""
        wanted = [(ALL, "Все", self._globe)]
        for pid, name in self.manager.friend_pids():
            wanted.append((pid, name, self._avatar_for(pid)))
        # Канал с активной перепиской не пропадает, если друг вышел (история остаётся)
        known = {ch for ch, _, _ in wanted}
        if self.current_channel not in known:
            self.current_channel = ALL

        self.channels.blockSignals(True)
        self.channels.clear()
        select_row = 0
        for row, (ch, name, icon) in enumerate(wanted):
            n = self._unread(ch)
            item = QListWidgetItem(icon, f"{name}  ({n})" if n else name)
            item.setData(Qt.ItemDataRole.UserRole, ch)
            if n:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            self.channels.addItem(item)
            if ch == self.current_channel:
                select_row = row
        self.channels.setCurrentRow(select_row)
        self.channels.blockSignals(False)
        self._render()

    def _on_channel_changed(self, item: QListWidgetItem | None, _prev=None) -> None:
        if item is None:
            return
        self.current_channel = str(item.data(Qt.ItemDataRole.UserRole))
        self.manager.chat_unread[self.current_channel] = 0
        self._update_badges()
        self._render()
        self.input.setFocus()

    def _update_badges(self) -> None:
        """Обновляет подписи «Имя (N)» без пересборки списка (безопасно внутри сигнала выбора)."""
        names = {ALL: "Все", **dict(self.manager.friend_pids())}
        for i in range(self.channels.count()):
            item = self.channels.item(i)
            ch = str(item.data(Qt.ItemDataRole.UserRole))
            n = self._unread(ch)
            item.setText(f"{names.get(ch, 'друг')}  ({n})" if n else names.get(ch, "друг"))
            font = item.font()
            font.setBold(bool(n))
            item.setFont(font)

    # --- Переписка ---

    def _channel_name(self) -> str:
        if self.current_channel == ALL:
            return "🌍 Все"
        for pid, name in self.manager.friend_pids():
            if pid == self.current_channel:
                return f"@ {name}"
        return "@ друг"

    def _render(self) -> None:
        self.channel_title.setText(self._channel_name())
        self.input.setPlaceholderText(f"Написать в «{self._channel_name()}»")
        parts = []
        for ts, name, text, mine in self.manager.chat_history.get(self.current_channel, []):
            stamp = time.strftime("%H:%M", time.localtime(ts))
            color = "#F2C94C" if mine else "#7289DA"
            parts.append(
                f'<p style="margin:4px 0;"><span style="color:{color};font-weight:bold;">'
                f"{html.escape(name)}</span> "
                f'<span style="color:#80848E;font-size:8pt;">{stamp}</span><br>'
                f'<span style="color:#DBDEE1;">{html.escape(text)}</span></p>'
            )
        self.view.setHtml("".join(parts) or '<p style="color:#80848E;">Здесь пока пусто.</p>')
        bar = self.view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def on_message(self, channel: str, mine: bool) -> None:
        """Пришло/отправлено сообщение, пока окно открыто."""
        if channel == self.current_channel:
            self.manager.chat_unread[channel] = 0
            self._render()
        else:
            self.refresh_channels()

    def _send(self) -> None:
        text = self.input.text().strip()
        if not text:
            return
        self.input.clear()
        self.manager.send_chat(self.current_channel, text)

    # --- Перетаскивание за шапку ---

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() <= self.header.height():
            self._drag = event.globalPosition().toPoint() - self.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag is not None:
            self.move(event.globalPosition().toPoint() - self._drag)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag = None
        super().mouseReleaseEvent(event)
