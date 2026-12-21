"""Run once after `npx cap add ios`: location permissions, background mode and the app icon."""
import os, plistlib, sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
APP = os.path.join(ROOT, "ios", "App", "App")
plist_path = os.path.join(APP, "Info.plist")
if not os.path.exists(plist_path):
    sys.exit("ios/ not found. Run `npx cap add ios` first.")

with open(plist_path, "rb") as f:
    info = plistlib.load(f)

WHEN_IN_USE = "SweatFitLog uses your location to record the route, distance and pace of your walks, runs and rides."
ALWAYS = "SweatFitLog keeps recording your route while the screen is off or you switch apps during a walk, run or ride."
info["NSLocationWhenInUseUsageDescription"] = WHEN_IN_USE
info["NSLocationAlwaysAndWhenInUseUsageDescription"] = ALWAYS
info["NSLocationAlwaysUsageDescription"] = ALWAYS
modes = list(info.get("UIBackgroundModes", []))
if "location" not in modes:
    modes.append("location")
info["UIBackgroundModes"] = modes
info["ITSAppUsesNonExemptEncryption"] = False     # the app only uses standard HTTPS
info["CFBundleDisplayName"] = "SweatFitLog"

with open(plist_path, "wb") as f:
    plistlib.dump(info, f)

# App icon: iOS wants one 1024x1024 PNG with no transparency (made from the web app's icon-512.png)
try:
    from PIL import Image
    src = Image.open(os.path.join(ROOT, "..", "static", "icon-512.png")).convert("RGBA")
    flat = Image.new("RGB", src.size, (31, 111, 235))      # app blue behind any transparent corners
    flat.paste(src, mask=src.split()[3])
    icon = flat.resize((1024, 1024), Image.LANCZOS)
    iconset = os.path.join(APP, "Assets.xcassets", "AppIcon.appiconset")
    os.makedirs(iconset, exist_ok=True)
    icon.save(os.path.join(iconset, "AppIcon-512@2x.png"))
    print("App icon written.")
except Exception as e:                                       # the app still builds with the default icon
    print("Icon step skipped:", e)

print("iOS project patched.")
