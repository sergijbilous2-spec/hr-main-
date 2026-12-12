"""
Список Telegram-акаунтів для відправки. Береться зі змінних середовища (значення сесій НЕ показуються):

  TG_SESSION_STRING          -> акаунт "main" (основний)
  TG_SESSION_STRING_HR2      -> акаунт "HR2"
  TG_SESSION_STRING_ANNA     -> акаунт "ANNA"
  ...будь-яка кількість змінних, назва яких починається з TG_SESSION_STRING або TG_SESSION

Ім'я акаунта = те, що стоїть після префікса (літери, цифри, _ і -). Регістр у назві змінної не важливий.
Для всіх акаунтів використовуються однакові TG_API_ID і TG_API_HASH.

При запуску в лог пишеться рядок [accounts] зі списком знайдених і відхилених змінних (лише назви, без значень).

Файл accounts_info.json (id -> ім'я з Telegram) пише poster_userbot.py після підключення;
вебпанель використовує його лише для підписів у списку.
"""
import json
import os
import re

PREFIX = "TG_SESSION_STRING_"  # лишено для сумісності
INFO_FILE = "accounts_info.json"
NAME_RE = re.compile(r"[A-Za-z0-9_\-]+")


def _clean(val: str) -> str:
    """Прибирає лапки та будь-які пробіли/переноси рядка, які могли потрапити при вставці в Render."""
    val = (val or "").strip().strip("\"'")
    return "".join(val.split())


def scan_env(environ=None):
    """(знайдені, відхилені): знайдені = {ім'я: (змінна, значення)}, відхилені = [(змінна, причина)]."""
    environ = os.environ if environ is None else environ
    found, rejected = {}, []
    for key in sorted(environ):
        upper = key.upper()
        if not upper.startswith("TG_SESSION"):
            continue
        val = _clean(environ[key])
        if upper == "TG_SESSION_STRING":
            name = "main"
        else:
            rest = key[len("TG_SESSION_STRING"):] if upper.startswith("TG_SESSION_STRING") else key[len("TG_SESSION"):]
            name = rest.lstrip("_-").strip()
            if not name:
                rejected.append((key, "немає імені після префікса (потрібно, наприклад, TG_SESSION_STRING_HR2)"))
                continue
            if not NAME_RE.fullmatch(name):
                rejected.append((key, "ім'я має містити лише літери, цифри, _ та -"))
                continue
            if name.lower() == "main":
                rejected.append((key, "ім'я main зарезервоване для TG_SESSION_STRING"))
                continue
        if not val:
            rejected.append((key, "порожнє значення"))
            continue
        if name in found:
            rejected.append((key, f"дублікат імені {name}"))
            continue
        found[name] = (key, val)
    return found, rejected


def load_sessions() -> dict:
    """{'main': '<рядок сесії>', 'HR2': '...'}. Лише непорожні значення."""
    found, _ = scan_env()
    return {name: val for name, (_, val) in found.items()}


def account_ids() -> list:
    """Імена акаунтів без значень сесій: main першим, решта за алфавітом."""
    return sorted(load_sessions().keys(), key=lambda x: (x != "main", x.lower()))


def describe_env() -> str:
    """Короткий опис для логів: що знайдено, що відхилено, які ще TG_* змінні є. Значення не показуються."""
    found, rejected = scan_env()
    parts = []
    for name, (key, val) in sorted(found.items(), key=lambda x: (x[0] != "main", x[0].lower())):
        warn = " (значення підозріло коротке: це точно рядок сесії?)" if len(val) < 100 else ""
        parts.append(f"{name} <- {key}{warn}")
    text = "знайдено акаунтів: " + (", ".join(parts) if parts else "жодного")
    if rejected:
        text += "; відхилено: " + "; ".join(f"{k}: {why}" for k, why in rejected)
    other = sorted(k for k in os.environ if k.upper().startswith("TG_") and not k.upper().startswith("TG_SESSION"))
    if other:
        text += "; інші TG_-змінні: " + ", ".join(other)
    return text


def log_env():
    print(f"[accounts] {describe_env()}", flush=True)


def load_info() -> dict:
    try:
        with open(INFO_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_info(info: dict):
    tmp = INFO_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
    os.replace(tmp, INFO_FILE)


def label(acc_id: str) -> str:
    """Підпис для вебу: 'main — Anna (id 123)' або просто 'main'."""
    name = load_info().get(acc_id)
    return f"{acc_id} — {name}" if name else acc_id


log_env()