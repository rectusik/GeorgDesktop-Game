"""Делает иконку GeorgDesktop.ico (для exe и окон) из спрайта Георга. Запускается из build_release.bat.

Берёт assets/texture/skins/skin_classic/georg_idle1.png (или любой georg_idle1.png в assets/texture/skins),
вписывает в квадрат и сохраняет assets/texture/georg.ico с размерами 16-256 px.
Нужен Pillow: pip install pillow
"""
from pathlib import Path
import sys

from PIL import Image

ROOT = Path(__file__).resolve().parent
SKINS = ROOT / "assets" / "texture" / "skins"
OUT = ROOT / "assets" / "texture" / "georg.ico"


def find_source() -> Path | None:
    preferred = SKINS / "skin_classic" / "georg_idle1.png"
    if preferred.is_file():
        return preferred
    for path in sorted(SKINS.glob("*/georg_idle1.png")):
        return path
    return None


def main() -> int:
    src = find_source()
    if src is None:
        print("Не найден georg_idle1.png в assets/texture/skins — иконку не сделал.")
        return 1
    img = Image.open(src).convert("RGBA")
    bbox = img.getbbox()  # обрезаем пустые поля вокруг Георга
    if bbox:
        img = img.crop(bbox)
    side = max(img.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(img, ((side - img.width) // 2, (side - img.height) // 2), img)
    canvas = canvas.resize((256, 256), Image.LANCZOS)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(OUT, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print(f"Иконка готова: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
