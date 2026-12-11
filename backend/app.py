# ============================================================
# EduPath — Python backend (Flask + Supabase)
# Деплой на Render: gunicorn app:app
# Переменные окружения: SUPABASE_URL, SUPABASE_ANON_KEY
#
# ВАЖНО: ИИ-воркер (Cloudflare) лежит отдельно: worker/ai-worker.js
# ============================================================

import os
import json
import re
import hashlib
import requests
import traceback
import threading
import time
from datetime import datetime, timedelta, timezone, date
from functools import wraps
from flask import Flask, request, jsonify
from flask_cors import CORS
from supabase import create_client, Client
from errors_i18n import pick_lang, translate_payload

app = Flask(__name__)

CORS(app, origins=[
    "https://edupath1.github.io",
    "http://localhost:3000",
    "http://localhost:5000"
], supports_credentials=True)

@app.after_request
def translate_errors(response):
    """Тексты ошибок пишутся по-русски; здесь они переводятся на язык сайта (заголовок X-Lang)."""
    try:
        lang = pick_lang(request.headers.get("X-Lang"))
        if lang != "ru" and response.is_json:
            data = response.get_json(silent=True)
            if translate_payload(data, lang):
                response.set_data(json.dumps(data, ensure_ascii=False))
    except Exception:
        print("translate_errors skipped:", traceback.format_exc(limit=1))
    return response


SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY")

if not SUPABASE_URL or not SUPABASE_ANON_KEY:
    raise Exception("SUPABASE_URL and SUPABASE_ANON_KEY must be set")


def new_client() -> Client:
    """Свежий клиент на каждый запрос.
    Общий глобальный клиент нельзя: он хранит сессию последнего вошедшего
    пользователя, и запросы разных людей перемешиваются."""
    return create_client(SUPABASE_URL, SUPABASE_ANON_KEY)


# ============================================================
# АВТОРИЗАЦИЯ
# ============================================================

