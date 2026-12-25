import csv
import gzip
import hmac
import io
import math
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone

from html import escape

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, send_from_directory, session, render_template_string
from pymongo import MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

# ---- Config (environment variables; see .env.example) ----
MONGODB_URI = os.environ["MONGODB_URI"]
DB_NAME = os.environ.get("DB_NAME", "fitness_tracker")
SECRET_KEY = os.environ["SECRET_KEY"]  # signs the login cookie; keep it private

_raw_maps_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
GOOGLE_MAPS_API_KEY = "" if _raw_maps_key.startswith("<PLACEHOLDER") else _raw_maps_key

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.secret_key = SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("INSECURE_COOKIES") != "1",  # set INSECURE_COOKIES=1 for http://localhost only
    PERMANENT_SESSION_LIFETIME=timedelta(days=90),
    MAX_CONTENT_LENGTH=1024 * 1024,
)

client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)
db = client[DB_NAME]
users = db["users"]
sessions = db["exercise_sessions"]  # timed exercises: start, end and duration
activity = db["activity"]  # one doc per user per calendar day with ticks: {_id: "<profile_id>:<date>", n: ticks}
user_progress = db["user_progress"]  # one doc per user per week: {_id: "<profile_id>:<week>", done: {"d-i": true}}
rate_limits = db["rate_limits"]  # short-lived attempt counters
posts = db["posts"]  # feed posts: a recorded activity or a daily summary, private or shareable by link
gps_activities = db["gps_activities"]  # GPS tracks: walking, running, cycling with route coordinates

GENDERS = {"male", "female", "other", "prefer_not"}
ACTIVITY = {"sedentary", "light", "moderate", "active"}
DIETS = {"non_veg", "eggetarian", "veg", "vegan"}
GOALS = {"lose_weight", "build_muscle", "stay_fit"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
PID_RE = re.compile(r"^SFL(\d{5}|[A-Z0-9]{6})$")  # new IDs: SFL + 5 digits. Older 6-character IDs still log in.
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # recovery codes: no 0/O/1/I to avoid mix-ups
MAX_FAILS, LOCK_MINUTES = 5, 15
ACCOUNT_CAP = 50  # attempts on one account from all networks, per window
MAX_WEEK, MAX_DAY, MAX_IDX = 520, 6, 19      # plan weeks are not limited to 12 (520 weeks = 10 years)
DUMMY_HASH = generate_password_hash("not-a-real-password")

_indexes_ready = False


def ensure_indexes():
    """Unique indexes are what really guarantee no duplicate profile ID / email / mobile."""
    global _indexes_ready
    if _indexes_ready:
        return
    users.create_index("profile_id", unique=True)
    users.create_index("email", unique=True)
    users.create_index("mobile", unique=True)
    user_progress.create_index("user")
    activity.create_index("user")
    sessions.create_index("user")
    gps_activities.create_index([("user", 1), ("start", -1)])
    posts.create_index([("user", 1), ("created", -1)])
    posts.create_index("token")
    rate_limits.create_index("expires", expireAfterSeconds=0)
    _indexes_ready = True


try:
    ensure_indexes()
except Exception as exc:  # Atlas not reachable yet; retried on first signup
    app.logger.warning("Could not create indexes at startup: %s", exc)


# ---------------- helpers ----------------
def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def norm_email(v):
    return str(v or "").strip().lower()


def norm_mobile(v):
    d = re.sub(r"[\s\-()]", "", str(v or ""))
    if d.startswith("+"):
        d = d[1:]
    if d.startswith("91") and len(d) == 12:
        d = d[2:]
    elif d.startswith("0") and len(d) == 11:
        d = d[1:]
    return d if re.fullmatch(r"[6-9]\d{9}", d) else None


def new_profile_id():
    return "SFL" + str(10000 + secrets.randbelow(90000))  # SFL10000 - SFL99999


def new_recovery_code():
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(12))
    return "-".join(raw[i:i + 4] for i in range(0, 12, 4))


def norm_recovery(code):
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())


def find_user(ident):
    """Look a user up by Profile ID, email or mobile number."""
    ident = str(ident or "").strip()
    if not ident:
        return None
    if PID_RE.match(ident.upper()):
        query = {"profile_id": ident.upper()}
    elif "@" in ident:
        query = {"email": norm_email(ident)}
    else:
        m = norm_mobile(ident)
        query = {"mobile": m} if m else None
    return users.find_one(query) if query else None


def client_ip():
    # Render sits behind Cloudflare, which sets this header itself. Elsewhere the header could be faked, so ignore it.
    if os.environ.get("RENDER"):
        return request.headers.get("CF-Connecting-IP") or request.remote_addr or "?"
    return request.remote_addr or "?"


