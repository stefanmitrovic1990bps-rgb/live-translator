import os
import time
import hmac
import hashlib
import base64
import sqlite3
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

# Besplatna proba u sekundama (npr. 180s = 3 min; možeš promeniti preko FREE_TRIAL_SECONDS)
FREE_TRIAL_SECONDS = int(os.environ.get("FREE_TRIAL_SECONDS", "180"))
EST_SEC_PER_TEXT_REQ = 6
EST_SEC_PER_IMAGE_REQ = 12
TRIAL_DB_PATH = os.environ.get("TRIAL_DB_PATH", "trial_usage.sqlite3")

# Limiti zaštite od zloupotrebe i nenamernog trošenja kvote
MAX_TEXT_CHARS = 1500
MAX_IMAGE_BYTES = 4 * 1024 * 1024
ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
RATE_LIMIT_WINDOW_SEC = 60
MAX_REQ_PER_IP_PER_MIN = 45
MAX_REQ_PER_TOKEN_PER_MIN = 35
REQUEST_TIMEOUT_SEC = 20

# Samo kratkotrajni brojači u RAM-u (NE čuvaju nikakav tekst, glas ni prepisku)
_ip_hits = defaultdict(deque)
_token_hits = defaultdict(deque)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_IMAGE_BYTES + 64 * 1024

