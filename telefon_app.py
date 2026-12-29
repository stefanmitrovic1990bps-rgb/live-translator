import os
import re
import time
import hmac
import hashlib
import base64
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from collections import defaultdict, deque
from flask import Flask, request, jsonify, render_template_string, send_from_directory
from google import genai
from google.genai import types

# API ključ se čita iz bezbednih podešavanja servera (Environment Variables)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
client = genai.Client(api_key=GEMINI_API_KEY)

# Tajni ključevi iz okruženja (bez čuvanja glasova i prepiski)
APP_SECRET = os.environ.get("APP_SECRET") or os.urandom(32).hex()
TRIAL_SALT = os.environ.get("TRIAL_SALT") or APP_SECRET
TOKEN_TTL_SECONDS = int(os.environ.get("TOKEN_TTL_SECONDS", "900"))
ALLOWED_ORIGINS = [o.strip().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]

# Vremenska zona za dnevni reset (ponoć u Beogradu)
RESET_TZ_NAME = os.environ.get("RESET_TZ", "Europe/Belgrade")
try:
    RESET_TZ = ZoneInfo(RESET_TZ_NAME)
except Exception:
    RESET_TZ = ZoneInfo("UTC")

# Dnevni besplatni limit u sekundama (900s = 15 min, resetuje se u ponoć)
FREE_TRIAL_SECONDS = int(os.environ.get("FREE_TRIAL_SECONDS", "900"))
EST_SEC_PER_TEXT_REQ = 6
EST_SEC_PER_IMAGE_REQ = 12
TRIAL_DB_PATH = os.environ.get("TRIAL_DB_PATH", "trial_usage.sqlite3")

# Opciona Play Integrity / app-gate zaštita (isključeno dok ne povežeš Android omotač)
REQUIRE_PLAY_INTEGRITY = os.environ.get("REQUIRE_PLAY_INTEGRITY", "0").strip().lower() in {"1", "true", "yes"}
PLAY_GATE_KEY = os.environ.get("PLAY_GATE_KEY", "").strip()

# Pragovi upozorenja za kupljene sate (u sekundama)
WARN_15M_SECONDS = 15 * 60
WARN_5M_SECONDS = 5 * 60

# Paketi za prikaz (prava naplata ide preko Google Play Billing-a na Androidu)
PACKAGES = [
    {"id": "pack_1h", "hours": 1, "price_eur": "2.99", "per_hour_eur": "2.99", "label": "1 hour"},
    {"id": "pack_5h", "hours": 5, "price_eur": "11.99", "per_hour_eur": "2.40", "label": "5 hours"},
    {"id": "pack_10h", "hours": 10, "price_eur": "19.99", "per_hour_eur": "2.00", "label": "10 hours"},
]

# Limiti zaštite od zloupotrebe i nenamernog trošenja kvote
MAX_TEXT_CHARS = 1500
MAX_IMAGE_BYTES = 4 * 1024 * 1024
ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
RATE_LIMIT_WINDOW_SEC = 60
MAX_REQ_PER_IP_PER_MIN = 45
MAX_REQ_PER_TOKEN_PER_MIN = 35
REQUEST_TIMEOUT_SEC = 20
REPLAY_WINDOW_SEC = 120

# Samo kratkotrajni brojači u RAM-u (NE čuvaju nikakav tekst, glas ni prepisku)
_ip_hits = defaultdict(deque)
_token_hits = defaultdict(deque)
_used_nonces = {}

# Kratkotrajni server-side keš prevoda (bez ličnih podataka, ograničene veličine)
_PHRASE_CACHE = {}
_PHRASE_CACHE_MAX = 4000

# 39 prioritetnih jezika/tržišta (uključujući Singapore mapiranje)
PRIORITY_LANGUAGES = [
    "English (UK)", "English (US)", "English (AU)", "Singapore", "German", "French", "Spanish",
    "Italian", "Portuguese", "Serbian", "Croatian", "Bosnian", "Montenegrin", "Macedonian",
    "Bulgarian", "Slovenian", "Russian", "Ukrainian", "Dutch", "Polish", "Czech", "Slovak",
    "Hungarian", "Romanian", "Greek", "Turkish", "Arabic", "Persian", "Hebrew",
    "Chinese (Mandarin)", "Chinese (Cantonese)", "Hindi", "Japanese", "Korean", "Vietnamese",
    "Thai", "Indonesian", "Malay", "Swedish", "Norwegian", "Danish", "Finnish",
]

# Unapred pripremljeni prevodi najčešćih fraza za ključne jezike (uključujući WC/toalet i komande)
PRELOADED_PHRASES = {
    ("English (UK)", "French", "let's go"): "Allons-y !",
    ("English (UK)", "French", "idemo"): "Allons-y !",
    ("English (UK)", "French", "hajmo"): "Allons-y !",
    ("English (UK)", "French", "where is the toilet"): "Où sont les toilettes ?",
    ("English (UK)", "French", "where is the wc"): "Où sont les toilettes ?",
    ("English (UK)", "French", "sit down"): "Asseyez-vous.",
    ("English (UK)", "French", "lie down"): "Allongez-vous.",
    ("English (UK)", "French", "stand up"): "Levez-vous.",
    ("English (UK)", "French", "go there"): "Allez là-bas.",
    ("English (UK)", "French", "come here"): "Venez ici.",
    ("English (UK)", "French", "go up"): "Montons.",
    ("English (UK)", "French", "go down"): "Descendons.",
    ("English (UK)", "German", "let's go"): "Los geht's!",
    ("English (UK)", "German", "where is the toilet"): "Wo ist die Toilette?",
    ("English (UK)", "German", "where is the wc"): "Wo ist das WC?",
    ("English (UK)", "German", "sit down"): "Setzen Sie sich.",
    ("English (UK)", "German", "lie down"): "Legen Sie sich hin.",
    ("English (UK)", "German", "stand up"): "Stehen Sie auf.",
    ("English (UK)", "Spanish", "let's go"): "¡Vamos!",
    ("English (UK)", "Spanish", "where is the toilet"): "¿Dónde está el baño?",
    ("English (UK)", "Spanish", "where is the wc"): "¿Dónde está el baño?",
    ("English (UK)", "Italian", "let's go"): "Andiamo!",
    ("English (UK)", "Italian", "where is the toilet"): "Dov'è il bagno?",
    ("English (UK)", "Portuguese", "let's go"): "Vamos!",
    ("English (UK)", "Portuguese", "where is the toilet"): "Onde fica o banheiro?",
    ("English (UK)", "Arabic", "let's go"): "هيا بنا",
    ("English (UK)", "Arabic", "where is the toilet"): "أين الدورة المياه؟",
    ("English (UK)", "Persian", "where is the toilet"): "سرویس بهداشتی کجاست؟",
    ("English (UK)", "Hebrew", "where is the toilet"): "איפה השירותים?",
    ("English (UK)", "Chinese (Mandarin)", "let's go"): "我们走吧。",
    ("English (UK)", "Chinese (Mandarin)", "where is the toilet"): "洗手间在哪里？",
    ("English (UK)", "Hindi", "let's go"): "चलिए।",
    ("English (UK)", "Hindi", "where is the toilet"): "शौचालय कहाँ है?",
    ("English (UK)", "Russian", "let's go"): "Пошли.",
    ("English (UK)", "Russian", "where is the toilet"): "Где туалет?",
    ("English (UK)", "Turkish", "let's go"): "Hadi gidelim.",
    ("English (UK)", "Turkish", "where is the toilet"): "Tuvalet nerede?",
    ("English (UK)", "Serbian", "let's go"): "Idemo!",
    ("English (UK)", "Serbian", "where is the toilet"): "Gde je WC?",
    ("English (UK)", "Croatian", "where is the toilet"): "Gdje je WC?",
    ("English (UK)", "Montenegrin", "where is the toilet"): "Gdje je WC?",
    ("English (UK)", "Dutch", "where is the toilet"): "Waar is het toilet?",
    ("English (UK)", "Singapore", "where is the toilet"): "Where is the toilet?",
}

for _k, _v in PRELOADED_PHRASES.items():
    _PHRASE_CACHE[_k] = _v

def _norm_phrase(text: str) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip().lower())
    s = s.replace("gde je toalet", "where is the toilet").replace("gde je wc", "where is the wc")
    s = s.replace("sedi", "sit down").replace("lezi", "lie down").replace("ustani", "stand up")
    s = s.replace("idi tamo", "go there").replace("dodji ovamo", "come here").replace("dođi ovamo", "come here")
    s = s.replace("idemo gore", "go up").replace("idemo dole", "go down")
    s = s.replace("pretovari", "transfer").replace("pretovariti", "transfer").replace("prebaci na drugu paletu", "transfer to another pallet")
    return s

def _cache_get(src: str, dst: str, text: str) -> str | None:
    return _PHRASE_CACHE.get((src, dst, _norm_phrase(text)))

def _cache_set(src: str, dst: str, text: str, translated: str):
    if not translated:
        return
    if len(_PHRASE_CACHE) >= _PHRASE_CACHE_MAX:
        # Ukloni najstarije unose (osim unapred pripremljenih)
        removable = [k for k in _PHRASE_CACHE if k not in PRELOADED_PHRASES]
        for k in removable[:500]:
            _PHRASE_CACHE.pop(k, None)
    _PHRASE_CACHE[(src, dst, _norm_phrase(text))] = translated

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_IMAGE_BYTES + 64 * 1024

def _current_day_key() -> str:
    return datetime.now(RESET_TZ).strftime("%Y-%m-%d")

def _seconds_until_midnight() -> int:
    now_dt = datetime.now(RESET_TZ)
    next_midnight = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((next_midnight - now_dt).total_seconds()))

