"""Run once after `npx cap add android`: permissions, app name and launcher icon."""
import glob, os, re, shutil, sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
AND = os.path.join(ROOT, "android", "app", "src", "main")
manifest = os.path.join(AND, "AndroidManifest.xml")
if not os.path.exists(manifest):
    sys.exit("android/ not found. Run `npx cap add android` first.")

PERMS = [
    "android.permission.INTERNET",
    "android.permission.ACCESS_COARSE_LOCATION",
    "android.permission.ACCESS_FINE_LOCATION",
    "android.permission.ACCESS_BACKGROUND_LOCATION",
    "android.permission.FOREGROUND_SERVICE",
    "android.permission.FOREGROUND_SERVICE_LOCATION",
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.WAKE_LOCK",
]
x = open(manifest, encoding="utf-8").read()
add = ""
for p in PERMS:
    if p not in x:
        add += f'    <uses-permission android:name="{p}" />\n'
if "android.hardware.location.gps" not in x:
    add += '    <uses-feature android:name="android.hardware.location.gps" android:required="false" />\n'
x = x.replace("</manifest>", add + "</manifest>")
open(manifest, "w", encoding="utf-8").write(x)

# launcher icon from the web app's icon-512.png (square legacy icons; adaptive XML removed so they are used)
try:
    from PIL import Image
    src = Image.open(os.path.join(ROOT, "..", "static", "icon-512.png")).convert("RGBA")
    sizes = {"mdpi": 48, "hdpi": 72, "xhdpi": 96, "xxhdpi": 144, "xxxhdpi": 192}
    for d, px in sizes.items():
        folder = os.path.join(AND, "res", f"mipmap-{d}")
        os.makedirs(folder, exist_ok=True)
        img = src.resize((px, px), Image.LANCZOS)
        for name in ("ic_launcher.png", "ic_launcher_round.png", "ic_launcher_foreground.png"):
            img.save(os.path.join(folder, name))
    shutil.rmtree(os.path.join(AND, "res", "mipmap-anydpi-v26"), ignore_errors=True)
except Exception as e:  # the app still builds with the default icon
    print("Icon step skipped:", e)

print("Android project patched.")
