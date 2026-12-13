import hashlib
import hmac
import os
import re
import time
from datetime import datetime
from typing import List
from urllib.parse import quote_plus

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, FileResponse
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat

import schedule_rules
import supabase_store


load_dotenv()


ACCESS_PASSWORD = os.getenv("BOT_ACCESS_PASSWORD", "1234")
SESSION_SECRET = os.getenv("WEB_SECRET", ACCESS_PASSWORD + "_hr_simple_secret")
DEFAULT_UID = 1

TG_API_ID_RAW = (os.getenv("TG_API_ID") or os.getenv("API_ID") or "").strip()
TG_API_HASH = (os.getenv("TG_API_HASH") or os.getenv("API_HASH") or "").strip()

DEFAULT_ACCOUNTS = {
    "acc_1": {"title": "Акаунт 1", "phone": "", "session_string": ""},
    "acc_2": {"title": "Акаунт 2", "phone": "", "session_string": ""},
}


def get_tg_api_credentials() -> tuple[int, str]:
    if not TG_API_ID_RAW.isdigit() or not TG_API_HASH:
        raise ValueError("Не задано TG_API_ID / TG_API_HASH у змінних середовища (.env)")
    return int(TG_API_ID_RAW), TG_API_HASH


def password_ok(password: str) -> bool:
    return hmac.compare_digest(password.strip().encode("utf-8"), ACCESS_PASSWORD.encode("utf-8"))


KEY_CHATS = "chats"
KEY_LABELS = "chat_labels"
KEY_SCHEDULE = "schedule_jobs"
KEY_HISTORY = "send_history"
KEY_QUEUE = "command_queue"
KEY_RESULT = "bot_result"
KEY_ACCOUNTS = "tg_accounts"
KEY_AUTH_PENDING = "tg_auth_pending"

# Короткий TTL-кеш (в секундах), щоб уникнути десятків однакових читань з БД за один клік/рендер
_STORE_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_TTL_SEC = 4.0


def _invalidate_cache(key: str):
    _STORE_CACHE.pop(key, None)


def load_data(key: str, default):
    now = time.monotonic()
    cached = _STORE_CACHE.get(key)
    if cached and (now - cached[0]) <= _CACHE_TTL_SEC:
        return cached[1]
    val = supabase_store.load_store(key, default)
    _STORE_CACHE[key] = (now, val)
    return val


def save_data(key: str, data):
    supabase_store.save_store(key, data)
    _STORE_CACHE[key] = (time.monotonic(), data)


app = FastAPI(title="HatchTech · HR Відправка")


def load_accounts() -> dict:
    raw = load_data(KEY_ACCOUNTS, None)
    if not isinstance(raw, dict) or not raw:
        save_data(KEY_ACCOUNTS, dict(DEFAULT_ACCOUNTS))
        return dict(DEFAULT_ACCOUNTS)
    return raw


def save_accounts(acc_map: dict):
    save_data(KEY_ACCOUNTS, acc_map)


def normalize_account(raw: str | None, acc_map: dict | None = None) -> str:
    if acc_map is None:
        acc_map = load_accounts()
    val = (raw or "").strip()
    if val in acc_map:
        return val
    return next(iter(acc_map.keys()), "acc_1")


def account_label(raw: str | None, acc_map: dict | None = None) -> str:
    if acc_map is None:
        acc_map = load_accounts()
    key = normalize_account(raw, acc_map)
    item = acc_map.get(key)
    if isinstance(item, dict) and item.get("title"):
        return str(item["title"])
    if isinstance(item, str) and item.strip():
        return item.strip()
    return key


def make_cookie_token() -> str:
    sig = hmac.new(SESSION_SECRET.encode("utf-8"), b"hr_password_auth", hashlib.sha256).hexdigest()[:24]
    return f"ok:{sig}"


def parse_cookie_user(request: Request) -> int | None:
    token = request.cookies.get("hr_auth")
    if not token or ":" not in token:
        return None
    prefix, sig = token.split(":", 1)
    expected = make_cookie_token().split(":", 1)[1]
    if prefix == "ok" and hmac.compare_digest(sig, expected):
        return DEFAULT_UID
    return None


def catalog_key(user_id: int) -> str:
    return f"catalog_{user_id}"


def load_catalog(user_id: int):
    k = catalog_key(user_id)
    items = load_data(k, None)
    if items is None:
        legacy = load_data("catalog", [])
        save_data(k, legacy)
        return legacy
    return items


def save_catalog(user_id: int, items):
    save_data(catalog_key(user_id), items)


def make_unique_post_id(title: str, existing_ids: set) -> str:
    clean = re.sub(r"\s+", " ", (title or "").strip())
    if not clean:
        clean = f"Пост {datetime.now().strftime('%H:%M:%S')}"
    clean = clean[:40]
    candidate = clean
    idx = 2
    while candidate in existing_ids:
        candidate = f"{clean} ({idx})"
        idx += 1
    return candidate