def _init_trial_db():
    conn = sqlite3.connect(TRIAL_DB_PATH)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trial_quotas (
                id_hash TEXT PRIMARY KEY,
                day_key TEXT NOT NULL DEFAULT '',
                used_seconds INTEGER NOT NULL DEFAULT 0,
                paid_seconds INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            )
            """
        )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(trial_quotas)").fetchall()}
        if "day_key" not in cols:
            conn.execute("ALTER TABLE trial_quotas ADD COLUMN day_key TEXT NOT NULL DEFAULT ''")
        if "paid_seconds" not in cols:
            conn.execute("ALTER TABLE trial_quotas ADD COLUMN paid_seconds INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    finally:
        conn.close()

_init_trial_db()

def _client_ip() -> str:
    xff = (request.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
    return xff or (request.remote_addr or "unknown")

def _hash_trial_key(raw_id: str) -> str:
    msg = f"{TRIAL_SALT}:{raw_id}".encode("utf-8")
    return hashlib.sha256(msg).hexdigest()

def _get_trial_client_id(token: str) -> str | None:
    install_id = (request.headers.get("X-Install-Id") or "").strip()
    if len(install_id) < 16 or len(install_id) > 128:
        return None
    return _hash_trial_key(f"inst:{install_id}")

def _quota_payload(free_remaining: int, paid_remaining: int) -> dict:
    total_remaining = max(0, free_remaining) + max(0, paid_remaining)
    resets_in = _seconds_until_midnight()
    warning = None
    if paid_remaining > 0:
        if paid_remaining <= WARN_5M_SECONDS:
            warning = "warn_5m"
        elif paid_remaining <= WARN_15M_SECONDS:
            warning = "warn_15m"
    return {
        "free_remaining_seconds": max(0, free_remaining),
        "paid_remaining_seconds": max(0, paid_remaining),
        "remaining_seconds": total_remaining,
        "free_trial_seconds": FREE_TRIAL_SECONDS,
        "resets_in_seconds": resets_in,
        "reset_label": "Resets at midnight (24h)",
        "exhausted": total_remaining <= 0,
        "warning": warning,
        "packages": PACKAGES,
    }

def _check_and_consume_trial(client_hash: str, add_seconds: int) -> tuple[bool, dict]:
    now = int(time.time())
    day_key = _current_day_key()
    conn = sqlite3.connect(TRIAL_DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute(
            "SELECT day_key, used_seconds, paid_seconds FROM trial_quotas WHERE id_hash = ?",
            (client_hash,)
        ).fetchone()
        if row:
            db_day = row[0] or ""
            used = int(row[1]) if db_day == day_key else 0
            paid = int(row[2])
        else:
            used = 0
            paid = 0

        free_rem = max(0, FREE_TRIAL_SECONDS - used)
        if free_rem + paid < add_seconds:
            conn.execute(
                """
                INSERT INTO trial_quotas (id_hash, day_key, used_seconds, paid_seconds, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id_hash) DO UPDATE SET
                    day_key = excluded.day_key,
                    used_seconds = excluded.used_seconds,
                    updated_at = excluded.updated_at
                """,
                (client_hash, day_key, used, paid, now)
            )
            conn.commit()
            return False, _quota_payload(free_rem, paid)

        take_free = min(free_rem, add_seconds)
        take_paid = add_seconds - take_free
        new_used = used + take_free
        new_paid = paid - take_paid

        cur.execute(
            """
            INSERT INTO trial_quotas (id_hash, day_key, used_seconds, paid_seconds, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id_hash) DO UPDATE SET
                day_key = excluded.day_key,
                used_seconds = excluded.used_seconds,
                paid_seconds = excluded.paid_seconds,
                updated_at = excluded.updated_at
            """,
            (client_hash, day_key, new_used, new_paid, now)
        )
        conn.commit()
        return True, _quota_payload(max(0, FREE_TRIAL_SECONDS - new_used), new_paid)
    finally:
        conn.close()

def _refund_trial(client_hash: str, refund_seconds: int):
    if not client_hash or refund_seconds <= 0:
        return
    now = int(time.time())
    day_key = _current_day_key()
    conn = sqlite3.connect(TRIAL_DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute(
            "SELECT day_key, used_seconds, paid_seconds FROM trial_quotas WHERE id_hash = ?",
            (client_hash,)
        ).fetchone()
        if row:
            db_day = row[0] or ""
            used = int(row[1]) if db_day == day_key else 0
            paid = int(row[2])
            new_used = max(0, used - refund_seconds)
            conn.execute(
                "UPDATE trial_quotas SET day_key = ?, used_seconds = ?, paid_seconds = ?, updated_at = ? WHERE id_hash = ?",
                (day_key, new_used, paid, now, client_hash)
            )
        conn.commit()
    finally:
        conn.close()

def _read_quota_state(client_hash: str | None) -> dict:
    if not client_hash:
        return _quota_payload(FREE_TRIAL_SECONDS, 0)
    day_key = _current_day_key()
    conn = sqlite3.connect(TRIAL_DB_PATH)
    try:
        row = conn.execute(
            "SELECT day_key, used_seconds, paid_seconds FROM trial_quotas WHERE id_hash = ?",
            (client_hash,)
        ).fetchone()
        if not row:
            return _quota_payload(FREE_TRIAL_SECONDS, 0)
        db_day = row[0] or ""
        used = int(row[1]) if db_day == day_key else 0
        paid = int(row[2])
        return _quota_payload(max(0, FREE_TRIAL_SECONDS - used), paid)
    finally:
        conn.close()

def _issue_session_token() -> str:
    exp = int(time.time()) + TOKEN_TTL_SECONDS
    nonce = base64.urlsafe_b64encode(os.urandom(9)).decode("ascii").rstrip("=")
    payload = f"{exp}.{nonce}"
    sig = hmac.new(APP_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{payload}.{sig_b64}"

def _verify_session_token(token: str) -> bool:
    if not token or token.count(".") != 2:
        return False
    exp_s, nonce, sig_b64 = token.split(".", 2)
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < int(time.time()) or not nonce:
        return False
    payload = f"{exp_s}.{nonce}"
    expected_sig = hmac.new(APP_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).digest()
    padded = sig_b64 + "=" * (-len(sig_b64) % 4)
    try:
        provided_sig = base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception:
        return False
    return hmac.compare_digest(expected_sig, provided_sig)

def _check_rate_limit(store: dict, key: str, limit: int, now: float) -> bool:
    bucket = store[key]
    while bucket and (now - bucket[0]) > RATE_LIMIT_WINDOW_SEC:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    if len(store) > 5000:
        stale = [k for k, dq in store.items() if not dq or (now - dq[-1]) > RATE_LIMIT_WINDOW_SEC]
        for k in stale[:1000]:
            store.pop(k, None)
    return True

def _check_anti_replay(nonce: str, ts_raw: str) -> bool:
    if not nonce or len(nonce) < 8 or len(nonce) > 64:
        return False
    try:
        ts = int(ts_raw)
    except (TypeError, ValueError):
        return False
    now = int(time.time())
    if abs(now - ts) > REPLAY_WINDOW_SEC:
        return False
    expired = [k for k, exp in _used_nonces.items() if exp < now]
    for k in expired[:1000]:
        _used_nonces.pop(k, None)
    if nonce in _used_nonces:
        return False
    _used_nonces[nonce] = now + REPLAY_WINDOW_SEC
    return True

def _verify_play_gate() -> bool:
    if not REQUIRE_PLAY_INTEGRITY:
        return True
    provided = (request.headers.get("X-Play-Integrity") or "").strip()
    if PLAY_GATE_KEY and hmac.compare_digest(provided, PLAY_GATE_KEY):
        return True
    return False

def _guard_api_request(cost_seconds: int, consume_quota: bool = True, require_replay: bool = True):
    if not _verify_play_gate():
        return None, (jsonify({"error": "Play Integrity verification required."}), 403)

    if request.headers.get("X-Requested-With") != "LiveTranslatorApp":
        return None, (jsonify({"error": "Unauthorized client."}), 401)

    origin = (request.headers.get("Origin") or "").rstrip("/")
    host_url = request.host_url.rstrip("/")
    allowed = set(ALLOWED_ORIGINS + [host_url])
    if origin and origin not in allowed:
        return None, (jsonify({"error": "Invalid origin."}), 403)

    token = request.headers.get("X-Session-Token", "")
    if not _verify_session_token(token):
        return None, (jsonify({"error": "Invalid or expired session token."}), 401)

    if require_replay:
        nonce = (request.headers.get("X-Nonce") or "").strip()
        ts = (request.headers.get("X-Timestamp") or "").strip()
        if not _check_anti_replay(nonce, ts):
            return None, (jsonify({"error": "Replay or clock check failed."}), 401)

    client_hash = _get_trial_client_id(token)
    if not client_hash:
        return None, (jsonify({"error": "Missing device identifier."}), 400)

    now = time.monotonic()
    ip = _client_ip()
    token_key = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]

    if not _check_rate_limit(_ip_hits, ip, MAX_REQ_PER_IP_PER_MIN, now):
        return None, (jsonify({"error": "Rate limit exceeded (IP)."}), 429)
    if not _check_rate_limit(_token_hits, token_key, MAX_REQ_PER_TOKEN_PER_MIN, now):
        return None, (jsonify({"error": "Rate limit exceeded (session)."}), 429)

    if consume_quota:
        allowed_q, q_state = _check_and_consume_trial(client_hash, cost_seconds)
        if not allowed_q:
            return None, (jsonify({
                "error": "Daily free 15-min limit reached. Resets at midnight.",
                "code": "TRIAL_EXHAUSTED",
                **q_state
            }), 402)

    return client_hash, None

@app.after_request
def _add_security_headers(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    if response.mimetype == "text/html":
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "img-src 'self' data: blob:; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; "
            "media-src 'self' blob:;"
        )
    return response

@app.route("/avatar_listen.mp4")
def avatar_listen():
    return send_from_directory(".", "avatar_listen.mp4", mimetype="video/mp4")

@app.route("/avatar_talk.mp4")
def avatar_talk():
    return send_from_directory(".", "avatar_talk.mp4", mimetype="video/mp4")

@app.route("/manifest.json")
def manifest():
    return jsonify({
        "name": "Live Translator",
        "short_name": "Translator",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0b0f19",
        "theme_color": "#0b0f19",
        "icons": [
            {
                "src": "https://cdn-icons-png.flaticon.com/512/3898/3898082.png",
                "sizes": "512x512",
                "type": "image/png"
            }
        ]
    })

@app.route("/session_token", methods=["POST"])
def session_token():
    if not _verify_play_gate():
        return jsonify({"error": "Play Integrity verification required."}), 403
    if request.headers.get("X-Requested-With") != "LiveTranslatorApp":
        return jsonify({"error": "Unauthorized."}), 401
    now = time.monotonic()
    ip = _client_ip()
    if not _check_rate_limit(_ip_hits, "tok_" + ip, 30, now):
        return jsonify({"error": "Too many token requests."}), 429
    tok = _issue_session_token()
    client_hash = _get_trial_client_id(tok)
    q_state = _read_quota_state(client_hash)
    return jsonify({
        "token": tok,
        "expires_in": TOKEN_TTL_SECONDS,
        **q_state
    })

@app.route("/quota", methods=["GET"])
def quota():
    client_hash, guard_err = _guard_api_request(0, consume_quota=False, require_replay=False)
    if guard_err:
        return guard_err
    return jsonify(_read_quota_state(client_hash))

LANGUAGES = [
    ("English (UK)", "en-GB", "British English", "engleski britanski uk united kingdom england britain"),
    ("English (US)", "en-US", "American English", "engleski americki us usa united states america"),
    ("English (AU)", "en-AU", "Australian English", "engleski australijski au australia"),
    ("Singapore", "en-SG", "Singapore English / SG", "singapur singlish sg"),
    ("German", "de-DE", "Deutsch", "nemacki nemacka germany"),
    ("Chinese (Mandarin)", "zh-CN", "中文", "kineski kina china mandarin"),
    ("Serbian", "sr-RS", "Srpski", "srpski srbija serbia"),
    ("Spanish", "es-ES", "Español", "spanski spanija spain"),
    ("French", "fr-FR", "Français", "francuski francuska france"),
    ("Italian", "it-IT", "Italiano", "italijanski italija italy"),
    ("Portuguese", "pt-PT", "Português", "portugalski portugal brazil"),
    ("Russian", "ru-RU", "Русский", "ruski rusija russia"),
    ("Arabic", "ar-SA", "العربية", "arapski dubai"),
    ("Hindi", "hi-IN", "हिन्दी", "hindi indija india"),
    ("Japanese", "ja-JP", "日本語", "japanski japan"),
    ("Korean", "ko-KR", "한국어", "korejski koreja korea"),
    ("Turkish", "tr-TR", "Türkçe", "turski turska turkey"),
    ("Dutch", "nl-NL", "Nederlands", "holandski holandija netherlands"),
    ("Polish", "pl-PL", "Polski", "poljski poljska poland"),
    ("Hungarian", "hu-HU", "Magyar", "madjarski madjarska hungary"),
    ("Romanian", "ro-RO", "Română", "rumunski rumunija romania"),
    ("Bulgarian", "bg-BG", "Български", "bugarski bugarska bulgaria"),
    ("Croatian", "hr-HR", "Hrvatski", "hrvatski hrvatska croatia"),
    ("Bosnian", "bs-BA", "Bosanski", "bosanski bosna bosnia"),
    ("Montenegrin", "sr-ME", "Crnogorski", "crnogorski crna gora montenegro"),
    ("Slovenian", "sl-SI", "Slovenščina", "slovenacki slovenija slovenia"),
    ("Macedonian", "mk-MK", "Македонски", "makedonski makedonija macedonia"),
    ("Albanian", "sq-AL", "Shqip", "albanski albanija albania"),
    ("Greek", "el-GR", "Ελληνικά", "grcki grcka greece"),
    ("Czech", "cs-CZ", "Čeština", "ceski ceska czechia"),
    ("Slovak", "sk-SK", "Slovenčina", "slovacki slovacka slovakia"),
    ("Ukrainian", "uk-UA", "Українська", "ukrajinski ukrajina ukraine"),
    ("Swedish", "sv-SE", "Svenska", "svedski svedska sweden"),
    ("Norwegian", "nb-NO", "Norsk", "norveski norveska norway"),
    ("Danish", "da-DK", "Dansk", "danski danska denmark"),
    ("Finnish", "fi-FI", "Suomi", "finski finska finland"),
    ("Hebrew", "he-IL", "עברית", "hebrejski izrael israel"),
    ("Vietnamese", "vi-VN", "Tiếng Việt", "vijetnamski vijetnam vietnam"),
    ("Thai", "th-TH", "ไทย", "tajlandski tajland thailand"),
    ("Indonesian", "id-ID", "Bahasa Indonesia", "indonezanski indonezija indonesia"),
    ("Malay", "ms-MY", "Bahasa Melayu", "malajski malezija malaysia"),
    ("Filipino", "fil-PH", "Filipino", "filipinski filipini philippines tagalog"),
    ("Persian", "fa-IR", "فارسی", "persijski iran farsi"),
    ("Urdu", "ur-PK", "اردو", "urdu pakistan"),
    ("Bengali", "bn-BD", "বাংলা", "bengalski banglades bangladesh"),
    ("Punjabi", "pa-IN", "ਪੰਜਾਬੀ", "pandzabi"),
    ("Tamil", "ta-IN", "தமிழ்", "tamilski"),
    ("Telugu", "te-IN", "తెలుగు", "telugu"),
    ("Marathi", "mr-IN", "मराठी", "marati"),
    ("Gujarati", "gu-IN", "ગુજરાતી", "gudzarati"),
    ("Kannada", "kn-IN", "ಕನ್ನಡ", "kanada"),
    ("Malayalam", "ml-IN", "മലയാളം", "malajalam"),
    ("Swahili", "sw-KE", "Kiswahili", "svahili"),
    ("Afrikaans", "af-ZA", "Afrikaans", "afrikans"),
    ("Amharic", "am-ET", "አማርኛ", "amharski"),
    ("Armenian", "hy-AM", "Հայերեն", "jermenski jermenija armenia"),
    ("Azerbaijani", "az-AZ", "Azərbaycan", "azerbejdzanski"),
    ("Basque", "eu-ES", "Euskara", "baskijski"),
    ("Belarusian", "be-BY", "Беларуская", "beloruski belorusija belarus"),
    ("Burmese", "my-MM", "မြန်မာ", "burmanski mijanmar myanmar"),
    ("Catalan", "ca-ES", "Català", "katalonski"),
    ("Chinese (Cantonese)", "zh-HK", "廣東話", "kantonski hong kong"),
    ("Estonian", "et-EE", "Eesti", "estonski estonija estonia"),
    ("Galician", "gl-ES", "Galego", "galicijski"),
    ("Georgian", "ka-GE", "ქართული", "gruzijski gruzija georgia"),
    ("Icelandic", "is-IS", "Íslenska", "islandski island iceland"),
    ("Irish", "ga-IE", "Gaeilge", "irski irska ireland"),
    ("Kazakh", "kk-KZ", "Қазақ", "kazaski kazahstan kazakhstan"),
    ("Khmer", "km-KH", "ខ្មែរ", "kmerski kambodza cambodia"),
    ("Kurdish", "ku-TR", "Kurdî", "kurdski"),
    ("Kyrgyz", "ky-KG", "Кыргызча", "kirgiski"),
    ("Lao", "lo-LA", "ລາວ", "laoski laos"),
    ("Latvian", "lv-LV", "Latviešu", "letonski letonija latvia"),
    ("Lithuanian", "lt-LT", "Lietuvių", "litvanski litvanija lithuania"),
    ("Luxembourgish", "lb-LU", "Lëtzebuergesch", "luksemburski"),
    ("Maltese", "mt-MT", "Malti", "malteski malta"),
    ("Mongolian", "mn-MN", "Монгол", "mongolski mongolija mongolia"),
    ("Nepali", "ne-NP", "नेपाली", "nepalski nepal"),
    ("Pashto", "ps-AF", "پښتو", "pastu"),
    ("Sinhala", "si-LK", "සිංහල", "sinhalski"),
    ("Somali", "so-SO", "Soomaali", "somalijski somalija somalia"),
    ("Tajik", "tg-TJ", "Тоҷикӣ", "tadzikistanski"),
    ("Uzbek", "uz-UZ", "Oʻzbek", "uzbekistanski"),
    ("Welsh", "cy-GB", "Cymraeg", "velski vels wales"),
    ("Yoruba", "yo-NG", "Yorùbá", "joruba"),
    ("Zulu", "zu-ZA", "isiZulu", "zulu"),
    ("Assamese", "as-IN", "অসমীয়া", "asamski"),
    ("Aymara", "ay-BO", "Aymar aru", "ajmara"),
    ("Bambara", "bm-ML", "Bamanankan", "bambara"),
    ("Bashkir", "ba-RU", "Башҡортса", "baskirski"),
    ("Bhojpuri", "bho-IN", "भोजपुरी", "bodzpuri"),
    ("Cebuano", "ceb-PH", "Sinugboanon", "cebuano"),
    ("Chichewa", "ny-MW", "Chichewa", "ciceva"),
    ("Chuvash", "cv-RU", "Чӑваш", "cuvaski"),
    ("Corsican", "co-FR", "Corsu", "korzikanski"),
    ("Dhivehi", "dv-MV", "ދިވެހި", "divehi"),
    ("Dogri", "doi-IN", "डोगरी", "dogri"),
    ("Esperanto", "eo", "Esperanto", "esperanto"),
    ("Ewe", "ee-GH", "Eʋegbe", "eve"),
    ("Faroese", "fo-FO", "Føroyskt", "farski"),
    ("Frisian", "fy-NL", "Frysk", "frizijski"),
    ("Guarani", "gn-PY", "Avañe'ẽ", "gvarani"),
    ("Haitian Creole", "ht-HT", "Kreyòl ayisyen", "haicanski"),
    ("Hausa", "ha-NG", "Hausa", "hausa"),
    ("Hawaiian", "haw-US", "ʻŌlelo Hawaiʻi", "havajski"),
    ("Hmong", "hmn", "Hmoob", "hmong"),
    ("Igbo", "ig-NG", "Asụsụ Igbo", "igbo"),
    ("Ilocano", "ilo-PH", "Ilokano", "ilokano"),
    ("Inuktitut", "iu-CA", "ᐃᓄᒃᑎᑐᑦ", "inuktitut"),
    ("Javanese", "jv-ID", "Basa Jawa", "javanski"),
    ("Kinyarwanda", "rw-RW", "Ikinyarwanda", "kinjaruanda"),
    ("Konkani", "kok-IN", "कोंकणी", "konkani"),
    ("Krio", "kri-SL", "Krio", "krio"),
    ("Latin", "la", "Latina", "latinski"),
    ("Lingala", "ln-CD", "Lingála", "lingala"),
    ("Luganda", "lg-UG", "Luganda", "luganda"),
    ("Maithili", "mai-IN", "मैथिली", "maitili"),
    ("Malagasy", "mg-MG", "Malagasy", "malagaski"),
    ("Maori", "mi-NZ", "Te Reo Māori", "maorski"),
    ("Meiteilon", "mni-IN", "ꯃꯩꯇꯩꯂꯣꯟ", "meiteilon"),
    ("Mizo", "lus-IN", "Mizo ṭawng", "mizo"),
    ("Odia", "or-IN", "ଓଡ଼ିଆ", "odia"),
    ("Oromo", "om-ET", "Afaan Oromoo", "oromo"),
    ("Quechua", "qu-PE", "Runasimi", "kecua"),
    ("Samoan", "sm-WS", "Gagana Sāmoa", "samoanski"),
    ("Sanskrit", "sa-IN", "संस्कृतम्", "sanskrit"),
    ("Scots Gaelic", "gd-GB", "Gàidhlig", "skotski"),
    ("Sepedi", "nso-ZA", "Sepedi", "sepedi"),
    ("Sesotho", "st-ZA", "Sesotho", "sesoto"),
    ("Shona", "sn-ZW", "chiShona", "sona"),
    ("Sindhi", "sd-PK", "سنڌي", "sindi"),
    ("Sundanese", "su-ID", "Basa Sunda", "sundanski"),
    ("Tatar", "tt-RU", "Татар", "tatarski"),
    ("Tibetan", "bo-CN", "བོད་ཡིག", "tibetanski"),
    ("Tigrinya", "ti-ER", "ትግርኛ", "tigrinja"),
    ("Tsonga", "ts-ZA", "Xitsonga", "conga"),
    ("Turkmen", "tk-TM", "Türkmen", "turkmenski"),
    ("Twi", "ak-GH", "Twi", "tvi"),
    ("Uyghur", "ug-CN", "ئۇيغۇرچە", "ujgurski"),
    ("Wolof", "wo-SN", "Wollof", "volof"),
    ("Xhosa", "xh-ZA", "isiXhosa", "kosa"),
    ("Yiddish", "yi", "ייִדיש", "jidis"),
]

def pozovi_gemini(contents):
    deadline = time.monotonic() + min(REQUEST_TIMEOUT_SEC, 12)
    for pokusaj in range(2):
        try:
            return client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=contents,
                config=types.GenerateContentConfig(http_options=types.HttpOptions(timeout=12000))
            )
        except Exception as e:
            if pokusaj < 1 and time.monotonic() < deadline and ("503" in str(e) or "UNAVAILABLE" in str(e) or "429" in str(e)):
                time.sleep(0.35)
                continue
            raise e

HTML_STRANICA = """
<!DOCTYPE html>
<html lang="en" translate="no" class="notranslate">
<head>
<link rel="manifest" href="/manifest.json">
<meta charset="UTF-8">
<meta name="google" content="notranslate">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Live Translator</title>
<style>
  *, *::before, *::after { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  body { margin: 0; background: #0f172a; color: #f8fafc; display: flex; flex-direction: column; height: 100dvh; overflow: hidden; padding: 14px; }

  .top-bar { display: flex; align-items: stretch; justify-content: space-between; gap: 10px; margin-bottom: 8px; }
  .lang {
    flex: 1;
    min-height: 78px;
    border-radius: 16px;
    border: 2px solid transparent;
    color: #ffffff;
    padding: 10px 8px;
    cursor: pointer;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    text-align: center;
    transition: transform 0.12s, box-shadow 0.2s, border-color 0.2s;
  }
  .lang:active { transform: scale(0.97); }
  .lang-src { background: #15803d; border-color: #22c55e; }
  .lang-dst { background: #1d4ed8; border-color: #3b82f6; }
  .lang.active-speaking { box-shadow: 0 0 0 3px rgba(255,255,255,0.45); }
  .lang-en { font-size: 16px; font-weight: 700; line-height: 1.2; }
  .lang-native { font-size: 13px; font-weight: 400; opacity: 0.9; margin-top: 3px; }
  .lang-hint { font-size: 11px; opacity: 0.75; margin-top: 4px; }

  .swap-bar-btn {
    width: 100%;
    height: 40px;
    margin-bottom: 8px;
    border-radius: 12px;
    border: 1px solid #475569;
    background: #1e293b;
    color: #e2e8f0;
    font-size: 20px;
    font-weight: 700;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
  }
  .media-row { display: flex; gap: 8px; margin-bottom: 8px; }
  .media-btn {
    flex: 1;
    height: 44px;
    border-radius: 12px;
    border: 1px solid #334155;
    background: #1e293b;
    color: #f8fafc;
    font-size: 19px;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
  }

  .chat-box { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 10px; padding-bottom: 12px; }
  .bubble { padding: 13px 15px; border-radius: 16px; line-height: 1.4; font-size: 17px; word-break: break-word; position: relative; }
  .src { background: #1e293b; color: #e2e8f0; align-self: flex-start; max-width: 90%; cursor: pointer; }
  .src.live-preview { border: 1px dashed #38bdf8; color: #bae6fd; font-style: italic; }
  .dst { background: #065f46; color: #ecfdf5; align-self: flex-end; max-width: 90%; font-weight: 500; }
  .speak-btn { background: transparent; border: none; color: #a7f3d0; font-size: 14px; cursor: pointer; padding: 6px 0 0 0; margin-top: 4px; display: inline-flex; align-items: center; gap: 6px; }
  .edit-hint { font-size: 11px; color: #64748b; margin-top: 4px; }
  .bubble:not(.live-preview) { padding-right: 42px; }
  .copy-btn { position: absolute; top: 8px; right: 8px; width: 28px; height: 28px; border-radius: 8px; border: none; background: rgba(255,255,255,0.12); color: #e2e8f0; font-size: 14px; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; padding: 0; }

  .status { text-align: center; color: #94a3b8; font-size: 13px; margin-bottom: 6px; min-height: 18px; }
  .text-row { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
  .controls { display: flex; gap: 8px; align-items: center; justify-content: center; padding-bottom: 6px; }
  .mic-btn { flex: 1; min-width: 0; height: 70px; border-radius: 35px; border: none; background: #22c55e; color: #052e16; font-size: 22px; font-weight: 800; cursor: pointer; }
  .mic-btn.recording { background: #ef4444; color: white; animation: pulse 1.2s infinite; }
  .icon-btn { width: 52px; height: 52px; border-radius: 26px; border: none; background: #334155; color: #f8fafc; font-size: 20px; cursor: pointer; flex-shrink: 0; }
  .icon-btn.avatar-on { background: #16a34a; color: #ffffff; }
  @keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.72; } 100% { opacity: 1; } }

  body.avatar-fs-mode .top-bar { position: fixed; top: 14px; left: 14px; right: 14px; z-index: 2500 !important; margin-bottom: 0; pointer-events: none; }
  body.avatar-fs-mode .lang { cursor: default; opacity: 0.96; }
  body.avatar-fs-mode .lang-hint { display: none; }
  body.avatar-fs-mode .chat-box, body.avatar-fs-mode .media-row, body.avatar-fs-mode .text-row, body.avatar-fs-mode #avatarToggleBtn, body.avatar-fs-mode #clearHistoryBtn { display: none !important; }
  body.avatar-fs-mode .status { position: fixed; left: 14px; right: 14px; bottom: 98px; z-index: 2500 !important; background: rgba(15, 23, 42, 0.8); border-radius: 10px; padding: 4px 8px; margin: 0 !important; }
  body.avatar-fs-mode .swap-bar-btn { position: fixed; left: 14px; right: 14px; bottom: 132px; width: auto; z-index: 2500 !important; margin: 0 !important; }
  body.avatar-fs-mode .controls { position: fixed; left: 14px; right: 14px; bottom: 14px; z-index: 2500 !important; padding-bottom: 0 !important; }

  #avatarStage { position: relative; width: 100%; height: 100%; overflow: hidden; }
  .avatar-vid { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; object-position: 50% 20%; display: none; }
  .voice-wave { position: absolute; left: 50%; bottom: 14%; transform: translateX(-50%); display: none; align-items: center; gap: 4px; padding: 6px 12px; border-radius: 999px; background: rgba(15, 23, 42, 0.72); pointer-events: none; z-index: 3; }
  .avatar-speaking .voice-wave { display: inline-flex; }
  .voice-wave span { width: 4px; height: 10px; border-radius: 999px; background: #4ade80; animation: waveBar 0.7s infinite ease-in-out; }
  @keyframes waveBar { 0%, 100% { transform: scaleY(0.5); } 50% { transform: scaleY(1.35); } }

  .modal { display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.95); z-index: 3000; flex-direction: column; padding: 16px; }
  .modal.open { display: flex; }
  .modal-header { display: flex; gap: 8px; margin-bottom: 12px; }
  .search-input { flex: 1; padding: 12px 14px; border-radius: 12px; border: 1px solid #3b82f6; background: #1e293b; color: white; font-size: 16px; outline: none; }
  .close-btn { padding: 0 16px; border-radius: 12px; border: none; background: #334155; color: white; font-size: 18px; cursor: pointer; }
  .lang-list { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 6px; }
  .lang-item { padding: 14px 16px; background: #1e293b; border-radius: 10px; font-size: 16px; cursor: pointer; display: flex; justify-content: space-between; align-items: center; }

  .paywall-card { background: #1e293b; border: 1px solid #334155; border-radius: 16px; padding: 16px; display: flex; flex-direction: column; gap: 10px; max-width: 440px; width: 100%; margin: auto; }
  .pack-btn { padding: 14px; border-radius: 12px; border: 1px solid #22c55e; background: #064e3b; color: #ecfdf5; font-size: 16px; font-weight: 700; cursor: pointer; display: flex; justify-content: space-between; align-items: center; }
</style>
</head>
<body>

<div class="top-bar">
  <button class="lang lang-src" id="srcLabel" onclick="otvoriPretragu('src')">
    <span class="lang-en" id="srcEn">English (UK)</span>
    <span class="lang-native" id="srcNat">(British English)</span>
    <span class="lang-hint">🔍 Change language</span>
  </button>
  <button class="lang lang-dst" id="dstLabel" onclick="otvoriPretragu('dst')">
    <span class="lang-en" id="dstEn">German</span>
    <span class="lang-native" id="dstNat">(Deutsch)</span>
    <span class="lang-hint">🔍 Change language</span>
  </button>
</div>

<div class="chat-box" id="chatBox"></div>
<div class="status" id="status">Ready. Tap TALK to speak.</div>

<button class="swap-bar-btn" onclick="zameniJezike()" title="Swap languages">⇄</button>
<div class="media-row">
  <button class="media-btn" type="button" onclick="podeliAplikaciju()" title="Share app">📤</button>
  <button class="media-btn" type="button" onclick="document.getElementById('imgMenu').style.display='flex'" title="Camera or Gallery">📷</button>
</div>

<div class="text-row">
  <button class="icon-btn" id="muteBtn" onclick="toggleMute()" title="Mute/Unmute">🔊</button>
  <input id="volSlider" type="range" min="0" max="1" step="0.1" value="1" oninput="promeniJacinu(this.value)" title="Volume" style="width:68px; accent-color:#22c55e;">
  <input id="manualTextInput" type="text" placeholder="Type text to translate..." onkeydown="if(event.key==='Enter') posaljiTekst()" style="flex:1; min-width:0; padding:12px 14px; border-radius:20px; border:none; background:#1e293b; color:white; font-size:15px; outline:none;">
  <button onclick="posaljiTekst()" style="width:44px; height:44px; border-radius:50%; border:none; background:#22c55e; color:#052e16; font-size:18px;">➤</button>
</div>

<div class="controls">
  <button class="icon-btn" id="avatarToggleBtn" type="button" onclick="toggleAvatarEnabled()" title="Toggle Avatar">🎭</button>
  <button class="icon-btn" id="clearHistoryBtn" type="button" onclick="novaPrica()" title="Clear history">🗑️</button>
  <button class="mic-btn" id="micBtn" onclick="toggleSnimanje()">🎤 TALK</button>
</div>

<input type="file" id="cameraInput" accept="image/*" capture="environment" style="display:none" onchange="posaljiSliku(this); document.getElementById('imgMenu').style.display='none';">
<input type="file" id="galleryInput" accept="image/*" style="display:none" onchange="posaljiSliku(this); document.getElementById('imgMenu').style.display='none';">
<div id="imgMenu" onclick="this.style.display='none'" style="display:none; position:fixed; inset:0; background:rgba(0,0,0,0.65); z-index:9999; align-items:center; justify-content:center; gap:15px;">
  <button onclick="event.stopPropagation(); document.getElementById('cameraInput').click();" style="padding:18px 24px; font-size:18px; border-radius:12px; border:none; background:#16a34a; color:white;">📷 Camera</button>
  <button onclick="event.stopPropagation(); document.getElementById('galleryInput').click();" style="padding:18px 24px; font-size:18px; border-radius:12px; border:none; background:#2563eb; color:white;">🖼️ Gallery</button>
</div>

<div id="videoAssistant" style="display:none; position:fixed; top:112px; right:14px; width:88px; height:128px; border-radius:16px; border:2px solid #4b5563; background:#111827; z-index:999; overflow:hidden; touch-action:none; cursor:grab;">
  <div id="avatarStage">
    <video id="avatarListenVid" class="avatar-vid" src="/avatar_listen.mp4" loop muted playsinline preload="auto"></video>
    <video id="avatarTalkVid" class="avatar-vid" src="/avatar_talk.mp4" loop muted playsinline preload="auto"></video>
  </div>
  <div class="voice-wave" aria-hidden="true"><span></span><span></span><span></span><span></span><span></span></div>
  <button id="avatarResetBtn" type="button" onclick="event.stopPropagation(); resetAvatarPosition();" title="Reset position" style="position:absolute; left:6px; bottom:6px; border:none; border-radius:999px; background:rgba(0,0,0,0.65); color:#fff; width:28px; height:28px; cursor:pointer; z-index:4;">↺</button>
  <button id="avatarFsBtn" type="button" onclick="event.stopPropagation(); toggleAvatarFullscreen();" title="Fullscreen" style="position:absolute; right:6px; bottom:6px; border:none; border-radius:999px; background:rgba(0,0,0,0.65); color:#fff; width:28px; height:28px; cursor:pointer; z-index:4;">↗</button>
</div>

<div class="modal" id="langModal">
  <div class="modal-header">
    <input type="text" class="search-input" id="searchInput" placeholder="🔍 Search..." oninput="filtrirajJezike()">
    <button class="close-btn" onclick="zatvoriPretragu()">✕</button>
  </div>
  <div class="lang-list" id="langList"></div>
</div>

<div class="modal" id="paywallModal">
  <div class="paywall-card">
    <div style="display:flex; justify-content:space-between; align-items:center;">
      <strong style="font-size:18px;">Daily 15-min free limit reached</strong>
      <button class="close-btn" onclick="zatvoriPaywall()">✕</button>
    </div>
    <p id="paywallResetInfo" style="margin:0; color:#94a3b8; font-size:13px;">Resets at midnight (24h). No ads inside the app.</p>
    <p style="margin:0; color:#cbd5e1; font-size:14px;">Choose a time package (Google Play Billing required on Android release):</p>
    <div id="packList" style="display:flex; flex-direction:column; gap:8px;"></div>
  </div>
</div>

<script>
  const SVI_JEZICI_DEFAULT = {{ languages | tojson }};
  let listaJezika = [...SVI_JEZICI_DEFAULT];

  try {
    const saved = JSON.parse(localStorage.getItem("redosled_jezika") || "null");
    if (Array.isArray(saved) && saved.length > 0) {
      const mapa = new Map(SVI_JEZICI_DEFAULT.map(x => [x[0], x]));
      const uredjena = saved.map(ime => mapa.get(ime)).filter(Boolean);
      const ostali = SVI_JEZICI_DEFAULT.filter(x => !saved.includes(x[0]));
      listaJezika = [...uredjena, ...ostali];
    }
  } catch (e) {}

  let srcLang = localStorage.getItem("zadnji_src") || "English (UK)";
  let dstLang = localStorage.getItem("zadnji_dst") || "German";
  let aktivnaStrana = "src", utisano = false, jacinaZvuka = 1.0;
  const SILENCE_TO_TRANSLATE_MS = 1000;

  const QUICK_CACHE = {
    "English (UK)|Spanish|yes i do": "Sí",
    "English (UK)|French|yes i do": "Oui",
    "English (UK)|German|yes i do": "Ja",
    "English (UK)|Serbian|yes i do": "Da.",
    "English (UK)|French|let's go": "Allons-y !",
    "English (UK)|Spanish|let's go": "¡Vamos!",
    "English (UK)|German|let's go": "Los geht's!",
    "English (UK)|Italian|let's go": "Andiamo!",
    "English (UK)|Portuguese|let's go": "Vamos!",
    "English (UK)|Serbian|let's go": "Idemo!",
    "English (UK)|Arabic|let's go": "هيا بنا",
    "English (UK)|Chinese (Mandarin)|let's go": "我们走吧。",
    "English (UK)|Hindi|let's go": "चलिए।",
    "English (UK)|French|where is the toilet": "Où sont les toilettes ?",
    "English (UK)|German|where is the toilet": "Wo ist die Toilette?",
    "English (UK)|Spanish|where is the toilet": "¿Dónde está el baño?",
    "English (UK)|Italian|where is the toilet": "Dov'è il bagno?",
    "English (UK)|Portuguese|where is the toilet": "Onde fica o banheiro?",
    "English (UK)|Arabic|where is the toilet": "أين الدورة المياه؟",
    "English (UK)|Persian|where is the toilet": "سرویس بهداشتی کجاست؟",
    "English (UK)|Hebrew|where is the toilet": "איפה השירותים?",
    "English (UK)|Serbian|where is the toilet": "Gde je WC?"
  };

  let shownWarn15 = false, shownWarn5 = false;

  function obezbediInstallId() {
    let id = "";
    try {
      id = localStorage.getItem("lt_install_id") || "";
      if (!id) {
        const arr = new Uint8Array(16);
        crypto.getRandomValues(arr);
        id = Array.from(arr, b => b.toString(16).padStart(2, "0")).join("");
        localStorage.setItem("lt_install_id", id);
      }
    } catch (_) {}
    return id;
  }
  const INSTALL_ID = obezbediInstallId();
  let sessionToken = "", tokenRefreshPromise = null, packagesCache = [];

  function napraviNonce() {
    const arr = new Uint8Array(12);
    crypto.getRandomValues(arr);
    return Array.from(arr, b => b.toString(16).padStart(2, "0")).join("");
  }

  async function obezbediToken(forceRefresh = false) {
    if (!forceRefresh && sessionToken) return sessionToken;
    if (tokenRefreshPromise) return tokenRefreshPromise;
    tokenRefreshPromise = (async () => {
      try {
        const headers = { "X-Requested-With": "LiveTranslatorApp" };
        if (INSTALL_ID) headers["X-Install-Id"] = INSTALL_ID;
        const r = await fetch("/session_token", { method: "POST", headers, cache: "no-store" });
        const d = await r.json();
        if (r.ok && d.token) {
          sessionToken = d.token;
          if (Array.isArray(d.packages)) packagesCache = d.packages;
          obradiUpozorenja(d);
          return sessionToken;
        }
      } catch (_) {}
      return "";
    })().finally(() => { tokenRefreshPromise = null; });
    return tokenRefreshPromise;
  }

  async function guardedFetch(url, options = {}, requireReplay = true) {
    let tok = await obezbediToken(false);
    const headers = Object.assign({}, options.headers || {}, {
      "X-Requested-With": "LiveTranslatorApp",
      "X-Session-Token": tok
    });
    if (INSTALL_ID) headers["X-Install-Id"] = INSTALL_ID;
    if (requireReplay) {
      headers["X-Timestamp"] = String(Math.floor(Date.now() / 1000));
      headers["X-Nonce"] = napraviNonce();
    }
    let res = await fetch(url, Object.assign({}, options, { headers, cache: "no-store" }));
    if (res.status === 401) {
      tok = await obezbediToken(true);
      headers["X-Session-Token"] = tok;
      if (requireReplay) {
        headers["X-Timestamp"] = String(Math.floor(Date.now() / 1000));
        headers["X-Nonce"] = napraviNonce();
      }
      res = await fetch(url, Object.assign({}, options, { headers, cache: "no-store" }));
    }
    return res;
  }

  function formatResetTime(sec) {
    const s = Math.max(0, Number(sec || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return `Resets at midnight (in ${h}h ${m}m). No ads inside the app.`;
  }

  function obradiUpozorenja(data) {
    if (!data || !data.warning) return;
    const status = document.getElementById("status");
    if (data.warning === "warn_5m" && !shownWarn5) {
      shownWarn5 = true;
      status.innerText = "Warning: 5 min left on paid balance. Top up soon.";
    } else if (data.warning === "warn_15m" && !shownWarn15) {
      shownWarn15 = true;
      status.innerText = "Notice: 15 min left on paid balance. Top up 15+ min.";
    }
  }

  function otvoriPaywall(packages, resetsInSec = null) {
    const list = packages && packages.length ? packages : packagesCache;
    const box = document.getElementById("packList");
    const info = document.getElementById("paywallResetInfo");
    if (info && resetsInSec !== null) info.innerText = formatResetTime(resetsInSec);
    box.innerHTML = "";
    (list || []).forEach(p => {
      const btn = document.createElement("button");
      btn.className = "pack-btn";
      btn.innerHTML = `<span>${p.label}</span><span>€${p.price_eur} (€${p.per_hour_eur}/h)</span>`;
      btn.onclick = () => {
        document.getElementById("status").innerText = `Selected ${p.label} (€${p.price_eur}). Connect Google Play Billing in Android wrapper.`;
        zatvoriPaywall();
      };
      box.appendChild(btn);
    });
    document.getElementById("paywallModal").classList.add("open");
  }
  function zatvoriPaywall() { document.getElementById("paywallModal").classList.remove("open"); }

  // Avatar stanje + prevlačenje i vraćanje pozicije
  let avatarEnabled = false, avatarExpanded = false, avatarSpeakingActive = false, wakeLockSentinel = null, ttsWatchTimer = null, avatarCustomPos = null;
  function loadAvatarPos() { try { const p = JSON.parse(localStorage.getItem("avatar_pos") || "null"); return p && typeof p.left === "number" && typeof p.top === "number" ? p : null; } catch (_) { return null; } }
  function saveAvatarPos(pos) { try { if (pos) localStorage.setItem("avatar_pos", JSON.stringify(pos)); else localStorage.removeItem("avatar_pos"); } catch (_) {} }
  function resetAvatarPosition() { avatarCustomPos = null; saveAvatarPos(null); applyAvatarBoxLayout(); }
  function syncAvatarVideos() {
    const l = document.getElementById("avatarListenVid"), t = document.getElementById("avatarTalkVid");
    if (!l || !t) return;
    if (!avatarEnabled || document.hidden) { l.pause(); t.pause(); l.style.display = "none"; t.style.display = "none"; return; }
    const speaking = avatarSpeakingActive && !utisano && jacinaZvuka > 0;
    if (speaking) { l.style.display = "none"; t.style.display = "block"; l.pause(); if (t.paused) t.play().catch(() => {}); }
    else { t.style.display = "none"; l.style.display = "block"; t.pause(); if (l.paused) l.play().catch(() => {}); }
  }
  function startTtsWatch() { stopTtsWatch(); if (!("speechSynthesis" in window)) return; ttsWatchTimer = setInterval(() => { const playing = Boolean(window.speechSynthesis.speaking) && !window.speechSynthesis.paused && !utisano && jacinaZvuka > 0; if (playing !== avatarSpeakingActive) setAvatarSpeaking(playing); }, 150); }
  function stopTtsWatch() { if (ttsWatchTimer) { clearInterval(ttsWatchTimer); ttsWatchTimer = null; } }
  async function setAvatarWakeLock(active) { try { if (active && "wakeLock" in navigator) wakeLockSentinel = await navigator.wakeLock.request("screen"); else if (!active && wakeLockSentinel) { await wakeLockSentinel.release(); wakeLockSentinel = null; } } catch (_) {} }
  function applyAvatarBoxLayout() {
    const box = document.getElementById("videoAssistant"), fsBtn = document.getElementById("avatarFsBtn"), resetBtn = document.getElementById("avatarResetBtn");
    if (!box) return;
    if (!avatarEnabled) { document.body.classList.remove("avatar-fs-mode"); avatarExpanded = false; if (fsBtn) fsBtn.innerText = "↗"; box.style.cssText = "display:none; position:fixed; top:112px; right:14px; width:88px; height:128px; border-radius:16px; border:2px solid #4b5563; background:#111827; z-index:999; overflow:hidden; touch-action:none; cursor:grab;"; setAvatarWakeLock(false); syncAvatarVideos(); return; }
    const borderCol = avatarSpeakingActive ? "#22c55e" : "#4b5563";
    if (avatarExpanded) { document.body.classList.add("avatar-fs-mode"); box.style.cssText = "display:block; position:fixed; top:104px; left:14px; right:14px; height:calc(100dvh - 282px); border-radius:20px; border:2px solid " + borderCol + "; background:#111827; z-index:1500; overflow:hidden; touch-action:auto; cursor:default;"; if (fsBtn) fsBtn.innerText = "↙"; if (resetBtn) resetBtn.style.display = "none"; setAvatarWakeLock(true); }
    else { document.body.classList.remove("avatar-fs-mode"); if (!avatarCustomPos) avatarCustomPos = loadAvatarPos(); const posCss = avatarCustomPos ? `left:${Math.round(avatarCustomPos.left)}px; top:${Math.round(avatarCustomPos.top)}px; right:auto;` : `top:112px; right:14px; left:auto;`; box.style.cssText = "display:block; position:fixed; " + posCss + " width:88px; height:128px; border-radius:16px; border:2px solid " + borderCol + "; background:#111827; z-index:999; overflow:hidden; touch-action:none; cursor:grab;"; if (fsBtn) fsBtn.innerText = "↗"; if (resetBtn) resetBtn.style.display = "block"; setAvatarWakeLock(false); }
    syncAvatarVideos();
  }
  (function initAvatarDrag() {
    const box = document.getElementById("videoAssistant");
    if (!box) return;
    let dragging = false, startX = 0, startY = 0, origLeft = 0, origTop = 0;
    box.addEventListener("pointerdown", (e) => { if (!avatarEnabled || avatarExpanded || (e.target && e.target.closest("button"))) return; const r = box.getBoundingClientRect(); dragging = true; startX = e.clientX; startY = e.clientY; origLeft = r.left; origTop = r.top; box.style.cursor = "grabbing"; try { box.setPointerCapture(e.pointerId); } catch (_) {} });
    box.addEventListener("pointermove", (e) => { if (!dragging) return; const r = box.getBoundingClientRect(); const maxL = Math.max(8, window.innerWidth - r.width - 8), maxT = Math.max(8, window.innerHeight - r.height - 8); const nextL = Math.min(maxL, Math.max(8, origLeft + (e.clientX - startX))); const nextT = Math.min(maxT, Math.max(8, origTop + (e.clientY - startY))); avatarCustomPos = { left: nextL, top: nextT }; box.style.left = Math.round(nextL) + "px"; box.style.top = Math.round(nextT) + "px"; box.style.right = "auto"; });
    function endDrag(e) { if (!dragging) return; dragging = false; box.style.cursor = "grab"; if (avatarCustomPos) saveAvatarPos(avatarCustomPos); try { box.releasePointerCapture(e.pointerId); } catch (_) {} }
    box.addEventListener("pointerup", endDrag); box.addEventListener("pointercancel", endDrag);
  })();
  function toggleAvatarEnabled() { avatarEnabled = !avatarEnabled; document.getElementById("avatarToggleBtn").classList.toggle("avatar-on", avatarEnabled); if (!avatarEnabled) { avatarSpeakingActive = false; stopTtsWatch(); } applyAvatarBoxLayout(); }
  function toggleAvatarFullscreen() { if (!avatarEnabled) return; avatarExpanded = !avatarExpanded; applyAvatarBoxLayout(); }
  function setAvatarSpeaking(isSpeaking) { const box = document.getElementById("videoAssistant"); if (!box) return; const active = Boolean(isSpeaking) && avatarEnabled && !utisano && jacinaZvuka > 0; avatarSpeakingActive = active; box.classList.toggle("avatar-speaking", active); box.style.borderColor = active ? "#22c55e" : "#4b5563"; syncAvatarVideos(); }

  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  let recognition = null, snimam = false, finalTranscript = "", interimTranscript = "", silenceTimer = null, liveBubble = null, obradjujemPrevod = false;
  let zavrsavaSe = false, poslednjiPoslatTekst = "", poslednjiPoslatVreme = 0;
  function nadjiJezik(ime) { return SVI_JEZICI_DEFAULT.find(x => x[0] === ime) || SVI_JEZICI_DEFAULT[0]; }
  function nadjiKod(ime) { return nadjiJezik(ime)[1] || "en-GB"; }

  function pomeriNaVrh(ime) {
    const idx = listaJezika.findIndex(x => x[0] === ime);
    if (idx > -1) {
      const [izabrani] = listaJezika.splice(idx, 1);
      listaJezika.unshift(izabrani);
      try {
        localStorage.setItem("redosled_jezika", JSON.stringify(listaJezika.map(x => x[0])));
      } catch (e) {}
    }
  }

  function osveziEkran() { localStorage.setItem("zadnji_src", srcLang); localStorage.setItem("zadnji_dst", dstLang); const s = nadjiJezik(srcLang), d = nadjiJezik(dstLang); document.getElementById("srcEn").innerText = s[0]; document.getElementById("srcNat").innerText = "(" + s[2] + ")"; document.getElementById("dstEn").innerText = d[0]; document.getElementById("dstNat").innerText = "(" + d[2] + ")"; }
  function zameniJezike() { const t = srcLang; srcLang = dstLang; dstLang = t; osveziEkran(); }
  function otvoriPretragu(strana) { if (avatarExpanded) return; aktivnaStrana = strana; document.getElementById("searchInput").value = ""; prikaziListu(listaJezika); document.getElementById("langModal").classList.add("open"); }
  function zatvoriPretragu() { document.getElementById("langModal").classList.remove("open"); }
  function prikaziListu(lista) { const c = document.getElementById("langList"); c.innerHTML = ""; lista.forEach(item => { const d = document.createElement("div"); d.className = "lang-item"; d.innerHTML = `<span>${item[0]}</span><span style="color:#94a3b8;font-size:14px;">(${item[2]})</span>`; d.onclick = () => { if (aktivnaStrana === "src") srcLang = item[0]; else dstLang = item[0]; pomeriNaVrh(item[0]); osveziEkran(); zatvoriPretragu(); }; c.appendChild(d); }); }
  function filtrirajJezike() { const q = document.getElementById("searchInput").value.trim().toLowerCase(); prikaziListu(!q ? listaJezika : listaJezika.filter(i => (i[0] + " " + i[2] + " " + (i[3] || "")).toLowerCase().includes(q))); }
  async function novaPrica() { document.getElementById("chatBox").innerHTML = ""; document.getElementById("status").innerText = "Cleared."; stopTtsWatch(); setAvatarSpeaking(false); await guardedFetch("/reset", { method: "POST" }); }
  async function podeliAplikaciju() { if (navigator.share) { try { await navigator.share({ title: "Live Translator AI", url: window.location.href }); } catch (_) {} } }
  function dodajPoruku(tekst, klasa, jezik = null) {
    const div = document.createElement("div");
    div.className = "bubble " + klasa;
    const span = document.createElement("div");
    span.innerText = tekst;
    div.appendChild(span);
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "copy-btn";
    copyBtn.title = "Copy message";
    copyBtn.innerText = "📋";
    copyBtn.onclick = async (e) => {
      e.stopPropagation();
      const zaKopiranje = span.innerText.replace(/^📷\\s*/, "");
      let ok = false;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(zaKopiranje);
          ok = true;
        }
      } catch (_) {}
      if (!ok) {
        try {
          const ta = document.createElement("textarea");
          ta.value = zaKopiranje;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          ta.focus();
          ta.select();
          ok = document.execCommand("copy");
          document.body.removeChild(ta);
        } catch (_) {}
      }
      if (ok) {
        copyBtn.innerText = "✓";
        setTimeout(() => { copyBtn.innerText = "📋"; }, 1200);
      }
    };
    div.appendChild(copyBtn);
    if (klasa === "src" && !tekst.startsWith("📷 ")) { const h = document.createElement("div"); h.className = "edit-hint"; h.innerText = "Tap to edit word"; div.appendChild(h); div.onclick = async () => { ocistiTajmer(); const n = prompt("Edit text:", span.innerText); if (n && n.trim() && n.trim() !== span.innerText) { span.innerText = n.trim(); await prevediIProcitaj(n.trim(), srcLang, dstLang, false); } }; }
    if (klasa === "dst" && jezik) { const b = document.createElement("button"); b.className = "speak-btn"; b.innerHTML = "🔊 Listen again"; b.onclick = () => procitaj(tekst, jezik); div.appendChild(b); }
    const box = document.getElementById("chatBox");
    box.appendChild(div);
    box.scrollTop = box.scrollHeight;
  }
  function procitaj(tekst, jezik, onDone = null) {
    const cist = (tekst || "").trim();
    if (!cist || utisano || jacinaZvuka <= 0 || !("speechSynthesis" in window)) {
      stopTtsWatch();
      setAvatarSpeaking(false);
      if (onDone) onDone();
      return;
    }
    try {
      const synth = window.speechSynthesis;
      if (synth.speaking || synth.pending) synth.cancel();

      const u = new SpeechSynthesisUtterance(cist);
      u.lang = nadjiKod(jezik);
      u.volume = jacinaZvuka;
      u.rate = 1.05;

      let zavrseno = false;
      const kraj = () => {
        if (zavrseno) return;
        zavrseno = true;
        stopTtsWatch();
        setAvatarSpeaking(false);
        if (onDone) onDone();
      };

      u.onstart = () => { setAvatarSpeaking(true); startTtsWatch(); };
      u.onend = kraj;
      u.onerror = kraj;

      setAvatarSpeaking(true);
      synth.speak(u);
      if (synth.paused) synth.resume();
      startTtsWatch();
    } catch (_) {
      stopTtsWatch();
      setAvatarSpeaking(false);
      if (onDone) onDone();
    }
  }
  function ocistiTajmer() { if (silenceTimer) { clearTimeout(silenceTimer); silenceTimer = null; } }
  function ukloniLivePreview() { if (liveBubble && liveBubble.parentNode) liveBubble.parentNode.removeChild(liveBubble); liveBubble = null; }
  function azurirajLivePreview(tekst) { if (!tekst) return ukloniLivePreview(); const box = document.getElementById("chatBox"); if (!liveBubble) { liveBubble = document.createElement("div"); liveBubble.className = "bubble src live-preview"; box.appendChild(liveBubble); } liveBubble.innerText = tekst; box.scrollTop = box.scrollHeight; }
  function postaviDugmeTalk() { const b = document.getElementById("micBtn"); b.classList.remove("recording"); b.innerText = "🎤 TALK"; }
  function postaviDugmeStop() { const b = document.getElementById("micBtn"); b.classList.add("recording"); b.innerText = "⏹ STOP"; }

  async function prevediIProcitaj(tekst, izvorJezik, ciljniJezik, dodajIzvor = true) {
    const cist = (tekst || "").trim().slice(0, 1500);
    if (!cist || obradjujemPrevod) return;
    const sada = Date.now();
    if (dodajIzvor && cist === poslednjiPoslatTekst && (sada - poslednjiPoslatVreme) < 3500) return;
    obradjujemPrevod = true;
    if (dodajIzvor) { poslednjiPoslatTekst = cist; poslednjiPoslatVreme = sada; }
    const status = document.getElementById("status");
    status.innerText = "Translating...";
    if (dodajIzvor) dodajPoruku(cist, "src");
    const kKey = `${izvorJezik}|${ciljniJezik}|${cist.toLowerCase()}`;
    if (QUICK_CACHE[kKey]) {
      const prevod = QUICK_CACHE[kKey];
      dodajPoruku(prevod, "dst", ciljniJezik);
      status.innerText = "Speaking...";
      procitaj(prevod, ciljniJezik, () => { status.innerText = "Done."; });
      obradjujemPrevod = false;
      return;
    }
    try {
      const res = await guardedFetch("/translate_text", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text: cist, src: izvorJezik, dst: ciljniJezik }) });
      const data = await res.json();
      if (data.error) {
        if (data.code === "TRIAL_EXHAUSTED") {
          status.innerText = formatResetTime(data.resets_in_seconds);
          otvoriPaywall(data.packages, data.resets_in_seconds);
        } else status.innerText = "Error: " + data.error;
        return;
      }
      const prevod = (data.translated || "").trim();
      if (!prevod) { status.innerText = "No translation."; return; }
      dodajPoruku(prevod, "dst", ciljniJezik);
      status.innerText = "Speaking...";
      procitaj(prevod, ciljniJezik, () => {
        status.innerText = "Done.";
        obradiUpozorenja(data);
      });
    } catch (e) { status.innerText = "Network error: " + e.message; }
    finally { obradjujemPrevod = false; }
  }

  async function zavrsiIZapocniPrevod() {
    if (zavrsavaSe) return;
    if (!snimam && !finalTranscript && !interimTranscript) return;
    zavrsavaSe = true;
    snimam = false;
    ocistiTajmer();
    postaviDugmeTalk();
    const zaPrevod = (finalTranscript + " " + interimTranscript).trim();
    finalTranscript = "";
    interimTranscript = "";
    ukloniLivePreview();
    if (recognition) {
      const rec = recognition;
      recognition = null;
      rec.onresult = null;
      rec.onend = null;
      rec.onerror = null;
      try { rec.stop(); } catch (_) {}
    }
    try {
      if (zaPrevod) await prevediIProcitaj(zaPrevod, srcLang, dstLang, true);
    } finally {
      zavrsavaSe = false;
    }
  }
  function ugasiSve(poruka = "Stopped.") { snimam = false; zavrsavaSe = false; ocistiTajmer(); finalTranscript = ""; interimTranscript = ""; ukloniLivePreview(); if (recognition) { const rec = recognition; recognition = null; rec.onresult = null; rec.onend = null; rec.onerror = null; try { rec.abort(); } catch (_) {} } stopTtsWatch(); setAvatarSpeaking(false); try { if (window.speechSynthesis) window.speechSynthesis.cancel(); } catch (_) {} postaviDugmeTalk(); document.getElementById("status").innerText = poruka; }
  async function pokreniSlusanje() { if (!SpeechRecognition) return; ugasiSve("Starting microphone..."); finalTranscript = ""; interimTranscript = ""; snimam = true; postaviDugmeStop(); recognition = new SpeechRecognition(); recognition.lang = nadjiKod(srcLang); recognition.interimResults = true; recognition.onresult = (e) => { const t = e.results[e.results.length - 1][0].transcript.trim(); finalTranscript = t; azurirajLivePreview(t); ocistiTajmer(); silenceTimer = setTimeout(zavrsiIZapocniPrevod, SILENCE_TO_TRANSLATE_MS); }; recognition.onend = () => { if (snimam && !zavrsavaSe) zavrsiIZapocniPrevod(); }; recognition.start(); }
  async function toggleSnimanje() { if (!snimam) await pokreniSlusanje(); else await zavrsiIZapocniPrevod(); }
  document.addEventListener("visibilitychange", () => { if (document.hidden) ugasiSve("Paused."); else syncAvatarVideos(); });
  window.addEventListener("pagehide", () => ugasiSve("Paused."));
  window.addEventListener("pageshow", () => { ugasiSve("Ready. Tap TALK to speak."); syncAvatarVideos(); });
  async function posaljiSliku(input) {
    if (!input.files || !input.files[0]) return;
    const status = document.getElementById("status");
    status.innerText = "Reading & translating photo...";
    try {
      const file = input.files[0];
      const slika = await new Promise((resolve) => {
        const url = URL.createObjectURL(file);
        const img = new Image();
        img.onload = () => {
          URL.revokeObjectURL(url);
          try {
            const maxSide = 1600;
            let w = img.naturalWidth || img.width;
            let h = img.naturalHeight || img.height;
            if (!w || !h) { resolve(file); return; }
            if (w <= maxSide && h <= maxSide && file.size <= 1500000 && (file.type === "image/jpeg" || file.type === "image/png" || file.type === "image/webp")) {
              resolve(file);
              return;
            }
            if (w > maxSide || h > maxSide) {
              const scale = maxSide / Math.max(w, h);
              w = Math.max(1, Math.round(w * scale));
              h = Math.max(1, Math.round(h * scale));
            }
            const canvas = document.createElement("canvas");
            canvas.width = w;
            canvas.height = h;
            const ctx = canvas.getContext("2d");
            ctx.fillStyle = "#ffffff";
            ctx.fillRect(0, 0, w, h);
            ctx.drawImage(img, 0, 0, w, h);
            canvas.toBlob((blob) => resolve(blob || file), "image/jpeg", 0.85);
          } catch (_) {
            resolve(file);
          }
        };
        img.onerror = () => {
          URL.revokeObjectURL(url);
          resolve(file);
        };
        img.src = url;
      });
      const fd = new FormData();
      fd.append("image", slika, (slika instanceof File && slika.name) ? slika.name : "photo.jpg");
      fd.append("dst", dstLang);
      const res = await guardedFetch("/translate_image", { method: "POST", body: fd });
      let data = null;
      try { data = await res.json(); } catch (_) {}
      if (!res.ok || !data || data.error) {
        if (data && data.code === "TRIAL_EXHAUSTED") otvoriPaywall(data.packages, data.resets_in_seconds);
        else status.innerText = "Error: " + ((data && data.error) ? data.error : ("HTTP " + res.status));
        return;
      }
      const orig = (data.original || "").trim();
      const prevod = (data.translated || "").trim();
      if (!orig && !prevod) { status.innerText = "No text found on photo."; return; }
      dodajPoruku("📷 " + (orig || "Photo text"), "src");
      if (prevod) {
        dodajPoruku(prevod, "dst", dstLang);
        status.innerText = "Done.";
        obradiUpozorenja(data);
        procitaj(prevod, dstLang);
      } else {
        status.innerText = "No translation.";
      }
    } catch (e) {
      status.innerText = "Network error: " + e.message;
    } finally {
      input.value = "";
    }
  }
  async function posaljiTekst() { const i = document.getElementById("manualTextInput"); const t = i.value.trim(); if (!t) return; i.value = ""; await prevediIProcitaj(t, srcLang, dstLang, true); }
  function toggleMute() { utisano = !utisano; document.getElementById("muteBtn").innerText = utisano ? "🔇" : "🔊"; if (utisano) { stopTtsWatch(); setAvatarSpeaking(false); if (window.speechSynthesis) window.speechSynthesis.cancel(); } else syncAvatarVideos(); }
  function promeniJacinu(v) { jacinaZvuka = parseFloat(v); utisano = (jacinaZvuka === 0); document.getElementById("muteBtn").innerText = utisano ? "🔇" : "🔊"; }

  osveziEkran();
  obezbediToken(false).then(() => guardedFetch("/quota", { method: "GET" }, false).then(r => r.json()).then(d => {
    if (d && Array.isArray(d.packages)) packagesCache = d.packages;
    obradiUpozorenja(d);
  }).catch(() => {}));
</script>
</body>
</html>
"""

@app.route("/")
def index():
    return render_template_string(HTML_STRANICA, languages=LANGUAGES)

@app.route("/reset", methods=["POST"])
def reset():
    _, guard_err = _guard_api_request(0, consume_quota=False)
    if guard_err:
        return guard_err
    return jsonify({"ok": True})

@app.route("/translate_image", methods=["POST"])
def translate_image():
    client_hash, guard_err = _guard_api_request(EST_SEC_PER_IMAGE_REQ)
    if guard_err:
        return guard_err
    image_file = request.files.get("image")
    dst = (request.form.get("dst") or "German")[:60]
    if not image_file:
        _refund_trial(client_hash, EST_SEC_PER_IMAGE_REQ)
        return jsonify({"error": "No image file."}), 400
    mime = (image_file.mimetype or image_file.content_type or "image/jpeg").split(";", 1)[0].strip().lower()
    if mime == "image/jpg":
        mime = "image/jpeg"
    if mime not in ALLOWED_IMAGE_MIMES:
        _refund_trial(client_hash, EST_SEC_PER_IMAGE_REQ)
        return jsonify({"error": "Unsupported image type."}), 400
    image_bytes = image_file.read(MAX_IMAGE_BYTES + 1)
    if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
        _refund_trial(client_hash, EST_SEC_PER_IMAGE_REQ)
        return jsonify({"error": "Invalid or oversized image."}), 413
    try:
        deadline = time.monotonic() + 26
        contents = [
            types.Part.from_bytes(data=image_bytes, mime_type=mime),
            f"Extract all visible text from this image accurately, then translate it into natural, fluent, idiomatic {dst} as used by native speakers worldwide. "
            f"Preserve exact meaning without inventing verbs or actions not in the source. "
            f"For Serbian, use Latin script unless Cyrillic is explicitly requested. "
            f"Native script only (for Hindi, Devanagari only). "
            f"If there is no readable text in the image, reply ONLY with EMPTY. "
            f"Otherwise reply EXACTLY in this format:\nORIGINAL:\n<extracted text>\n<<<TRANSLATION>>>\n<translated text>"
        ]
        odgovor = None
        for pokusaj in range(2):
            rem_ms = max(5000, min(20000, int((deadline - time.monotonic()) * 1000)))
            try:
                odgovor = client.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    contents=contents,
                    config=types.GenerateContentConfig(http_options=types.HttpOptions(timeout=rem_ms))
                )
                break
            except Exception as e:
                if pokusaj < 1 and time.monotonic() + 5 < deadline and ("503" in str(e) or "UNAVAILABLE" in str(e) or "429" in str(e)):
                    time.sleep(0.35)
                    continue
                raise e
        raw = (odgovor.text or "").strip() if odgovor else ""
        q_state = _read_quota_state(client_hash)
        if not raw or raw.upper() == "EMPTY":
            return jsonify({"original": "", "translated": "", **q_state})
        if "<<<TRANSLATION>>>" in raw:
            orig_part, trans_part = raw.split("<<<TRANSLATION>>>", 1)
            orig_part = re.sub(r"^\s*ORIGINAL:\s*", "", orig_part, count=1, flags=re.IGNORECASE).strip()
            return jsonify({
                "original": orig_part,
                "translated": trans_part.strip(),
                **q_state
            })
        tekst = raw[:MAX_TEXT_CHARS]
        odgovor_prevod = pozovi_gemini(
            f"Translate into natural, fluent, idiomatic {dst} as used by native speakers worldwide. "
            f"Preserve exact meaning without inventing verbs or actions not in the source. "
            f"For Serbian, use Latin script unless Cyrillic is explicitly requested. "
            f"Native script only (for Hindi, Devanagari only). Output ONLY the translation.\n\n{tekst}"
        )
        return jsonify({
            "original": tekst,
            "translated": (odgovor_prevod.text or "").strip(),
            **q_state
        })
    except Exception:
        _refund_trial(client_hash, EST_SEC_PER_IMAGE_REQ)
        app.logger.exception("Image translation failed")
        return jsonify({"error": "Translation service temporarily unavailable."}), 500

@app.route("/translate_text", methods=["POST"])
def translate_text():
    client_hash, guard_err = _guard_api_request(EST_SEC_PER_TEXT_REQ)
    if guard_err:
        return guard_err
    data = request.get_json(silent=True) or {}
    tekst = (data.get("text") or "").strip()
    src = (data.get("src") or "English (UK)")[:60]
    dst = (data.get("dst") or "German")[:60]
    if not tekst or len(tekst) > MAX_TEXT_CHARS:
        _refund_trial(client_hash, EST_SEC_PER_TEXT_REQ)
        return jsonify({"error": "Invalid text length."}), 400
    cached = _cache_get(src, dst, tekst)
    if cached:
        q_state = _read_quota_state(client_hash)
        return jsonify({"translated": cached, **q_state})
    try:
        dst_rule = "clear standard English (SG context)" if dst == "Singapore" else dst
        odgovor = pozovi_gemini(
            f"Strict interpreter from {src} to {dst_rule}. Output ONLY the translation in {dst_rule}, never {src}. "
            f"Fix STT typos. Neutral origin (never assume Serbia). "
            f"For 'yes I do'/'yes I am', output neutral confirmation only (never 'imam'/'radim'). "
            f"For 'let's go' in French output 'Allons-y !'. "
            f"For transfer/reload commands ('pretovariti', 'prebaciti na drugu paletu'), use natural transfer/relocate phrasing in {dst_rule}, not 'load again'. "
            f"Serbian: Latin unless Cyrillic asked. Hindi: Devanagari ('पैलेट' for pallet).\n\n{tekst}"
        )
        prevod = (odgovor.text or "").strip()
        if prevod:
            _cache_set(src, dst, tekst, prevod)
        q_state = _read_quota_state(client_hash)
        return jsonify({
            "translated": prevod,
            **q_state
        })
    except Exception:
        _refund_trial(client_hash, EST_SEC_PER_TEXT_REQ)
        app.logger.exception("Text translation failed")
        return jsonify({"error": "Translation service temporarily unavailable."}), 500

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