def hit(key, seconds):
    """Count one attempt in the current time window. One atomic update, so parallel requests cannot slip past."""
    window = int(time.time() // seconds)
    args = ({"_id": f"{key}:{window}"},
            {"$inc": {"n": 1}, "$setOnInsert": {"expires": utcnow() + timedelta(seconds=seconds * 2)}})
    try:
        doc = rate_limits.find_one_and_update(*args, upsert=True, return_document=ReturnDocument.AFTER)
    except DuplicateKeyError:
        doc = rate_limits.find_one_and_update(*args, upsert=True, return_document=ReturnDocument.AFTER)
    return doc["n"]


def too_many():
    return {"error": "Too many requests. Please try again later."}, 429


def lock_message(user):
    """Call before checking a password or recovery code. The limit is per account AND per network,
    so a stranger's guesses do not lock the owner out. A higher account-wide cap covers many networks."""
    pid, secs = user["profile_id"], LOCK_MINUTES * 60
    if hit(f"try:{pid}:{client_ip()}", secs) > MAX_FAILS or hit(f"acct:{pid}", secs) > ACCOUNT_CAP:
        return f"Too many failed attempts. Try again in {LOCK_MINUTES} minutes."
    return None


def clear_failures(user):
    rate_limits.delete_many({"_id": {"$regex": "^" + re.escape(f"try:{user['profile_id']}:{client_ip()}:")}})


def password_error(pw):
    if not isinstance(pw, str) or not (8 <= len(pw) <= 128):
        return "Password must be 8-128 characters."
    if not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        return "Password must contain at least one letter and one number."
    return None


def to_num(v, lo, hi):
    try:
        if isinstance(v, bool) or v in (None, ""):
            return None
        x = round(float(v), 1)
    except (TypeError, ValueError):
        return None
    return x if lo <= x <= hi else None


def age_from(dob_str):
    try:
        d = date.fromisoformat(dob_str)
    except (TypeError, ValueError):
        return None
    t = date.today()
    return t.year - d.year - ((t.month, t.day) < (d.month, d.day))


def min_goal_weight(height_cm):
    """Lowest goal weight we accept: BMI 18.5 at the user's height."""
    return math.ceil(18.5 * (height_cm / 100) ** 2 * 10) / 10


def goal_too_low_msg(height_cm):
    return (f"That goal is below a healthy BMI range. For your height, choose at least "
            f"{min_goal_weight(height_cm)} kg, and talk to a doctor before aiming lower.")


def validate_profile(d):
    errs, out = {}, {}
    name = str(d.get("name") or "").strip()
    if not 2 <= len(name) <= 60:
        errs["name"] = "Enter your full name (2-60 characters)."
    out["name"] = name
    g = d.get("gender")
    if g not in GENDERS:
        errs["gender"] = "Select your gender."
    out["gender"] = g
    dob = str(d.get("dob") or "")
    age = age_from(dob)
    if age is None or not 18 <= age <= 100:
        errs["dob"] = "Enter a valid date of birth."
    out["dob"] = dob
    h = to_num(d.get("height_cm"), 100, 250)
    if h is None:
        errs["height_cm"] = "Height must be 100-250 cm."
    out["height_cm"] = h
    w = to_num(d.get("weight_kg"), 30, 300)
    if w is None:
        errs["weight_kg"] = "Weight must be 30-300 kg."
    out["weight_kg"] = w
    gw_raw = d.get("goal_weight_kg")
    gw = to_num(gw_raw, 30, 300)
    if gw_raw not in (None, "") and gw is None:
        errs["goal_weight_kg"] = "Goal weight must be 30-300 kg."
    out["goal_weight_kg"] = gw
    if gw is not None and h is not None and gw < min_goal_weight(h):
        errs["goal_weight_kg"] = goal_too_low_msg(h)
    for key, allowed, msg in (
        ("activity", ACTIVITY, "Select your activity level."),
        ("diet", DIETS, "Select your diet type."),
        ("goal", GOALS, "Select your goal."),
    ):
        if d.get(key) not in allowed:
            errs[key] = msg
        out[key] = d.get(key)
    notes = str(d.get("notes") or "").strip()
    if len(notes) > 300:
        errs["notes"] = "Keep notes under 300 characters."
    out["notes"] = notes
    return out, errs


def public(u):
    h, w = u["height_cm"], u["weight_kg"]
    return {
        "profile_id": u["profile_id"],
        "name": u["name"],
        "email": u["email"],
        "mobile": u["mobile"],
        "gender": u["gender"],
        "dob": u["dob"],
        "age": age_from(u["dob"]),
        "height_cm": h,
        "weight_kg": w,
        "goal_weight_kg": u.get("goal_weight_kg"),
        "activity": u["activity"],
        "diet": u["diet"],
        "goal": u["goal"],
        "notes": u.get("notes", ""),
        "bmi": round(w / ((h / 100) ** 2), 1),
        "weight_log": u.get("weight_log", [])[-200:],
        "member_since": u["created"].date().isoformat(),
        "weekly_goal": u.get("weekly_goal", 4),
        "onboarded": u.get("onboarded", True),   # accounts made before onboarding existed skip it
        "measurements": u.get("measurements", [])[-100:],
    }


def merge_weight(log, iso_date, kg):
    """Add or replace the entry for a date, keep the log sorted by date."""
    log = [e for e in log if e["date"] != iso_date]
    log.append({"date": iso_date, "kg": kg})
    log.sort(key=lambda e: e["date"])
    return log[-500:]


def json_body():
    data = request.get_json(silent=True)  # needs Content-Type: application/json (also blocks cross-site form posts)
    return data if isinstance(data, dict) else None


def current_user():
    pid = session.get("pid")
    if not pid:
        return None
    u = users.find_one({"profile_id": pid})
    if not u or session.get("sv", 0) != u.get("sv", 0):
        session.clear()
        return None
    return u


def login_session(u):
    session.clear()
    session["pid"] = u["profile_id"]
    session["sv"] = u.get("sv", 0)
    session.permanent = True


def unauthorized():
    return {"error": "unauthorized"}, 401


# Scripts, styles and the map library come only from this site; the browser may contact only the two map services.
# 'unsafe-inline' is needed because the app's own script and styles are inside index.html.
CSP = "; ".join([
    "default-src 'self'", "script-src 'self' 'unsafe-inline'", "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob: https://tiles.openfreemap.org", "font-src 'self' data:",
    "connect-src 'self' https://tiles.openfreemap.org https://nominatim.openstreetmap.org",
    "worker-src 'self' blob:", "object-src 'none'", "base-uri 'self'", "form-action 'self'", "frame-ancestors 'none'"])


COMPRESSIBLE = {"text/html", "text/css", "text/csv", "text/javascript", "application/javascript",
                "application/json", "application/manifest+json", "image/svg+xml"}
_gzip_cache = {}  # static files are compressed once, then reused


@app.after_request
def compress(resp):
    """Send text files gzipped (much smaller downloads) and let the phone keep files that rarely change."""
    path = request.path
    if resp.status_code in (200, 304) and path.startswith(("/static/vendor/", "/static/exercises/")):
        resp.headers["Cache-Control"] = "public, max-age=604800"
    if resp.status_code != 200 or resp.mimetype not in COMPRESSIBLE or "Content-Encoding" in resp.headers:
        return resp
    resp.vary.add("Accept-Encoding")
    if request.method != "GET" or not request.accept_encodings["gzip"]:
        return resp
    etag = resp.get_etag()[0]
    key = (path, etag) if etag and not path.startswith("/api/") else None
    packed = _gzip_cache.get(key) if key else None
    if packed is None:
        resp.direct_passthrough = False
        data = resp.get_data()
        if len(data) < 1024:
            return resp
        packed = gzip.compress(data, 6)
        if key and len(_gzip_cache) < 50:
            _gzip_cache[key] = packed
    else:
        resp.close()
        resp.direct_passthrough = False
    resp.set_data(packed)
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers.pop("Accept-Ranges", None)
    if etag:
        resp.set_etag(etag, weak=True)
    return resp


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(self), camera=(), microphone=()")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Content-Security-Policy", CSP)
    if request.is_secure or os.environ.get("RENDER"):
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return resp


# ---------------- pages ----------------
@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/favicon.ico")
def favicon():
    return send_from_directory("static", "favicon.ico", mimetype="image/x-icon", max_age=86400)


@app.get("/sw.js")
def service_worker():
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


# ---------------- accounts ----------------
@app.get("/api/check")
def check_available():
    """Live 'is this email / mobile already registered?' check for the sign-up form."""
    if hit(f"check:{client_ip()}", 600) > 40:
        return too_many()
    field, value = request.args.get("field", ""), request.args.get("value", "")
    if field == "email":
        v = norm_email(value)
        if not EMAIL_RE.match(v) or len(v) > 254:
            return {"valid": False, "available": False, "message": "Enter a valid email address."}
        taken = users.find_one({"email": v}, {"_id": 1}) is not None
        label = "email"
    elif field == "mobile":
        v = norm_mobile(value)
        if not v:
            return {"valid": False, "available": False, "message": "Enter a valid 10-digit mobile number."}
        taken = users.find_one({"mobile": v}, {"_id": 1}) is not None
        label = "mobile number"
    else:
        return {"error": "bad field"}, 400
    if taken:
        return {"valid": True, "available": False, "message": f"This {label} is already registered."}
    return {"valid": True, "available": True, "message": f"This {label} is available."}


def find_taken(email, mobile):
    taken = {}
    if users.find_one({"email": email}, {"_id": 1}):
        taken["email"] = "This email is already registered."
    if users.find_one({"mobile": mobile}, {"_id": 1}):
        taken["mobile"] = "This mobile number is already registered."
    return taken


@app.post("/api/signup")
def signup():
    if hit(f"signup:{client_ip()}", 3600) > 20:
        return too_many()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    clean, errors = validate_profile(data)
    email = norm_email(data.get("email"))
    if not EMAIL_RE.match(email) or len(email) > 254:
        errors["email"] = "Enter a valid email address."
    mobile = norm_mobile(data.get("mobile"))
    if not mobile:
        errors["mobile"] = "Enter a valid 10-digit mobile number."
    pw_err = password_error(data.get("password"))
    if pw_err:
        errors["password"] = pw_err
    if data.get("consent") is not True:
        errors["consent"] = "Please accept the privacy notice to create an account."
    if errors:
        return {"errors": errors}, 400

    taken = find_taken(email, mobile)
    if taken:
        return {"errors": taken}, 409

    try:
        ensure_indexes()
    except Exception:
        return {"error": "Database not ready, please try again."}, 503

    now = utcnow()
    recovery_code = new_recovery_code()
    doc = {
        **clean,
        "email": email,
        "mobile": mobile,
        "password_hash": generate_password_hash(data["password"]),
        "recovery_hash": generate_password_hash(norm_recovery(recovery_code)),
        "weight_log": [{"date": activity_date(data.get("date")), "kg": clean["weight_kg"]}],
        "failed_logins": 0,
        "locked_until": None,
        "weekly_goal": 4,
        "onboarded": False,
        "measurements": [],
        "consent_at": now,
        "last_seen": date.today().isoformat(),
        "created": now,
        "updated": now,
    }
    for _ in range(30):  # retry if the random number is already taken
        doc["profile_id"] = new_profile_id()
        try:
            users.insert_one(doc)
            break
        except DuplicateKeyError:
            doc.pop("_id", None)
            taken = find_taken(email, mobile)  # lost a race on email/mobile, or the profile ID collided
            if taken:
                return {"errors": taken}, 409
    else:
        return {"error": "Could not create your profile, please try again."}, 500

    login_session(doc)
    return jsonify({**public(doc), "recovery_code": recovery_code}), 201


