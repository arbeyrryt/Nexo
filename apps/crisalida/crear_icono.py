"""Genera icono.ico e icono.png (mariposa) para Crisálida."""
from PIL import Image, ImageDraw, ImageFilter

S = 1024
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

# Fondo: cuadrado redondeado con degradado violeta
grad = Image.new("RGBA", (S, S))
gd = ImageDraw.Draw(grad)
for y in range(S):
    t = y / S
    gd.line([(0, y), (S, y)], fill=(int(140 - 50 * t), int(100 - 45 * t), int(255 - 30 * t), 255))
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle([32, 32, S - 32, S - 32], radius=220, fill=255)
img.paste(grad, (0, 0), mask)

# Mariposa
wing = Image.new("RGBA", (S, S), (0, 0, 0, 0))
w = ImageDraw.Draw(wing)
white = (255, 255, 255, 255)
soft = (255, 255, 255, 215)
cx = S // 2
# alas superiores
w.ellipse([cx - 360, 230, cx - 20, 560], fill=white)
w.ellipse([cx + 20, 230, cx + 360, 560], fill=white)
# alas inferiores
w.ellipse([cx - 290, 500, cx - 30, 790], fill=soft)
w.ellipse([cx + 30, 500, cx + 290, 790], fill=soft)
wing = wing.filter(ImageFilter.GaussianBlur(1.5))
img.alpha_composite(wing)
d = ImageDraw.Draw(img)
# cuerpo
d.rounded_rectangle([cx - 26, 300, cx + 26, 760], radius=26, fill=(70, 45, 170, 255))
# antenas
d.line([(cx - 8, 310), (cx - 110, 190)], fill=(70, 45, 170, 255), width=18)
d.line([(cx + 8, 310), (cx + 110, 190)], fill=(70, 45, 170, 255), width=18)
d.ellipse([cx - 135, 165, cx - 85, 215], fill=(70, 45, 170, 255))
d.ellipse([cx + 85, 165, cx + 135, 215], fill=(70, 45, 170, 255))
# detalle en las alas
for x0 in (cx - 250, cx + 130):
    d.ellipse([x0, 330, x0 + 120, 450], fill=(150, 115, 255, 255))

img = img.resize((512, 512), Image.LANCZOS)
img.save("icono.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128),
                            (256, 256)])
img.save("icono.png")
print("icono creado")
