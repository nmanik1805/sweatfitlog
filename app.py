import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory, session
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

# ---- Config (environment variables; see .env.example) ----
MONGODB_URI = os.environ["MONGODB_URI"]
DB_NAME = os.environ.get("DB_NAME", "fitness_tracker")
SECRET_KEY = os.environ["SECRET_KEY"]  # signs the login cookie; keep it private

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.secret_key = SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("INSECURE_COOKIES") != "1",  # set INSECURE_COOKIES=1 for http://localhost only
    PERMANENT_SESSION_LIFETIME=timedelta(days=90),
    MAX_CONTENT_LENGTH=64 * 1024,
)

client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)
db = client[DB_NAME]
users = db["users"]
user_progress = db["user_progress"]  # one doc per user per week: {_id: "<profile_id>:<week>", done: {"d-i": true}}

GENDERS = {"male", "female", "other", "prefer_not"}
ACTIVITY = {"sedentary", "light", "moderate", "active"}
DIETS = {"non_veg", "eggetarian", "veg"}
GOALS = {"lose_weight", "build_muscle", "stay_fit"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
PID_RE = re.compile(r"^SFL(\d{5}|[A-Z0-9]{6})$")  # new IDs: SFL + 5 digits. Older 6-character IDs still log in.
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # recovery codes: no 0/O/1/I to avoid mix-ups
MAX_FAILS, LOCK_MINUTES = 5, 15
MAX_WEEK, MAX_DAY, MAX_IDX = 52, 6, 19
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


def lock_message(user):
    """Returns an error message if the account is temporarily locked, else None."""
    locked, now = user.get("locked_until"), utcnow()
    if locked and locked > now:
        mins = int((locked - now).total_seconds() // 60) + 1
        return f"Too many failed attempts. Try again in {mins} minute(s)."
    return None


def register_failure(user):
    fails = user.get("failed_logins", 0) + 1
    upd = {"failed_logins": fails}
    if fails >= MAX_FAILS:
        upd = {"failed_logins": 0, "locked_until": utcnow() + timedelta(minutes=LOCK_MINUTES)}
    users.update_one({"_id": user["_id"]}, {"$set": upd})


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
    if age is None or not 14 <= age <= 100:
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
    if not u:
        session.clear()
    return u


def login_session(u):
    session.clear()
    session["pid"] = u["profile_id"]
    session.permanent = True


def unauthorized():
    return {"error": "unauthorized"}, 401


# ---------------- pages ----------------
@app.get("/")
def index():
    return send_from_directory("static", "index.html")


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
        "weight_log": [{"date": date.today().isoformat(), "kg": clean["weight_kg"]}],
        "failed_logins": 0,
        "locked_until": None,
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
        register_failure(user)
        return generic, 401

    users.update_one({"_id": user["_id"]}, {"$set": {"failed_logins": 0, "locked_until": None}})
    login_session(user)
    return jsonify(public(user))


@app.post("/api/password/reset")
def reset_password():
    """Forgot password: Profile ID / mobile / email + recovery code + new password."""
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
        register_failure(user)
        return generic, 401

    new_code = new_recovery_code()  # recovery codes are single-use: issue a fresh one
    users.update_one({"_id": user["_id"]}, {"$set": {
        "password_hash": generate_password_hash(new_pw),
        "recovery_hash": generate_password_hash(norm_recovery(new_code)),
        "failed_logins": 0, "locked_until": None, "updated": utcnow()}})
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
        register_failure(u)
        return {"errors": {"password": "Password is incorrect."}}, 400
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
        upd["weight_log"] = merge_weight(list(u.get("weight_log", [])), date.today().isoformat(), clean["weight_kg"])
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
    if not check_password_hash(u["password_hash"], str(data.get("current") or "")):
        return {"errors": {"current": "Current password is incorrect."}}, 400
    err = password_error(data.get("new"))
    if err:
        return {"errors": {"new": err}}, 400
    users.update_one({"_id": u["_id"]}, {"$set": {"password_hash": generate_password_hash(data["new"]), "updated": utcnow()}})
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


@app.put("/api/progress/<int:week>/<int:day>/<int:idx>")
def set_progress(week, day, idx):
    u = current_user()
    if not u:
        return unauthorized()
    if not valid(week, day, idx):
        return {"error": "bad range"}, 400
    body = json_body() or {}
    pid = u["profile_id"]
    field = f"done.{day}-{idx}"
    base = {"user": pid, "week": week, "updated": utcnow()}
    if body.get("done"):
        user_progress.update_one({"_id": f"{pid}:{week}"}, {"$set": {**base, field: True}}, upsert=True)
    else:
        user_progress.update_one({"_id": f"{pid}:{week}"}, {"$set": base, "$unset": {field: ""}}, upsert=True)
    return {"ok": True}


@app.delete("/api/progress/<int:week>")
def clear_week(week):
    u = current_user()
    if not u:
        return unauthorized()
    if not valid(week):
        return {"error": "bad range"}, 400
    user_progress.delete_one({"_id": f"{u['profile_id']}:{week}"})
    return {"ok": True}


if __name__ == "__main__":
    app.run(debug=True, port=5000)