def safe_filename_part(post_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", (post_id or "").strip()).strip("_")
    return (cleaned or "post")[:40]


def get_chat_name(chat_ref, labels: dict | None = None) -> str:
    key = str(chat_ref)
    if labels is None:
        labels = load_data(KEY_LABELS, {})
    if isinstance(labels, dict) and key in labels:
        val = labels[key]
        if isinstance(val, dict) and val.get("title"):
            return str(val["title"])
        if isinstance(val, str) and val.strip():
            return val.strip()
    return key


def push_command(action: str, owner_user_id: int, extra: dict | None = None):
    _invalidate_cache(KEY_QUEUE)
    queue = supabase_store.load_store(KEY_QUEUE, [])
    if not isinstance(queue, list):
        queue = []
    entry = {
        "action": action,
        "owner_user_id": owner_user_id,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if extra:
        entry.update(extra)
    queue.append(entry)
    save_data(KEY_QUEUE, queue)


def esc(val) -> str:
    s = str(val or "")
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def normalize_chat_id(raw: str):
    """@username або t.me/name -> @name; числовий ID зберігається як є.
    Запрошувальні посилання t.me/+... не підтримуються."""
    s = (raw or "").strip()
    if not s:
        raise ValueError("Порожній ID")
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    m = re.fullmatch(r"(?:https?://)?(?:t\.me/|telegram\.me/)?@?([A-Za-z][A-Za-z0-9_]{3,31})", s)
    if m:
        return "@" + m.group(1)
    raise ValueError("Невірний ID. Приклад: -5514894896, -1001234567890 або @username")


def msg_redirect(text: str, path: str = "/") -> RedirectResponse:
    sep = "&" if "?" in path else "?"
    return RedirectResponse(f"{path}{sep}msg=" + quote_plus(text), status_code=303)


def image_src_url(user_id: int, image_ref: str) -> str:
    ref = (image_ref or "").strip()
    if not ref:
        return ""
    if ref.startswith("http://") or ref.startswith("https://"):
        return ref
    fname = os.path.basename(ref)
    return f"/media/{user_id}/{quote_plus(fname)}" if fname else ""


def _resolve_logo_path() -> str | None:
    candidates = [
        "хечтек.png",
        "hatchtech.png",
        os.path.join("assets", "hatchtech.png"),
        os.path.join("static", "hatchtech.png"),
    ]
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


@app.get("/brand-logo")
async def brand_logo():
    p = _resolve_logo_path()
    if p:
        return FileResponse(p)
    return JSONResponse({"error": "logo not found"}, status_code=404)


SELECT_AND_UPLOAD_JS = """<script>
(function () {
  function boxes(name) {
    return Array.prototype.slice.call(document.querySelectorAll('input[type="checkbox"][name="' + name + '"]'));
  }
  function sync(name) {
    var master = document.getElementById('all_' + name);
    if (!master) return;
    var b = boxes(name);
    var n = b.filter(function (x) { return x.checked; }).length;
    master.checked = b.length > 0 && n === b.length;
    master.indeterminate = n > 0 && n < b.length;
    var cnt = document.getElementById('cnt_' + name);
    if (cnt) cnt.textContent = '(' + n + ' / ' + b.length + ')';
  }
  function syncCardSelection(cb) {
    var card = cb.closest ? cb.closest('.pick-card') : null;
    if (card) {
      card.classList.toggle('selected', cb.checked);
    }
  }

  ['posts', 'chats'].forEach(function (name) {
    var master = document.getElementById('all_' + name);
    if (master) {
      master.addEventListener('change', function () {
        boxes(name).forEach(function (x) {
          x.checked = master.checked;
          syncCardSelection(x);
        });
        sync(name);
      });
    }
    boxes(name).forEach(function (x) {
      syncCardSelection(x);
      x.addEventListener('change', function () {
        syncCardSelection(x);
        sync(name);
      });
    });
    sync(name);
  });

  document.querySelectorAll('.pick-card.post-pick-card').forEach(function (card) {
    card.addEventListener('click', function (e) {
      if (e.target.closest('button') || e.target.tagName === 'INPUT') return;
      var cb = card.querySelector('input[type="checkbox"][name="posts"]');
      if (!cb) return;
      cb.checked = !cb.checked;
      syncCardSelection(cb);
      sync('posts');
    });
  });

  var folderInput = document.getElementById('addFolderInput');
  var folderInfo = document.getElementById('addFolderInfo');
  var uploadFolderBtn = document.getElementById('uploadFolderBtn');
  var folderTextInput = document.getElementById('addFolderText');
  var pickedFolderImages = [];

  if (folderInput && folderInfo) {
    folderInput.addEventListener('change', function (e) {
      var files = Array.prototype.slice.call(e.target.files || []);
      pickedFolderImages = files.filter(function (f) {
        return f.type && f.type.indexOf('image/') === 0;
      });
      if (!pickedFolderImages.length) {
        folderInfo.textContent = 'У папці не знайдено картинок';
        return;
      }
      folderInfo.textContent = 'Обрано картинок у папці: ' + pickedFolderImages.length;
    });
  }

  if (uploadFolderBtn) {
    uploadFolderBtn.addEventListener('click', function () {
      if (!pickedFolderImages.length) {
        alert('Спочатку обери папку з картинками');
        return;
      }
      uploadFolderBtn.disabled = true;
      folderInfo.textContent = 'Вивантажую ' + pickedFolderImages.length + ' картинок у базу...';

      var fd = new FormData();
      fd.append('text', folderTextInput ? folderTextInput.value : '');
      pickedFolderImages.forEach(function (file) {
        fd.append('files', file, file.name);
      });

      fetch('/post/batch_add', {
        method: 'POST',
        body: fd,
        credentials: 'same-origin'
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (data && data.ok) {
            window.location.href = '/?msg=' + encodeURIComponent('Вивантажено картинок із папки: ' + (data.created_ids ? data.created_ids.length : pickedFolderImages.length));
          } else {
            uploadFolderBtn.disabled = false;
            folderInfo.textContent = 'Помилка при вивантаженні папки';
          }
        })
        .catch(function () {
          uploadFolderBtn.disabled = false;
          folderInfo.textContent = 'Помилка з’єднання при вивантаженні';
        });
    });
  }

  var fetchBtn = document.getElementById('fetchPublicChatsBtn');
  var accSelect = document.getElementById('syncAccountSelect');
  var modal = document.getElementById('publicChatsModal');
  var modalClose = document.getElementById('closePublicChatsModal');
  var modalList = document.getElementById('publicChatsList');
  var modalStatus = document.getElementById('publicChatsStatus');
  var addSelectedBtn = document.getElementById('addSelectedPublicChatsBtn');

  function openModal() {
    if (modal) modal.style.display = 'flex';
  }
  function closeModal() {
    if (modal) modal.style.display = 'none';
  }
  if (modalClose) modalClose.addEventListener('click', closeModal);
  if (modal) {
    modal.addEventListener('click', function (e) {
      if (e.target === modal) closeModal();
    });
  }

  if (fetchBtn) {
    fetchBtn.addEventListener('click', function () {
      var accKey = accSelect ? accSelect.value : 'acc_1';
      openModal();
      modalList.innerHTML = '';
      modalStatus.textContent = 'Завантажую публічні чати з Telegram...';

      fetch('/chat/public_dialogs?account=' + encodeURIComponent(accKey), {
        credentials: 'same-origin'
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (!data || !data.ok) {
            modalStatus.textContent = 'Помилка: ' + ((data && data.error) || 'не вдалося отримати список чатів');
            return;
          }
          var chats = data.chats || [];
          if (!chats.length) {
            modalStatus.textContent = 'Публічних чатів із @username у цьому акаунті не знайдено.';
            return;
          }
          modalStatus.textContent = 'Знайдено публічних чатів: ' + chats.length + '. Обери потрібні та натисни «Додати обрані»:';
          chats.forEach(function (ch) {
            var row = document.createElement('label');
            row.className = 'modal-chat-item';
            var disabledAttr = ch.already_added ? 'disabled' : '';
            var badgeHtml = ch.already_added
              ? '<span class="warn-pill">Вже в базі</span>'
              : '<span class="ok-pill">' + (ch.kind || 'Чат') + '</span>';
            row.innerHTML =
              '<input type="checkbox" class="big-check pub-chat-cb" value="' + encodeURIComponent(JSON.stringify({username: ch.username, title: ch.title})) + '" ' + disabledAttr + '>' +
              '<div style="flex:1;min-width:0;">' +
                '<div><strong>' + (ch.title || ch.username) + '</strong> ' + badgeHtml + '</div>' +
                '<div style="font-size:12px;color:#52525b;">' + ch.username + '</div>' +
              '</div>';
            modalList.appendChild(row);
          });
        })
        .catch(function () {
          modalStatus.textContent = 'Помилка з’єднання при запиті до сервера.';
        });
    });
  }

  if (addSelectedBtn) {
    addSelectedBtn.addEventListener('click', function () {
      var checked = Array.prototype.slice.call(document.querySelectorAll('.pub-chat-cb:checked'));
      if (!checked.length) {
        alert('Обери хоча б один чат зі списку');
        return;
      }
      var selected = checked.map(function (cb) {
        return JSON.parse(decodeURIComponent(cb.value));
      });
      addSelectedBtn.disabled = true;
      modalStatus.textContent = 'Додаю обрані чати у базу...';

      fetch('/chat/batch_add_public', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        credentials: 'same-origin',
        body: JSON.stringify({chats: selected})
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (data && data.ok) {
            window.location.href = '/?msg=' + encodeURIComponent('Додано публічних чатів: ' + (data.added_count || selected.length));
          } else {
            addSelectedBtn.disabled = false;
            modalStatus.textContent = 'Помилка при додаванні чатів';
          }
        })
        .catch(function () {
          addSelectedBtn.disabled = false;
          modalStatus.textContent = 'Помилка з’єднання при додаванні чатів';
        });
    });
  }
})();
</script>"""


@app.get("/health")
async def health():
    return JSONResponse({"status": "ok"})


@app.get("/media/{user_id}/{filename}")
async def serve_media(user_id: int, filename: str):
    safe_name = os.path.basename(filename)
    path = os.path.join(f"images_{user_id}", safe_name)
    if os.path.exists(path):
        return FileResponse(path)
    return JSONResponse({"error": "not found"}, status_code=404)


def page_html(content: str, uid: int | None = None, active: str = "main", has_logo: bool = False) -> str:
    top = ""
    if uid is not None:
        m_cls = "nav-btn active" if active == "main" else "nav-btn"
        a_cls = "nav-btn active" if active == "accounts" else "nav-btn"
        c_cls = "nav-btn active" if active == "cabinet" else "nav-btn"
        logo_html = '<img src="/brand-logo" alt="HatchTech" class="brand-logo">' if has_logo else ""
        top = f"""
        <div class="bar">
            <div class="row" style="gap:12px;">
                <div class="brand-wrap">
                    {logo_html}
                    <span class="brand-tag">HR Відправка</span>
                </div>
                <a href="/" class="{m_cls}">🖼 Головна</a>
                <a href="/accounts" class="{a_cls}">🔐 Акаунти</a>
                <a href="/cabinet" class="{c_cls}">👤 Кабінет і Звіт</a>
            </div>
            <div><a href="/logout" class="link-out">Вийти</a></div>
        </div>
        """
    return f"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>HatchTech · HR Відправка</title>
<style>
    :root {{
        --ht-crimson: #c80e36;
        --ht-crimson-dark: #9f0929;
        --ht-orange: #f5820d;
        --ht-yellow: #ffd100;
        --ht-bg: #f6f7f9;
        --ht-surface: #ffffff;
        --ht-surface-alt: #fafafa;
        --ht-border: #e5e7eb;
        --ht-text: #18181b;
        --ht-muted: #52525b;
    }}
    body {{
        margin: 0;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        background: var(--ht-bg);
        color: var(--ht-text);
    }}
    .bar {{
        display: flex;
        flex-wrap: wrap;
        justify-content: space-between;
        align-items: center;
        gap: 10px;
        padding: 10px 20px;
        background: var(--ht-surface);
        border-bottom: 3px solid var(--ht-crimson);
        box-shadow: 0 2px 8px rgba(0, 0, 0, 0.04);
    }}
    .brand-wrap {{
        display: inline-flex;
        align-items: center;
        gap: 10px;
        margin-right: 6px;
    }}
    .brand-logo {{
        height: 36px;
        width: auto;
        display: block;
    }}
    .brand-tag {{
        font-size: 13px;
        font-weight: 700;
        color: var(--ht-crimson);
        background: #fff1f3;
        border: 1px solid #fecdd3;
        padding: 4px 10px;
        border-radius: 999px;
    }}
    .nav-btn {{
        color: var(--ht-muted);
        text-decoration: none;
        padding: 7px 12px;
        border-radius: 8px;
        font-size: 14px;
        font-weight: 600;
        transition: background 0.15s ease, color 0.15s ease;
    }}
    .nav-btn.active, .nav-btn:hover {{
        background: var(--ht-crimson);
        color: #fff;
    }}
    .link-out {{ color: var(--ht-muted); text-decoration: none; font-size: 14px; font-weight: 600; }}
    .link-out:hover {{ color: var(--ht-crimson); }}
    .wrap {{ max-width: 1120px; margin: 20px auto; padding: 0 14px; }}
    .box {{
        background: var(--ht-surface);
        border: 1px solid var(--ht-border);
        border-top: 3px solid var(--ht-orange);
        border-radius: 12px;
        padding: 16px;
        margin-bottom: 16px;
        box-shadow: 0 2px 6px rgba(15, 23, 42, 0.03);
    }}
    .two-col {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
    @media (max-width: 760px) {{ .two-col {{ grid-template-columns: 1fr; }} }}
    .pick-card {{
        display: flex;
        gap: 10px;
        align-items: center;
        background: var(--ht-surface-alt);
        border: 2px solid var(--ht-border);
        border-radius: 10px;
        padding: 8px;
        margin-bottom: 8px;
        transition: border-color 0.15s ease, box-shadow 0.15s ease;
    }}
    .pick-card.post-pick-card {{
        cursor: pointer;
    }}
    .pick-card.selected {{
        border-color: #16a34a;
        background: #f0fdf4;
        box-shadow: 0 0 0 2px rgba(22, 163, 74, 0.22);
    }}
    .pick-card img {{
        width: 64px;
        height: 64px;
        object-fit: cover;
        border-radius: 8px;
        flex-shrink: 0;
    }}
    input[type="text"], input[type="time"], input[type="date"], input[type="password"], input[type="number"], select {{
        width: 100%;
        box-sizing: border-box;
        padding: 9px 11px;
        border-radius: 8px;
        border: 1px solid #cbd5e1;
        background: #ffffff;
        color: var(--ht-text);
        font-size: 14px;
    }}
    .btn {{
        border: none;
        border-radius: 8px;
        padding: 10px 16px;
        font-size: 14px;
        font-weight: 600;
        cursor: pointer;
        color: #fff;
        background: var(--ht-crimson);
        text-decoration: none;
        display: inline-block;
        transition: background 0.15s ease;
    }}
    .btn:hover {{ background: var(--ht-crimson-dark); }}
    .btn-green {{ background: #16a34a; }}
    .btn-green:hover {{ background: #15803d; }}
    .btn-amber {{ background: var(--ht-orange); color: #fff; }}
    .btn-amber:hover {{ background: #d97006; }}
    .btn-red {{ background: #dc2626; padding: 6px 10px; font-size: 12px; }}
    .btn-red:hover {{ background: #b91c1c; }}
    .btn-gray {{ background: #e4e4e7; color: #27272a; padding: 6px 10px; font-size: 12px; }}
    .btn-gray:hover {{ background: #d4d4d8; }}
    .row {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }}
    .notice {{
        background: #ecfdf5;
        border: 1px solid #16a34a;
        color: #14532d;
        padding: 10px 14px;
        border-radius: 10px;
        margin-bottom: 14px;
        font-weight: 500;
    }}
    .err-notice {{
        background: #fef2f2;
        border: 1px solid #dc2626;
        color: #991b1b;
        padding: 10px 14px;
        border-radius: 10px;
        margin-bottom: 14px;
        font-weight: 500;
    }}
    .sched-row {{
        display: flex;
        justify-content: space-between;
        align-items: center;
        gap: 10px;
        background: var(--ht-surface-alt);
        border: 1px solid var(--ht-border);
        border-radius: 10px;
        padding: 10px 12px;
        margin-bottom: 8px;
    }}
    .acc-badge {{
        display: inline-block;
        background: var(--ht-crimson);
        color: #ffffff;
        border-radius: 6px;
        padding: 2px 8px;
        font-size: 12px;
        font-weight: 600;
        margin-right: 6px;
    }}
    .ok-pill {{
        display: inline-block;
        background: #dcfce7;
        color: #166534;
        border: 1px solid #86efac;
        border-radius: 999px;
        padding: 2px 9px;
        font-size: 12px;
        font-weight: 600;
    }}
    .warn-pill {{
        display: inline-block;
        background: #fef9c3;
        color: #854d0e;
        border: 1px solid #fde047;
        border-radius: 999px;
        padding: 2px 9px;
        font-size: 12px;
        font-weight: 600;
    }}
    .stats-grid {{
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
        gap: 12px;
    }}
    .stat-card {{
        background: var(--ht-surface-alt);
        border: 1px solid var(--ht-border);
        border-left: 4px solid var(--ht-crimson);
        border-radius: 10px;
        padding: 14px;
    }}
    .stat-val {{
        font-size: 24px;
        font-weight: 700;
        margin-top: 6px;
    }}
    input[type="checkbox"].big-check {{
        width: 24px;
        height: 24px;
        cursor: pointer;
        accent-color: #16a34a;
        flex-shrink: 0;
    }}
    .btn-folder {{
        display: inline-flex;
        align-items: center;
        gap: 8px;
        padding: 9px 14px;
        border-radius: 8px;
        background: var(--ht-orange);
        color: #ffffff;
        font-weight: 600;
        font-size: 14px;
        cursor: pointer;
        border: none;
    }}
    .btn-folder:hover {{
        background: #d97006;
    }}
    code {{
        background: #f1f5f9;
        color: #0f172a;
        padding: 2px 6px;
        border-radius: 5px;
    }}
    .modal-backdrop {{
        display: none;
        position: fixed;
        inset: 0;
        background: rgba(15, 23, 42, 0.55);
        z-index: 999;
        align-items: center;
        justify-content: center;
        padding: 16px;
    }}
    .modal-panel {{
        background: #ffffff;
        border: 1px solid var(--ht-border);
        border-top: 4px solid var(--ht-crimson);
        border-radius: 12px;
        width: 100%;
        max-width: 620px;
        max-height: 82vh;
        display: flex;
        flex-direction: column;
        overflow: hidden;
        box-shadow: 0 18px 40px rgba(0, 0, 0, 0.25);
    }}
    .modal-head {{
        display: flex;
        justify-content: space-between;
        align-items: center;
        padding: 14px 16px;
        border-bottom: 1px solid var(--ht-border);
    }}
    .modal-body {{
        padding: 14px 16px;
        overflow-y: auto;
    }}
    .modal-foot {{
        display: flex;
        justify-content: flex-end;
        gap: 10px;
        padding: 12px 16px;
        border-top: 1px solid var(--ht-border);
        background: #fafafa;
    }}
    .modal-chat-item {{
        display: flex;
        align-items: center;
        gap: 10px;
        padding: 8px 10px;
        border: 1px solid var(--ht-border);
        border-radius: 8px;
        margin-bottom: 8px;
        background: #fff;
        cursor: pointer;
    }}
</style>
</head>
<body>
{top}
<div class="wrap">
{content}
</div>
</body>
</html>"""


async def _tg_send_code(phone: str) -> tuple[str, str]:
    api_id, api_hash = get_tg_api_credentials()
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    try:
        sent = await client.send_code_request(phone)
        temp_session = client.session.save()
        return sent.phone_code_hash, temp_session
    finally:
        await client.disconnect()


async def _tg_verify_code(
    phone: str,
    phone_code_hash: str,
    temp_session: str,
    code: str,
    password_2fa: str = "",
) -> str:
    api_id, api_hash = get_tg_api_credentials()
    client = TelegramClient(StringSession(temp_session), api_id, api_hash)
    await client.connect()
    try:
        try:
            await client.sign_in(phone=phone, code=code.strip(), phone_code_hash=phone_code_hash)
        except SessionPasswordNeededError:
            if not password_2fa.strip():
                raise ValueError("Акаунт захищено хмарним паролем (2FA). Введіть пароль у поле 2FA.")
            await client.sign_in(password=password_2fa.strip())
        return client.session.save()
    finally:
        await client.disconnect()


async def _tg_fetch_public_chats(session_string: str, existing_keys: set[str]) -> list[dict]:
    api_id, api_hash = get_tg_api_credentials()
    client = TelegramClient(StringSession(session_string), api_id, api_hash)
    await client.connect()
    try:
        dialogs = await client.get_dialogs(limit=200)
        found: list[dict] = []
        seen_usernames: set[str] = set()
        for d in dialogs:
            entity = d.entity
            username = getattr(entity, "username", None)
            if not username:
                continue
            handle = "@" + str(username).lstrip("@")
            low = handle.lower()
            if low in seen_usernames:
                continue
            seen_usernames.add(low)

            if isinstance(entity, Channel):
                kind = "Канал" if getattr(entity, "broadcast", False) else "Публічна група"
            elif isinstance(entity, Chat):
                kind = "Група"
            else:
                kind = "Чат"

            title = getattr(entity, "title", None) or d.name or handle
            found.append({
                "username": handle,
                "title": str(title),
                "kind": kind,
                "already_added": low in existing_keys,
            })
        return found
    finally:
        await client.disconnect()


@app.get("/login", response_class=HTMLResponse)
async def login_page(err: str = ""):
    err_box = f'<div class="err-notice">{esc(err)}</div>' if err else ""
    has_logo = bool(_resolve_logo_path())
    logo_html = (
        '<div style="text-align:center;margin-bottom:14px;"><img src="/brand-logo" alt="HatchTech" style="max-height:58px;width:auto;"></div>'
        if has_logo else ""
    )
    return page_html(f"""
    <div class="box" style="max-width:390px;margin:60px auto;">
        {logo_html}
        <h2 style="margin-top:0;text-align:center;">Вхід у панель</h2>
        {err_box}
        <form method="post" action="/login">
            <p><label>Пароль</label><input type="password" name="password" autofocus required></p>
            <button class="btn" type="submit" style="width:100%;">Увійти</button>
        </form>
    </div>
    """, has_logo=has_logo)


@app.post("/login")
async def login_submit(password: str = Form(...)):
    if not password_ok(password):
        return RedirectResponse("/login?err=Невірний+пароль", status_code=303)
    load_catalog(DEFAULT_UID)
    load_accounts()
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie("hr_auth", make_cookie_token(), httponly=True, max_age=60 * 60 * 24 * 30)
    return resp


@app.get("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("hr_auth")
    return resp


@app.get("/accounts", response_class=HTMLResponse)
async def accounts_page(request: Request, msg: str = "", err: str = ""):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)

    acc_map = load_accounts()
    pending = load_data(KEY_AUTH_PENDING, {})
    if not isinstance(pending, dict):
        pending = {}

    notice_html = f'<div class="notice">✅ {esc(msg)}</div>' if msg else ""
    err_box = f'<div class="err-notice">⚠️ {esc(err)}</div>' if err else ""

    pending_slot = pending.get("slot_key", "")
    pending_phone = pending.get("phone", "")
    pending_title = pending.get("title", "")
    code_form_html = ""
    if pending.get("phone_code_hash") and pending_slot:
        code_form_html = f"""
        <div style="margin-top:14px;padding:12px;border:2px solid #f5820d;border-radius:10px;background:#fffbeb;">
            <h4 style="margin:0 0 8px 0;">2. Підтвердження коду для «{esc(pending_title)}» ({esc(pending_phone)})</h4>
            <form method="post" action="/accounts/verify_code" class="row">
                <input type="hidden" name="slot_key" value="{esc(pending_slot)}">
                <input type="text" name="code" placeholder="Код із Telegram (напр. 12345)" required style="max-width:210px;">
                <input type="password" name="password_2fa" placeholder="Хмарний пароль 2FA (якщо є)" style="max-width:230px;">
                <button class="btn btn-green" type="submit">Підтвердити і зберегти сесію</button>
            </form>
        </div>
        """

    cards_html = []
    for key, info in acc_map.items():
        if not isinstance(info, dict):
            info = {"title": str(info), "phone": "", "session_string": ""}
        title = str(info.get("title") or key)
        phone = str(info.get("phone") or "—")
        has_sess = bool((info.get("session_string") or "").strip())
        badge = '<span class="ok-pill">Авторизовано (сесія активна)</span>' if has_sess else '<span class="warn-pill">Сесію не підключено</span>'
        cards_html.append(f"""
        <div class="pick-card" style="justify-content:space-between;flex-wrap:wrap;">
            <div>
                <div><strong>{esc(title)}</strong> <code>{esc(key)}</code> {badge}</div>
                <div style="color:#52525b;font-size:13px;margin-top:3px;">Телефон: {esc(phone)}</div>
            </div>
            <div class="row" style="gap:6px;">
                <form method="post" action="/accounts/rename" class="row" style="gap:6px;margin:0;">
                    <input type="hidden" name="slot_key" value="{esc(key)}">
                    <input type="text" name="title" value="{esc(title)}" style="width:150px;padding:6px 8px;font-size:12px;">
                    <button class="btn btn-gray" type="submit">Зберегти назву</button>
                </form>
                <form method="post" action="/accounts/delete" style="margin:0;" onsubmit="return confirm('Видалити акаунт зі списку?');">
                    <input type="hidden" name="slot_key" value="{esc(key)}">
                    <button class="btn btn-red" type="submit">✕</button>
                </form>
            </div>
        </div>
        """)

    return page_html(f"""
    {notice_html}
    {err_box}

    <div class="box">
        <h2 style="margin-top:0;">🔐 Авторизація Telegram-акаунтів для відправки</h2>
        <p style="color:#52525b;font-size:14px;margin-top:0;">
            Вкажи назву акаунта (наприклад, <em>HR Менеджер</em>) та номер у міжнародному форматі (<code>+380...</code>), щоб отримати код у Telegram і зберегти сесію у базі.
        </p>

        <form method="post" action="/accounts/send_code" class="row">
            <input type="text" name="title" placeholder="Назва (напр. Акаунт 3 / HR Олена)" required style="max-width:240px;">
            <input type="text" name="phone" value="{esc(pending_phone)}" placeholder="+380XXXXXXXXX" required style="max-width:210px;">
            <button class="btn btn-amber" type="submit">Надіслати код у Telegram</button>
        </form>
        {code_form_html}
    </div>

    <div class="box">
        <h3 style="margin-top:0;">📋 Підключені акаунти</h3>
        {"".join(cards_html) if cards_html else "<p style='color:#52525b;'>Акаунтів поки немає.</p>"}
    </div>
    """, uid=uid, active="accounts", has_logo=bool(_resolve_logo_path()))


@app.post("/accounts/send_code")
async def accounts_send_code(
    request: Request,
    title: str = Form(...),
    phone: str = Form(...),
):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)

    clean_phone = re.sub(r"[^\d+]", "", (phone or "").strip())
    if not clean_phone.startswith("+") or len(re.sub(r"\D", "", clean_phone)) < 8:
        return RedirectResponse("/accounts?err=" + quote_plus("Вкажи коректний номер телефону у форматі +380..."), status_code=303)

    acc_map = load_accounts()
    idx = len(acc_map) + 1
    slot_key = f"acc_{idx}"
    while slot_key in acc_map:
        idx += 1
        slot_key = f"acc_{idx}"

    try:
        phone_code_hash, temp_session = await _tg_send_code(clean_phone)
    except Exception as e:
        return RedirectResponse("/accounts?err=" + quote_plus(f"Помилка відправки коду: {e}"), status_code=303)

    save_data(KEY_AUTH_PENDING, {
        "slot_key": slot_key,
        "title": title.strip() or f"Акаунт {idx}",
        "phone": clean_phone,
        "phone_code_hash": phone_code_hash,
        "temp_session": temp_session,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    return RedirectResponse("/accounts?msg=" + quote_plus(f"Код відправлено на {clean_phone}. Введіть його нижче."), status_code=303)


@app.post("/accounts/verify_code")
async def accounts_verify_code(
    request: Request,
    slot_key: str = Form(...),
    code: str = Form(...),
    password_2fa: str = Form(""),
):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)

    pending = load_data(KEY_AUTH_PENDING, {})
    if not isinstance(pending, dict) or not pending.get("phone_code_hash"):
        return RedirectResponse("/accounts?err=" + quote_plus("Запит коду не знайдено або прострочений. Запросіть код заново."), status_code=303)

    phone = str(pending.get("phone") or "")
    phone_code_hash = str(pending.get("phone_code_hash") or "")
    temp_session = str(pending.get("temp_session") or "")
    title = str(pending.get("title") or slot_key)

    try:
        final_session = await _tg_verify_code(phone, phone_code_hash, temp_session, code, password_2fa)
    except Exception as e:
        return RedirectResponse("/accounts?err=" + quote_plus(f"Не вдалося увійти: {e}"), status_code=303)

    acc_map = load_accounts()
    acc_map[slot_key] = {
        "title": title,
        "phone": phone,
        "session_string": final_session,
    }
    save_accounts(acc_map)
    save_data(KEY_AUTH_PENDING, {})

    return RedirectResponse("/accounts?msg=" + quote_plus(f"Акаунт «{title}» успішно авторизовано та збережено!"), status_code=303)


@app.post("/accounts/rename")
async def accounts_rename(
    request: Request,
    slot_key: str = Form(...),
    title: str = Form(...),
):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    acc_map = load_accounts()
    if slot_key in acc_map and isinstance(acc_map[slot_key], dict):
        acc_map[slot_key]["title"] = title.strip() or slot_key
        save_accounts(acc_map)
    return RedirectResponse("/accounts?msg=" + quote_plus("Назву акаунта оновлено"), status_code=303)


@app.post("/accounts/delete")
async def accounts_delete(
    request: Request,
    slot_key: str = Form(...),
):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    acc_map = load_accounts()
    if slot_key in acc_map:
        acc_map.pop(slot_key)
        save_accounts(acc_map)
    return RedirectResponse("/accounts?msg=" + quote_plus("Акаунт видалено зі списку"), status_code=303)


@app.get("/", response_class=HTMLResponse)
async def main_page(request: Request, msg: str = ""):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)

    posts = load_catalog(uid)
    chats = load_data(KEY_CHATS, [])
    labels = load_data(KEY_LABELS, {})
    jobs = load_data(KEY_SCHEDULE, [])
    res = load_data(KEY_RESULT, {})
    acc_map = load_accounts()
    has_logo = bool(_resolve_logo_path())

    notice_html = f'<div class="notice">✅ {esc(msg)}</div>' if msg else ""

    post_cards = []
    for p in posts:
        pid = p["id"]
        txt = (p.get("text") or "").strip()
        src = image_src_url(uid, p.get("image") or "")
        img_tag = f'<img src="{esc(src)}" alt="">' if src else ""
        post_cards.append(f"""
        <div class="pick-card post-pick-card">
            <input type="checkbox" class="big-check" name="posts" value="{esc(pid)}" form="actionForm">
            {img_tag}
            <div style="flex:1;min-width:0;">
                <div><strong>{esc(pid)}</strong></div>
                <div style="color:#52525b;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{esc(txt or "без тексту")}</div>
            </div>
            <button class="btn btn-red" type="submit" form="delPostForm" name="post_id" value="{esc(pid)}">✕</button>
        </div>
        """)

    chat_cards = []
    for idx_c, c in enumerate(chats):
        ckey = str(c)
        cname = get_chat_name(c, labels)
        chat_cards.append(f"""
        <div class="pick-card">
            <input type="checkbox" class="big-check" name="chats" value="{esc(ckey)}" form="actionForm">
            <div style="flex:1;min-width:0;">
                <div><strong>{esc(cname)}</strong></div>
                <div style="color:#52525b;font-size:12px;"><code>{esc(ckey)}</code></div>
            </div>
            <div style="display:flex;flex-direction:column;gap:6px;">
                <div class="row" style="gap:6px;margin:0;">
                    <input type="hidden" name="chat_key" value="{esc(ckey)}" form="labelChatForm_{idx_c}">
                    <input type="text" name="label" value="{esc(cname)}" form="labelChatForm_{idx_c}" style="width:130px;padding:6px 8px;font-size:12px;">
                    <button class="btn btn-gray" type="submit" form="labelChatForm_{idx_c}">Назва</button>
                </div>
                <div class="row" style="gap:6px;margin:0;">
                    <input type="hidden" name="old_key" value="{esc(ckey)}" form="idChatForm_{idx_c}">
                    <input type="text" name="new_id" value="{esc(ckey)}" form="idChatForm_{idx_c}" style="width:130px;padding:6px 8px;font-size:12px;">
                    <button class="btn btn-gray" type="submit" form="idChatForm_{idx_c}">ID</button>
                    <button class="btn btn-red" type="submit" form="delChatForm" name="chat_key" value="{esc(ckey)}"
                            onclick="return confirm('Видалити чат?')">✕</button>
                </div>
            </div>
        </div>
        """)

    label_forms_hidden = "".join(
        f'<form id="labelChatForm_{i}" method="post" action="/chat/label" style="display:none;"></form>'
        for i in range(len(chats))
    )
    id_forms_hidden = "".join(
        f'<form id="idChatForm_{i}" method="post" action="/chat/edit_id" style="display:none;"></form>'
        for i in range(len(chats))
    )

    job_items = []
    for idx, j in enumerate(jobs):
        c_names = ", ".join(get_chat_name(x, labels) for x in j.get("chats", []))
        p_names = ", ".join(j.get("posts", []))
        acc_txt = account_label(j.get("account"), acc_map)
        job_items.append(f"""
        <div class="sched-row">
            <div>
                <span class="acc-badge">{esc(acc_txt)}</span>
                <strong>⏰ {esc(schedule_rules.describe(j))}</strong> →
                <span>Пости: <strong>{esc(p_names)}</strong></span> ·
                <span>Чати: <strong>{esc(c_names)}</strong></span>
            </div>
            <button class="btn btn-red" type="submit" form="delJobForm" name="idx" value="{idx}">Видалити</button>
        </div>
        """)

    account_options = "".join(
        f'<option value="{esc(k)}">{esc((v.get("title") if isinstance(v, dict) else str(v)) or k)}</option>'
        for k, v in acc_map.items()
    )

    last_status = res.get("message", "") if isinstance(res, dict) else ""
    status_box = f'<div class="box" style="font-size:14px;"><strong>Останнє сповіщення:</strong> {last_status}</div>' if last_status else ""

    clear_posts_btn = (
        '<button class="btn btn-red" type="submit" form="clearPostsForm" '
        'onclick="return confirm(\'Видалити ВСІ картинки з бази? Це дію не можна скасувати.\')">🗑 Видалити всі</button>'
        if posts else ""
    )

    return page_html(f"""
    {notice_html}
    {status_box}

    <form id="delPostForm" method="post" action="/post/delete" style="display:none;"></form>
    <form id="clearPostsForm" method="post" action="/post/clear" style="display:none;"></form>
    <form id="delJobForm" method="post" action="/schedule/delete" style="display:none;"></form>
    <form id="delChatForm" method="post" action="/chat/delete" style="display:none;"></form>
    {label_forms_hidden}
    {id_forms_hidden}

    <div class="box">
        <h3 style="margin-top:0;">➕ Додати картинку</h3>
        <form method="post" action="/post/add" enctype="multipart/form-data" class="row" style="margin-bottom:12px;">
            <input type="text" name="title" placeholder="Назва (напр. Водій)" required style="max-width:220px;">
            <input type="text" name="text" placeholder="Текст (необов'язково)" style="max-width:260px;">
            <input type="file" name="photo" accept="image/*" required style="max-width:240px;">
            <button class="btn btn-green" type="submit">Додати</button>
        </form>
        <div style="border-top:1px solid #e5e7eb;padding-top:12px;" class="row">
            <label class="btn-folder">
                <span>📁 Обрати папку з ПК</span>
                <input type="file" id="addFolderInput" webkitdirectory directory multiple accept="image/*" hidden>
            </label>
            <input type="text" id="addFolderText" placeholder="Спільний текст для картинок із папки (необов'язково)" style="max-width:260px;">
            <button class="btn btn-green" type="button" id="uploadFolderBtn">Вивантажити папку</button>
            <span id="addFolderInfo" style="font-size:13px;color:#52525b;">Папку ще не обрано</span>
        </div>
    </div>

    <div class="box">
        <div class="row" style="justify-content:space-between;margin-bottom:10px;">
            <h3 style="margin:0;">➕ Додати чат</h3>
            <div class="row" style="gap:8px;margin:0;">
                <select id="syncAccountSelect" style="width:185px;padding:7px 9px;font-size:13px;">
                    {account_options}
                </select>
                <button class="btn btn-gray" type="button" id="fetchPublicChatsBtn">🔄 Підтягнути чати з Telegram</button>
            </div>
        </div>
        <form method="post" action="/chat/add" class="row">
            <input type="text" name="new_chat" placeholder="ID (-100...) або @username" required style="max-width:260px;">
            <input type="text" name="new_label" placeholder="Своя назва чату (необов'язково)" style="max-width:240px;">
            <button class="btn" type="submit">Додати чат</button>
        </form>
    </div>

    <div id="publicChatsModal" class="modal-backdrop">
        <div class="modal-panel">
            <div class="modal-head">
                <h3 style="margin:0;">🌐 Доступні публічні чати акаунта</h3>
                <button class="btn btn-gray" type="button" id="closePublicChatsModal">✕</button>
            </div>
            <div class="modal-body">
                <div id="publicChatsStatus" style="font-size:13px;color:#52525b;margin-bottom:10px;">Очікування...</div>
                <div id="publicChatsList"></div>
            </div>
            <div class="modal-foot">
                <button class="btn btn-green" type="button" id="addSelectedPublicChatsBtn">Додати обрані</button>
            </div>
        </div>
    </div>

    <form id="actionForm" method="post" action="/send_or_schedule">
        <div class="two-col">
            <div class="box">
                <div class="row" style="justify-content:space-between;margin-bottom:10px;">
                    <h3 style="margin:0;">🖼 1. Обери картинки</h3>
                    <div class="row" style="gap:8px;">
                        {clear_posts_btn}
                        <label style="font-size:13px;color:#27272a;display:inline-flex;align-items:center;gap:6px;">
                            <input type="checkbox" class="big-check" id="all_posts">
                            <span>Вибрати всі <span id="cnt_posts" style="color:#52525b;"></span></span>
                        </label>
                    </div>
                </div>
                {"".join(post_cards) if post_cards else "<p style='color:#52525b;'>Картинок поки немає.</p>"}
            </div>
            <div class="box">
                <div class="row" style="justify-content:space-between;margin-bottom:10px;">
                    <h3 style="margin:0;">💬 2. Обери чати</h3>
                    <label style="font-size:13px;color:#27272a;display:inline-flex;align-items:center;gap:6px;">
                        <input type="checkbox" class="big-check" id="all_chats">
                        <span>Вибрати всі <span id="cnt_chats" style="color:#52525b;"></span></span>
                    </label>
                </div>
                {"".join(chat_cards) if chat_cards else "<p style='color:#52525b;'>Чатів поки немає.</p>"}
            </div>
        </div>

        <div class="box">
            <h3 style="margin-top:0;">⚡ 3. Обери акаунт і відправ або постав у розклад</h3>
            <div class="row" style="margin-bottom:12px;">
                <label style="display:flex;align-items:center;gap:8px;">
                    <span>Акаунт відправки:</span>
                    <select name="account" style="width:210px;">
                        {account_options}
                    </select>
                </label>
                <a href="/accounts" class="btn btn-gray">+ Керувати акаунтами</a>
                <button class="btn btn-green" type="submit" name="mode" value="now">🚀 Відправити зараз</button>
            </div>
            <div style="border-top:1px solid #e5e7eb;padding-top:12px;">
                <div style="color:#52525b;margin-bottom:8px;">Розклад (час за Києвом, піде з обраного вище акаунта):</div>
                <div class="row" style="margin-bottom:8px;">
                    <label><input type="radio" name="sched_mode" value="daily" checked> Щодня</label>
                    <label><input type="radio" name="sched_mode" value="days"> У вибрані дні тижня</label>
                    <label><input type="radio" name="sched_mode" value="date"> У конкретну дату</label>
                </div>
                <div class="row" style="margin-bottom:8px;">
                    <label><input type="checkbox" class="big-check" name="days" value="0"> Пн</label>
                    <label><input type="checkbox" class="big-check" name="days" value="1"> Вт</label>
                    <label><input type="checkbox" class="big-check" name="days" value="2"> Ср</label>
                    <label><input type="checkbox" class="big-check" name="days" value="3"> Чт</label>
                    <label><input type="checkbox" class="big-check" name="days" value="4"> Пт</label>
                    <label><input type="checkbox" class="big-check" name="days" value="5"> Сб</label>
                    <label><input type="checkbox" class="big-check" name="days" value="6"> Нд</label>
                </div>
                <div class="row">
                    <label>Дата: <input type="date" name="date_str" style="width:170px;"></label>
                    <label>Час: <input type="time" name="time_str" value="10:00" style="width:140px;"></label>
                    <button class="btn" type="submit" name="mode" value="schedule">🕒 Зберегти в розклад</button>
                </div>
            </div>
        </div>
    </form>

    <div class="box">
        <h3 style="margin-top:0;">🕒 Розклад</h3>
        {"".join(job_items) if job_items else "<p style='color:#52525b;'>Поки порожньо.</p>"}
    </div>
    {SELECT_AND_UPLOAD_JS}
    """, uid=uid, active="main", has_logo=has_logo)


@app.get("/chat/public_dialogs")
async def chat_public_dialogs(request: Request, account: str = "acc_1"):
    uid = parse_cookie_user(request)
    if uid is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    acc_map = load_accounts()
    acc_key = account if account in acc_map else normalize_account(account, acc_map)
    acc_info = acc_map.get(acc_key) if isinstance(acc_map.get(acc_key), dict) else {}
    session_str = str((acc_info or {}).get("session_string") or "").strip()
    if not session_str:
        return JSONResponse({
            "ok": False,
            "error": "Для цього акаунта ще немає збереженої сесії. Авторизуй його у вкладці «Акаунти»."
        })

    existing_chats = load_data(KEY_CHATS, [])
    existing_keys = {str(c).strip().lower() for c in (existing_chats or [])}

    try:
        public_chats = await _tg_fetch_public_chats(session_str, existing_keys)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)})

    return JSONResponse({"ok": True, "chats": public_chats})


@app.post("/chat/batch_add_public")
async def chat_batch_add_public(request: Request):
    uid = parse_cookie_user(request)
    if uid is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    try:
        payload = await request.json()
    except Exception:
        payload = {}

    raw_items = payload.get("chats") if isinstance(payload, dict) else []
    if not isinstance(raw_items, list):
        raw_items = []

    chats = list(load_data(KEY_CHATS, []) or [])
    labels = dict(load_data(KEY_LABELS, {}) or {})

    existing_lower = {str(c).strip().lower() for c in chats}
    added_count = 0

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        raw_user = str(item.get("username") or "").strip()
        title = str(item.get("title") or "").strip()
        try:
            norm = normalize_chat_id(raw_user)
        except ValueError:
            continue
        norm_str = str(norm)
        if norm_str.lower() not in existing_lower:
            chats.append(norm)
            existing_lower.add(norm_str.lower())
            added_count += 1
        if title:
            labels[norm_str] = {"title": title, "manual": True}

    save_data(KEY_CHATS, chats)
    save_data(KEY_LABELS, labels)
    return JSONResponse({"ok": True, "added_count": added_count})


@app.get("/cabinet", response_class=HTMLResponse)
async def cabinet_page(request: Request, date: str = "", msg: str = ""):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)

    today_str = datetime.now().strftime("%Y-%m-%d")
    selected_date = (date or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", selected_date):
        selected_date = today_str

    history = load_data(KEY_HISTORY, [])
    if not isinstance(history, list):
        history = []

    posts = load_catalog(uid)
    jobs = load_data(KEY_SCHEDULE, [])
    res = load_data(KEY_RESULT, {})
    acc_map = load_accounts()
    has_logo = bool(_resolve_logo_path())

    day_runs = [h for h in history if isinstance(h, dict) and h.get("date") == selected_date]
    day_ok = sum(int(h.get("ok", 0) or 0) for h in day_runs)
    day_fail = sum(int(h.get("fail", 0) or 0) for h in day_runs)
    day_runs_count = len(day_runs)
    my_total_ok = sum(
        int(h.get("ok", 0) or 0)
        for h in history
        if isinstance(h, dict) and h.get("owner_user_id") == uid
    )

    available_dates = sorted(
        {str(h.get("date")) for h in history if isinstance(h, dict) and h.get("date")},
        reverse=True,
    )
    quick_chips = [
        f'<a href="/cabinet?date={esc(today_str)}" class="btn btn-gray">Сьогодні ({esc(today_str)})</a>'
    ]
    for d in available_dates[:7]:
        if d != today_str:
            quick_chips.append(f'<a href="/cabinet?date={esc(d)}" class="btn btn-gray">{esc(d)}</a>')

    run_rows = []
    for h in reversed(day_runs):
        run_time = esc(h.get("time") or "—")
        run_acc = esc(account_label(h.get("account"), acc_map))
        run_ok = int(h.get("ok", 0) or 0)
        run_fail = int(h.get("fail", 0) or 0)
        run_posts = int(h.get("posts", 0) or 0)
        run_chats = int(h.get("chats", 0) or 0)
        run_rows.append(
            f"<tr>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{run_time}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'><span class='acc-badge'>{run_acc}</span></td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{run_ok}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{run_fail}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{run_posts} постів · {run_chats} чатів</td>"
            f"</tr>"
        )

    runs_table_html = (
        "<table style='width:100%;border-collapse:collapse;font-size:14px;'>"
        "<thead><tr style='text-align:left;color:#52525b;border-bottom:1px solid #e5e7eb;'>"
        "<th style='padding:8px;'>Час</th>"
        "<th style='padding:8px;'>Акаунт</th>"
        "<th style='padding:8px;'>Успішно</th>"
        "<th style='padding:8px;'>Помилок</th>"
        "<th style='padding:8px;'>Обсяг</th>"
        "</tr></thead><tbody>"
        + "".join(run_rows)
        + "</tbody></table>"
        if run_rows
        else "<p style='color:#52525b;margin:0;'>За обраний день відправок не було.</p>"
    )

    notice_html = f'<div class="notice">✅ {esc(msg)}</div>' if msg else ""
    last_report_html = (res.get("message") if isinstance(res, dict) else "") or "Звіт по переглядах і реакціях ще не формувався. Натисніть «Оновити звіт»."
    report_updated = esc((res.get("updated_at") if isinstance(res, dict) else None) or "—")

    return page_html(f"""
    {notice_html}

    <div class="box">
        <div class="row" style="justify-content:space-between;margin-bottom:12px;">
            <h2 style="margin:0;">📅 Календар статистики ({esc(selected_date)})</h2>
            <form method="get" action="/cabinet" class="row" style="margin:0;">
                <input type="date" name="date" value="{esc(selected_date)}" max="{esc(today_str)}" style="width:175px;">
                <button class="btn" type="submit">Показати</button>
            </form>
        </div>
        <div class="row" style="margin-bottom:14px;">
            {"".join(quick_chips)}
        </div>
        <div class="stats-grid">
            <div class="stat-card">
                <div style="color:#52525b;font-size:13px;">Відправлено за день</div>
                <div class="stat-val">{day_ok}</div>
            </div>
            <div class="stat-card">
                <div style="color:#52525b;font-size:13px;">Помилок за день</div>
                <div class="stat-val">{day_fail}</div>
            </div>
            <div class="stat-card">
                <div style="color:#52525b;font-size:13px;">Запусків за день</div>
                <div class="stat-val">{day_runs_count}</div>
            </div>
            <div class="stat-card">
                <div style="color:#52525b;font-size:13px;">Моїх відправок за весь час</div>
                <div class="stat-val">{my_total_ok}</div>
            </div>
            <div class="stat-card">
                <div style="color:#52525b;font-size:13px;">Картинок у моїй базі</div>
                <div class="stat-val">{len(posts)}</div>
            </div>
            <div class="stat-card">
                <div style="color:#52525b;font-size:13px;">Правил у розкладі</div>
                <div class="stat-val">{len(jobs)}</div>
            </div>
        </div>
    </div>

    <div class="box">
        <h3 style="margin-top:0;">🗂 Деталі відправок за {esc(selected_date)}</h3>
        {runs_table_html}
    </div>

    <div class="box">
        <div class="row" style="justify-content:space-between;margin-bottom:10px;">
            <div>
                <h2 style="margin:0;">📊 Звіт по переглядах та реакціях</h2>
                <div style="color:#52525b;font-size:12px;margin-top:4px;">Оновлено: {report_updated}</div>
            </div>
            <form method="post" action="/cabinet/report" style="margin:0;">
                <button class="btn btn-green" type="submit">🔄 Оновити звіт</button>
            </form>
        </div>
        <div style="background:#fafafa;border:1px solid #e5e7eb;border-radius:10px;padding:14px;line-height:1.5;">
            {last_report_html}
        </div>
    </div>
    """, uid=uid, active="cabinet", has_logo=has_logo)


@app.post("/cabinet/report")
async def cabinet_report(request: Request):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    push_command("report", owner_user_id=uid)
    return RedirectResponse("/cabinet?msg=Запит+на+звіт+відправлено.+Оновіть+сторінку+через+3-5+секунд", status_code=303)


@app.post("/post/add")
async def post_add(
    request: Request,
    title: str = Form(...),
    text: str = Form(""),
    photo: UploadFile = File(...),
):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    items = list(load_catalog(uid) or [])
    existing_ids = {x["id"] for x in items}
    post_id = make_unique_post_id(title, existing_ids)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    orig_ext = os.path.splitext(photo.filename or "")[1].lower()
    if orig_ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        orig_ext = ".jpg"
    fname = f"{safe_filename_part(post_id)}_{stamp}{orig_ext}"
    raw_bytes = await photo.read()
    img_ref = supabase_store.upload_post_image(uid, fname, raw_bytes, photo.content_type)
    items.append({"id": post_id, "image": img_ref, "text": text.strip()})
    save_catalog(uid, items)
    return RedirectResponse("/?msg=Картинку+додано", status_code=303)


@app.post("/post/batch_add")
async def post_batch_add(
    request: Request,
    text: str = Form(""),
    files: List[UploadFile] = File(...),
):
    uid = parse_cookie_user(request)
    if uid is None:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    items = list(load_catalog(uid) or [])
    existing_ids = {x["id"] for x in items}
    created_ids = []

    for f in files:
        base_title = os.path.splitext(os.path.basename(f.filename or "Картинка"))[0]
        post_id = make_unique_post_id(base_title, existing_ids)
        existing_ids.add(post_id)

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        orig_ext = os.path.splitext(f.filename or "")[1].lower()
        if orig_ext not in {".jpg", ".jpeg", ".png", ".webp"}:
            orig_ext = ".jpg"
        fname = f"{safe_filename_part(post_id)}_{stamp}{orig_ext}"
        raw_bytes = await f.read()
        img_ref = supabase_store.upload_post_image(uid, fname, raw_bytes, f.content_type)
        items.append({"id": post_id, "image": img_ref, "text": text.strip()})
        created_ids.append(post_id)

    if created_ids:
        save_catalog(uid, items)

    return JSONResponse({"ok": True, "created_ids": created_ids})


@app.post("/post/delete")
async def post_delete(request: Request, post_id: str = Form(...)):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    items = [x for x in (load_catalog(uid) or []) if x["id"] != post_id]
    save_catalog(uid, items)
    return RedirectResponse("/?msg=Видалено", status_code=303)


@app.post("/post/clear")
async def post_clear(request: Request):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    save_catalog(uid, [])
    return RedirectResponse("/?msg=Усі+картинки+видалено+з+бази", status_code=303)


@app.post("/chat/add")
async def chat_add(request: Request, new_chat: str = Form(...), new_label: str = Form("")):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    try:
        parsed = normalize_chat_id(new_chat)
    except ValueError as e:
        return msg_redirect(str(e))
    chats = list(load_data(KEY_CHATS, []) or [])
    if str(parsed) not in {str(c) for c in chats}:
        chats.append(parsed)
        save_data(KEY_CHATS, chats)
    if new_label.strip():
        labels = dict(load_data(KEY_LABELS, {}) or {})
        labels[str(parsed)] = {"title": new_label.strip(), "manual": True}
        save_data(KEY_LABELS, labels)
    return msg_redirect(f"Чат додано: {parsed}")


@app.post("/chat/label")
async def chat_label(request: Request, chat_key: str = Form(...), label: str = Form(...)):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    labels = dict(load_data(KEY_LABELS, {}) or {})
    labels[chat_key] = {"title": label.strip(), "manual": True}
    save_data(KEY_LABELS, labels)
    return RedirectResponse("/?msg=Назву+збережено", status_code=303)


@app.post("/chat/delete")
async def chat_delete(request: Request, chat_key: str = Form(...)):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)

    save_data(KEY_CHATS, [c for c in (load_data(KEY_CHATS, []) or []) if str(c) != chat_key])

    labels = dict(load_data(KEY_LABELS, {}) or {})
    if chat_key in labels:
        labels.pop(chat_key)
        save_data(KEY_LABELS, labels)

    jobs, kept, dropped = list(load_data(KEY_SCHEDULE, []) or []), [], 0
    for j in jobs:
        j["chats"] = [x for x in j.get("chats", []) if str(x) != chat_key]
        if j["chats"]:
            kept.append(j)
        else:
            dropped += 1
    save_data(KEY_SCHEDULE, kept)

    extra = f" (видалено правил розкладу без чатів: {dropped})" if dropped else ""
    return msg_redirect("Чат видалено" + extra)


@app.post("/chat/edit_id")
async def chat_edit_id(request: Request, old_key: str = Form(...), new_id: str = Form(...)):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    try:
        new = normalize_chat_id(new_id)
    except ValueError as e:
        return msg_redirect(str(e))

    new_key = str(new)
    if new_key == old_key:
        return msg_redirect("ID не змінився")

    chats = list(load_data(KEY_CHATS, []) or [])
    if new_key in {str(c) for c in chats}:
        return msg_redirect("Чат із таким ID уже є")
    save_data(KEY_CHATS, [new if str(c) == old_key else c for c in chats])

    labels = dict(load_data(KEY_LABELS, {}) or {})
    if old_key in labels:
        labels[new_key] = labels.pop(old_key)
        save_data(KEY_LABELS, labels)

    return msg_redirect(f"ID чату оновлено: {new_key}")


@app.post("/send_or_schedule")
async def send_or_schedule(
    request: Request,
    mode: str = Form("now"),
    account: str = Form("acc_1"),
    posts: List[str] = Form([]),
    chats: List[str] = Form([]),
    sched_mode: str = Form("daily"),
    days: List[str] = Form([]),
    date_str: str = Form(""),
    time_str: str = Form("10:00"),
):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)

    if not posts:
        return msg_redirect("Обери хоча б одну картинку")
    if not chats:
        return msg_redirect("Обери хоча б один чат")

    acc_key = normalize_account(account)

    if mode == "now":
        push_command(
            "send_custom",
            owner_user_id=uid,
            extra={"posts": posts, "chats": chats, "account": acc_key},
        )
        return msg_redirect(f"Поставлено в чергу відправку ({len(posts)} постів, {len(chats)} чатів)")

    job = {
        "owner_user_id": uid,
        "account": acc_key,
        "posts": posts,
        "chats": chats,
        "mode": sched_mode,
        "days": [int(d) for d in days if d.isdigit()],
        "date": (date_str or "").strip(),
        "time": (time_str or "10:00").strip(),
    }
    jobs = list(load_data(KEY_SCHEDULE, []) or [])
    jobs.append(job)
    save_data(KEY_SCHEDULE, jobs)
    return msg_redirect("Додано до розкладу")


@app.post("/schedule/delete")
async def schedule_delete(request: Request, idx: int = Form(...)):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    jobs = list(load_data(KEY_SCHEDULE, []) or [])
    if 0 <= idx < len(jobs):
        jobs.pop(idx)
        save_data(KEY_SCHEDULE, jobs)
    return RedirectResponse("/?msg=Видалено+з+розкладу", status_code=303)
