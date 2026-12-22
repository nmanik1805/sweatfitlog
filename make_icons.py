"""Builds every icon from the three source images in branding/source/.
Run after changing them:  pip install pillow numpy scipy  &&  python make_icons.py

  favicon-64     -> static/favicon-64.png, static/favicon.ico            (browser tab)
  website-icon   -> static/icon-192/512.png, icon-maskable-192/512.png,
                    static/apple-touch-icon.png, branding/logo-circle-512.png   (website / home-screen / splash)
  app-icon-1024  -> branding/app-icon-rounded-1024.png (Android) and
                    branding/app-icon-fullbleed-1024.png (iOS, no transparency)
"""
import os
import numpy as np
from PIL import Image
from scipy import ndimage as ndi

SRC = "branding/source"
NAVY = (1, 9, 26)          # the dark colour inside the logo (used behind it where a solid background is needed)


def load(name):
    return Image.open(os.path.join(SRC, name)).convert("RGB")


def background_mask(rgb, thr=232):
    """True for the white that surrounds the artwork (white connected to the image edge)."""
    a = np.asarray(rgb).astype(int)
    lab, _ = ndi.label(a.min(axis=2) > thr)
    edge = set(lab[0, :]) | set(lab[-1, :]) | set(lab[:, 0]) | set(lab[:, -1])
    edge.discard(0)
    return np.isin(lab, list(edge))


def cut_out(rgb, erode=2):
    """RGBA copy with the white surround made transparent (and a smooth edge, no white fringe)."""
    bg = background_mask(rgb)
    fg = ndi.binary_erosion(~bg, iterations=erode)
    alpha = np.clip(ndi.gaussian_filter(fg.astype(float), 0.7) * 255, 0, 255).astype(np.uint8)
    out = np.dstack([np.asarray(rgb), alpha])
    return Image.fromarray(out, "RGBA")


def fill_square(rgb, erode=3):
    """Opaque full-bleed square: the white corners are replaced with the nearest border colour."""
    bg = background_mask(rgb)
    keep = ndi.binary_erosion(~bg, iterations=erode)
    idx = ndi.distance_transform_edt(~keep, return_distances=False, return_indices=True)
    a = np.asarray(rgb)
    return Image.fromarray(a[idx[0], idx[1]], "RGB")


def on_navy(logo_rgba, size, scale):
    canvas = Image.new("RGB", (size, size), NAVY)
    d = round(size * scale)
    logo = logo_rgba.resize((d, d), Image.LANCZOS)
    canvas.paste(logo, ((size - d) // 2, (size - d) // 2), logo)
    return canvas


# ---- favicon (browser tab)
fav = cut_out(load("sweatfitlog-favicon-64.png"), erode=1)
fav.save("static/favicon-64.png")
fav.save("static/favicon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])

# ---- website icon: transparent circle for the browser/PWA, safe-zone version for maskable, opaque for iOS
circle = cut_out(load("sweatfitlog-website-icon-512.png"), erode=2)
circle.save("branding/logo-circle-512.png")
for n in (192, 512):
    circle.resize((n, n), Image.LANCZOS).save(f"static/icon-{n}.png")
    on_navy(circle, n, 0.74).save(f"static/icon-maskable-{n}.png")          # logo kept inside the 80% safe zone
on_navy(circle, 180, 0.88).save("static/apple-touch-icon.png")

# ---- app icon (Android launcher / iOS)
app = load("sweatfitlog-app-icon-1024.png")
cut_out(app, erode=2).save("branding/app-icon-rounded-1024.png")
fill_square(app).save("branding/app-icon-fullbleed-1024.png")
print("icons written")
