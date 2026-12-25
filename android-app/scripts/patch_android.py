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
    "android.permission.ACTIVITY_RECOGNITION",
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

# ---- launcher icon + splash screen, built from the images in ../branding (made by make_icons.py)
try:
    from PIL import Image
    BRAND = os.path.join(ROOT, "..", "branding")
    NAVY = (1, 9, 26)
    res = os.path.join(AND, "res")
    art = Image.open(os.path.join(BRAND, "app-icon-rounded-1024.png")).convert("RGBA")      # rounded badge, transparent corners
    circle = Image.open(os.path.join(BRAND, "logo-circle-512.png")).convert("RGBA")         # round logo (round icon + splash)

    def centred(canvas_size, img, fraction, bg=None):
        canvas = Image.new("RGBA", canvas_size, bg or (0, 0, 0, 0))
        d = round(min(canvas_size) * fraction)
        small = img.resize((d, d), Image.LANCZOS)
        canvas.paste(small, ((canvas_size[0] - d) // 2, (canvas_size[1] - d) // 2), small)
        return canvas

    # adaptive icon (Android 8+): navy background + logo kept inside the safe zone so any launcher shape shows it whole
    scale = {"mdpi": 1, "hdpi": 1.5, "xhdpi": 2, "xxhdpi": 3, "xxxhdpi": 4}
    for d, k in scale.items():
        folder = os.path.join(res, f"mipmap-{d}")
        os.makedirs(folder, exist_ok=True)
        fg = round(108 * k)
        centred((fg, fg), art, 0.64).save(os.path.join(folder, "sfl_icon_fg.png"))
        legacy = round(48 * k)
        art.resize((legacy, legacy), Image.LANCZOS).save(os.path.join(folder, "ic_launcher.png"))             # old Android versions
        circle.resize((legacy, legacy), Image.LANCZOS).save(os.path.join(folder, "ic_launcher_round.png"))
    os.makedirs(os.path.join(res, "mipmap-anydpi-v26"), exist_ok=True)
    adaptive = ('<?xml version="1.0" encoding="utf-8"?>\n'
                '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
                '    <background android:drawable="@color/sfl_icon_bg"/>\n'
                '    <foreground android:drawable="@mipmap/sfl_icon_fg"/>\n'
                '</adaptive-icon>\n')
    for name in ("ic_launcher.xml", "ic_launcher_round.xml"):
        open(os.path.join(res, "mipmap-anydpi-v26", name), "w", encoding="utf-8").write(adaptive)
    os.makedirs(os.path.join(res, "values"), exist_ok=True)
    open(os.path.join(res, "values", "sfl_icon_colors.xml"), "w", encoding="utf-8").write(
        '<?xml version="1.0" encoding="utf-8"?>\n<resources>\n    <color name="sfl_icon_bg">#01091A</color>\n</resources>\n')

    # launch screen: dark background with the logo instead of the default Capacitor image
    found = glob.glob(os.path.join(res, "drawable*", "splash.png"))
    if not found:
        os.makedirs(os.path.join(res, "drawable"), exist_ok=True)
        found = [os.path.join(res, "drawable", "splash.png")]
        Image.new("RGB", (1080, 1920), NAVY).save(found[0])
    for path in found:
        try:
            w, h = Image.open(path).size
        except Exception:
            w, h = 1080, 1920
        splash = centred((w, h), circle, 0.42 if min(w, h) == w else 0.3, bg=NAVY + (255,))
        splash.convert("RGB").save(path)
    # Android 12+ draws its own splash from the app icon: give it the same dark background
    styles = os.path.join(res, "values", "styles.xml")
    if os.path.exists(styles):
        st = open(styles, encoding="utf-8").read()
        m = re.search(r'<style name="AppTheme\.NoActionBarLaunch"[^>]*parent="[^"]*SplashScreen[^"]*"[^>]*>', st)
        if m and "windowSplashScreenBackground" not in st:
            st = st.replace(m.group(0), m.group(0) + '\n        <item name="windowSplashScreenBackground">@color/sfl_icon_bg</item>')
            open(styles, "w", encoding="utf-8").write(st)
    print("Icons and splash written.")
except Exception as e:  # the app still builds with the default icon
    print("Icon step skipped:", e)

# ---- notification (status bar) icon: Android uses only the shape, so it must be white on a transparent background.
# A full colour launcher icon shows there as a white box.
try:
    from PIL import Image
    mark = Image.open(os.path.join(ROOT, "..", "branding", "notification-icon.png")).convert("RGBA")
    res = os.path.join(AND, "res")
    for d, px in {"mdpi": 24, "hdpi": 36, "xhdpi": 48, "xxhdpi": 72, "xxxhdpi": 96}.items():
        folder = os.path.join(res, f"drawable-{d}")
        os.makedirs(folder, exist_ok=True)
        mark.resize((px, px), Image.LANCZOS).save(os.path.join(folder, "ic_stat_sfl.png"))
    os.makedirs(os.path.join(res, "values"), exist_ok=True)
    open(os.path.join(res, "values", "sfl_notification.xml"), "w", encoding="utf-8").write(
        '<?xml version="1.0" encoding="utf-8"?>\n<resources>\n'
        '    <string name="capacitor_background_geolocation_notification_icon">drawable/ic_stat_sfl</string>\n'
        '    <string name="capacitor_background_geolocation_notification_color">#2E9E5B</string>\n'
        '</resources>\n')
    print("Notification icon written.")
except Exception as e:
    sys.exit("Notification icon step failed: %s" % e)

# ---- keep the login: Android only writes web-view cookies to disk on a timer, so a quickly closed app can lose them.
# Flush them whenever the app is paused or stopped.
try:
    found = glob.glob(os.path.join(AND, "java", "**", "MainActivity.java"), recursive=True)
    if found:
        path = found[0]
        src = open(path, encoding="utf-8").read()
        pkg = re.search(r"^\s*package\s+[\w.]+\s*;", src, re.M).group(0).strip()
        open(path, "w", encoding="utf-8").write(
            pkg + """

import android.webkit.CookieManager;
import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    @Override
    public void onCreate(android.os.Bundle state) {
        registerPlugin(StepSensorPlugin.class);
        registerPlugin(GallerySaverPlugin.class);
        super.onCreate(state);
    }

    @Override
    public void onPause() {
        super.onPause();
        CookieManager.getInstance().flush();   // write the login cookie to disk
    }

    @Override
    public void onStop() {
        super.onStop();
        CookieManager.getInstance().flush();
    }
}
""")
        java = """

import android.Manifest;
import android.content.Context;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import com.getcapacitor.JSObject;
import com.getcapacitor.PermissionState;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;
import com.getcapacitor.annotation.Permission;
import com.getcapacitor.annotation.PermissionCallback;

@CapacitorPlugin(name = "StepSensor", permissions = { @Permission(alias = "steps", strings = { Manifest.permission.ACTIVITY_RECOGNITION }) })
public class StepSensorPlugin extends Plugin implements SensorEventListener {
    private long count = -1;
    private boolean listening = false;

    @PluginMethod
    public void start(PluginCall call) {
        if (Build.VERSION.SDK_INT >= 29 && getPermissionState("steps") != PermissionState.GRANTED) {
            requestPermissionForAlias("steps", call, "afterPermission");
        } else {
            listen(call);
        }
    }

    @PermissionCallback
    private void afterPermission(PluginCall call) {
        if (getPermissionState("steps") == PermissionState.GRANTED) listen(call);
        else call.reject("Permission denied");
    }

    private void listen(PluginCall call) {
        SensorManager sm = (SensorManager) getContext().getSystemService(Context.SENSOR_SERVICE);
        Sensor s = sm.getDefaultSensor(Sensor.TYPE_STEP_COUNTER);
        if (s == null) { call.reject("No step sensor"); return; }
        if (!listening) listening = sm.registerListener(this, s, SensorManager.SENSOR_DELAY_UI);
        new Handler(Looper.getMainLooper()).postDelayed(call::resolve, 700);
    }

    @PluginMethod
    public void read(PluginCall call) {
        if (!listening) { listen(call); return; }
        if (count < 0) { call.reject("No reading yet"); return; }
        JSObject r = new JSObject();
        r.put("count", count);
        call.resolve(r);
    }

    @Override
    public void onSensorChanged(SensorEvent e) { count = (long) e.values[0]; }

    @Override
    public void onAccuracyChanged(Sensor s, int accuracy) { }
}
"""
        open(os.path.join(os.path.dirname(path), "StepSensorPlugin.java"), "w", encoding="utf-8").write(pkg + java)
        gallery = """

import android.content.ContentResolver;
import android.content.ContentValues;
import android.net.Uri;
import android.os.Build;
import android.provider.MediaStore;
import android.util.Base64;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;
import java.io.OutputStream;

@CapacitorPlugin(name = "GallerySaver")
public class GallerySaverPlugin extends Plugin {
    @PluginMethod
    public void save(PluginCall call) {
        if (Build.VERSION.SDK_INT < 29) { call.reject("Use the share sheet"); return; }
        ContentResolver cr = getContext().getContentResolver();
        Uri uri = null;
        try {
            ContentValues v = new ContentValues();
            v.put(MediaStore.Images.Media.DISPLAY_NAME, call.getString("name", "sweatfitlog.jpg"));
            v.put(MediaStore.Images.Media.MIME_TYPE, "image/jpeg");
            v.put(MediaStore.Images.Media.RELATIVE_PATH, "Pictures/SweatFitLog");
            uri = cr.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, v);
            try (OutputStream out = cr.openOutputStream(uri)) {
                out.write(Base64.decode(call.getString("data"), Base64.DEFAULT));
            }
            call.resolve();
        } catch (Exception e) {
            if (uri != null) cr.delete(uri, null, null);
            call.reject("Could not save the image");
        }
    }
}
"""
        open(os.path.join(os.path.dirname(path), "GallerySaverPlugin.java"), "w", encoding="utf-8").write(pkg + gallery)
        print("Login cookie flush added to MainActivity.")
    else:
        print("MainActivity.java not found: cookie flush skipped.")
except Exception as e:
    print("Cookie flush step skipped:", e)

# ---- keep the login cookie out of device backups
x = open(manifest, encoding="utf-8").read()
x = x.replace('android:allowBackup="true"', 'android:allowBackup="false"')
open(manifest, "w", encoding="utf-8").write(x)

# ---- version: Android only installs an APK "over" the old app if the package name and signing key are the same
# and the version number is not lower. Use a number that always grows (minutes since 1970) for every build.
try:
    import time
    gradle = os.path.join(ROOT, "android", "app", "build.gradle")
    g = open(gradle, encoding="utf-8").read()
    code = int(time.time() // 60)
    g = re.sub(r"versionCode\s+\d+", "versionCode %d" % code, g)
    g = re.sub(r'versionName\s+"[^"]*"', 'versionName "%s"' % time.strftime("1.%Y.%m.%d"), g)
    open(gradle, "w", encoding="utf-8").write(g)
    app_id = re.search(r'applicationId\s+"([^"]+)"', g)
    print("Package:", app_id.group(1) if app_id else "?", "| versionCode:", code)
except Exception as e:
    print("Version step skipped:", e)

print("Android project patched.")
