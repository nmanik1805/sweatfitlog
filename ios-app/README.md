# SweatFitLog iPhone app

A real iPhone app (Capacitor), built the same way as the Android app. It opens your deployed
SweatFitLog site inside the app and uses native **background location**, so walks, runs and rides
keep recording with the screen off. The server stays on Render; accounts and data are unchanged.

## What you need (Apple's rules, not ours)
* Apple only lets iPhone apps be built on a **Mac**. The workflow below borrows one from GitHub, so
  you do not need to own one. (On a *private* repo, macOS build minutes count 10x against GitHub's
  free monthly allowance, so one build of ~10-15 min uses ~100-150 of the free minutes. Public repos are free.)
* Every iPhone app must be **signed** by an Apple ID before it will run:
  * **Free Apple ID:** works for your own phone, but the app expires after **7 days** and must be
    re-installed (max 3 apps). Fine for testing.
  * **Apple Developer Program (US$99/year):** apps last a year, you can use **TestFlight** to share
    with others, and you can publish on the App Store.

## 1. Build the IPA online
1. Put this project in a GitHub repository (the folder that contains `app.py`).
2. Repo > Settings > Secrets and variables > Actions > **Variables**: `APP_URL` =
   `https://your-app.onrender.com` (the same one the Android build uses).
3. Repo > Actions > **Build iPhone app (IPA)** > Run workflow.
4. When it finishes, download the `SweatFitLog-ios` artifact and unzip it: you get `SweatFitLog.ipa`.
   This IPA is intentionally **unsigned**; the next step signs it with your Apple ID.

## 2. Install it on your iPhone (free Apple ID, from Windows or Mac)
1. Install **Sideloadly** (sideloadly.io). On Windows also install iTunes and iCloud from
   apple.com (not the Microsoft Store versions). Alternative: **AltStore**.
2. Connect the iPhone by cable and tap *Trust*.
3. Drag `SweatFitLog.ipa` into Sideloadly, enter your Apple ID, press **Start**.
4. On the iPhone: Settings > General > **VPN & Device Management** > your Apple ID > **Trust**.
   On iOS 16 and later also turn on Settings > Privacy & Security > **Developer Mode** (phone restarts).
5. Open SweatFitLog. Re-do steps 3 to 4 every 7 days with a free Apple ID.

## First run on the phone
Start a walk/run/ride and allow location. When iOS offers *Allow While Using App*, choose it, then
later iOS may ask to change to **Always**: choose **Keep Only While Using / Change to Always Allow**
(Always gives the most reliable recording with the screen off). iPhone shows a blue bar or pill
while the app is recording in the background; that is normal and is what keeps GPS alive.
Also leave **Settings > General > Background App Refresh** on.

## Build on your own Mac instead
Needs Xcode 15+, Node 20, CocoaPods and `pip install pillow`.
```
cd ios-app
APP_URL=https://your-app.onrender.com node scripts/configure.js
npm install --legacy-peer-deps
npx cap add ios
python3 scripts/patch_ios.py
npx cap sync ios
npx cap open ios        # Xcode: pick your Team under Signing & Capabilities, then Run on your iPhone
```

## TestFlight / App Store later
You need the paid Apple Developer account, a signed release build and an App Store listing
(privacy policy URL, screenshots). Account deletion already exists in the app (Apple requires it).
Apple can reject apps that are only a website in a frame (guideline 4.2); the native background
GPS and image sharing help, but it is not guaranteed. When you have the account, ask for the
signed TestFlight workflow to be added.
