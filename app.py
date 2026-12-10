import hmac
import os
from datetime import datetime, timezone

from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory
from pymongo import MongoClient

load_dotenv()

# ---- Config (set these as environment variables; see .env.example) ----
MONGODB_URI = os.environ["MONGODB_URI"]
DB_NAME = os.environ.get("DB_NAME", "fitness_tracker")
TRACKER_KEY = os.environ["TRACKER_KEY"]  # your private access key

app = Flask(__name__, static_folder="static", static_url_path="/static")
client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)
progress = client[DB_NAME]["progress"]  # one document per week: {_id: week, done: {"d-i": true}}

MAX_WEEK, MAX_DAY, MAX_IDX = 52, 6, 19


def authorized():
    sent = request.headers.get("X-API-Key", "")
    return hmac.compare_digest(sent.encode(), TRACKER_KEY.encode())


def valid(week, day=0, idx=0):
    return 1 <= week <= MAX_WEEK and 0 <= day <= MAX_DAY and 0 <= idx <= MAX_IDX


@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/sw.js")
def service_worker():
    # Served from the site root so the service worker controls the whole app
    resp = send_from_directory("static", "sw.js", mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/.well-known/assetlinks.json")
def assetlinks():
    """Lets the Android APK open this site full-screen (no browser address bar)."""
    pkg = os.environ.get("ANDROID_PACKAGE", "")
    fps = [f.strip() for f in os.environ.get("ANDROID_SHA256", "").split(",") if f.strip()]
    if not pkg or not fps:
        return {"error": "not configured"}, 404
    return jsonify([{
        "relation": ["delegate_permission/common.handle_all_urls"],
        "target": {"namespace": "android_app", "package_name": pkg, "sha256_cert_fingerprints": fps},
    }])


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/progress")
def get_progress():
    if not authorized():
        return {"error": "unauthorized"}, 401
    out = {}
    for doc in progress.find({}):
        out[str(doc["_id"])] = sorted(doc.get("done", {}).keys())
    return jsonify(out)


@app.put("/api/progress/<int:week>/<int:day>/<int:idx>")
def set_progress(week, day, idx):
    if not authorized():
        return {"error": "unauthorized"}, 401
    if not valid(week, day, idx):
        return {"error": "bad range"}, 400
    done = bool((request.get_json(silent=True) or {}).get("done"))
    field = f"done.{day}-{idx}"
    now = datetime.now(timezone.utc)
    if done:
        progress.update_one({"_id": week}, {"$set": {field: True, "updated": now}}, upsert=True)
    else:
        progress.update_one({"_id": week}, {"$unset": {field: ""}, "$set": {"updated": now}}, upsert=True)
    return {"ok": True}


@app.delete("/api/progress/<int:week>")
def clear_week(week):
    if not authorized():
        return {"error": "unauthorized"}, 401
    if not valid(week):
        return {"error": "bad range"}, 400
    progress.delete_one({"_id": week})
    return {"ok": True}


if __name__ == "__main__":
    app.run(debug=True, port=5000)