@app.post("/api/login")
def login():
    if hit(f"login:{client_ip()}", 900) > 60:
        return too_many()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    ident = str(data.get("identifier") or "").strip()
    password = data.get("password")
    if not ident or not isinstance(password, str):
        return {"error": "Enter your Profile ID, mobile number or email, and your password."}, 400

    user = find_user(ident)
    generic = {"error": "Incorrect ID or password."}
    if not user:
        check_password_hash(DUMMY_HASH, password)  # keeps timing similar for unknown IDs
        return generic, 401
    msg = lock_message(user)
    if msg:
        return {"error": msg}, 429
    if not check_password_hash(user["password_hash"], password):
        return generic, 401

    clear_failures(user)
    users.update_one({"_id": user["_id"]}, {"$set": {"failed_logins": 0, "locked_until": None, "last_seen": date.today().isoformat()}})
    login_session(user)
    return jsonify(public(user))


@app.post("/api/password/reset")
def reset_password():
    """Forgot password: Profile ID / mobile / email + recovery code + new password."""
    if hit(f"reset:{client_ip()}", 900) > 30:
        return too_many()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    new_pw = data.get("new")
    err = password_error(new_pw)
    if err:
        return {"errors": {"new": err}}, 400
    code = norm_recovery(data.get("code"))
    generic = {"error": "Incorrect ID or recovery code."}
    user = find_user(data.get("identifier"))
    if not user or not code:
        check_password_hash(DUMMY_HASH, code or "x")
        return generic, 401
    msg = lock_message(user)
    if msg:
        return {"error": msg}, 429
    rh = user.get("recovery_hash")
    if not rh or not check_password_hash(rh, code):
        return generic, 401

    clear_failures(user)
    new_code = new_recovery_code()  # recovery codes are single-use: issue a fresh one
    users.update_one({"_id": user["_id"]}, {"$set": {
        "password_hash": generate_password_hash(new_pw),
        "recovery_hash": generate_password_hash(norm_recovery(new_code)),
        "failed_logins": 0, "locked_until": None, "updated": utcnow()}, "$inc": {"sv": 1}})
    user = users.find_one({"_id": user["_id"]})
    login_session(user)
    return jsonify({**public(user), "recovery_code": new_code})


@app.post("/api/recovery-code")
def regenerate_recovery_code():
    """Logged-in users can (re)generate their recovery code. The old one stops working."""
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    msg = lock_message(u)
    if msg:
        return {"error": msg}, 429
    if not check_password_hash(u["password_hash"], str(data.get("password") or "")):
        return {"errors": {"password": "Password is incorrect."}}, 400
    clear_failures(u)
    code = new_recovery_code()
    users.update_one({"_id": u["_id"]}, {"$set": {"recovery_hash": generate_password_hash(norm_recovery(code)), "updated": utcnow()}})
    return {"recovery_code": code}


@app.post("/api/logout")
def logout():
    session.clear()
    return {"ok": True}


@app.get("/api/me")
def me():
    u = current_user()
    if not u:
        return unauthorized()
    today = date.today().isoformat()
    if u.get("last_seen") != today:
        users.update_one({"_id": u["_id"]}, {"$set": {"last_seen": today}})
    return jsonify(public(u))


@app.put("/api/me")
def update_me():
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    clean, errors = validate_profile(data)
    if errors:
        return {"errors": errors}, 400
    upd = dict(clean)
    upd["updated"] = utcnow()
    if clean["weight_kg"] != u["weight_kg"]:
        upd["weight_log"] = merge_weight(list(u.get("weight_log", [])), activity_date(data.get("date")), clean["weight_kg"])
    users.update_one({"_id": u["_id"]}, {"$set": upd})
    return jsonify(public(users.find_one({"_id": u["_id"]})))


@app.post("/api/weight")
def log_weight():
    """Dashboard: log a weight for a date (today by default). The latest entry becomes the current weight."""
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    kg = to_num(data.get("kg"), 30, 300)
    if kg is None:
        return {"errors": {"kg": "Weight must be 30-300 kg."}}, 400
    try:
        d = date.fromisoformat(str(data.get("date") or date.today().isoformat()))
    except ValueError:
        return {"errors": {"date": "Enter a valid date."}}, 400
    if d > date.today() + timedelta(days=1):  # one day of slack for time zones
        return {"errors": {"date": "The date cannot be in the future."}}, 400
    if d < date.today() - timedelta(days=3650):
        return {"errors": {"date": "Enter a valid date."}}, 400
    log = merge_weight(list(u.get("weight_log", [])), d.isoformat(), kg)
    users.update_one({"_id": u["_id"]}, {"$set": {"weight_log": log, "weight_kg": log[-1]["kg"], "updated": utcnow()}})
    return jsonify(public(users.find_one({"_id": u["_id"]})))


@app.put("/api/me/password")
def change_password():
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    msg = lock_message(u)
    if msg:
        return {"error": msg}, 429
    if not check_password_hash(u["password_hash"], str(data.get("current") or "")):
        return {"errors": {"current": "Current password is incorrect."}}, 400
    err = password_error(data.get("new"))
    if err:
        return {"errors": {"new": err}}, 400
    users.update_one({"_id": u["_id"]}, {"$set": {"password_hash": generate_password_hash(data["new"]), "updated": utcnow()}, "$inc": {"sv": 1}})
    clear_failures(u)
    login_session(users.find_one({"_id": u["_id"]}))
    return {"ok": True}


# ---------------- workout progress (per user) ----------------
def valid(week, day=0, idx=0):
    return 1 <= week <= MAX_WEEK and 0 <= day <= MAX_DAY and 0 <= idx <= MAX_IDX


@app.get("/api/progress")
def get_progress():
    u = current_user()
    if not u:
        return unauthorized()
    out = {}
    for doc in user_progress.find({"user": u["profile_id"]}):
        out[str(doc["week"])] = sorted(doc.get("done", {}).keys())
    return jsonify(out)


def parse_day(v):
    try:
        return date.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None


def activity_date(v):
    """The calendar day a tick belongs to (sent by the phone, so offline ticks keep their real day)."""
    d, today = parse_day(v), date.today()
    if d is None or d > today + timedelta(days=1) or d < today - timedelta(days=14):
        d = today
    return d.isoformat()


@app.put("/api/progress/<int:week>/<int:day>/<int:idx>")
def set_progress(week, day, idx):
    u = current_user()
    if not u:
        return unauthorized()
    if not valid(week, day, idx):
        return {"error": "bad range"}, 400
    body = json_body() or {}
    want = bool(body.get("done"))
    pid = u["profile_id"]
    key = f"{day}-{idx}"
    field = f"done.{key}"
    doc_id = f"{pid}:{week}"
    cur = user_progress.find_one({"_id": doc_id})
    already = bool(cur and key in cur.get("done", {}))
    base = {"user": pid, "week": week, "updated": utcnow()}
    if want:
        user_progress.update_one({"_id": doc_id}, {"$set": {**base, field: True}}, upsert=True)
    else:
        user_progress.update_one({"_id": doc_id}, {"$set": base, "$unset": {field: ""}}, upsert=True)
    if want != already:  # only real changes count towards workout days
        aid = f"{pid}:{activity_date(body.get('date'))}"
        if want:
            activity.update_one({"_id": aid}, {"$set": {"user": pid, "date": aid.split(":", 1)[1]}, "$inc": {"n": 1}}, upsert=True)
        else:
            a = activity.find_one({"_id": aid})
            if a:
                n = a.get("n", 0) - 1
                if n <= 0:
                    activity.delete_one({"_id": aid})
                else:
                    activity.update_one({"_id": aid}, {"$set": {"n": n}})
    return {"ok": True}


# ---------------- streaks, goals, measurements ----------------
def week_start(d):
    return d - timedelta(days=d.weekday())  # weeks run Monday to Sunday


