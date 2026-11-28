"""Патчноуты: окно «Что нового», которое показывается ОДИН раз после обновления Георга.

Как добавить патчноут для новой версии (например 2.2):
  1. Допиши запись в PATCH_NOTES ниже (ключ — номер версии, как в APP_VERSION).
  2. Если нужна картинка — положи её в assets/patchnotes/ и укажи имя файла в "image".
  3. Подними APP_VERSION в GeorgDesktop.py и выпусти релиз.
У версии без записи (или с None) окно не показывается — у 2.1 патчноута нет.
Окно появляется только если версия изменилась с прошлого запуска (не при первой установке).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from updater import same_version

if TYPE_CHECKING:
    from GeorgDesktop import GeorgAppController

SEEN_KEY = "LastSeenVersion"  # в save.json: версия, с которой Георг запускался в прошлый раз

# ключ — версия; значение — {"title": ..., "text": ..., "image": "файл.png" (необязательно)} или None
PATCH_NOTES: dict[str, dict[str, str] | None] = {
    "2.1": None,  # у 2.1 патчноута нет
    # Пример на будущее:
    # "2.2": {
    #     "title": "Что нового в 2.2",
    #     "text": "• Новый скин\n• Исправлена охота на Георга",
    #     "image": "2.2.png",  # лежит в assets/patchnotes/2.2.png
    # },
}


def find_note(version: str) -> dict[str, str] | None:
    for key, note in PATCH_NOTES.items():
        if same_version(key, version):
            return note
    return None


class PatchNotesWindow(QWidget):
    MAX_IMG_W = 460

    def __init__(self, version: str, note: dict[str, str], assets_dir: Path) -> None:
        super().__init__()
        self.setObjectName("PatchNotes")
        self.setWindowTitle(f"Георг {version}: что нового")
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint)
        self.setStyleSheet(
            "QWidget#PatchNotes { background: #FFFFD8; } QLabel { color: #1E1E1E; } "
            "QPushButton { background: #FFFDF0; color: #1E1E1E; border: 1px solid #999; "
            "border-radius: 4px; padding: 6px 16px; } QPushButton:hover { background: #F3E7A3; }"
        )
        lay = QVBoxLayout(self)
        title = QLabel(f"📰 {note.get('title') or f'Что нового в {version}'}")
        title.setStyleSheet("font-weight: bold; font-size: 14pt;")
        title.setWordWrap(True)
        lay.addWidget(title)

        body = QWidget()
        body_lay = QVBoxLayout(body)
        image_name = note.get("image", "")
        if image_name:
            pix = QPixmap(str(assets_dir / "patchnotes" / image_name))
            if not pix.isNull():
                if pix.width() > self.MAX_IMG_W:
                    pix = pix.scaledToWidth(self.MAX_IMG_W, Qt.TransformationMode.SmoothTransformation)
                img = QLabel()
                img.setPixmap(pix)
                img.setAlignment(Qt.AlignmentFlag.AlignCenter)
                body_lay.addWidget(img)
        text = QLabel(note.get("text", ""))
        text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        text.setStyleSheet("font-size: 10pt;")
        body_lay.addWidget(text)
        body_lay.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(body)
        lay.addWidget(scroll, 1)

        ok = QPushButton("Понятно!")
        ok.clicked.connect(self.close)
        lay.addWidget(ok)
        self.resize(500, 460)


def maybe_show_patch_notes(controller: "GeorgAppController", version: str, assets_dir: Path) -> None:
    """Зовётся при запуске: показывает патчноут, если Георг обновился с прошлого запуска."""
    save = controller.save_data
    last = save.get(SEEN_KEY)
    save[SEEN_KEY] = version
    controller.save_state()
    if last is None or same_version(str(last), version):
        return  # первая установка или версия не менялась
    note = find_note(version)
    if not note:
        return
    win = PatchNotesWindow(version, note, assets_dir)
    controller._patch_window = win  # держим ссылку, чтобы окно не собралось сборщиком
    win.show()
    win.raise_()