def _init_trial_db():
    conn = sqlite3.connect(TRIAL_DB_PATH)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trial_quotas (
                id_hash TEXT PRIMARY KEY,
                used_seconds INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            )
            """
        )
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
    # Zahteva validan X-Install-Id (bez fallbacka na novi token)
    install_id = (request.headers.get("X-Install-Id") or "").strip()
    if len(install_id) < 16 or len(install_id) > 128:
        return None
    return _hash_trial_key(f"inst:{install_id}")

def _check_and_consume_trial(client_hash: str, add_seconds: int) -> tuple[bool, int]:
    now = int(time.time())
    conn = sqlite3.connect(TRIAL_DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute(
            "SELECT used_seconds FROM trial_quotas WHERE id_hash = ?",
            (client_hash,)
        ).fetchone()
        used = int(row[0]) if row else 0
        if used + add_seconds > FREE_TRIAL_SECONDS:
            conn.commit()
            return False, max(0, FREE_TRIAL_SECONDS - used)
        new_used = used + add_seconds
        cur.execute(
            """
            INSERT INTO trial_quotas (id_hash, used_seconds, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(id_hash) DO UPDATE SET
                used_seconds = excluded.used_seconds,
                updated_at = excluded.updated_at
            """,
            (client_hash, new_used, now)
        )
        conn.commit()
        return True, max(0, FREE_TRIAL_SECONDS - new_used)
    finally:
        conn.close()

def _refund_trial(client_hash: str, refund_seconds: int):
    if not client_hash or refund_seconds <= 0:
        return
    now = int(time.time())
    conn = sqlite3.connect(TRIAL_DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        row = cur.execute(
            "SELECT used_seconds FROM trial_quotas WHERE id_hash = ?",
            (client_hash,)
        ).fetchone()
        if row:
            new_used = max(0, int(row[0]) - refund_seconds)
            cur.execute(
                "UPDATE trial_quotas SET used_seconds = ?, updated_at = ? WHERE id_hash = ?",
                (new_used, now, client_hash)
            )
        conn.commit()
    finally:
        conn.close()

def _read_remaining_trial(client_hash: str | None) -> int:
    if not client_hash:
        return 0
    conn = sqlite3.connect(TRIAL_DB_PATH)
    try:
        row = conn.execute(
            "SELECT used_seconds FROM trial_quotas WHERE id_hash = ?",
            (client_hash,)
        ).fetchone()
        used = int(row[0]) if row else 0
        return max(0, FREE_TRIAL_SECONDS - used)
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

def _guard_api_request(cost_seconds: int, consume_quota: bool = True):
    # Provera X-Requested-With i Origin/Referer (osnovna anti-script/CSRF zaštita)
    if request.headers.get("X-Requested-With") != "LiveTranslatorApp":
        return None, (jsonify({"error": "Unauthorized client."}), 401)

    origin = request.headers.get("Origin") or ""
    host_url = request.host_url.rstrip("/")
    if origin and not origin.startswith(host_url):
        return None, (jsonify({"error": "Invalid origin."}), 403)

    token = request.headers.get("X-Session-Token", "")
    if not _verify_session_token(token):
        return None, (jsonify({"error": "Invalid or expired session token."}), 401)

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
        allowed, remaining = _check_and_consume_trial(client_hash, cost_seconds)
        if not allowed:
            return None, (jsonify({
                "error": "Free trial minutes exhausted.",
                "code": "TRIAL_EXHAUSTED",
                "remaining_seconds": remaining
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
    if request.headers.get("X-Requested-With") != "LiveTranslatorApp":
        return jsonify({"error": "Unauthorized."}), 401
    now = time.monotonic()
    ip = _client_ip()
    if not _check_rate_limit(_ip_hits, "tok_" + ip, 30, now):
        return jsonify({"error": "Too many token requests."}), 429
    tok = _issue_session_token()
    client_hash = _get_trial_client_id(tok)
    remaining = _read_remaining_trial(client_hash)
    return jsonify({
        "token": tok,
        "expires_in": TOKEN_TTL_SECONDS,
        "remaining_seconds": remaining
    })

# Format: (Engleski naziv, BCP-47 kod, Maternji naziv, Dodatne ključne reči za pretragu)
LANGUAGES = [
    ("English (UK)", "en-GB", "British English", "engleski britanski uk united kingdom england britain"),
    ("English (US)", "en-US", "American English", "engleski americki us usa united states america"),
    ("English (AU)", "en-AU", "Australian English", "engleski australijski au australia"),
    ("German", "de-DE", "Deutsch", "nemacki nemacka germany"),
    ("Chinese (Mandarin)", "zh-CN", "中文", "kineski kina china mandarin"),
    ("Serbian", "sr-RS", "Srpski", "srpski srbija serbia"),
    ("Spanish", "es-ES", "Español", "spanski spanija spain"),
    ("French", "fr-FR", "Français", "francuski francuska france"),
    ("Italian", "it-IT", "Italiano", "italijanski italija italy"),
    ("Portuguese", "pt-PT", "Português", "portugalski portugal brazil"),
    ("Russian", "ru-RU", "Русский", "ruski rusija russia"),
    ("Arabic", "ar-SA", "العربية", "arapski"),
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

# Pomoćna funkcija sa automatskim ponovnim pokušajem kod 503/429 greške i timeout zaštitom
def pozovi_gemini(contents):
    deadline = time.monotonic() + REQUEST_TIMEOUT_SEC
    for pokusaj in range(3):
        try:
            return client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=contents,
                config=types.GenerateContentConfig(http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_SEC * 1000))
            )
        except Exception as e:
            if pokusaj < 2 and time.monotonic() < deadline and ("503" in str(e) or "UNAVAILABLE" in str(e) or "429" in str(e)):
                time.sleep(1.2)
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

  /* Dva velika kvadratna dugmeta: levo zeleno, desno plavo */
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

  /* Red 1: dugačko dugme za zamenu jezika */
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
    transition: background 0.15s, transform 0.1s;
  }
  .swap-bar-btn:active { background: #334155; transform: scale(0.98); }

  /* Red 2: deljenje levo, kamera desno */
  .media-row {
    display: flex;
    gap: 8px;
    margin-bottom: 8px;
  }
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
    transition: background 0.15s, transform 0.1s;
  }
  .media-btn:active { background: #334155; transform: scale(0.98); }

  .chat-box { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 10px; padding-bottom: 12px; }
  .bubble { padding: 13px 15px; border-radius: 16px; line-height: 1.4; font-size: 17px; word-break: break-word; }
  .src { background: #1e293b; color: #e2e8f0; align-self: flex-start; max-width: 90%; cursor: pointer; }
  .src.live-preview { border: 1px dashed #38bdf8; color: #bae6fd; font-style: italic; }
  .dst { background: #065f46; color: #ecfdf5; align-self: flex-end; max-width: 90%; font-weight: 500; }
  .speak-btn { background: transparent; border: none; color: #a7f3d0; font-size: 14px; cursor: pointer; padding: 6px 0 0 0; margin-top: 4px; display: inline-flex; align-items: center; gap: 6px; }
  .speak-btn:active { transform: scale(0.95); opacity: 0.8; }
  .edit-hint { font-size: 11px; color: #64748b; margin-top: 4px; }

  .status { text-align: center; color: #94a3b8; font-size: 13px; margin-bottom: 6px; min-height: 18px; }

  /* Red 3: zvuk i tekstualni unos */
  .text-row {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-bottom: 8px;
  }

  /* Red 4: maska, korpa i ogromno zeleno TALK dugme */
  .controls {
    display: flex;
    gap: 8px;
    align-items: center;
    justify-content: center;
    padding-bottom: 6px;
  }
  .mic-btn {
    flex: 1;
    min-width: 0;
    height: 70px;
    border-radius: 35px;
    border: none;
    background: #22c55e;
    color: #052e16;
    font-size: 22px;
    font-weight: 800;
    cursor: pointer;
    transition: 0.2s;
  }
  .mic-btn.recording { background: #ef4444; color: white; animation: pulse 1.2s infinite; }
  .icon-btn { width: 52px; height: 52px; border-radius: 26px; border: none; background: #334155; color: #f8fafc; font-size: 20px; cursor: pointer; flex-shrink: 0; }
  .icon-btn:active { background: #475569; transform: scale(0.95); }
  .icon-btn.avatar-on { background: #16a34a; color: #ffffff; }
  @keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.72; } 100% { opacity: 1; } }

  /* Režim velikog avatara: jezici na vrhu (zaključani), ⇄ i TALK uvek vidljivi */
  body.avatar-fs-mode .top-bar {
    position: fixed;
    top: 14px;
    left: 14px;
    right: 14px;
    z-index: 2500 !important;
    margin-bottom: 0;
    pointer-events: none;
  }
  body.avatar-fs-mode .lang {
    cursor: default;
    opacity: 0.96;
  }
  body.avatar-fs-mode .lang-hint { display: none; }
  body.avatar-fs-mode .chat-box,
  body.avatar-fs-mode .media-row,
  body.avatar-fs-mode .text-row,
  body.avatar-fs-mode #avatarToggleBtn,
  body.avatar-fs-mode #clearHistoryBtn {
    display: none !important;
  }
  body.avatar-fs-mode .status {
    position: fixed;
    left: 14px;
    right: 14px;
    bottom: 98px;
    z-index: 2500 !important;
    background: rgba(15, 23, 42, 0.8);
    border-radius: 10px;
    padding: 4px 8px;
    margin: 0 !important;
  }
  body.avatar-fs-mode .swap-bar-btn {
    position: fixed;
    left: 14px;
    right: 14px;
    bottom: 132px;
    width: auto;
    z-index: 2500 !important;
    margin: 0 !important;
  }
  body.avatar-fs-mode .controls {
    position: fixed;
    left: 14px;
    right: 14px;
    bottom: 14px;
    z-index: 2500 !important;
    padding-bottom: 0 !important;
  }

  /* Video avatar: listen ide uvek kad je uključen, talk samo dok se čuje glas */
  #avatarStage {
    position: relative;
    width: 100%;
    height: 100%;
    overflow: hidden;
  }
  .avatar-vid {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: cover;
    object-position: 50% 20%;
    display: none;
  }

  .voice-wave {
    position: absolute;
    left: 50%;
    bottom: 14%;
    transform: translateX(-50%);
    display: none;
    align-items: center;
    gap: 4px;
    padding: 6px 12px;
    border-radius: 999px;
    background: rgba(15, 23, 42, 0.72);
    backdrop-filter: blur(4px);
    pointer-events: none;
    z-index: 3;
  }
  .avatar-speaking .voice-wave { display: inline-flex; }
  .voice-wave span {
    width: 4px;
    height: 10px;
    border-radius: 999px;
    background: #4ade80;
    animation: waveBar 0.7s infinite ease-in-out;
  }
  .voice-wave span:nth-child(2) { animation-delay: 0.12s; height: 16px; }
  .voice-wave span:nth-child(3) { animation-delay: 0.24s; height: 12px; }
  .voice-wave span:nth-child(4) { animation-delay: 0.36s; height: 16px; }
  .voice-wave span:nth-child(5) { animation-delay: 0.48s; height: 10px; }
  @keyframes waveBar {
    0%, 100% { transform: scaleY(0.5); opacity: 0.65; }
    50% { transform: scaleY(1.35); opacity: 1; }
  }

  /* Prozor sa lupom za izbor jezika */
  .modal { display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.95); z-index: 3000; flex-direction: column; padding: 16px; }
  .modal.open { display: flex; }
  .modal-header { display: flex; gap: 8px; margin-bottom: 12px; }
  .search-input { flex: 1; padding: 12px 14px; border-radius: 12px; border: 1px solid #3b82f6; background: #1e293b; color: white; font-size: 16px; outline: none; }
  .close-btn { padding: 0 16px; border-radius: 12px; border: none; background: #334155; color: white; font-size: 18px; cursor: pointer; }
  .lang-list { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 6px; }
  .lang-item { padding: 14px 16px; background: #1e293b; border-radius: 10px; font-size: 16px; cursor: pointer; display: flex; justify-content: space-between; align-items: center; }
  .lang-item:active { background: #2563eb; }
  .lang-item-native { color: #94a3b8; font-size: 14px; }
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

<!-- Red 1: zamena jezika -->
<button class="swap-bar-btn" onclick="zameniJezike()" title="Swap languages">⇄</button>

<!-- Red 2: deljenje levo, kamera desno -->
<div class="media-row">
  <button class="media-btn" type="button" onclick="podeliAplikaciju()" title="Share app">📤</button>
  <button class="media-btn" type="button" onclick="document.getElementById('imgMenu').style.display='flex'" title="Camera or Gallery">📷</button>
</div>

<!-- Red 3: zvuk i tekstualni unos -->
<div class="text-row">
  <button class="icon-btn" id="muteBtn" onclick="toggleMute()" title="Mute/Unmute" style="flex-shrink:0;">🔊</button>
  <input id="volSlider" type="range" min="0" max="1" step="0.1" value="1" oninput="promeniJacinu(this.value)" title="Volume" style="width:68px; accent-color:#22c55e; flex-shrink:0;">
  <input id="manualTextInput" type="text" placeholder="Type text to translate..." onkeydown="if(event.key==='Enter') posaljiTekst()" style="flex:1; min-width:0; padding:12px 14px; border-radius:20px; border:none; background:#1e293b; color:white; font-size:15px; outline:none;">
  <button onclick="posaljiTekst()" style="width:44px; height:44px; border-radius:50%; border:none; background:#22c55e; color:#052e16; font-size:18px; flex-shrink:0;">➤</button>
</div>

<!-- Red 4: maska, korpa i ogromno zeleno TALK dugme -->
<div class="controls">
  <button class="icon-btn" id="avatarToggleBtn" type="button" onclick="toggleAvatarEnabled()" title="Toggle Avatar">🎭</button>
  <button class="icon-btn" id="clearHistoryBtn" type="button" onclick="novaPrica()" title="Clear history">🗑️</button>
  <button class="mic-btn" id="micBtn" onclick="toggleSnimanje()">🎤 TALK</button>
</div>

<input type="file" id="cameraInput" accept="image/*" capture="environment" style="display:none" onchange="posaljiSliku(this); document.getElementById('imgMenu').style.display='none';">
<input type="file" id="galleryInput" accept="image/*" style="display:none" onchange="posaljiSliku(this); document.getElementById('imgMenu').style.display='none';">
<div id="imgMenu" onclick="this.style.display='none'" style="display:none; position:fixed; inset:0; background:rgba(0,0,0,0.65); z-index:9999; align-items:center; justify-content:center; gap:15px;">
  <button onclick="event.stopPropagation(); document.getElementById('cameraInput').click();" style="padding:18px 24px; font-size:18px; border-radius:12px; border:none; background:#16a34a; color:white;">📷 Kamera</button>
  <button onclick="event.stopPropagation(); document.getElementById('galleryInput').click();" style="padding:18px 24px; font-size:18px; border-radius:12px; border:none; background:#2563eb; color:white;">🖼️ Galerija</button>
</div>

<div id="videoAssistant" style="display:none; position:fixed; top:112px; right:14px; width:88px; height:128px; border-radius:16px; border:2px solid #4b5563; background:#111827; z-index:999; overflow:hidden; touch-action:none; cursor:grab;">
  <div id="avatarStage">
    <video id="avatarListenVid" class="avatar-vid" src="/avatar_listen.mp4" loop muted playsinline preload="auto"></video>
    <video id="avatarTalkVid" class="avatar-vid" src="/avatar_talk.mp4" loop muted playsinline preload="auto"></video>
  </div>
  <div class="voice-wave" aria-hidden="true">
    <span></span><span></span><span></span><span></span><span></span>
  </div>
  <button id="avatarResetBtn" type="button" onclick="event.stopPropagation(); resetAvatarPosition();" title="Reset position" style="position:absolute; left:6px; bottom:6px; border:none; border-radius:999px; background:rgba(0,0,0,0.65); color:#fff; width:28px; height:28px; cursor:pointer; z-index:4;">↺</button>
  <button id="avatarFsBtn" type="button" onclick="event.stopPropagation(); toggleAvatarFullscreen();" title="Fullscreen" style="position:absolute; right:6px; bottom:6px; border:none; border-radius:999px; background:rgba(0,0,0,0.65); color:#fff; width:28px; height:28px; cursor:pointer; z-index:4;">↗</button>
</div>

<div class="modal" id="langModal">
  <div class="modal-header">
    <input type="text" class="search-input" id="searchInput" placeholder="🔍 Search (e.g. German, Deutsch, Nemačka)..." oninput="filtrirajJezike()">
    <button class="close-btn" onclick="zatvoriPretragu()">✕</button>
  </div>
  <div class="lang-list" id="langList"></div>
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
  if (!SVI_JEZICI_DEFAULT.find(x => x[0] === srcLang)) srcLang = "English (UK)";
  if (!SVI_JEZICI_DEFAULT.find(x => x[0] === dstLang)) dstLang = "German";

  let aktivnaStrana = "src";
  let utisano = false;
  let jacinaZvuka = 1.0;
  const SILENCE_TO_TRANSLATE_MS = 1000;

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

  let sessionToken = "";
  let tokenRefreshPromise = null;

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
          return sessionToken;
        }
      } catch (_) {}
      return "";
    })().finally(() => {
      tokenRefreshPromise = null;
    });
    return tokenRefreshPromise;
  }

  async function guardedFetch(url, options = {}) {
    let tok = await obezbediToken(false);
    const headers = Object.assign({}, options.headers || {}, {
      "X-Requested-With": "LiveTranslatorApp",
      "X-Session-Token": tok
    });
    if (INSTALL_ID) headers["X-Install-Id"] = INSTALL_ID;
    let res = await fetch(url, Object.assign({}, options, { headers, cache: "no-store" }));
    if (res.status === 401) {
      tok = await obezbediToken(true);
      headers["X-Session-Token"] = tok;
      res = await fetch(url, Object.assign({}, options, { headers, cache: "no-store" }));
    }
    return res;
  }

  // Avatar stanje + prevlačenje i vraćanje pozicije
  let avatarEnabled = false;
  let avatarExpanded = false;
  let avatarSpeakingActive = false;
  let wakeLockSentinel = null;
  let ttsWatchTimer = null;
  let avatarCustomPos = null; // { left, top }

  function loadAvatarPos() {
    try {
      const raw = localStorage.getItem("avatar_pos");
      if (!raw) return null;
      const p = JSON.parse(raw);
      if (p && typeof p.left === "number" && typeof p.top === "number") return p;
    } catch (_) {}
    return null;
  }

  function saveAvatarPos(pos) {
    try {
      if (pos) localStorage.setItem("avatar_pos", JSON.stringify(pos));
      else localStorage.removeItem("avatar_pos");
    } catch (_) {}
  }

  function resetAvatarPosition() {
    avatarCustomPos = null;
    saveAvatarPos(null);
    applyAvatarBoxLayout();
  }

  function syncAvatarVideos() {
    const listenVid = document.getElementById("avatarListenVid");
    const talkVid = document.getElementById("avatarTalkVid");
    if (!listenVid || !talkVid) return;

    if (!avatarEnabled || document.hidden) {
      listenVid.pause();
      talkVid.pause();
      listenVid.style.display = "none";
      talkVid.style.display = "none";
      return;
    }

    const actuallyAudibleSpeaking = avatarSpeakingActive && !utisano && jacinaZvuka > 0;
    if (actuallyAudibleSpeaking) {
      listenVid.style.display = "none";
      talkVid.style.display = "block";
      listenVid.pause();
      if (talkVid.paused) talkVid.play().catch(() => {});
    } else {
      talkVid.style.display = "none";
      listenVid.style.display = "block";
      talkVid.pause();
      if (listenVid.paused) listenVid.play().catch(() => {});
    }
  }

  function startTtsWatch() {
    stopTtsWatch();
    if (!("speechSynthesis" in window)) return;
    ttsWatchTimer = setInterval(() => {
      const playing = Boolean(window.speechSynthesis.speaking) && !window.speechSynthesis.paused && !utisano && jacinaZvuka > 0;
      if (playing !== avatarSpeakingActive) {
        setAvatarSpeaking(playing);
      }
    }, 150);
  }

  function stopTtsWatch() {
    if (ttsWatchTimer) {
      clearInterval(ttsWatchTimer);
      ttsWatchTimer = null;
    }
  }

  async function setAvatarWakeLock(active) {
    try {
      if (active && "wakeLock" in navigator) {
        wakeLockSentinel = await navigator.wakeLock.request("screen");
      } else if (!active && wakeLockSentinel) {
        await wakeLockSentinel.release();
        wakeLockSentinel = null;
      }
    } catch (_) {}
  }

  function applyAvatarBoxLayout() {
    const box = document.getElementById("videoAssistant");
    const fsBtn = document.getElementById("avatarFsBtn");
    const resetBtn = document.getElementById("avatarResetBtn");
    if (!box) return;

    if (!avatarEnabled) {
      document.body.classList.remove("avatar-fs-mode");
      avatarExpanded = false;
      if (fsBtn) fsBtn.innerText = "↗";
      box.style.cssText = "display:none; position:fixed; top:112px; right:14px; width:88px; height:128px; border-radius:16px; border:2px solid #4b5563; background:#111827; z-index:999; overflow:hidden; touch-action:none; cursor:grab;";
      setAvatarWakeLock(false);
      syncAvatarVideos();
      return;
    }

    const borderCol = avatarSpeakingActive ? "#22c55e" : "#4b5563";
    if (avatarExpanded) {
      document.body.classList.add("avatar-fs-mode");
      box.style.cssText = "display:block; position:fixed; top:104px; left:14px; right:14px; height:calc(100dvh - 282px); border-radius:20px; border:2px solid " + borderCol + "; background:#111827; z-index:1500; overflow:hidden; touch-action:auto; cursor:default;";
      if (fsBtn) fsBtn.innerText = "↙";
      if (resetBtn) resetBtn.style.display = "none";
      setAvatarWakeLock(true);
    } else {
      document.body.classList.remove("avatar-fs-mode");
      if (!avatarCustomPos) avatarCustomPos = loadAvatarPos();
      const posCss = avatarCustomPos
        ? `left:${Math.round(avatarCustomPos.left)}px; top:${Math.round(avatarCustomPos.top)}px; right:auto;`
        : `top:112px; right:14px; left:auto;`;
      box.style.cssText = "display:block; position:fixed; " + posCss + " width:88px; height:128px; border-radius:16px; border:2px solid " + borderCol + "; background:#111827; z-index:999; overflow:hidden; touch-action:none; cursor:grab;";
      if (fsBtn) fsBtn.innerText = "↗";
      if (resetBtn) resetBtn.style.display = "block";
      setAvatarWakeLock(false);
    }
    syncAvatarVideos();
  }

  (function initAvatarDrag() {
    const box = document.getElementById("videoAssistant");
    if (!box) return;
    let dragging = false;
    let startX = 0, startY = 0, origLeft = 0, origTop = 0;

    box.addEventListener("pointerdown", (e) => {
      if (!avatarEnabled || avatarExpanded) return;
      if (e.target && e.target.closest("button")) return;
      const rect = box.getBoundingClientRect();
      dragging = true;
      startX = e.clientX;
      startY = e.clientY;
      origLeft = rect.left;
      origTop = rect.top;
      box.style.cursor = "grabbing";
      try { box.setPointerCapture(e.pointerId); } catch (_) {}
    });

    box.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      const dx = e.clientX - startX;
      const dy = e.clientY - startY;
      const rect = box.getBoundingClientRect();
      const maxLeft = Math.max(8, window.innerWidth - rect.width - 8);
      const maxTop = Math.max(8, window.innerHeight - rect.height - 8);
      const nextLeft = Math.min(maxLeft, Math.max(8, origLeft + dx));
      const nextTop = Math.min(maxTop, Math.max(8, origTop + dy));
      avatarCustomPos = { left: nextLeft, top: nextTop };
      box.style.left = Math.round(nextLeft) + "px";
      box.style.top = Math.round(nextTop) + "px";
      box.style.right = "auto";
    });

    function endDrag(e) {
      if (!dragging) return;
      dragging = false;
      box.style.cursor = "grab";
      if (avatarCustomPos) saveAvatarPos(avatarCustomPos);
      try { box.releasePointerCapture(e.pointerId); } catch (_) {}
    }
    box.addEventListener("pointerup", endDrag);
    box.addEventListener("pointercancel", endDrag);
  })();

  function toggleAvatarEnabled() {
    avatarEnabled = !avatarEnabled;
    const btn = document.getElementById("avatarToggleBtn");
    if (btn) btn.classList.toggle("avatar-on", avatarEnabled);
    if (!avatarEnabled) {
      avatarSpeakingActive = false;
      stopTtsWatch();
    }
    applyAvatarBoxLayout();
  }

  function toggleAvatarFullscreen() {
    if (!avatarEnabled) return;
    avatarExpanded = !avatarExpanded;
    applyAvatarBoxLayout();
  }

  function setAvatarSpeaking(isSpeaking) {
    const box = document.getElementById("videoAssistant");
    if (!box) return;
    const active = Boolean(isSpeaking) && avatarEnabled && !utisano && jacinaZvuka > 0;
    avatarSpeakingActive = active;
    box.classList.toggle("avatar-speaking", active);
    box.style.borderColor = active ? "#22c55e" : "#4b5563";
    syncAvatarVideos();
  }

  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  let recognition = null;
  let snimam = false;
  let finalTranscript = "";
  let interimTranscript = "";
  let silenceTimer = null;
  let liveBubble = null;
  let noiseStream = null;
  let obradjujemPrevod = false;

  function nadjiJezik(ime) {
    return SVI_JEZICI_DEFAULT.find(x => x[0] === ime) || SVI_JEZICI_DEFAULT[0];
  }

  function nadjiKod(ime) {
    const found = nadjiJezik(ime);
    return found ? found[1] : "en-GB";
  }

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

  function osveziEkran() {
    localStorage.setItem("zadnji_src", srcLang);
    localStorage.setItem("zadnji_dst", dstLang);
    const s = nadjiJezik(srcLang);
    const d = nadjiJezik(dstLang);
    document.getElementById("srcEn").innerText = s[0];
    document.getElementById("srcNat").innerText = "(" + s[2] + ")";
    document.getElementById("dstEn").innerText = d[0];
    document.getElementById("dstNat").innerText = "(" + d[2] + ")";
  }

  function zameniJezike() {
    const temp = srcLang;
    srcLang = dstLang;
    dstLang = temp;
    osveziEkran();
    document.getElementById("status").innerText = `${srcLang} ↔ ${dstLang}`;
  }

  function otvoriPretragu(strana) {
    if (avatarExpanded) return;
    aktivnaStrana = strana;
    document.getElementById("searchInput").value = "";
    prikaziListu(listaJezika);
    document.getElementById("langModal").classList.add("open");
    setTimeout(() => document.getElementById("searchInput").focus(), 100);
  }

  function zatvoriPretragu() {
    document.getElementById("langModal").classList.remove("open");
  }

  function prikaziListu(lista) {
    const container = document.getElementById("langList");
    container.innerHTML = "";
    lista.forEach(item => {
      const div = document.createElement("div");
      div.className = "lang-item";
      const enSpan = document.createElement("span");
      enSpan.innerText = item[0];
      const natSpan = document.createElement("span");
      natSpan.className = "lang-item-native";
      natSpan.innerText = "(" + item[2] + ")";
      div.appendChild(enSpan);
      div.appendChild(natSpan);
      div.onclick = async () => {
        if (aktivnaStrana === "src") srcLang = item[0];
        else dstLang = item[0];
        pomeriNaVrh(item[0]);
        osveziEkran();
        zatvoriPretragu();
        document.getElementById("status").innerText = `${srcLang} ↔ ${dstLang}`;
      };
      container.appendChild(div);
    });
  }

  function filtrirajJezike() {
    const upit = document.getElementById("searchInput").value.trim().toLowerCase();
    if (!upit) {
      prikaziListu(listaJezika);
      return;
    }
    const filtrirani = listaJezika.filter(item => {
      const tekst = (item[0] + " " + item[2] + " " + (item[3] || "")).toLowerCase();
      return tekst.includes(upit);
    });
    prikaziListu(filtrirani);
  }

  async function novaPrica() {
    document.getElementById("chatBox").innerHTML = "";
    document.getElementById("status").innerText = "Cleared.";
    stopTtsWatch();
    setAvatarSpeaking(false);
    await guardedFetch("/reset", { method: "POST" });
  }

  async function podeliAplikaciju() {
    const shareData = {
      title: "Live Translator AI",
      text: "Check out this awesome real-time AI voice & camera translator! Works great for travel, work and daily conversations.",
      url: window.location.href
    };
    if (navigator.share) {
      try {
        await navigator.share(shareData);
      } catch (e) {}
    } else {
      try {
        await navigator.clipboard.writeText(shareData.text + " " + shareData.url);
        document.getElementById("status").innerText = "Link copied! Paste in Viber/WhatsApp/Telegram.";
      } catch (e) {
        alert("Copy this link: " + shareData.url);
      }
    }
  }

  function dodajPoruku(tekst, klasa, jezik = null, izvornaRef = null) {
    const div = document.createElement("div");
    div.className = "bubble " + klasa;

    const span = document.createElement("div");
    span.innerText = tekst;
    div.appendChild(span);

    if (klasa === "src" && !tekst.startsWith("📷 ")) {
      const hint = document.createElement("div");
      hint.className = "edit-hint";
      hint.innerText = "Tap to edit word";
      div.appendChild(hint);

      div.onclick = async () => {
        const ispravljen = prompt("Edit text:", span.innerText);
        if (ispravljen === null) return;
        const novi = ispravljen.trim();
        if (!novi || novi === span.innerText) return;
        span.innerText = novi;
        await prevediIProcitaj(novi, srcLang, dstLang, false);
      };
    }

    if (klasa === "dst" && jezik) {
      const btn = document.createElement("button");
      btn.className = "speak-btn";
      btn.innerHTML = "🔊 Listen again";
      btn.onclick = () => procitaj(tekst, jezik);
      div.appendChild(btn);
    }

    const box = document.getElementById("chatBox");
    box.appendChild(div);
    box.scrollTop = box.scrollHeight;
    return div;
  }

  function procitaj(tekst, jezik, onDone = null) {
    if (utisano || jacinaZvuka <= 0 || !("speechSynthesis" in window)) {
      stopTtsWatch();
      setAvatarSpeaking(false);
      if (onDone) onDone();
      return;
    }
    try {
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(tekst);
      u.lang = nadjiKod(jezik);
      u.rate = 1.0;
      u.volume = jacinaZvuka;
      let finished = false;
      const finish = () => {
        if (finished) return;
        finished = true;
        stopTtsWatch();
        setAvatarSpeaking(false);
        if (onDone) onDone();
      };
      u.onstart = () => {
        setAvatarSpeaking(true);
        startTtsWatch();
      };
      u.onend = finish;
      u.onerror = finish;
      window.speechSynthesis.speak(u);
      startTtsWatch();
    } catch (e) {
      stopTtsWatch();
      setAvatarSpeaking(false);
      if (onDone) onDone();
    }
  }

  async function aktivirajFilterBuke() {
    if (!noiseStream && navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
      try {
        noiseStream = await navigator.mediaDevices.getUserMedia({
          audio: {
            noiseSuppression: true,
            echoCancellation: true,
            autoGainControl: true,
            channelCount: 1
          }
        });
      } catch (e) {}
    }
  }

  function oslobodiFilterBuke() {
    if (noiseStream) {
      try {
        noiseStream.getTracks().forEach(t => t.stop());
      } catch (e) {}
      noiseStream = null;
    }
  }

  function ocistiTajmer() {
    if (silenceTimer) {
      clearTimeout(silenceTimer);
      silenceTimer = null;
    }
  }

  function ukloniLivePreview() {
    if (liveBubble && liveBubble.parentNode) {
      liveBubble.parentNode.removeChild(liveBubble);
    }
    liveBubble = null;
  }

  function azurirajLivePreview(tekst) {
    if (!tekst) {
      ukloniLivePreview();
      return;
    }
    const box = document.getElementById("chatBox");
    if (!liveBubble) {
      liveBubble = document.createElement("div");
      liveBubble.className = "bubble src live-preview";
      box.appendChild(liveBubble);
    }
    liveBubble.innerText = tekst;
    box.scrollTop = box.scrollHeight;
  }

  function postaviDugmeTalk() {
    const btn = document.getElementById("micBtn");
    btn.classList.remove("recording");
    btn.innerText = "🎤 TALK";
  }

  function postaviDugmeStop() {
    const btn = document.getElementById("micBtn");
    btn.classList.add("recording");
    btn.innerText = "⏹ STOP";
  }

  async function prevediIProcitaj(tekst, izvorJezik, ciljniJezik, dodajIzvor = true) {
    const cist = (tekst || "").trim().slice(0, 1500);
    if (!cist || obradjujemPrevod) return;
    obradjujemPrevod = true;

    const status = document.getElementById("status");
    status.innerText = "Translating...";
    if (dodajIzvor) {
      dodajPoruku(cist, "src");
    }

    try {
      const res = await guardedFetch("/translate_text", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: cist, src: izvorJezik, dst: ciljniJezik })
      });
      const data = await res.json();
      if (data.error) {
        status.innerText = (data.code === "TRIAL_EXHAUSTED")
          ? "Free trial finished. Choose a package to continue."
          : ("Error: " + data.error);
        obradjujemPrevod = false;
        return;
      }
      const prevod = (data.translated || "").trim();
      if (!prevod) {
        status.innerText = "No translation.";
        obradjujemPrevod = false;
        return;
      }
      dodajPoruku(prevod, "dst", ciljniJezik);
      status.innerText = "Speaking...";
      procitaj(prevod, ciljniJezik, () => {
        status.innerText = "Done.";
      });
    } catch (e) {
      status.innerText = "Network error: " + e.message;
    } finally {
      obradjujemPrevod = false;
    }
  }

  async function zavrsiIZapocniPrevod() {
    if (!snimam && !finalTranscript && !interimTranscript) return;
    snimam = false;
    ocistiTajmer();
    postaviDugmeTalk();

    const zaPrevod = (finalTranscript + " " + interimTranscript).trim();
    finalTranscript = "";
    interimTranscript = "";
    ukloniLivePreview();

    if (recognition) {
      try { recognition.onresult = null; recognition.onend = null; recognition.stop(); } catch (e) {}
      recognition = null;
    }
    oslobodiFilterBuke();

    if (zaPrevod) {
      await prevediIProcitaj(zaPrevod, srcLang, dstLang, true);
    } else {
      document.getElementById("status").innerText = "Ready. Tap TALK to speak.";
    }
  }

  function ugasiSve(poruka = "Stopped.") {
    snimam = false;
    ocistiTajmer();
    finalTranscript = "";
    interimTranscript = "";
    ukloniLivePreview();
    if (recognition) {
      try { recognition.onend = null; recognition.abort(); } catch (e) {}
      recognition = null;
    }
    oslobodiFilterBuke();
    stopTtsWatch();
    setAvatarSpeaking(false);
    try { if (window.speechSynthesis) window.speechSynthesis.cancel(); } catch (e) {}
    postaviDugmeTalk();
    document.getElementById("status").innerText = poruka;
  }

  async function pokreniSlusanje() {
    if (!SpeechRecognition) {
      document.getElementById("status").innerText = "Use Chrome/Edge for Google SpeechRecognition.";
      return;
    }

    ugasiSve("Starting microphone...");

    finalTranscript = "";
    interimTranscript = "";
    snimam = true;
    postaviDugmeStop();

    try {
      recognition = new SpeechRecognition();
      recognition.lang = nadjiKod(srcLang);
      recognition.continuous = false;
      recognition.interimResults = true;
      recognition.maxAlternatives = 1;

      recognition.onstart = () => {
        document.getElementById("status").innerText = `Listening (${srcLang})...`;
      };

      recognition.onresult = (event) => {
        let ceoTekst = event.results[event.results.length - 1][0].transcript.trim();
        finalTranscript = ceoTekst;
        interimTranscript = "";
        azurirajLivePreview(ceoTekst);

        if (ceoTekst) {
          ocistiTajmer();
          document.getElementById("status").innerText = "Listening...";
          silenceTimer = setTimeout(() => {
            zavrsiIZapocniPrevod();
          }, SILENCE_TO_TRANSLATE_MS);
        }
      };

      recognition.onerror = (event) => {
        if (event.error === "no-speech" || event.error === "aborted") {
          return;
        }
        ugasiSve("Mic error: " + event.error);
      };

      recognition.onend = () => {
        if (snimam) {
          zavrsiIZapocniPrevod();
        }
      };

      recognition.start();
    } catch (err) {
      ugasiSve("Mic start error: " + err.message);
    }
  }

  async function toggleSnimanje() {
    if (!snimam) {
      await pokreniSlusanje();
    } else {
      await zavrsiIZapocniPrevod();
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      ugasiSve("Paused (app in background).");
      setAvatarWakeLock(false);
      syncAvatarVideos();
    } else {
      if (avatarEnabled && avatarExpanded) {
        setAvatarWakeLock(true);
      }
      syncAvatarVideos();
      document.getElementById("status").innerText = "Ready. Tap TALK to speak.";
    }
  });

  window.addEventListener("pagehide", () => {
    ugasiSve("Paused.");
    setAvatarWakeLock(false);
    syncAvatarVideos();
  });

  async function posaljiSliku(input) {
    if (!input.files || !input.files[0]) return;
    const file = input.files[0];
    const status = document.getElementById("status");
    status.innerText = "Reading & translating photo...";
    const formData = new FormData();
    formData.append("image", file);
    formData.append("dst", dstLang);

    try {
      const res = await guardedFetch("/translate_image", { method: "POST", body: formData });
      const data = await res.json();
      if (data.error) {
        status.innerText = (data.code === "TRIAL_EXHAUSTED")
          ? "Free trial finished. Choose a package to continue."
          : ("Error: " + data.error);
        return;
      }
      if (!data.translated) {
        status.innerText = "No text found in image.";
        return;
      }
      dodajPoruku("📷 " + (data.original || "Photo text"), "src");
      dodajPoruku(data.translated, "dst", dstLang);
      status.innerText = "Done.";
      procitaj(data.translated, dstLang);
    } catch (err) {
      status.innerText = "Photo error: " + err.message;
    } finally {
      input.value = "";
    }
  }

  async function posaljiTekst() {
    const input = document.getElementById("manualTextInput");
    const tekst = input.value.trim();
    if (!tekst) return;
    input.value = "";
    await prevediIProcitaj(tekst, srcLang, dstLang, true);
  }

  function toggleMute() {
    utisano = !utisano;
    const btn = document.getElementById("muteBtn");
    btn.innerText = utisano ? "🔇" : "🔊";
    if (utisano) {
      stopTtsWatch();
      setAvatarSpeaking(false);
      if (window.speechSynthesis) window.speechSynthesis.cancel();
    } else {
      syncAvatarVideos();
    }
  }
function promeniJacinu(vrednost) {
  jacinaZvuka = parseFloat(vrednost);
  utisano = (jacinaZvuka === 0);
  document.getElementById("muteBtn").innerText = utisano ? "🔇" : "🔊";
  document.getElementById("status").innerText = utisano
    ? "Muted"
    : `Volume: ${Math.round(jacinaZvuka * 100)}% (use phone + for Media)`;
  if (!utisano && "speechSynthesis" in window) {
    window.speechSynthesis.cancel();
    const u = new SpeechSynthesisUtterance("Test");
    u.lang = "en-US";
    u.volume = jacinaZvuka;
    u.onstart = () => {
      setAvatarSpeaking(true);
      startTtsWatch();
    };
    u.onend = () => {
      stopTtsWatch();
      setAvatarSpeaking(false);
    };
    u.onerror = () => {
      stopTtsWatch();
      setAvatarSpeaking(false);
    };
    window.speechSynthesis.speak(u);
    startTtsWatch();
  } else {
    stopTtsWatch();
    setAvatarSpeaking(false);
  }
}
  osveziEkran();
  obezbediToken(false);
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

    mime = (image_file.mimetype or image_file.content_type or "image/jpeg").lower()
    if mime not in ALLOWED_IMAGE_MIMES:
        _refund_trial(client_hash, EST_SEC_PER_IMAGE_REQ)
        return jsonify({"error": "Unsupported image type."}), 400

    image_bytes = image_file.read(MAX_IMAGE_BYTES + 1)
    if not image_bytes:
        _refund_trial(client_hash, EST_SEC_PER_IMAGE_REQ)
        return jsonify({"error": "Empty image file."}), 400
    if len(image_bytes) > MAX_IMAGE_BYTES:
        _refund_trial(client_hash, EST_SEC_PER_IMAGE_REQ)
        return jsonify({"error": "Image too large (max 4MB)."}), 413

    try:
        odgovor_ocr = pozovi_gemini([
            types.Part.from_bytes(data=image_bytes, mime_type=mime),
            "Extract all visible text from this image accurately. Return ONLY the extracted text, nothing else. If there is no text, return empty."
        ])
        tekst = (odgovor_ocr.text or "").strip()[:MAX_TEXT_CHARS]
        if not tekst:
            return jsonify({"original": "", "translated": "", "remaining_seconds": _read_remaining_trial(client_hash)})

        odgovor_prevod = pozovi_gemini(
            f"Translate the following text into natural, fluent {dst}. "
            f"CRITICAL SCRIPT RULE: Write 100% of the translation ONLY in the native script of {dst} (for Hindi, use ONLY Devanagari characters: अ-ह; ZERO Latin transliteration/Hinglish allowed). "
            f"Output ONLY the translation.\n\n{tekst}\n\n"
            f"REMINDER: Respond strictly in the native script of {dst} (no Latin letters except acronyms like DJIA/numbers)."
        )
        prevod = (odgovor_prevod.text or "").strip()
        return jsonify({
            "original": tekst,
            "translated": prevod,
            "remaining_seconds": _read_remaining_trial(client_hash)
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
    if not tekst:
        _refund_trial(client_hash, EST_SEC_PER_TEXT_REQ)
        return jsonify({"error": "Empty text."}), 400
    if len(tekst) > MAX_TEXT_CHARS:
        _refund_trial(client_hash, EST_SEC_PER_TEXT_REQ)
        return jsonify({"error": "Text too long."}), 413
    try:
        odgovor = pozovi_gemini(
            f"You are an expert human translator for spoken and workplace conversations. "
            f"Silently fix obvious speech-to-text typos, missing punctuation, and accidental mid-sentence capitalization (do NOT treat common nouns like 'Đak' as proper names—translate their actual meaning). "
            f"Keep domain terms consistent in {dst} (for example, in Hindi use 'पैलेट' for pallet, never 'फलेटे'). "
            f"Translate from {src} to natural, concise, everyday {dst}. "
            f"Always write the translation strictly in the native script of {dst} (e.g., Devanagari for Hindi, Cyrillic for Russian, Arabic script for Arabic). Never use Latin transliteration/romanization. "
            f"Output ONLY the translation.\n\n{tekst}"
        )
        return jsonify({
            "translated": (odgovor.text or "").strip(),
            "remaining_seconds": _read_remaining_trial(client_hash)
        })
    except Exception:
        _refund_trial(client_hash, EST_SEC_PER_TEXT_REQ)
        app.logger.exception("Text translation failed")
        return jsonify({"error": "Translation service temporarily unavailable."}), 500

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