@app.get("/api/stats")
def stats():
    """Workout days, weekly goal and streaks. 'today' comes from the phone so time zones do not matter."""
    u = current_user()
    if not u:
        return unauthorized()
    real = date.today()
    today = parse_day(request.args.get("today"))
    if today is None or abs((today - real).days) > 1:
        today = real
    pid, goal = u["profile_id"], u.get("weekly_goal", 4)
    docs = [a for a in activity.find({"user": pid}) if a.get("n", 0) > 0]
    per_day = {a["date"]: a["n"] for a in docs}
    days = sorted(per_day)
    wk_days, wk_ex = {}, {}
    for ds in days:
        ws = week_start(date.fromisoformat(ds)).isoformat()
        wk_days[ws] = wk_days.get(ws, 0) + 1
        wk_ex[ws] = wk_ex.get(ws, 0) + per_day[ds]

    def met(ws):
        return wk_days.get(ws.isoformat(), 0) >= goal

    cur_ws = week_start(today)
    streak, w = 0, cur_ws
    if met(w):
        streak = 1
    w -= timedelta(days=7)  # the running week never breaks a streak, it only adds to it once the goal is met
    while met(w):
        streak += 1
        w -= timedelta(days=7)
    best = run = 0
    if days:
        w = week_start(date.fromisoformat(days[0]))
        while w <= cur_ws:
            run = run + 1 if met(w) else 0
            best = max(best, run)
            w += timedelta(days=7)
    dayset = set(days)
    d = today if today.isoformat() in dayset else today - timedelta(days=1)
    streak_days = 0
    while d.isoformat() in dayset:
        streak_days += 1
        d -= timedelta(days=1)
    cur = cur_ws.isoformat()
    week_flags = [(cur_ws + timedelta(days=i)).isoformat() in dayset for i in range(7)]
    weeks = [{"start": k, "active_days": wk_days[k], "exercises": wk_ex[k]} for k in sorted(wk_days)][-52:]
    return jsonify({
        "weekly_goal": goal,
        "today": today.isoformat(),
        "week": {"start": cur, "end": (cur_ws + timedelta(days=6)).isoformat(), "active_days": wk_days.get(cur, 0),
                 "exercises": wk_ex.get(cur, 0), "goal": goal, "met": wk_days.get(cur, 0) >= goal, "days": week_flags},
        "streak_weeks": streak,
        "best_streak_weeks": best,
        "streak_days": streak_days,
        "total_active_days": len(days),
        "best_week_days": max(wk_days.values()) if wk_days else 0,
        "weeks": weeks,
        "daily": [{"date": ds, "n": per_day[ds]} for ds in days][-400:],   # one row per workout day, for the history screen
    })


@app.post("/api/settings")
def settings():
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    upd = {}
    if "weekly_goal" in data:
        wg = data["weekly_goal"]
        if isinstance(wg, bool) or not isinstance(wg, int) or not 1 <= wg <= 7:
            return {"errors": {"weekly_goal": "Choose between 1 and 7 workout days."}}, 400
        upd["weekly_goal"] = wg
    if "onboarded" in data:
        upd["onboarded"] = bool(data["onboarded"])
    if upd:
        users.update_one({"_id": u["_id"]}, {"$set": {**upd, "updated": utcnow()}})
    return jsonify(public(users.find_one({"_id": u["_id"]})))


@app.post("/api/goal")
def set_goal():
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    raw = data.get("goal_weight_kg")
    gw = to_num(raw, 30, 300)
    if raw not in (None, "") and gw is None:
        return {"errors": {"goal_weight_kg": "Goal weight must be 30-300 kg."}}, 400
    if gw is not None and gw < min_goal_weight(u["height_cm"]):
        return {"errors": {"goal_weight_kg": goal_too_low_msg(u["height_cm"])}}, 400
    users.update_one({"_id": u["_id"]}, {"$set": {"goal_weight_kg": gw, "updated": utcnow()}})
    return jsonify(public(users.find_one({"_id": u["_id"]})))


M_RANGES = {"waist": (40, 200), "thigh": (20, 120), "chest": (50, 200)}


@app.post("/api/measurements")
def add_measurement():
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    d = parse_day(data.get("date") or date.today().isoformat())
    if d is None or d > date.today() + timedelta(days=1) or d < date.today() - timedelta(days=3650):
        return {"errors": {"date": "Enter a valid date that is not in the future."}}, 400
    vals, errors = {}, {}
    for key, (lo, hi) in M_RANGES.items():
        raw = data.get(key)
        if raw in (None, ""):
            continue
        v = to_num(raw, lo, hi)
        if v is None:
            errors[key] = f"{key.capitalize()} must be {lo}-{hi} cm."
        else:
            vals[key] = v
    if not errors and not vals:
        errors["general"] = "Enter at least one measurement."
    if errors:
        return {"errors": errors}, 400
    log = list(u.get("measurements", []))
    iso = d.isoformat()
    entry = next((e for e in log if e["date"] == iso), None)
    if entry:
        entry.update(vals)
    else:
        log.append({"date": iso, **vals})
    log.sort(key=lambda e: e["date"])
    users.update_one({"_id": u["_id"]}, {"$set": {"measurements": log[-300:], "updated": utcnow()}})
    return jsonify(public(users.find_one({"_id": u["_id"]})))


# ---------------- timed exercises (Start / Stop) ----------------
MIN_SESSION_SECONDS, MAX_SESSION_SECONDS = 5, 6 * 3600


def parse_dt(v):
    """ISO date-time (the phone sends UTC with a trailing Z) -> naive UTC datetime."""
    try:
        d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).replace(tzinfo=None)


def iso_z(d):
    return d.replace(microsecond=0).isoformat() + "Z"


def session_public(x):
    return {"id": x["id"], "week": x["week"], "day": x["day"], "idx": x["idx"], "name": x["name"],
            "start": iso_z(x["start"]), "end": iso_z(x["end"]), "seconds": x["seconds"], "date": x["date"],
            "location": x.get("location", "")}


