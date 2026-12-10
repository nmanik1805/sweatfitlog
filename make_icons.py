"""Generates the app icons (static/icon-192.png and static/icon-512.png). Requires: pip install pillow"""
from PIL import Image, ImageDraw

def make(size):
    img = Image.new("RGB", (size, size), "#1f6feb")
    d = ImageDraw.Draw(img)
    s = size / 512
    # dumbbell, kept inside the central safe zone so it works as a maskable icon
    d.rounded_rectangle([150*s, 243*s, 362*s, 269*s], radius=8*s, fill="white")           # bar
    for x in (118, 366):                                                                    # inner plates
        d.rounded_rectangle([x*s, 190*s, (x+28)*s, 322*s], radius=8*s, fill="white")
    for x in (90, 394):                                                                     # outer plates
        d.rounded_rectangle([x*s, 215*s, (x+28)*s, 297*s], radius=8*s, fill="white")
    return img

for n in (192, 512):
    make(n).save(f"static/icon-{n}.png")
print("icons written")
