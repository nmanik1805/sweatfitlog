// Writes capacitor.config.json for your deployed server (iPhone app).
// Usage:  APP_URL=https://your-app.onrender.com node scripts/configure.js
const fs = require("fs");
const url = (process.env.APP_URL || process.argv[2] || "").trim().replace(/\/+$/, "");
if (!/^https:\/\/[^/\s]+$/.test(url)) {
  console.error("Set APP_URL to your HTTPS site, e.g. APP_URL=https://your-app.onrender.com");
  process.exit(1);
}
const host = new URL(url).host;
const config = {
  appId: process.env.APP_ID || "com.sweatfitlog.app",
  appName: "SweatFitLog",
  webDir: "www",
  server: { url, allowNavigation: [host] },
  // the web app looks for this word to switch on native GPS tracking
  ios: { appendUserAgent: "SweatFitLogApp", contentInset: "never", backgroundColor: "#12161c" },
  // CapacitorHttp keeps network calls working while the app is in the background
  plugins: { CapacitorHttp: { enabled: true } },
};
fs.writeFileSync("capacitor.config.json", JSON.stringify(config, null, 2) + "\n");
console.log("capacitor.config.json written for " + url);