@app.post("/api/sessions")
def add_session():
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    sid = str(data.get("id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", sid):
        return {"error": "bad id"}, 400
    try:
        week, day, idx = int(data.get("week")), int(data.get("day")), int(data.get("idx"))
    except (TypeError, ValueError):
        return {"error": "bad exercise"}, 400
    if not valid(week, day, idx):
        return {"error": "bad exercise"}, 400
    name = str(data.get("name") or "").strip()[:60]
    if not name:
        return {"error": "name required"}, 400
    start, end, now = parse_dt(data.get("start")), parse_dt(data.get("end")), utcnow()
    if not start or not end or end <= start:
        return {"error": "End time must be after the start time."}, 400
    span = int((end - start).total_seconds())
    try:
        secs = int(round(float(data.get("seconds", span))))   # active time: paused time is not counted
    except (TypeError, ValueError):
        secs = span
    secs = min(secs, span + 2)
    if secs < MIN_SESSION_SECONDS:
        return {"error": "That timing is too short to save."}, 400
    if secs > MAX_SESSION_SECONDS:
        return {"error": "An exercise cannot be longer than 6 hours."}, 400
    if end > now + timedelta(minutes=5) or start < now - timedelta(days=15):
        return {"error": "Those times are not valid."}, 400
    loc = str(data.get("location") or "").strip()[:120]
    pid = u["profile_id"]
    if sessions.count_documents({"user": pid}) >= 3000:
        return {"error": "Session limit reached."}, 400
    doc = {"_id": f"{pid}:{sid}", "user": pid, "id": sid, "week": week, "day": day, "idx": idx, "name": name,
           "start": start, "end": end, "seconds": secs, "date": activity_date(data.get("date")), "created": now,
           "location": loc}
    try:
        sessions.insert_one(doc)
    except DuplicateKeyError:
        return {"ok": True, "duplicate": True}  # the phone retried; it was already saved
    return {"ok": True}, 201


@app.get("/api/sessions")
def list_sessions():
    u = current_user()
    if not u:
        return unauthorized()
    rows = sorted(sessions.find({"user": u["profile_id"]}), key=lambda x: x["start"], reverse=True)[:1000]
    return jsonify({"sessions": [session_public(x) for x in rows]})


def remove_session(pid, sid):
    """Deletes one timed exercise (and any post about it). If that was the last timing of that plan
    exercise on that day, the exercise is un-ticked in the plan and the workout-day count goes down.
    Returns {"week", "day", "idx", "date"} when the plan tick was removed, else None."""
    sx = sessions.find_one({"_id": f"{pid}:{sid}", "user": pid})
    sessions.delete_one({"_id": f"{pid}:{sid}", "user": pid})
    posts.delete_many({"user": pid, "kind": "session", "ref": sid})
    if not sx:
        return None
    still_done = sessions.count_documents({"user": pid, "week": sx["week"], "day": sx["day"],
                                           "idx": sx["idx"], "date": sx["date"]})
    if still_done:
        return None  # it was done at least once more that day, so it stays ticked
    doc_id, key = f"{pid}:{sx['week']}", f"{sx['day']}-{sx['idx']}"
    cur = user_progress.find_one({"_id": doc_id})
    if not cur or key not in cur.get("done", {}):
        return None
    user_progress.update_one({"_id": doc_id}, {"$unset": {f"done.{key}": ""}, "$set": {"updated": utcnow()}})
    credit_activity_day(pid, sx["date"], -1)
    return {"week": sx["week"], "day": sx["day"], "idx": sx["idx"], "date": sx["date"]}


@app.delete("/api/sessions/<sid>")
def delete_session(sid):
    u = current_user()
    if not u:
        return unauthorized()
    return {"ok": True, "unticked": remove_session(u["profile_id"], sid)}


# ---------------- GPS activities (Strava-style) ----------------
@app.get("/api/config")
def client_config():
    """Returns public client configuration (Google Maps JS API key)."""
    u = current_user()
    if not u:
        return unauthorized()
    return jsonify({"google_maps_api_key": GOOGLE_MAPS_API_KEY})


GPS_TYPES = {
    "running", "trail_run", "walking", "hike", "wheelchair", "cycling",
    "mtb", "gravel", "ebike", "emtb", "handcycle", "velomobile",
    "weight_training", "workout", "hybrid_racing", "hiit", "crossfit", "physiotherapy",
    "tennis", "padel", "pickleball", "racquetball", "squash", "badminton",
    "table_tennis", "swim", "surf", "sup", "windsurf", "kitesurf",
    "kayak", "rowing", "canoe", "sailing", "ice_skate", "alpine_ski",
    "nordic_ski", "skate_nordic_ski", "classic_nordic_ski", "backcountry_ski", "snowboard", "snowshoe",
    "football", "basketball", "volleyball", "cricket", "inline_skate", "roller_ski",
    "rock_climb", "elliptical", "stair_stepper", "yoga", "dance", "skateboarding",
    "golf", "pilates",
}
MAX_GPS_SECONDS = 12 * 3600
MAX_GPS_POINTS = 4000





def credit_activity_day(pid, day_iso, delta):
    """Workout-day counter used for streaks: +1 for a new activity, -1 when it is deleted."""
    key = f"{pid}:{day_iso}"
    if delta > 0:
        activity.update_one({"_id": key}, {"$set": {"user": pid, "date": day_iso}, "$inc": {"n": delta}}, upsert=True)
        return
    a = activity.find_one({"_id": key})
    if a:
        n = a.get("n", 0) + delta
        if n <= 0:
            activity.delete_one({"_id": key})
        else:
            activity.update_one({"_id": key}, {"$set": {"n": n}})


def downsample_points(pts, limit):
    if len(pts) <= limit:
        return pts
    step = (len(pts) - 1) / (limit - 1)
    return [pts[round(i * step)] for i in range(limit)]


PREVIEW_POINTS = 200   # enough to keep the shape of a route with many laps


def preview_points(pts):
    return [[p[0], p[1]] for p in downsample_points(pts, PREVIEW_POINTS)]


def clean_gps_points(raw):
    if not isinstance(raw, list):
        return []
    out = []
    for p in raw:
        if not isinstance(p, (list, tuple)) or len(p) < 2:
            continue
        try:
            lat, lng = float(p[0]), float(p[1])
            t = float(p[2]) if len(p) >= 3 and p[2] is not None else 0.0
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(lat) and math.isfinite(lng) and math.isfinite(t)):
            continue
        if not (-90 <= lat <= 90 and -180 <= lng <= 180 and 0 <= t <= MAX_GPS_SECONDS):
            continue
        item = [round(lat, 6), round(lng, 6), round(t, 1)]
        if len(p) >= 4 and p[3] is not None:
            try:
                alt = float(p[3])
                if math.isfinite(alt) and -500 <= alt <= 9000:
                    item.append(round(alt, 1))
            except (TypeError, ValueError):
                pass
        out.append(item)
    return downsample_points(out, MAX_GPS_POINTS)


def gps_activity_date(v):
    d, today = parse_day(v), date.today()
    if d is None or d > today + timedelta(days=1) or d < today - timedelta(days=30):
        d = today
    return d.isoformat()


def gps_summary(x):
    return {
        "id": x["id"],
        "type": x["type"],
        "title": x["title"],
        "notes": x.get("notes", ""),
        "start": iso_z(x["start"]),
        "end": iso_z(x["end"]),
        "seconds": x["seconds"],
        "distance_m": x["distance_m"],
        "steps": x.get("steps"),
        "avg_pace_sec_km": x.get("avg_pace_sec_km"),
        "avg_speed_kmh": x.get("avg_speed_kmh", 0),
        "calories": x.get("calories", 0),
        "elevation_gain_m": x.get("elevation_gain_m", 0),
        "point_count": x.get("point_count", 0),
        "location": x.get("location", ""),
        "preview": x.get("preview", []),
        "date": x["date"],
    }


