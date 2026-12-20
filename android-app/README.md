# SweatFitLog Android app

A real Android app (Capacitor). It opens your deployed SweatFitLog site inside the app and uses a
native **foreground location service**, so walks, runs and rides keep recording with the screen off.
The server stays on Render; your accounts and data are unchanged.

## Easiest: build the APK online (no Android Studio)
1. Put this project in a GitHub repository (the folder that contains `app.py`).
2. Repo > Settings > Secrets and variables > Actions > **Variables** > New variable:
   `APP_URL` = `https://your-app.onrender.com` (your real address, https, no trailing slash).
3. Repo > Actions > **Build Android APK** > Run workflow.
4. When it finishes, download the `SweatFitLog-apk` artifact, unzip, and send `app-debug.apk` to your phone.
   Allow "install unknown apps" for the app you open it from.

## Build on your computer instead
Needs Node 20, JDK 17 and the Android SDK (or Android Studio).
```
cd android-app
APP_URL=https://your-app.onrender.com node scripts/configure.js
npm install --legacy-peer-deps
npx cap add android
python3 scripts/patch_android.py      # needs: pip install pillow
npx cap sync android
cd android && ./gradlew assembleDebug  # APK: app/build/outputs/apk/debug/app-debug.apk
```

## First run on the phone
Start a walk/run/ride, allow location, and choose **Allow all the time** when asked (or later in
Settings > Apps > SweatFitLog > Permissions > Location). Allow notifications too: Android shows a
"SweatFitLog is recording your walk" notification while tracking, which is what keeps GPS alive.
On Xiaomi, Oppo, Vivo, Samsung and similar phones also set the app's battery use to **Unrestricted**.

## Play Store later
The debug APK is for your own phones. For the Play Store you need a signed release build (`.aab`)
with your own keystore and a Google Play developer account.