def get_user_and_client():
    """Проверяет токен и возвращает (user, client).
    client отправляет запросы в базу ОТ ИМЕНИ пользователя (его JWT),
    поэтому в политиках RLS auth.uid() = id пользователя.
    Раньше JWT не передавался -> auth.uid() был пустым ->
    'new row violates row-level security policy for table test_results'."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None, None

    token = auth_header[len("Bearer "):].strip()
    if not token:
        return None, None

    try:
        client = new_client()
        user_response = client.auth.get_user(token)
        if user_response and user_response.user:
            client.postgrest.auth(token)  # <-- главное исправление
            return user_response.user, client
    except Exception:
        print("=== TOKEN ERROR ===")
        print(traceback.format_exc())

    return None, None


def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        user, client = get_user_and_client()
        if not user or not client:
            return jsonify({"error": "Unauthorized"}), 401
        return f(user, client, *args, **kwargs)
    return decorated


# ============================================================
# ОПОВЕЩЕНИЯ В TELEGRAM (шаг 16)
# Переменные окружения на Render: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
# Если их нет — просто ничего не отправляем. Одна и та же ошибка
# приходит не чаще раза в 30 минут, чтобы не засыпать чат.
# ============================================================
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
ALERT_EVERY_SEC = 30 * 60
_alert_last = {}
_alert_lock = threading.Lock()


def _tg_send(text):
    try:
        requests.post("https://api.telegram.org/bot" + TG_TOKEN + "/sendMessage",
                      json={"chat_id": TG_CHAT, "text": text[:3900], "disable_web_page_preview": True},
                      timeout=8)
    except Exception:
        print("Telegram alert failed:", traceback.format_exc(limit=1))


def alert(label, details=""):
    """Отправить сообщение об ошибке бэкенда (в фоне, не задерживая ответ)."""
    if not TG_TOKEN or not TG_CHAT:
        return
    now = time.time()
    with _alert_lock:
        if now - _alert_last.get(label, 0) < ALERT_EVERY_SEC:
            return
        _alert_last[label] = now
        if len(_alert_last) > 500:
            _alert_last.clear()
    text = "🔴 EduPath бэкенд: ошибка\n" + label
    if details:
        text += "\n\n" + details[-1500:]
    text += "\n\n(такая же ошибка не придёт повторно ближайшие 30 минут)"
    threading.Thread(target=_tg_send, args=(text,), daemon=True).start()


def db_error(label, e):
    print("=== " + label + " ERROR ===")
    print(traceback.format_exc())
    alert(label, type(e).__name__ + ": " + str(e)[:600])
    msg = str(e)
    if "row-level security" in msg or "42501" in msg:
        return jsonify({"error": "Нет доступа к базе данных (RLS). Сообщи команде."}), 500
    return jsonify({"error": "Ошибка сервера. Попробуй ещё раз."}), 500


# ============================================================
# HEALTH CHECK (его же можно пинговать, чтобы Render не засыпал)
# ============================================================

@app.route("/", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "EduPath API", "version": "1.4"})


@app.route("/health", methods=["GET"])
def health_deep():
    """Для мониторинга: сервер жив И база Supabase отвечает."""
    started = time.time()
    db_ok = True
    try:
        new_client().table("profiles").select("id").limit(1).execute()
    except Exception as e:
        db_ok = False
        print("HEALTH DB ERROR:", traceback.format_exc(limit=1))
        alert("GET /health: база не отвечает", str(e)[:400])
    body = {"status": "ok" if db_ok else "degraded", "db": db_ok,
            "alerts": bool(TG_TOKEN and TG_CHAT), "ms": int((time.time() - started) * 1000)}
    return jsonify(body), (200 if db_ok else 503)


@app.errorhandler(Exception)
def unhandled_error(e):
    """Любая непойманная ошибка: пишем в лог, шлём в Telegram, отдаём аккуратный ответ."""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    print("=== UNHANDLED ERROR ===")
    print(traceback.format_exc())
    alert(request.method + " " + request.path, traceback.format_exc(limit=3))
    return jsonify({"error": "Ошибка сервера. Попробуй ещё раз."}), 500


# ============================================================
# AUTH
# ============================================================

def session_payload(session):
    if not session:
        return None
    return {
        "access_token": session.access_token,
        "refresh_token": session.refresh_token
    }


def captcha_of(data):
    """Токен Cloudflare Turnstile из формы. Пока капча не включена в Supabase,
    его просто нет — тогда Supabase и не спрашивает."""
    tok = (data.get("captcha_token") or "").strip()
    return tok[:4000] or None


def auth_options(data, extra=None):
    opts = dict(extra or {})
    tok = captcha_of(data)
    if tok:
        opts["captcha_token"] = tok
    return opts


def password_leaked(password):
    """Проверка по базе утёкших паролей Have I Been Pwned (k-анонимность:
    наружу уходят только первые 5 символов SHA-1, сам пароль никуда не уходит).
    Если сервис не ответил — не мешаем регистрации."""
    try:
        h = hashlib.sha1(password.encode("utf-8")).hexdigest().upper()
        r = requests.get("https://api.pwnedpasswords.com/range/" + h[:5],
                         headers={"Add-Padding": "true", "User-Agent": "EduPath"}, timeout=4)
        if r.status_code != 200:
            return False
        tail = h[5:]
        for line in r.text.splitlines():
            part, _, count = line.partition(":")
            if part.strip() == tail and int((count or "0").strip() or 0) > 0:
                return True
    except Exception:
        print("HIBP check skipped:", traceback.format_exc(limit=1))
    return False


def password_problem(password):
    if len(password) < 8:
        return "Пароль должен быть не короче 8 символов"
    if len(password) > 72:
        return "Пароль слишком длинный (максимум 72 символа)"
    if not re.search(r"[^\W\d_]", password) or not re.search(r"\d", password) or len(set(password)) < 4:
        return "Пароль должен содержать и буквы, и цифры"
    if password_leaked(password):
        return "Этот пароль уже утёк в интернете в чужих базах. Придумай другой"
    return None


def email_allowed(client, email):
    try:
        res = client.rpc("is_email_allowed", {"p_email": email}).execute()
        return res.data is not False
    except Exception:
        print("is_email_allowed skipped:", traceback.format_exc(limit=1))
        return True


# ------------------------------------------------------------
# АНТИБОТ без капчи: ловушка (honeypot), время заполнения формы и лимит по IP.
# Капча Cloudflare не пускала живых людей из некоторых браузеров (Samsung Internet).
# ------------------------------------------------------------
MIN_FORM_MS = 2000            # быстрее 2 секунд форму заполняет только бот
REG_LIMIT_PER_IP = 5          # регистраций с одного IP...
REG_WINDOW_SEC = 3600         # ...за час
_reg_hits = {}

# Лимиты: bucket -> (сколько попыток, за сколько секунд)
RATE_LIMITS = {
    "reg":          (REG_LIMIT_PER_IP, REG_WINDOW_SEC),  # регистрации с одного IP
    "forgot":       (REG_LIMIT_PER_IP, REG_WINDOW_SEC),  # сброс пароля с одного IP
    "forgot_email": (3, REG_WINDOW_SEC),                 # сброс пароля на одну почту
    "resend":       (5, REG_WINDOW_SEC),                 # повторное письмо с одного IP
    "login_ip":     (20, 15 * 60),                       # неудачные входы с одного IP за 15 минут
    "login_email":  (8, 15 * 60),                        # неудачные входы в один аккаунт за 15 минут
}


def client_ip():
    """Настоящий IP посетителя.
    Первое значение X-Forwarded-For присылает сам клиент — его легко подделать,
    поэтому оно больше не используется. Render стоит за Cloudflare: заголовок
    CF-Connecting-IP Cloudflare всегда перезаписывает сам. Если его нет — берём
    ПОСЛЕДНЕЕ значение X-Forwarded-For: его дописал прокси Render, а не клиент."""
    ip = (request.headers.get("CF-Connecting-IP") or "").strip()
    if not ip:
        parts = [x.strip() for x in request.headers.get("X-Forwarded-For", "").split(",") if x.strip()]
        ip = parts[-1] if parts else ""
    return (ip or request.remote_addr or "?")[:64]


def _rate_hits(key, window, now):
    return [t for t in _reg_hits.get(key, []) if now - t < window]


def rate_blocked(value, bucket):
    """Только проверка, без записи попытки (для входа считаем лишь неудачные)."""
    limit, window = RATE_LIMITS[bucket]
    now = datetime.now(timezone.utc).timestamp()
    return len(_rate_hits(bucket + ":" + value, window, now)) >= limit


def rate_hit(value, bucket):
    _, window = RATE_LIMITS[bucket]
    now = datetime.now(timezone.utc).timestamp()
    key = bucket + ":" + value
    hits = _rate_hits(key, window, now)
    hits.append(now)
    _reg_hits[key] = hits
    if len(_reg_hits) > 5000:          # не даём словарю расти бесконечно
        for k in list(_reg_hits)[:2500]:
            _reg_hits.pop(k, None)


def rate_reset(value, bucket):
    _reg_hits.pop(bucket + ":" + value, None)


def ip_rate_limited(ip, bucket="reg"):
    limit, window = RATE_LIMITS.get(bucket, (REG_LIMIT_PER_IP, REG_WINDOW_SEC))
    now = datetime.now(timezone.utc).timestamp()
    key = bucket + ":" + ip
    hits = _rate_hits(key, window, now)
    if len(hits) >= limit:
        _reg_hits[key] = hits
        return True
    hits.append(now)
    _reg_hits[key] = hits
    if len(_reg_hits) > 5000:          # не даём словарю расти бесконечно
        for k in list(_reg_hits)[:2500]:
            _reg_hits.pop(k, None)
    return False


def looks_like_bot(data):
    if (data.get("website") or "").strip():
        return True
    ms = data.get("form_ms")
    if isinstance(ms, (int, float)) and 0 <= ms < MIN_FORM_MS:
        return True
    return False


UI_LANGS = ("ru", "en", "zh", "kk", "ky")
SITE_URL = "https://edupath1.github.io/"


def ui_lang(data):
    l = (data.get("lang") or "").strip().lower()
    return l if l in UI_LANGS else "en"


DISPOSABLE_MSG = "Временные (одноразовые) почты не подходят. Используй свою обычную почту"


@app.route("/api/register", methods=["POST"])
def register():
    data = request.json or {}
    name = (data.get("name") or "").strip()[:60]
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not name or not email or not password:
        return jsonify({"error": "Заполните все поля"}), 400
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email) or len(email) > 254:
        return jsonify({"error": "Проверь email"}), 400
    problem = password_problem(password)
    if problem:
        return jsonify({"error": problem, "code": "weak_password"}), 400

    # Боту отвечаем «успешно», чтобы он не понял, что его поймали. Аккаунт не создаётся.
    if looks_like_bot(data):
        print("Bot blocked at register:", client_ip())
        return jsonify({"user": {"id": None, "email": email, "name": name},
                        "session": None, "message": "Аккаунт создан"}), 200
    if ip_rate_limited(client_ip()):
        return jsonify({"error": "Слишком много регистраций с этого устройства. Попробуй через час", "code": "rate_limit"}), 429

    meta = {"name": name, "lang": ui_lang(data)}   # lang — язык писем (шаблоны Supabase)
    if data.get("consent") is True:
        meta["consent_at"] = datetime.now(timezone.utc).isoformat()

    try:
        client = new_client()
        if not email_allowed(client, email):
            return jsonify({"error": DISPOSABLE_MSG, "code": "disposable_email"}), 400
        response = client.auth.sign_up({
            "email": email,
            "password": password,
            "options": auth_options(data, {"data": meta})
        })

        # Профиль (не критично). Если сессия есть — пишем от имени пользователя.
        if response.user and response.session:
            try:
                client.postgrest.auth(response.session.access_token)
                client.table("profiles").upsert({
                    "id": response.user.id,
                    "name": name
                }).execute()
            except Exception as e:
                print("Profile insert error:", e)

        return jsonify({
            "user": {
                "id": response.user.id if response.user else None,
                "email": response.user.email if response.user else None,
                "name": name
            },
            "session": session_payload(response.session),
            "message": "Аккаунт создан"
        }), 200

    except Exception as e:
        msg = str(e)
        print("=== REGISTER ERROR ===")
        print(traceback.format_exc())
        low = msg.lower()
        if "already registered" in low or "already exists" in low:
            return jsonify({"error": "Пользователь с таким email уже существует"}), 400
        if "edupath_disposable_email" in low or "database error saving new user" in low:
            return jsonify({"error": DISPOSABLE_MSG, "code": "disposable_email"}), 400
        if "captcha" in low:
            return jsonify({"error": "Проверка «я не робот» не прошла. Обнови страницу и попробуй ещё раз", "code": "captcha"}), 400
        if "rate limit" in low or "too many" in low:
            return jsonify({"error": "Слишком много регистраций. Попробуй позже", "code": "rate_limit"}), 429
        if "weak" in low or "pwned" in low or "password" in low:
            return jsonify({"error": "Пароль слишком простой или уже утёк. Придумай другой", "code": "weak_password"}), 400
        return jsonify({"error": "Не получилось создать аккаунт. Попробуй ещё раз"}), 400


@app.route("/api/login", methods=["POST"])
def login():
    data = request.json or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not email or not password:
        return jsonify({"error": "Заполните все поля"}), 400

    # Защита от перебора паролей: считаем неудачные входы и по IP, и по почте
    # (лимит по почте работает, даже если IP меняют).
    ip = client_ip()
    if rate_blocked(ip, "login_ip") or rate_blocked(email, "login_email"):
        return jsonify({"error": "Слишком много неудачных попыток входа. Подожди 15 минут или сбрось пароль",
                        "code": "rate_limit"}), 429

    try:
        client = new_client()
        creds = {"email": email, "password": password}
        opts = auth_options(data)
        if opts:
            creds["options"] = opts
        response = client.auth.sign_in_with_password(creds)
        rate_reset(email, "login_email")   # вошёл — счётчик неудачных попыток обнуляем

        user_name = ""
        try:
            if response.user and response.user.user_metadata:
                user_name = response.user.user_metadata.get("name", "")
        except Exception:
            pass

        return jsonify({
            "user": {
                "id": response.user.id,
                "email": response.user.email,
                "name": user_name
            },
            "session": session_payload(response.session)
        }), 200

    except Exception as e:
        msg = str(e)
        print("=== LOGIN ERROR ===")
        print(traceback.format_exc())
        if "email not confirmed" in msg.lower() or "email_not_confirmed" in msg.lower():
            return jsonify({"error": "Email не подтверждён. Проверь почту."}), 401
        if "captcha" in msg.lower():
            return jsonify({"error": "Проверка «я не робот» не прошла. Обнови страницу и попробуй ещё раз", "code": "captcha"}), 400
        if "invalid" in msg.lower() or "credentials" in msg.lower():
            rate_hit(ip, "login_ip")
            rate_hit(email, "login_email")
            return jsonify({"error": "Неверный email или пароль"}), 401
        if "rate limit" in msg.lower() or "too many" in msg.lower():
            return jsonify({"error": "Слишком много попыток. Попробуй позже", "code": "rate_limit"}), 429
        return jsonify({"error": "Не получилось войти. Попробуй ещё раз"}), 401


@app.route("/api/refresh", methods=["POST"])
def refresh():
    """Обновляет сессию по refresh_token. Его вызывает auth.js,
    когда access_token (живёт ~1 час) истёк. Раньше маршрута не было,
    и через час профиль становился пустым, хотя «Привет, имя» оставалось."""
    data = request.json or {}
    refresh_token = (data.get("refresh_token") or "").strip()
    if not refresh_token:
        return jsonify({"error": "refresh_token required"}), 400

    try:
        client = new_client()
        response = client.auth.refresh_session(refresh_token)
        if not response or not response.session:
            return jsonify({"error": "Invalid refresh token"}), 401

        user_name = ""
        try:
            if response.user and response.user.user_metadata:
                user_name = response.user.user_metadata.get("name", "")
        except Exception:
            pass

        return jsonify({
            "user": {
                "id": response.user.id if response.user else None,
                "email": response.user.email if response.user else None,
                "name": user_name
            },
            "session": session_payload(response.session)
        }), 200
    except Exception:
        print("=== REFRESH ERROR ===")
        print(traceback.format_exc())
        return jsonify({"error": "Invalid refresh token"}), 401


@app.route("/api/resend-confirmation", methods=["POST"])
def resend_confirmation():
    data = request.json or {}
    email = (data.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "Email обязателен"}), 400
    if ip_rate_limited(client_ip(), "resend"):
        return jsonify({"error": "Слишком много запросов. Попробуй через час", "code": "rate_limit"}), 429

    try:
        params = {"type": "signup", "email": email}
        opts = auth_options(data)
        if opts:
            params["options"] = opts
        new_client().auth.resend(params)
        return jsonify({"ok": True, "message": "Письмо отправлено заново"}), 200
    except Exception as e:
        print("=== RESEND ERROR ===")
        print(traceback.format_exc())
        low = str(e).lower()
        if "rate limit" in low or "security purposes" in low or "too many" in low:
            return jsonify({"error": "Письмо уже отправлено недавно. Подожди минуту и попробуй снова", "code": "rate_limit"}), 429
        return jsonify({"error": "Не получилось отправить письмо. Попробуй позже"}), 400


# ============================================================
# ВОССТАНОВЛЕНИЕ ПАРОЛЯ
# Запрос идёт напрямую в Supabase Auth (без PKCE), поэтому ссылка из письма
# возвращает на сайт #access_token=...&type=recovery — его ловит auth.js
# и показывает окно «Новый пароль».
# ============================================================

@app.route("/api/forgot", methods=["POST"])
def forgot_password():
    data = request.json or {}
    email = (data.get("email") or "").strip().lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email) or len(email) > 254:
        return jsonify({"error": "Проверь email"}), 400
    ok = {"ok": True}   # одинаковый ответ, есть такой аккаунт или нет — чужие почты не угадать
    if (data.get("website") or "").strip():
        return jsonify(ok), 200
    if ip_rate_limited(client_ip(), "forgot"):
        return jsonify({"error": "Слишком много запросов. Попробуй через час", "code": "rate_limit"}), 429
    if ip_rate_limited(email, "forgot_email"):
        return jsonify(ok), 200   # тот же ответ: не выдаём, что на эту почту уже слали
    try:
        r = requests.post(SUPABASE_URL.rstrip("/") + "/auth/v1/recover",
                          params={"redirect_to": SITE_URL},
                          json={"email": email},
                          headers={"apikey": SUPABASE_ANON_KEY, "Content-Type": "application/json"},
                          timeout=20)
        if r.status_code == 429:
            return jsonify({"error": "Письмо уже отправлено недавно. Подожди минуту и попробуй снова", "code": "rate_limit"}), 429
        if r.status_code >= 500:
            print("=== FORGOT ERROR ===", r.status_code, r.text[:500])
            return jsonify({"error": "Не получилось отправить письмо. Попробуй позже"}), 502
    except Exception:
        print("=== FORGOT ERROR ===")
        print(traceback.format_exc())
        return jsonify({"error": "Не получилось отправить письмо. Попробуй позже"}), 502
    return jsonify(ok), 200


@app.route("/api/update-password", methods=["POST"])
@require_auth
def update_password(user, client):
    data = request.json or {}
    password = data.get("password") or ""
    problem = password_problem(password)
    if problem:
        return jsonify({"error": problem, "code": "weak_password"}), 400
    token = request.headers.get("Authorization", "")[len("Bearer "):].strip()
    try:
        r = requests.put(SUPABASE_URL.rstrip("/") + "/auth/v1/user",
                         json={"password": password},
                         headers={"apikey": SUPABASE_ANON_KEY, "Authorization": "Bearer " + token,
                                  "Content-Type": "application/json"},
                         timeout=20)
        if r.status_code == 200:
            return jsonify({"ok": True}), 200
        body = (r.text or "").lower()
        if "same_password" in body or "different from the old" in body:
            return jsonify({"error": "Новый пароль должен отличаться от старого", "code": "same_password"}), 400
        if "weak" in body or "pwned" in body:
            return jsonify({"error": "Пароль слишком простой или уже утёк. Придумай другой", "code": "weak_password"}), 400
        print("=== UPDATE PASSWORD ERROR ===", r.status_code, r.text[:500])
        return jsonify({"error": "Не получилось сменить пароль. Запроси новую ссылку"}), 400
    except Exception:
        print("=== UPDATE PASSWORD ERROR ===")
        print(traceback.format_exc())
        return jsonify({"error": "Ошибка сервера. Попробуй ещё раз"}), 500


@app.route("/api/me", methods=["GET"])
@require_auth
def me(user, client):
    name = ""
    try:
        if user.user_metadata:
            name = user.user_metadata.get("name", "")
    except Exception:
        pass
    return jsonify({"user": {"id": user.id, "email": user.email, "name": name}})


# ============================================================
# SAVED UNIVERSITIES
# ============================================================

@app.route("/api/saved", methods=["GET"])
@require_auth
def get_saved(user, client):
    try:
        response = (client.table("saved_universities").select("*")
                    .eq("user_id", user.id).order("saved_at", desc=True).execute())
        return jsonify({"saved": response.data or []})
    except Exception as e:
        return db_error("GET /api/saved", e)


@app.route("/api/saved", methods=["POST"])
@require_auth
def add_saved(user, client):
    data = request.json or {}
    name = (data.get("name") or "").strip()
    country = (data.get("country") or "").strip()
    city = (data.get("city") or "").strip()

    if not name:
        return jsonify({"error": "name required"}), 400

    try:
        existing = (client.table("saved_universities").select("id")
                    .eq("user_id", user.id).eq("university_name", name).execute())
        if existing.data:
            return jsonify({"ok": True, "already": True})

        client.table("saved_universities").insert({
            "user_id": user.id,
            "university_name": name,
            "country": country,
            "city": city
        }).execute()
        return jsonify({"ok": True, "added": True})
    except Exception as e:
        if "23505" in str(e) or "duplicate key" in str(e).lower():
            return jsonify({"ok": True, "already": True})
        return db_error("POST /api/saved", e)


@app.route("/api/saved/<path:name>", methods=["DELETE"])
@require_auth
def remove_saved(user, client, name):
    try:
        (client.table("saved_universities").delete()
         .eq("user_id", user.id).eq("university_name", name).execute())
        return jsonify({"ok": True, "removed": True})
    except Exception as e:
        return db_error("DELETE /api/saved", e)


# ============================================================
# TEST RESULTS
# ============================================================

@app.route("/api/tests", methods=["GET"])
@require_auth
def get_tests(user, client):
    try:
        response = (client.table("test_results").select("*")
                    .eq("user_id", user.id).order("created_at", desc=True).execute())
        return jsonify({"tests": response.data or []})
    except Exception as e:
        return db_error("GET /api/tests", e)


@app.route("/api/tests", methods=["POST"])
@require_auth
def save_test(user, client):
    data = request.json or {}
    categories = data.get("categories") or {}
    summary = str(data.get("summary") or "").strip()[:2000]

    # Не даём записать в базу что угодно и сколько угодно
    if not isinstance(categories, dict):
        return jsonify({"error": "Неверный формат результата"}), 400
    if len(json.dumps(categories, ensure_ascii=False)) > 50000:
        return jsonify({"error": "Результат теста слишком большой"}), 413

    try:
        inserted = client.table("test_results").insert({
            "user_id": user.id,
            "categories": categories,
            "summary": summary
        }).execute()
    except Exception as e:
        return db_error("POST /api/tests", e)

    # Ответы на вопросы — в приватную таблицу test_answers.
    # Пользователь может только записать их (RLS), прочитать — нельзя:
    # они видны только в дашборде Supabase. На сайте не показываются.
    _save_test_answers(client, user.id, inserted, data.get("answers"))
    return jsonify({"ok": True})


def _save_test_answers(client, user_id, inserted, raw):
    """Ошибка здесь не должна ломать сохранение результата — только пишем в лог."""
    if not isinstance(raw, dict):
        return
    answers = raw.get("answers")
    if not isinstance(answers, dict) or not answers:
        return
    try:
        if len(json.dumps(answers, ensure_ascii=False)) > 20000:
            print("POST /api/tests: answers too large, skipped")
            return
        test_id = (inserted.data or [{}])[0].get("id")
        if not test_id:
            return
        client.table("test_answers").insert({
            "test_id": test_id,
            "user_id": user_id,
            "degree": str(raw.get("degree") or "")[:20] or None,
            "citizenship": str(raw.get("citizenship") or "")[:5] or None,
            "lang": str(raw.get("lang") or "")[:5] or None,
            "answers": answers,
        }, returning="minimal").execute()
    except Exception as e:
        print("POST /api/tests: answers not saved:", e)


# ============================================================
# ФОКУС: ТАЙМЕР УЧЁБЫ (таблица study_sessions)
# ============================================================

STUDY_MIN_SEC = 60            # меньше минуты не сохраняем
STUDY_MAX_SEC = 12 * 3600     # один таймер — не больше 12 часов
STUDY_MAX_AGE_DAYS = 14       # офлайн-очередь может прислать сессию максимум двухнедельной давности
STREAK_MIN_SEC = 15 * 60      # день идёт в серию, если за него набралось 15 минут
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


def _parse_iso(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _clean_label(value):
    label = re.sub(r"\s+", " ", str(value or "")).strip()
    return label[:60]


def _streaks(day_totals, today):
    """day_totals: {date: секунды}. Серия — подряд идущие дни по 15+ минут.
    Если сегодня ещё не набралось 15 минут, серия считается до вчера (она не сгорает до конца дня)."""
    good = {d for d, s in day_totals.items() if s >= STREAK_MIN_SEC}
    cur, d = 0, today
    if d not in good:
        d = d - timedelta(days=1)
    while d in good:
        cur += 1
        d = d - timedelta(days=1)
    best, run, prev = 0, 0, None
    for d in sorted(good):
        run = run + 1 if prev is not None and (d - prev).days == 1 else 1
        best = max(best, run)
        prev = d
    return cur, best


@app.route("/api/study/sessions", methods=["POST"])
@require_auth
def add_study_session(user, client):
    data = request.json or {}
    label = _clean_label(data.get("label"))
    started = _parse_iso(data.get("started_at"))
    ended = _parse_iso(data.get("ended_at"))
    client_id = str(data.get("client_id") or "")
    try:
        duration = int(data.get("duration_sec"))
    except (TypeError, ValueError):
        duration = 0
    try:
        local_date = date.fromisoformat(str(data.get("local_date") or ""))
    except ValueError:
        local_date = None

    now = datetime.now(timezone.utc)
    if not label:
        return jsonify({"error": "Напиши, что ты учил"}), 400
    if not started or not ended or ended <= started:
        return jsonify({"error": "Неверное время сессии"}), 400
    if ended > now + timedelta(minutes=5):
        return jsonify({"error": "Время сессии в будущем"}), 400
    if ended < now - timedelta(days=STUDY_MAX_AGE_DAYS):
        return jsonify({"error": "Сессия слишком старая"}), 400
    if duration < STUDY_MIN_SEC:
        return jsonify({"error": "Меньше минуты не сохраняется"}), 400
    # активное время не может быть больше, чем прошло от старта до конца (паузы не считаются)
    duration = min(duration, int((ended - started).total_seconds()) + 60, STUDY_MAX_SEC)
    # локальная дата пользователя может отличаться от даты по UTC максимум на сутки
    if not local_date or abs((local_date - ended.date()).days) > 1:
        local_date = ended.date()
    if client_id and not _CLIENT_ID_RE.match(client_id):
        client_id = ""

    row = {
        "user_id": user.id,
        "label": label,
        "duration_sec": duration,
        "started_at": started.isoformat(),
        "ended_at": ended.isoformat(),
        "local_date": local_date.isoformat(),
    }
    if client_id:
        row["client_id"] = client_id

    try:
        client.table("study_sessions").insert(row).execute()
        return jsonify({"ok": True, "duration_sec": duration, "local_date": row["local_date"]})
    except Exception as e:
        # та же сессия уже пришла раньше (повторная отправка из офлайн-очереди)
        if "23505" in str(e) or "duplicate key" in str(e).lower():
            return jsonify({"ok": True, "already": True})
        return db_error("POST /api/study/sessions", e)


@app.route("/api/study/summary", methods=["GET"])
@require_auth
def study_summary(user, client):
    """Итоги по дням: сколько и что учил, серия дней.
    ?today=YYYY-MM-DD — сегодняшняя дата по часам пользователя, ?days=N — сколько дней показать (до 90)."""
    try:
        today = date.fromisoformat(request.args.get("today", ""))
    except ValueError:
        today = datetime.now(timezone.utc).date()
    if abs((today - datetime.now(timezone.utc).date()).days) > 1:
        today = datetime.now(timezone.utc).date()
    try:
        days = max(1, min(90, int(request.args.get("days", 30))))
    except ValueError:
        days = 30

    since = today - timedelta(days=400)
    try:
        rows, start = [], 0
        while True:  # постранично, чтобы не упереться в лимит 1000 строк
            res = (client.table("study_sessions")
                   .select("label,duration_sec,local_date")
                   .eq("user_id", user.id)
                   .gte("local_date", since.isoformat())
                   .order("local_date", desc=True)
                   .range(start, start + 999).execute())
            batch = res.data or []
            rows.extend(batch)
            if len(batch) < 1000 or len(rows) >= 20000:
                break
            start += 1000
    except Exception as e:
        return db_error("GET /api/study/summary", e)

    totals, per_day = {}, {}
    for r in rows:
        try:
            d = date.fromisoformat(r["local_date"])
        except (KeyError, TypeError, ValueError):
            continue
        sec = int(r.get("duration_sec") or 0)
        totals[d] = totals.get(d, 0) + sec
        if (today - d).days < days:
            label = _clean_label(r.get("label")) or "—"
            key = label.casefold()            # «Китайский» и «китайский» складываются
            bucket = per_day.setdefault(d, {})
            if key not in bucket:
                bucket[key] = {"label": label, "sec": 0, "count": 0}
            bucket[key]["sec"] += sec
            bucket[key]["count"] += 1

    current, best = _streaks(totals, today)
    week = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        week.append({"date": d.isoformat(), "sec": totals.get(d, 0)})
    out_days = []
    for d in sorted(per_day.keys(), reverse=True):
        items = sorted(per_day[d].values(), key=lambda x: -x["sec"])
        out_days.append({"date": d.isoformat(), "total_sec": totals.get(d, 0), "items": items})

    labels = []
    for r in rows:  # недавние названия — для подсказок в поле «Что учишь?»
        lab = _clean_label(r.get("label"))
        if lab and lab.casefold() not in {x.casefold() for x in labels}:
            labels.append(lab)
        if len(labels) >= 8:
            break

    return jsonify({
        "today": today.isoformat(),
        "today_sec": totals.get(today, 0),
        "streak": current,
        "best_streak": best,
        "streak_min_sec": STREAK_MIN_SEC,
        "week": week,
        "days": out_days,
        "recent_labels": labels,
    })


# ============================================================
# ФОКУС: СОХРАНЁННЫЕ ЦИТАТЫ (таблица saved_quotes)
# ============================================================

@app.route("/api/quotes/saved", methods=["GET"])
@require_auth
def get_saved_quotes(user, client):
    try:
        res = (client.table("saved_quotes").select("quote_id,saved_at")
               .eq("user_id", user.id).order("saved_at", desc=True).execute())
        return jsonify({"saved": [r["quote_id"] for r in (res.data or [])]})
    except Exception as e:
        return db_error("GET /api/quotes/saved", e)


@app.route("/api/quotes/saved", methods=["POST"])
@require_auth
def add_saved_quote(user, client):
    data = request.json or {}
    try:
        qid = int(data.get("quote_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "quote_id required"}), 400
    if qid < 1 or qid > 10000:
        return jsonify({"error": "quote_id out of range"}), 400
    try:
        client.table("saved_quotes").insert({"user_id": user.id, "quote_id": qid}).execute()
        return jsonify({"ok": True, "added": True})
    except Exception as e:
        if "23505" in str(e) or "duplicate key" in str(e).lower():
            return jsonify({"ok": True, "already": True})
        return db_error("POST /api/quotes/saved", e)


@app.route("/api/quotes/saved/<int:qid>", methods=["DELETE"])
@require_auth
def remove_saved_quote(user, client, qid):
    try:
        (client.table("saved_quotes").delete()
         .eq("user_id", user.id).eq("quote_id", qid).execute())
        return jsonify({"ok": True, "removed": True})
    except Exception as e:
        return db_error("DELETE /api/quotes/saved", e)


# ============================================================
# ПРОФИЛЬ: гражданство и уровень обучения (общие для всех устройств)
# ============================================================

DEGREES = ("foundation", "bachelor", "master", "phd")


@app.route("/api/profile", methods=["GET"])
@require_auth
def get_profile(user, client):
    try:
        res = (client.table("profiles").select("name,citizenship,degree,consent_at,created_at")
               .eq("id", user.id).limit(1).execute())
        row = (res.data or [None])[0] or {}
        return jsonify({"profile": {
            "name": row.get("name") or "",
            "citizenship": row.get("citizenship"),
            "degree": row.get("degree"),
            "consent_at": row.get("consent_at"),
            "created_at": row.get("created_at")
        }})
    except Exception as e:
        return db_error("GET /api/profile", e)


@app.route("/api/profile", methods=["PUT", "PATCH"])
@require_auth
def update_profile(user, client):
    data = request.json or {}
    patch = {}
    if "citizenship" in data:
        cit = (data.get("citizenship") or "").strip().upper()
        if cit and not re.match(r"^[A-Z]{2}$", cit):
            return jsonify({"error": "citizenship must be a 2-letter code"}), 400
        patch["citizenship"] = cit or None
    if "degree" in data:
        deg = (data.get("degree") or "").strip().lower()
        if deg and deg not in DEGREES:
            return jsonify({"error": "unknown degree"}), 400
        patch["degree"] = deg or None
    if not patch:
        return jsonify({"error": "nothing to update"}), 400
    patch["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        res = client.table("profiles").update(patch).eq("id", user.id).execute()
        if not res.data:
            # строки профиля нет (старый аккаунт) — создаём
            name = (user.user_metadata or {}).get("name", "") if user.user_metadata else ""
            client.table("profiles").upsert(dict(patch, id=user.id, name=name)).execute()
        return jsonify({"ok": True})
    except Exception as e:
        return db_error("PUT /api/profile", e)


# ============================================================
# ВЫХОД (завершает сессию и в Supabase, а не только в браузере)
# ============================================================

@app.route("/api/logout", methods=["POST"])
def logout_route():
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify({"ok": True})
    try:
        requests.post(SUPABASE_URL.rstrip("/") + "/auth/v1/logout?scope=local",
                      headers={"apikey": SUPABASE_ANON_KEY, "Authorization": auth_header}, timeout=8)
    except Exception:
        print("logout skipped:", traceback.format_exc(limit=1))
    return jsonify({"ok": True})


# ============================================================
# УДАЛЕНИЕ ДАННЫХ ПО ВЫБОРУ / УДАЛЕНИЕ АККАУНТА
# Лимиты (ИИ-тесты и т.п.) при этом не обнуляются — они хранятся отдельно.
# ============================================================

DELETE_PARTS = ("saved", "tests", "study", "quotes", "profile", "account")


@app.route("/api/account/delete", methods=["POST"])
@require_auth
def delete_account_data(user, client):
    data = request.json or {}
    parts = data.get("parts")
    if not isinstance(parts, list) or not parts:
        return jsonify({"error": "Выбери, что удалить"}), 400
    parts = [str(p).strip().lower() for p in parts][:10]
    if any(p not in DELETE_PARTS for p in parts):
        return jsonify({"error": "unknown part"}), 400
    if "account" in parts:
        if (data.get("confirm") or "").strip().upper() not in ("УДАЛИТЬ", "DELETE", "ЖОЮ", "删除", "ӨЧҮРҮҮ"):
            return jsonify({"error": "Чтобы удалить аккаунт, впиши слово для подтверждения"}), 400
        parts = ["account"]
    try:
        res = client.rpc("delete_my_data", {"p_parts": parts}).execute()
        return jsonify({"ok": True, "deleted": res.data or {}})
    except Exception as e:
        return db_error("POST /api/account/delete", e)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