@app.post("/api/activities")
def add_activity():
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    aid = str(data.get("id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", aid):
        return {"error": "bad id"}, 400
    atype = str(data.get("type") or "").lower()
    if atype not in GPS_TYPES:
        return {"error": "Unknown activity type."}, 400
    title = str(data.get("title") or atype.capitalize()).strip()[:80]
    notes = str(data.get("notes") or "").strip()[:300]
    location_label = str(data.get("location") or "").strip()[:120]
    start, end, now = parse_dt(data.get("start")), parse_dt(data.get("end")), utcnow()
    if not start or not end or end <= start:
        return {"error": "End time must be after the start time."}, 400
    try:
        secs = int(round(float(data.get("seconds", (end - start).total_seconds()))))
    except (TypeError, ValueError):
        return {"error": "Invalid duration."}, 400
    if secs < MIN_SESSION_SECONDS or secs > MAX_GPS_SECONDS:
        return {"error": "Activity duration must be between 5 seconds and 12 hours."}, 400
    if end > now + timedelta(minutes=5) or start < now - timedelta(days=30):
        return {"error": "Those times are not valid."}, 400

    dist_m = to_num(data.get("distance_m"), 0, 500000)
    if dist_m is None:
        dist_m = 0.0
    cals = to_num(data.get("calories"), 0, 20000) or 0.0
    elev = to_num(data.get("elevation_gain_m"), 0, 15000) or 0.0
    pts = clean_gps_points(data.get("points", []))
    preview = preview_points(pts)
    km = dist_m / 1000.0
    avg_speed = round(km / (secs / 3600.0), 2) if km > 0 and secs > 0 else 0.0
    avg_pace = round(secs / km, 1) if km >= 0.02 and secs > 0 else None

    pid = u["profile_id"]
    if gps_activities.count_documents({"user": pid}) >= 2000:
        return {"error": "Activity limit reached."}, 400
    doc = {
        "_id": f"{pid}:{aid}",
        "user": pid,
        "id": aid,
        "type": atype,
        "title": title,
        "notes": notes,
        "location": location_label,
        "start": start,
        "end": end,
        "seconds": secs,
        "distance_m": round(dist_m, 1),
        "steps": None if data.get("steps") is None else int(to_num(data.get("steps"), 0, 200000) or 0),
        "avg_pace_sec_km": avg_pace,
        "avg_speed_kmh": avg_speed,
        "calories": round(cals),
        "elevation_gain_m": round(elev, 1),
        "points": pts,
        "point_count": len(pts),
        "preview": preview,
        "date": gps_activity_date(data.get("date")),
        "created": now,
    }
    try:
        gps_activities.insert_one(doc)
    except DuplicateKeyError:
        return {"ok": True, "duplicate": True}
    if secs >= 60:
        credit_activity_day(pid, doc["date"], +1)  # an outdoor activity counts as a workout day
    return jsonify({"ok": True, "activity": gps_summary(doc)}), 201


def remove_gps_activity(pid, aid):
    """Deletes one GPS activity, its posts, and its workout-day credit."""
    doc = gps_activities.find_one({"_id": f"{pid}:{aid}", "user": pid}, {"points": 0})
    gps_activities.delete_one({"_id": f"{pid}:{aid}", "user": pid})
    if doc:
        if doc.get("seconds", 0) >= 60:
            credit_activity_day(pid, doc["date"], -1)
        posts.delete_many({"user": pid, "kind": "activity", "ref": aid})


@app.get("/api/activities")
def list_activities():
    u = current_user()
    if not u:
        return unauthorized()
    docs = list(gps_activities.find({"user": u["profile_id"]}, {"points": 0}).sort("start", -1).limit(500))
    for x in docs:   # routes saved earlier kept only 28 preview points: rebuild them once from the full route
        if len(x.get("preview", [])) == 28 and x.get("point_count", 0) > 28:
            full = gps_activities.find_one({"_id": x["_id"]}, {"points": 1})
            x["preview"] = preview_points(full.get("points", []))
            gps_activities.update_one({"_id": x["_id"]}, {"$set": {"preview": x["preview"]}})
    return jsonify({"activities": [gps_summary(x) for x in docs]})


@app.get("/api/activities/<aid>")
def get_activity(aid):
    u = current_user()
    if not u:
        return unauthorized()
    doc = gps_activities.find_one({"_id": f"{u['profile_id']}:{aid}", "user": u["profile_id"]})
    if not doc:
        return {"error": "not found"}, 404
    out = gps_summary(doc)
    out["points"] = doc.get("points", [])
    return jsonify(out)


@app.delete("/api/activities/<aid>")
def delete_activity(aid):
    u = current_user()
    if not u:
        return unauthorized()
    remove_gps_activity(u["profile_id"], aid)
    return {"ok": True}


# ---------------- posts (feed) and public share pages ----------------
VISIBILITY = {"me", "link"}
MAX_POSTS = 1000


def hav_m(a, b):
    R = 6371000.0
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    x = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.atan2(math.sqrt(x), math.sqrt(1 - x))


def trim_route(points, meters=200.0, limit=40):
    """Route shown on a public page: the first and last ~200 m are cut off, so a start point (often home) is not revealed."""
    pts = [(p[0], p[1]) for p in points if isinstance(p, (list, tuple)) and len(p) >= 2]
    if len(pts) < 2:
        return []
    cum = [0.0]
    for i in range(1, len(pts)):
        cum.append(cum[-1] + hav_m(pts[i - 1], pts[i]))
    total = cum[-1]
    if total < meters * 3:
        return []  # too short to show safely
    kept = [pts[i] for i in range(len(pts)) if meters <= cum[i] <= total - meters]
    if len(kept) < 2:
        return []
    return [[round(a, 5), round(b, 5)] for a, b in downsample_points(kept, limit)]


def new_token():
    return secrets.token_urlsafe(12)


def activity_snapshot(g):
    return {"type": g["type"], "distance_m": g["distance_m"], "seconds": g["seconds"],
            "avg_pace_sec_km": g.get("avg_pace_sec_km"), "avg_speed_kmh": g.get("avg_speed_kmh", 0),
            "calories": g.get("calories", 0), "elevation_gain_m": g.get("elevation_gain_m", 0), "start": iso_z(g["start"]),
            "location": g.get("location", "")}


def daily_snapshot(pid, day_iso):
    """What was done on one day, computed from the database (the phone cannot make this up)."""
    a = activity.find_one({"_id": f"{pid}:{day_iso}"})
    gps, gps_days = {}, 0
    for g in gps_activities.find({"user": pid, "date": day_iso}, {"points": 0}):
        t = gps.setdefault(g["type"], {"count": 0, "distance_m": 0.0, "seconds": 0})
        t["count"] += 1
        t["distance_m"] = round(t["distance_m"] + g["distance_m"], 1)
        t["seconds"] += g["seconds"]
        if g.get("seconds", 0) >= 60:
            gps_days += 1
    timed = list(sessions.find({"user": pid, "date": day_iso}))
    return {
        "exercises": max(0, (a.get("n", 0) if a else 0) - gps_days),
        "timed_seconds": sum(x["seconds"] for x in timed),
        "steps_seconds": sum(x["seconds"] for x in timed if re.search(r"walk|step", x["name"], re.I)),
        "gps": gps,
    }


def post_public(p):
    return {"id": p["id"], "kind": p["kind"], "ref": p.get("ref"), "date": p["date"], "title": p["title"],
            "caption": p.get("caption", ""), "visibility": p["visibility"], "token": p.get("token"),
            "snapshot": p["snapshot"], "created": iso_z(p["created"])}


@app.post("/api/posts")
def create_post():
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    pid = u["profile_id"]
    post_id = str(data.get("id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", post_id):
        return {"error": "bad id"}, 400
    kind = data.get("kind")
    vis = data.get("visibility", "me")
    if kind not in ("activity", "daily", "session") or vis not in VISIBILITY:
        return {"error": "bad post"}, 400
    title = str(data.get("title") or "").strip()[:80]
    caption = str(data.get("caption") or "").strip()[:500]
    if posts.count_documents({"user": pid}) >= MAX_POSTS:
        return {"error": "Post limit reached."}, 400
    route = []
    if kind == "activity":
        ref = str(data.get("ref") or "")
        g = gps_activities.find_one({"_id": f"{pid}:{ref}", "user": pid})
        if not g:
            return {"error": "Activity not found yet."}, 404  # the phone retries after the activity has uploaded
        snap, day = activity_snapshot(g), g["date"]
        route = trim_route(g.get("points", []))
        title = title or g["title"]
    elif kind == "session":
        ref = str(data.get("ref") or "")
        sx = sessions.find_one({"_id": f"{pid}:{ref}", "user": pid})
        if not sx:
            return {"error": "Timing not found yet."}, 404  # the phone retries after it has uploaded
        snap = {"name": sx["name"], "seconds": sx["seconds"], "start": iso_z(sx["start"]), "end": iso_z(sx["end"]),
                "location": sx.get("location", "")}
        day = sx["date"]
        title = title or sx["name"]
    else:
        d = parse_day(data.get("date"))
        today = date.today()
        if d is None or d > today + timedelta(days=1) or d < today - timedelta(days=30):
            return {"error": "Pick a day from the last 30 days."}, 400
        ref, day = d.isoformat(), d.isoformat()
        snap = daily_snapshot(pid, day)
        if not snap["exercises"] and not snap["timed_seconds"] and not snap["gps"]:
            return {"error": "Nothing to post for that day yet."}, 400
        title = title or "Daily activity"
    existing = posts.find_one({"user": pid, "kind": kind, "ref": ref})
    if existing:
        return {"error": "Already posted.", "post": post_public(existing)}, 409
    now = utcnow()
    doc = {"_id": f"{pid}:{post_id}", "user": pid, "id": post_id, "kind": kind, "ref": ref, "date": day, "title": title,
           "caption": caption, "visibility": vis, "token": new_token() if vis == "link" else None,
           "snapshot": snap, "route": route, "created": now, "updated": now}
    try:
        posts.insert_one(doc)
    except DuplicateKeyError:
        return {"ok": True, "duplicate": True}
    return {"post": post_public(doc)}, 201


@app.get("/api/posts")
def list_posts():
    u = current_user()
    if not u:
        return unauthorized()
    rows = sorted(posts.find({"user": u["profile_id"]}), key=lambda p: p["created"], reverse=True)[:200]
    return jsonify({"posts": [post_public(p) for p in rows]})


@app.put("/api/posts/<post_id>")
def update_post(post_id):
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    p = posts.find_one({"_id": f"{u['profile_id']}:{post_id}", "user": u["profile_id"]})
    if not p:
        return {"error": "not found"}, 404
    upd = {"updated": utcnow()}
    if "title" in data:
        t = str(data["title"] or "").strip()[:80]
        if not t:
            return {"error": "Title cannot be empty."}, 400
        upd["title"] = t
    if "caption" in data:
        upd["caption"] = str(data["caption"] or "").strip()[:500]
    if "visibility" in data:
        if data["visibility"] not in VISIBILITY:
            return {"error": "bad visibility"}, 400
        upd["visibility"] = data["visibility"]
        if data["visibility"] == "link" and not p.get("token"):
            upd["token"] = new_token()
        if data["visibility"] == "me":
            upd["token"] = None  # old links stop working
    posts.update_one({"_id": p["_id"]}, {"$set": upd})
    return {"post": post_public(posts.find_one({"_id": p["_id"]}))}


@app.delete("/api/posts/<post_id>")
def delete_post(post_id):
    u = current_user()
    if not u:
        return unauthorized()
    pid = u["profile_id"]
    p = posts.find_one({"_id": f"{pid}:{post_id}", "user": pid})
    posts.delete_one({"_id": f"{pid}:{post_id}", "user": pid})
    unticked = None
    if p and p.get("kind") == "session":
        # deleting a workout post also deletes the timed exercise itself (and un-ticks the plan if needed)
        unticked = remove_session(pid, p.get("ref"))
    elif p and p.get("kind") == "activity":
        remove_gps_activity(pid, p.get("ref"))   # a run, ride or walk is removed together with its post
    return {"ok": True, "kind": p.get("kind") if p else None, "ref": p.get("ref") if p else None, "unticked": unticked}


def _dur(s):
    s = int(round(s))
    h, m = s // 3600, (s % 3600) // 60
    return f"{h}h {m:02d}m" if h else (f"{m}m {s % 60:02d}s" if m else f"{s}s")


def _pace(sec_per_km):
    if not sec_per_km or sec_per_km > 3600:
        return "--:--"
    s = int(round(sec_per_km))
    return f"{s // 60}:{s % 60:02d}"


def route_svg(route, color="#1f6feb", w=320, h=180):
    if len(route) < 2:
        return ""
    lats, lngs = [p[0] for p in route], [p[1] for p in route]
    la0, la1, ln0, ln1 = min(lats), max(lats), min(lngs), max(lngs)
    sa, sn, pad = max(la1 - la0, 0.0004), max(ln1 - ln0, 0.0004), 10
    pts = " ".join(
        ("L" if i else "M") + f"{pad + (p[1] - ln0) / sn * (w - 2 * pad):.1f},{h - pad - (p[0] - la0) / sa * (h - 2 * pad):.1f}"
        for i, p in enumerate(route))
    return (f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="Route"><path d="{pts}" fill="none" '
            f'stroke="{color}" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"/></svg>')


SPEED_TYPES = {"cycling", "mtb", "gravel", "ebike", "emtb", "handcycle", "velomobile", "surf", "sup", "windsurf", "kitesurf", "kayak", "rowing", "canoe", "sailing", "ice_skate", "alpine_ski", "nordic_ski", "skate_nordic_ski", "classic_nordic_ski", "backcountry_ski", "snowboard", "inline_skate", "roller_ski", "skateboarding"}
TYPE_LABEL = {
    "running": "Run",
    "trail_run": "Trail Run",
    "walking": "Walk",
    "hike": "Hike",
    "wheelchair": "Wheelchair",
    "cycling": "Ride",
    "mtb": "Mountain Bike Ride",
    "gravel": "Gravel Ride",
    "ebike": "E-Bike Ride",
    "emtb": "E-Mountain Bike Ride",
    "handcycle": "Handcycle",
    "velomobile": "Velomobile",
    "weight_training": "Weight Training",
    "workout": "Workout",
    "hybrid_racing": "Hybrid Racing",
    "hiit": "HIIT",
    "crossfit": "Crossfit",
    "physiotherapy": "Physiotherapy",
    "tennis": "Tennis",
    "padel": "Padel",
    "pickleball": "Pickleball",
    "racquetball": "Racquetball",
    "squash": "Squash",
    "badminton": "Badminton",
    "table_tennis": "Table Tennis",
    "swim": "Swim",
    "surf": "Surf",
    "sup": "Stand Up Paddling",
    "windsurf": "Windsurf",
    "kitesurf": "Kitesurf",
    "kayak": "Kayak",
    "rowing": "Rowing",
    "canoe": "Canoe",
    "sailing": "Sailing",
    "ice_skate": "Ice Skate",
    "alpine_ski": "Alpine Ski",
    "nordic_ski": "Nordic Ski",
    "skate_nordic_ski": "Skate Nordic Ski",
    "classic_nordic_ski": "Classic Nordic Ski",
    "backcountry_ski": "Backcountry Ski",
    "snowboard": "Snowboard",
    "snowshoe": "Snowshoe",
    "football": "Football (Soccer)",
    "basketball": "Basketball",
    "volleyball": "Volleyball",
    "cricket": "Cricket",
    "inline_skate": "Inline Skate",
    "roller_ski": "Roller Ski",
    "rock_climb": "Rock Climb",
    "elliptical": "Elliptical",
    "stair_stepper": "Stair Stepper",
    "yoga": "Yoga",
    "dance": "Dance",
    "skateboarding": "Skateboarding",
    "golf": "Golf",
    "pilates": "Pilates",
}


def render_public(p, first):
    snap = p["snapshot"]
    cells = []
    if p["kind"] == "activity":
        km = snap["distance_m"] / 1000
        cells = [("Distance", f"{km:.2f} km"), ("Time", _dur(snap["seconds"]))]
        cells.append(("Avg speed", f"{snap.get('avg_speed_kmh', 0):.1f} km/h") if snap["type"] in SPEED_TYPES
                     else ("Pace", f"{_pace(snap.get('avg_pace_sec_km'))} /km"))
        kind_label = TYPE_LABEL.get(snap["type"], "Activity")
        if not snap["distance_m"]:  # indoor sports have no distance or pace
            cells = [("Time", _dur(snap["seconds"]))]
    elif p["kind"] == "session":
        cells = [("Time", _dur(snap["seconds"]))]
        kind_label = "Workout"
    else:
        kind_label = "Daily activity"
        if snap.get("exercises"):
            cells.append(("Exercises", str(snap["exercises"])))
        if snap.get("timed_seconds"):
            cells.append(("Active time", _dur(snap["timed_seconds"])))
        for t, v in snap.get("gps", {}).items():
            cells.append((TYPE_LABEL.get(t, t), f"{v['distance_m'] / 1000:.1f} km" if v["distance_m"] else _dur(v["seconds"])))
    stats = "".join(f'<div class="c"><b>{escape(v)}</b><span>{escape(k)}</span></div>' for k, v in cells[:4])
    title, caption = escape(p["title"]), escape(p.get("caption", ""))
    svg = route_svg(p.get("route") or [])
    cap_html = f'<p class="cap">{caption}</p>' if caption else ""
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>{title} - SweatFitLog</title>
<meta property="og:title" content="{title}"><meta property="og:description" content="{escape(first)}'s {escape(kind_label.lower())} on SweatFitLog">
<style>body{{margin:0;background:#f6f7f9;color:#1d2530;font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif}}
.top{{background:#1f6feb;color:#fff;padding:14px 16px;font-weight:800;letter-spacing:.02em}}
.card{{max-width:520px;margin:16px auto;background:#fff;border:1px solid #e1e5ea;border-radius:14px;padding:16px}}
.who{{color:#6b7685;font-size:.85rem}}h1{{font-size:1.4rem;margin:6px 0 4px}}.cap{{margin:8px 0;white-space:pre-wrap}}
.stats{{display:flex;gap:8px;margin:14px 0}}.c{{flex:1;text-align:center;background:#f6f7f9;border-radius:10px;padding:10px 4px}}
.c b{{display:block;font-size:1.15rem}}.c span{{font-size:.72rem;color:#6b7685}}
.cta{{display:block;text-align:center;background:#1f6feb;color:#fff;text-decoration:none;font-weight:700;border-radius:12px;padding:13px;margin-top:14px}}
.note{{text-align:center;color:#6b7685;font-size:.72rem;margin:10px 0 24px}}</style></head><body>
<div class="top">SweatFitLog</div>
<div class="card"><div class="who">{escape(first)} &middot; {escape(kind_label)} &middot; {escape(p['date'])}</div>
<h1>{title}</h1>{cap_html}{svg}<div class="stats">{stats}</div>
<a class="cta" href="/">Track your own workouts on SweatFitLog</a></div>
<div class="note">Route start and end are hidden for privacy.</div></body></html>"""


@app.get("/p/<token>")
def public_post(token):
    def not_found():
        return Response("<h1>Not found</h1><p>This post is private or no longer exists.</p>", status=404, mimetype="text/html")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", token):
        return not_found()
    p = posts.find_one({"token": token, "visibility": "link"})
    if not p:
        return not_found()
    owner = users.find_one({"profile_id": p["user"]}, {"name": 1})
    first = (owner.get("name", "").split() or ["An athlete"])[0] if owner else "An athlete"
    resp = Response(render_public(p, first), mimetype="text/html")
    resp.headers["X-Robots-Tag"] = "noindex"
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------- public privacy policy (linked from app store listings) ----------------
def support_email():
    return os.environ.get("SUPPORT_EMAIL", "").strip() or "sweatfitlog@gmail.com"


@app.get("/api/support")
def support_contact():
    return {"email": support_email()}


PRIVACY_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>SweatFitLog Privacy Policy</title>
<style>body{font:16px/1.6 system-ui,sans-serif;max-width:680px;margin:0 auto;padding:20px}h1{font-size:1.5rem}h2{font-size:1.1rem;margin-top:24px}
@media (prefers-color-scheme:dark){body{background:#111;color:#eee}a{color:#8ab4ff}}</style></head><body>
<h1>SweatFitLog Privacy Policy</h1>
<p>Last updated: 23 December 2026. This policy covers the SweatFitLog app and website.</p>
<h2>Who can use it</h2><p>SweatFitLog is for people aged 18 and above. We do not knowingly collect data from anyone younger.</p>
<h2>What we collect</h2><p>Your name, email, mobile number, date of birth, gender, height, weight, goal weight, goal, diet, activity level and notes. Your workout ticks and workout days, exercise timings, GPS routes you choose to track (with distance and time), posts you create, weight and body measurements, and the date you last opened the app. On Android, with your permission, the phone step sensor counts steps during walks and runs. Otherwise steps are estimated. Calories are estimates.</p>
<h2>Why</h2><p>To run your account, record your workouts and show your progress. We do not sell your data or use it for advertising.</p>
<h2>Location</h2><p>Your location is used only while you record a walk, run or ride. On Android, recording can continue with the screen off and shows a notification while it does.</p>
<h2>Sharing and third parties</h2><p>Data is stored in the database and hosting services used to run the app. When a map is shown, it is loaded from OpenFreeMap, which receives your IP address and the area you view. To name the place where an activity or exercise starts, your coordinates are sent to OpenStreetMap (Nominatim). A post is private unless you choose to share it by link. Anyone with that link can see your first name, the title, caption and summary; the first and last 200 m of the route are hidden.</p>
<h2>Security</h2><p>Passwords are stored as hashes, never as plain text.</p>
<h2>Retention, download and deletion</h2><p>We keep your data while your account exists. In Profile you can download your data (CSV) or delete your account and its data. You can also email us to ask for access, correction or deletion.</p>
<h2>Not medical advice</h2><p>SweatFitLog is a general fitness tracker. Talk to a doctor before starting an exercise or weight loss plan.</p>
<h2>Contact</h2><p>&#9993;&#65039; <a href="mailto:{{ email }}">{{ email }}</a></p>
<p><a href="/">Back to SweatFitLog</a></p></body></html>"""


@app.get("/privacy")
def privacy_policy():
    return render_template_string(PRIVACY_HTML, email=support_email())


# ---------------- your data: export and delete ----------------
def csv_safe(v):
    """Stop spreadsheet apps from treating text as a formula."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


@app.get("/api/export")
def export_data():
    u = current_user()
    if not u:
        return unauthorized()
    pid = u["profile_id"]
    p = public(u)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["section", "date", "key", "value"])
    for key in ("profile_id", "name", "email", "mobile", "gender", "dob", "height_cm", "weight_kg", "goal_weight_kg",
                "activity", "diet", "goal", "notes", "weekly_goal", "member_since"):
        w.writerow(["profile", "", key, csv_safe(p.get(key, ""))])
    for e in u.get("weight_log", []):
        w.writerow(["weight", e["date"], "kg", e["kg"]])
    for e in u.get("measurements", []):
        for key in M_RANGES:
            if key in e:
                w.writerow(["measurement", e["date"], key + "_cm", e[key]])
    for a in sorted(activity.find({"user": pid}), key=lambda a: a["date"]):
        w.writerow(["workout_day", a["date"], "exercises_ticked", a.get("n", 0)])
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    for x in sorted(sessions.find({"user": pid}), key=lambda x: x["start"]):
        w.writerow(["exercise_session", x["date"], f"week{x['week']}_{names[x['day']]}_exercise{x['idx'] + 1}_{csv_safe(x['name'])}",
                    f"start={iso_z(x['start'])}|end={iso_z(x['end'])}|seconds={x['seconds']}"])
    for doc in sorted(user_progress.find({"user": pid}), key=lambda d: d["week"]):
        for key in sorted(doc.get("done", {})):
            day, idx = key.split("-")
            w.writerow(["workout_tick", "", f"week{doc['week']}_{names[int(day)]}_exercise{int(idx) + 1}", "done"])
    for g in gps_activities.find({"user": pid}, {"points": 0}).sort("start", 1):
        w.writerow(["gps_activity", g["date"], f"{g['type']}_{csv_safe(g['title'])}",
                    f"start={iso_z(g['start'])}|seconds={g['seconds']}|distance_m={g['distance_m']}|calories={g.get('calories', 0)}"])
    for p in sorted(posts.find({"user": pid}), key=lambda p: p["created"]):
        w.writerow(["post", p["date"], f"{p['kind']}_{csv_safe(p['title'])}",
                    f"visibility={p['visibility']}|caption={csv_safe(p.get('caption', ''))}"])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="sweatfitlog-{pid}.csv"'})


@app.delete("/api/me")
def delete_account():
    u = current_user()
    if not u:
        return unauthorized()
    data = json_body()
    if data is None:
        return {"error": "JSON body required"}, 400
    msg = lock_message(u)
    if msg:
        return {"error": msg}, 429
    if not check_password_hash(u["password_hash"], str(data.get("password") or "")):
        return {"errors": {"password": "Password is incorrect."}}, 400
    pid = u["profile_id"]
    user_progress.delete_many({"user": pid})
    activity.delete_many({"user": pid})
    sessions.delete_many({"user": pid})
    gps_activities.delete_many({"user": pid})
    posts.delete_many({"user": pid})
    users.delete_one({"_id": u["_id"]})
    session.clear()
    return {"ok": True}


# ---------------- simple retention analytics (for you, not for users) ----------------
@app.get("/api/admin/stats")
def admin_stats():
    """Send header X-Admin-Key: <ADMIN_KEY>. Returns 404 until the ADMIN_KEY environment variable is set."""
    key = os.environ.get("ADMIN_KEY", "")
    if not key:
        return {"error": "not found"}, 404
    if not hmac.compare_digest(request.headers.get("X-Admin-Key", "").encode(), key.encode()):
        return {"error": "unauthorized"}, 401
    today = date.today()
    iso = lambda n: (today - timedelta(days=n)).isoformat()
    since = lambda n: utcnow() - timedelta(days=n)
    recent = list(activity.find({"date": {"$gte": iso(6)}}))
    users7 = {a["user"] for a in recent}
    by_day = {}
    for usr in users.find({"created": {"$gte": since(14)}}, {"created": 1}):
        k = usr["created"].date().isoformat()
        by_day[k] = by_day.get(k, 0) + 1
    return jsonify({
        "date": today.isoformat(),
        "total_users": users.count_documents({}),
        "signups_last_7_days": users.count_documents({"created": {"$gte": since(7)}}),
        "signups_last_30_days": users.count_documents({"created": {"$gte": since(30)}}),
        "daily_active_users": users.count_documents({"last_seen": {"$gte": iso(0)}}),
        "weekly_active_users": users.count_documents({"last_seen": {"$gte": iso(6)}}),
        "monthly_active_users": users.count_documents({"last_seen": {"$gte": iso(29)}}),
        "users_who_worked_out_last_7_days": len(users7),
        "workout_days_last_7_days": len(recent),
        "avg_workout_days_per_active_user": round(len(recent) / len(users7), 2) if users7 else 0,
        "exercises_ticked_last_7_days": sum(a.get("n", 0) for a in recent),
        "signups_by_day_last_14_days": dict(sorted(by_day.items())),
        "note": "Active = opened the app. Worked out = ticked at least one exercise.",
    })


if __name__ == "__main__":
    app.run(debug=True, port=5000)
