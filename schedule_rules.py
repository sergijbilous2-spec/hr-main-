"""
Розклад відправок: щодня / у вибрані дні тижня / у конкретну дату. Час завжди Europe/Kyiv.

Формат завдання в schedule_jobs.json (старі записи без days/date вважаються «щодня»):
  {"owner_user_id": 1, "time": "10:00", "days": [0, 3] | null, "date": "2026-12-15" | null,
   "chats": [...], "posts": [...], "enabled": true}
  days: 0 = понеділок ... 6 = неділя
"""
import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Kyiv")
STATE_FILE = "schedule_state.json"
GRACE_MIN = int(os.getenv("SCHEDULE_GRACE_MIN", "10"))  # скільки хвилин після призначеного часу ще відправляємо
DAY_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]


def now_kyiv() -> datetime:
    return datetime.now(TZ)


def _parse_time(s: str):
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", s or "")
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ValueError("Невірний час. Приклад: 10:00")
    return int(m[1]), int(m[2])


def build_job(owner_user_id, mode, time_str, days, date_str, posts, chats, now=None) -> dict:
    """Створює завдання з даних форми. mode: daily | days | date. Кидає ValueError з текстом для користувача."""
    now = now or now_kyiv()
    h, m = _parse_time(time_str)
    job = {"owner_user_id": owner_user_id, "time": f"{h:02d}:{m:02d}", "days": None, "date": None,
           "chats": list(chats), "posts": list(posts), "enabled": True}
    if mode == "days":
        try:
            ds = sorted({int(x) for x in days})
        except ValueError:
            raise ValueError("Невірні дні тижня")
        if not ds or any(d < 0 or d > 6 for d in ds):
            raise ValueError("Оберіть хоча б один день тижня")
        job["days"] = ds
    elif mode == "date":
        try:
            d = datetime.strptime((date_str or "").strip(), "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("Оберіть дату")
        when = datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)
        if when <= now:
            raise ValueError("Цей час уже минув")
        job["date"] = d.isoformat()
    elif mode != "daily":
        raise ValueError("Невідомий тип розкладу")
    return job


def describe(job: dict) -> str:
    t = job.get("time", "?")
    if job.get("date"):
        d = datetime.strptime(job["date"], "%Y-%m-%d")
        tail = " (минуло)" if is_expired(job) else ""
        return f"{d:%d.%m.%Y} о {t}{tail}"
    if job.get("days"):
        return ", ".join(DAY_SHORT[d] for d in job["days"]) + f" о {t}"
    return f"щодня о {t}"


def is_expired(job: dict, now=None) -> bool:
    if not job.get("date"):
        return False
    now = now or now_kyiv()
    h, m = _parse_time(job.get("time", "00:00"))
    d = datetime.strptime(job["date"], "%Y-%m-%d")
    return datetime(d.year, d.month, d.day, h, m, tzinfo=TZ) + timedelta(minutes=GRACE_MIN) <= now


def job_uid(job: dict) -> str:
    core = {k: job.get(k) for k in ("owner_user_id", "time", "days", "date", "chats", "posts")}
    return hashlib.sha1(json.dumps(core, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def occurrence_key(job: dict, now=None):
    """Повертає ключ запуску 'YYYY-MM-DD HH:MM', якщо завдання треба виконати зараз, інакше None."""
    if job.get("enabled", True) is False:
        return None
    try:
        h, m = _parse_time(job.get("time", ""))
    except ValueError:
        return None
    now = (now or now_kyiv()).astimezone(TZ)
    for back in (0, 1):  # сьогодні і вчора: щоб не губити запуск через північ
        day = (now - timedelta(days=back)).date()
        if job.get("date"):
            if day.isoformat() != job["date"]:
                continue
        elif job.get("days"):
            if day.weekday() not in job["days"]:
                continue
        sched = datetime(day.year, day.month, day.day, h, m, tzinfo=TZ)
        delta = (now - sched).total_seconds() / 60
        if 0 <= delta < GRACE_MIN:
            return sched.strftime("%Y-%m-%d %H:%M")
    return None


def _load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def due_jobs(jobs, now=None):
    """[(job, key), ...] завдання, які треба відправити зараз і ще не відправлені."""
    state = _load_state()
    out = []
    for job in jobs:
        key = occurrence_key(job, now)
        if key and state.get(job_uid(job)) != key:
            out.append((job, key))
    return out


def mark_done(job: dict, key: str):
    """Викликайте ДО відправки, щоб після збою не було дублів."""
    state = _load_state()
    state[job_uid(job)] = key
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)