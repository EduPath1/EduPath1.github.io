"""
EduPath — мониторинг (шаг 16). Запускается из GitHub Actions каждый час.

Что проверяет (ни одна проверка НЕ тратит Tavily):
  * сайт на GitHub Pages: главные страницы открываются, каталог вузов на месте;
  * бэкенд на Render: /health (сервер + база), вход тест-аккаунтом, профиль;
  * воркер вузов (Cloudflare): /health, поиск по реестру ROR, карточки каталога из кэша;
  * раз в сутки в 16:00 по Алматы — глубокая проверка воркера (ИИ, ROR, Wikidata, курсы валют);
  * лента «Контент» обновлялась не позже 12 часов назад.

Когда пишет в Telegram:
  * что-то сломалось — сразу; пока не починено — напоминание раз в 3 часа;
  * всё починилось — «снова работает»;
  * всё хорошо — раз в 3 дня сводка + статистика сайта за 3 дня;
  * каждый день в 16:00 — отчёт воркера (ИИ, Wikidata, ROR, курсы валют), даже если всё хорошо.

Ошибки ежедневной проверки помнятся до следующей такой же проверки: часовые запуски их
не перепроверяют, поэтому и не пишут «снова работает», пока проверка не пройдёт на самом деле.

Секреты (GitHub → Settings → Secrets → Actions):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, MONITOR_EMAIL, MONITOR_PASSWORD, ADMIN_STATS_TOKEN
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

SITE = "https://edupath1.github.io"
BACKEND = "https://edupath1-github-io.onrender.com"
WORKER = "https://edupath-university-search.muqiyatalkar.workers.dev"
SUPABASE = "https://upqvqqotslqubqdhvjkc.supabase.co"
SUPABASE_KEY = "sb_publishable_FKrfmv2082XopsZ-EuZHWw_JwoA6rVm"  # публичный ключ, он и так есть на сайте

PAGES = ["index.html", "app.html", "universities.html", "test.html", "content.html",
         "focus.html", "resources.html", "profile.html", "privacy.html", "terms.html"]

REMIND_EVERY = timedelta(hours=3)
SUMMARY_EVERY = timedelta(days=3) - timedelta(minutes=30)   # запас, чтобы сводка не «уползала» на час
DEEP_HOUR = 16                      # ежедневная глубокая проверка — в 16:00 по Алматы
DEEP_TAG = " (по проверке воркера в 16:00)"

STATE_FILE = os.environ.get("MONITOR_STATE", "monitor-state.json")
ALMATY = timezone(timedelta(hours=5))
NOW = datetime.now(timezone.utc)


def env(name):
    return os.environ.get(name, "").strip()


def http(method, url, body=None, headers=None, timeout=30):
    """Возвращает (статус, json-или-текст). Статус 0 — сеть/таймаут."""
    data = json.dumps(body).encode() if body is not None else None
    h = {"User-Agent": "EduPath-Monitor/1.0"}
    if data is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        status = e.code
    except Exception as e:  # таймаут, DNS, обрыв
        return 0, str(e)[:200]
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


# ---------------------------------------------------------------- проверки

def check_site(fails, info):
    for p in PAGES:
        st, _ = http("GET", f"{SITE}/{p}", timeout=30)
        if st != 200:
            fails.append(f"Сайт: страница {p} не открывается (код {st})")
    st, cat = http("GET", f"{SITE}/catalog.json", timeout=30)
    n = len(cat.get("universities", [])) if isinstance(cat, dict) else 0
    if st != 200 or n < 40:
        fails.append(f"Сайт: каталог вузов пустой или не открывается (код {st}, вузов {n})")
    else:
        info.append(f"каталог: {n} вузов")


def check_feed(fails, info):
    st, feed = http("GET", f"{SITE}/feed.json", timeout=30)
    if st != 200 or not isinstance(feed, dict):
        fails.append(f"«Контент»: feed.json не открывается (код {st})")
        return
    try:
        upd = datetime.fromisoformat(str(feed.get("updated")).replace("Z", "+00:00"))
        if upd.tzinfo is None:
            upd = upd.replace(tzinfo=timezone.utc)
        age = NOW - upd
        if age > timedelta(hours=12):
            fails.append(f"«Контент»: лента не обновлялась {int(age.total_seconds() // 3600)} ч")
    except Exception:
        fails.append("«Контент»: в feed.json нет даты обновления")


def check_backend(fails, info):
    # Бесплатный Render засыпает: первый запрос может идти до минуты. Ошибка — только если 3 попытки подряд не прошли.
    last = None
    for attempt in range(3):
        st, data = http("GET", f"{BACKEND}/health", timeout=90)
        if st == 200 and isinstance(data, dict) and data.get("db"):
            if not data.get("alerts"):
                info.append("⚠️ на Render не заданы TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")
            break
        last = (st, data if isinstance(data, dict) else str(data)[:120])
        time.sleep(20)
    else:
        if last and last[0] == 503:
            fails.append("Бэкенд: сервер работает, но база Supabase не отвечает")
        else:
            fails.append(f"Бэкенд (Render) не отвечает: {last}")
        return False

    email, pwd = env("MONITOR_EMAIL"), env("MONITOR_PASSWORD")
    if not email or not pwd:
        info.append("⚠️ нет секретов MONITOR_EMAIL / MONITOR_PASSWORD — вход не проверен")
        return True
    st, data = http("POST", f"{BACKEND}/api/login", {"email": email, "password": pwd}, timeout=60)
    token = (data.get("session") or {}).get("access_token") if isinstance(data, dict) else None
    if st != 200 or not token:
        err = data.get("error") if isinstance(data, dict) else data
        fails.append(f"Вход на сайт не работает (код {st}: {err})")
        return True
    auth = {"Authorization": "Bearer " + token}
    for path in ("/api/me", "/api/profile", "/api/saved", "/api/study/summary"):
        st, _ = http("GET", BACKEND + path, headers=auth, timeout=60)
        if st != 200:
            fails.append(f"Бэкенд: {path} отвечает с ошибкой (код {st})")
    http("POST", f"{BACKEND}/api/logout", {}, headers=auth, timeout=30)
    return True


def check_worker(fails, info):
    st, h = http("GET", f"{WORKER}/health", timeout=30)
    if st != 200 or not isinstance(h, dict) or not h.get("ok"):
        fails.append(f"Воркер вузов (Cloudflare) не отвечает (код {st})")
        return
    missing = [k for k in ("ai", "cache", "tavily") if not h.get(k)]
    if str(h.get("version", "")).startswith("7") and not h.get("uniDb"):
        missing.append("UNI_DB_KEY (база вузов для ИИ-теста)")
    if missing:
        fails.append("Воркер вузов: не подключено " + ", ".join(missing))

    st, s = http("GET", f"{WORKER}/suggest?q=Harvard", timeout=40)
    if st != 200 or not isinstance(s, dict) or not s.get("results"):
        fails.append(f"Поиск вузов не работает (код {st})")

    st, c = http("POST", f"{WORKER}/catalog-status", {"degree": "bachelor"}, timeout=30)
    if st != 200 or not isinstance(c, dict):
        fails.append(f"Карточки каталога: ошибка (код {st})")
    elif not c.get("groups"):
        info.append("⚠️ кэш карточек каталога пуст (ночной прогрев ещё не прошёл?)")



def deep_check():
    """Глубокая проверка воркера. Возвращает (строки отчёта, список ошибок)."""
    st, d = http("GET", f"{WORKER}/health?deep=1", timeout=90)
    if st != 200 or not isinstance(d, dict):
        msg = f"Глубокая проверка воркера не прошла (код {st})"
        return [f"❌ Воркер не ответил на проверку (код {st})"], [msg]
    rows, fails = [], []

    ai = d.get("aiTest") or {}
    if ai.get("error") or not ai.get("json"):
        rows.append("❌ ИИ (Workers AI) — не отвечает")
        fails.append("ИИ (Workers AI) не отвечает — ИИ-тест и досье могут не работать")
    else:
        ms = ai.get("ms")
        rows.append("✅ ИИ (Workers AI)" + (f" — ответ за {ms / 1000:.1f} с" if isinstance(ms, (int, float)) else ""))

    wd = d.get("wikidataTest") or {}
    if wd.get("error"):
        rows.append("❌ Wikidata — не отвечает (валюта, языки и столица страны)")
        fails.append("Wikidata не отвечает (валюта, языки и столица страны в досье)")
    else:
        rows.append("✅ Wikidata")

    ror = d.get("rorTest") or {}
    if not ror.get("found"):
        rows.append("❌ Реестр вузов ROR — не отвечает")
        fails.append("Реестр вузов ROR не отвечает")
    else:
        rows.append("✅ Реестр вузов ROR")

    rt = d.get("ratesTest") or {}
    if rt.get("error"):
        rows.append("❌ Курсы валют — не обновляются")
        fails.append("Курсы валют не обновляются")
    else:
        kzt = rt.get("KZT")
        rows.append("✅ Курсы валют" + (f" — 1 $ = {kzt:.0f} ₸" if isinstance(kzt, (int, float)) else ""))

    if d.get("kvRead") is False:
        rows.append("❌ Кэш воркера (KV) — не читается")
        fails.append("Кэш воркера (KV) не читается")
    return rows, fails


def get_stats(days=3):
    tok = env("ADMIN_STATS_TOKEN")
    if not tok:
        return None, "нет секрета ADMIN_STATS_TOKEN"
    st, data = http("POST", f"{SUPABASE}/rest/v1/rpc/admin_stats", {"p_days": days, "p_token": tok},
                    headers={"apikey": SUPABASE_KEY}, timeout=40)
    if st != 200 or not isinstance(data, dict):
        return None, f"статистика недоступна (код {st})"
    return data, None


# ---------------------------------------------------------------- Telegram

def tg(text):
    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("Telegram не настроен, сообщение:\n" + text)
        return False
    st, data = http("POST", f"https://api.telegram.org/bot{token}/sendMessage",
                    {"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True}, timeout=20)
    if st != 200:
        print("Telegram error:", st, data)
        return False
    return True


def stats_text(s):
    pages = s.get("pages") or {}
    page_line = ", ".join(f"{k} {v}" for k, v in sorted(pages.items(), key=lambda x: -x[1])[:6]) or "—"
    top = s.get("top_unis") or []
    top_line = "\n".join(f"   {i}. {u['name']} — {u['n']}" for i, u in enumerate(top[:5], 1)) or "   —"
    return (
        f"📊 Статистика за {s.get('days')} дн. ({s.get('from')} — {s.get('to')})\n"
        f"👤 Пользователей всего: {s.get('users_total')} (новых: {s.get('users_new')}, заходили в аккаунт: {s.get('users_active')})\n"
        f"📱 Устройств на сайте: {s.get('devices')} · входов: {s.get('logins')}\n"
        f"📄 Страницы: {page_line}\n"
        f"🎓 Открыто карточек вузов: {s.get('uni_opens')} · поисков: {s.get('uni_searches')} · "
        f"по условиям: {s.get('criteria_searches')} · «похожие»: {s.get('similar')}\n"
        f"🔥 Чаще всего смотрели:\n{top_line}\n"
        f"🤖 ИИ-тестов пройдено: {s.get('tests_done')} (запусков: {s.get('ai_test_runs')}, упёрлись в лимит: {s.get('ai_limit_users')})\n"
        f"⭐ Сохранено вузов: {s.get('saved_unis')} · цитат: {s.get('saved_quotes')}\n"
        f"⏱ «Фокус»: {s.get('study_minutes')} мин у {s.get('study_users')} чел.\n"
        f"🔗 Открыто ссылок: «Контент» {s.get('content_opens')}, «Полезное» {s.get('resource_opens')}"
        + uni_db_text(s.get("uni_db"))
    )


def uni_db_text(u):
    """Строка про базу вузов ИИ-теста и расход Tavily (шаг «база вузов»)."""
    if not u:
        return ""
    progs = u.get("programs") or {}
    return (
        f"\n🏛 База вузов: {u.get('universities')} (Foundation {progs.get('foundation', 0)}, бакалавриат {progs.get('bachelor', 0)}) · "
        f"городов с расходами: {u.get('cities_with_costs')} из {u.get('cities')} · в очереди: {u.get('queue_pending')}, не нашлись: {u.get('queue_failed')}\n"
        f"🔎 Tavily в этом месяце: {u.get('tavily_month')} из {u.get('tavily_limit')}"
    )


def tavily_alert(state, local_now):
    """Сигнал в Telegram при 80 % и 95 % месячного лимита Tavily — один раз за месяц на каждый порог."""
    stats, err = get_stats(1)
    u = (stats or {}).get("uni_db") or {}
    used, limit = u.get("tavily_month") or 0, u.get("tavily_limit") or 1000
    month = local_now.strftime("%Y-%m")
    for lvl in (95, 80):
        if used >= limit * lvl / 100:
            if state.get(f"tavily{lvl}") != month:
                extra = ("Заполнение базы вузов остановлено до следующего месяца; поиск на сайте работает из кэша."
                         if lvl == 95 else "Заполнение базы замедлится, чтобы осталось на поиск на сайте.")
                if tg(f"⚠️ Tavily: использовано {used} из {limit} кредитов ({used * 100 // limit} %) за {month}. {extra}"):
                    state[f"tavily{lvl}"] = month
                    state["tavily80"] = month
            break


# ---------------------------------------------------------------- main

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def ts(dt):
    return dt.isoformat()


def since(state, key):
    v = state.get(key)
    if not v:
        return None
    try:
        return NOW - datetime.fromisoformat(v)
    except ValueError:
        return None


def main():
    state = load_state()
    force_summary = env("FORCE_SUMMARY") == "1"
    local_now = NOW.astimezone(ALMATY)
    today = local_now.date().isoformat()
    # Ежедневный отчёт: отдельный запуск по расписанию в 16:00 (DEEP_RUN=1),
    # а если GitHub его пропустил — первый часовой запуск после 16:00.
    daily = (env("DEEP_RUN") == "1" or local_now.hour >= DEEP_HOUR) and state.get("report_day") != today
    deep = daily or force_summary
    reported = False   # в этом запуске ушёл ежедневный отчёт — он и есть сообщение о проблеме

    try:
        tavily_alert(state, local_now)
    except Exception as e:  # сигнал о лимите не должен ломать мониторинг
        print("tavily alert:", e)

    fails, info = [], []
    check_site(fails, info)
    check_feed(fails, info)
    check_backend(fails, info)
    check_worker(fails, info)

    local = NOW.astimezone(ALMATY).strftime("%d.%m %H:%M")
    if deep:
        rows, deep_fails = deep_check()
        state["deep_fails"] = deep_fails
        state["last_deep"] = ts(NOW)
        if daily:
            head = "🤖 EduPath: проверка воркера" + (" — всё работает" if not deep_fails else f" — проблем: {len(deep_fails)}")
            if tg(f"{head} ({local} по Алматы)\n\n" + "\n".join(rows) + "\n\nСледующая проверка — завтра в 16:00."):
                state["report_day"] = today
                reported = True
    # ошибки ежедневной проверки держим до следующей проверки, а не «забываем» через час
    fails += [f + DEEP_TAG for f in state.get("deep_fails", [])]
    was_failing = bool(state.get("failing"))
    sig = sorted(fails)

    if fails:
        remind_age = since(state, "last_alert")
        changed = sig != state.get("failing")
        only_deep = all(f.endswith(DEEP_TAG) for f in fails)
        if reported and only_deep:
            # о сбое ежедневной проверки только что написал отчёт — второе сообщение не шлём
            state["last_alert"] = ts(NOW)
        elif not was_failing or changed or remind_age is None or remind_age >= REMIND_EVERY:
            head = "🔴 EduPath: есть проблемы" if not was_failing else "🔴 EduPath: всё ещё есть проблемы"
            if was_failing and changed:
                head = "🔴 EduPath: проблемы изменились"
            started = state.get("failing_since") or ts(NOW)
            body = "\n".join("• " + f for f in fails)
            extra = ""
            if was_failing:
                mins = int((NOW - datetime.fromisoformat(started)).total_seconds() // 60)
                extra = f"\n\nНе работает уже ~{mins // 60} ч {mins % 60} мин."
            if tg(f"{head} ({local} по Алматы)\n\n{body}{extra}\n\nСледующее напоминание — через 3 часа, если не починится."):
                state["last_alert"] = ts(NOW)
        state["failing"] = sig
        state.setdefault("failing_since", ts(NOW))
    else:
        if was_failing:
            mins = int((NOW - datetime.fromisoformat(state.get("failing_since", ts(NOW)))).total_seconds() // 60)
            tg(f"✅ EduPath снова работает ({local} по Алматы). Проблемы длились ~{mins // 60} ч {mins % 60} мин.")
        for k in ("failing", "failing_since", "last_alert"):
            state.pop(k, None)

    sum_age = since(state, "last_summary")
    if force_summary or sum_age is None or sum_age >= SUMMARY_EVERY:
        stats, err = get_stats(3)
        status = "✅ Всё работает" if not fails else f"🔴 Есть проблемы ({len(fails)}) — см. сообщения выше"
        lines = [f"🧭 EduPath: сводка ({local} по Алматы)", status,
                 "Проверки: сайт, бэкенд, вход, база, поиск вузов, кэш, лента «Контент». ИИ и Wikidata — в ежедневном отчёте в 16:00."]
        if info:
            lines.append("\n".join("• " + i for i in info))
        lines.append("")
        lines.append(stats_text(stats) if stats else "📊 Статистика: " + err)
        if tg("\n".join(lines)):
            state["last_summary"] = ts(NOW)

    with open(STATE_FILE, "w") as f:
        json.dump(state, f)
    print("fails:", fails)
    print("info:", info)
    return 0


if __name__ == "__main__":
    sys.exit(main())
