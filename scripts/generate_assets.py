"""Gera ícones e imagens técnicas a partir da marca VOXES em frontend/static/img/brand.

Fontes (PNG com transparência, recortadas das artes originais):
- voxes-mark.png: "V" azul (ícone do Router, favicon e instalador);
- voxes-active.png / voxes-inactive.png: "V" verde e vermelho (bandeja e aba: ativo/parado);
- logo-voxes-router.png: logotipo completo (tela de login).
"""

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
IMG = ROOT / "frontend" / "static" / "img"
BRAND = IMG / "brand"
ICON_SIZES = [(16, 16), (20, 20), (24, 24), (32, 32), (40, 40), (48, 48), (64, 64), (128, 128), (256, 256)]


def square(source: Path) -> Image.Image:
    image = Image.open(source).convert("RGBA")
    side = max(image.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.alpha_composite(image, ((side - image.width) // 2, (side - image.height) // 2))
    return canvas


def main() -> None:
    for source, icon, favicon in (
        ("voxes-mark.png", "router.ico", "favicon.png"),
        ("voxes-active.png", "tray-active.ico", "favicon-active.png"),
        ("voxes-inactive.png", "tray-inactive.ico", "favicon-inactive.png"),
    ):
        image = square(BRAND / source)
        image.save(IMG / icon, sizes=ICON_SIZES)
        image.resize((64, 64), Image.Resampling.LANCZOS).save(IMG / favicon)

    # Imagem lateral do assistente do Inno Setup (164x314, BMP sem transparência).
    splash = Image.new("RGB", (164, 314), "#0a1f44")
    mark = square(BRAND / "voxes-mark.png")
    mark.thumbnail((132, 132), Image.Resampling.LANCZOS)
    splash.paste(mark, ((164 - mark.width) // 2, 91), mark)
    splash.save(IMG / "splash.bmp", format="BMP")


if __name__ == "__main__":
    main()
