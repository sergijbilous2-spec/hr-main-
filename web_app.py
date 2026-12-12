import hashlib
import hmac
import os
import re
from datetime import datetime
from typing import List
from urllib.parse import quote_plus

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, FileResponse

import schedule_rules
import supabase_store


load_dotenv()


ACCESS_PASSWORD = os.getenv("BOT_ACCESS_PASSWORD", "1234")
SESSION_SECRET = os.getenv("WEB_SECRET", ACCESS_PASSWORD + "_hr_simple_secret")
DEFAULT_UID = 1

ACCOUNTS = [
    ("acc_1", "Акаунт 1"),
    ("acc_2", "Акаунт 2"),
]
ACCOUNT_TITLES = dict(ACCOUNTS)


def normalize_account(raw: str | None) -> str:
    val = (raw or "").strip()
    return val if val in ACCOUNT_TITLES else "acc_1"


def account_label(raw: str | None) -> str:
    return ACCOUNT_TITLES.get(normalize_account(raw), "Акаунт 1")


def password_ok(password: str) -> bool:
    return hmac.compare_digest(password.strip().encode("utf-8"), ACCESS_PASSWORD.encode("utf-8"))


KEY_CHATS = "chats"
KEY_LABELS = "chat_labels"
KEY_SCHEDULE = "schedule_jobs"
KEY_HISTORY = "send_history"
KEY_QUEUE = "command_queue"
KEY_RESULT = "bot_result"


app = FastAPI(title="HR Відправка")


def load_data(key: str, default):
    return supabase_store.load_store(key, default)


def save_data(key: str, data):
    supabase_store.save_store(key, data)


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
    items = load_data(catalog_key(user_id), None)
    if items is None:
        legacy = load_data("catalog", [])
        save_data(catalog_key(user_id), legacy)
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


def get_chat_name(chat_ref) -> str:
    key = str(chat_ref)
    labels = load_data(KEY_LABELS, {})
    if isinstance(labels, dict) and key in labels:
        val = labels[key]
        if isinstance(val, dict) and val.get("title"):
            return str(val["title"])
        if isinstance(val, str) and val.strip():
            return val.strip()
    return key


def push_command(action: str, owner_user_id: int, extra: dict | None = None):
    queue = load_data(KEY_QUEUE, [])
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


def msg_redirect(text: str) -> RedirectResponse:
    return RedirectResponse("/?msg=" + quote_plus(text), status_code=303)


def image_src_url(user_id: int, image_ref: str) -> str:
    ref = (image_ref or "").strip()
    if not ref:
        return ""
    if ref.startswith("http://") or ref.startswith("https://"):
        return ref
    fname = os.path.basename(ref)
    return f"/media/{user_id}/{quote_plus(fname)}" if fname else ""


FOLDER_AND_SELECT_JS = """<script>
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
  ['posts', 'chats'].forEach(function (name) {
    var master = document.getElementById('all_' + name);
    if (master) {
      master.addEventListener('change', function () {
        boxes(name).forEach(function (x) { x.checked = master.checked; });
        sync(name);
      });
    }
    boxes(name).forEach(function (x) { x.addEventListener('change', function () { sync(name); }); });
    sync(name);
  });

  // Вибір папки з ПК + клік по картинці з підсвіткою зеленим контуром
  var folderInput = document.getElementById('folderInput');
  var imagesGrid = document.getElementById('imagesGrid');
  var folderStatus = document.getElementById('folderStatus');
  var selectedImages = new Map();
  var activeObjectUrls = [];

  function updateFolderStatus(totalCount) {
    if (!folderStatus) return;
    folderStatus.textContent = 'Картинок у папці: ' + totalCount + ' | Вибрано зеленим: ' + selectedImages.size;
  }

  if (folderInput && imagesGrid && folderStatus) {
    folderInput.addEventListener('change', function (event) {
      activeObjectUrls.forEach(function (url) { URL.revokeObjectURL(url); });
      activeObjectUrls = [];
      selectedImages.clear();
      imagesGrid.innerHTML = '';

      var allFiles = Array.prototype.slice.call(event.target.files || []);
      var imageFiles = allFiles.filter(function (f) { return f.type && f.type.indexOf('image/') === 0; });

      if (!imageFiles.length) {
        folderStatus.textContent = 'У вибраній папці немає картинок';
        return;
      }

      updateFolderStatus(imageFiles.length);

      imageFiles.forEach(function (file, idx) {
        var key = (file.webkitRelativePath || file.name) + '_' + file.size + '_' + idx;
        var previewUrl = URL.createObjectURL(file);
        activeObjectUrls.push(previewUrl);

        var card = document.createElement('div');
        card.className = 'img-card';

        var img = document.createElement('img');
        img.src = previewUrl;
        img.alt = file.name;
        img.title = file.webkitRelativePath || file.name;

        card.addEventListener('click', function () {
          var isSel = card.classList.toggle('selected');
          if (isSel) {
            selectedImages.set(key, file);
          } else {
            selectedImages.delete(key);
          }
          updateFolderStatus(imageFiles.length);
        });

        card.appendChild(img);
        imagesGrid.appendChild(card);
      });
    });
  }

  // Підв'язка під основну форму відправки/розкладу
  var actionForm = document.getElementById('actionForm');
  var isSubmittingFolder = false;

  if (actionForm) {
    actionForm.addEventListener('submit', function (e) {
      if (isSubmittingFolder) return;
      if (!selectedImages.size) return;

      e.preventDefault();
      var submitter = e.submitter;
      var modeVal = (submitter && submitter.value) ? submitter.value : 'now';
      var textInput = document.getElementById('folderPostText');
      var batchText = textInput ? textInput.value : '';

      var fd = new FormData();
      fd.append('text', batchText);
      selectedImages.forEach(function (file) {
        fd.append('files', file, file.name);
      });

      if (folderStatus) {
        folderStatus.textContent = 'Завантажую обрані картинки у базу...';
      }

      fetch('/post/batch_add', {
        method: 'POST',
        body: fd,
        credentials: 'same-origin'
      })
        .then(function (resp) { return resp.json(); })
        .then(function (data) {
          var createdIds = (data && Array.isArray(data.created_ids)) ? data.created_ids : [];
          createdIds.forEach(function (pid) {
            var hid = document.createElement('input');
            hid.type = 'hidden';
            hid.name = 'posts';
            hid.value = pid;
            actionForm.appendChild(hid);
          });

          var modeHidden = document.createElement('input');
          modeHidden.type = 'hidden';
          modeHidden.name = 'mode';
          modeHidden.value = modeVal;
          actionForm.appendChild(modeHidden);

          isSubmittingFolder = true;
          actionForm.submit();
        })
        .catch(function () {
          if (folderStatus) {
            folderStatus.textContent = 'Помилка завантаження картинок із папки';
          }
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


def page_html(content: str, uid: int | None = None, active: str = "main") -> str:
    top = ""
    if uid is not None:
        m_cls = "nav-btn active" if active == "main" else "nav-btn"
        c_cls = "nav-btn active" if active == "cabinet" else "nav-btn"
        top = f"""
        <div class="bar">
            <div class="row" style="gap:12px;">
                <strong>HR Відправка</strong>
                <a href="/" class="{m_cls}">🖼 Головна</a>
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
<title>HR Відправка</title>
<style>
    body {{
        margin: 0;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        background: #0f172a;
        color: #f1f5f9;
    }}
    .bar {{
        display: flex;
        flex-wrap: wrap;
        justify-content: space-between;
        align-items: center;
        gap: 10px;
        padding: 12px 20px;
        background: #1e293b;
        border-bottom: 1px solid #334155;
    }}
    .nav-btn {{
        color: #cbd5e1;
        text-decoration: none;
        padding: 6px 12px;
        border-radius: 8px;
        font-size: 14px;
        font-weight: 600;
    }}
    .nav-btn.active, .nav-btn:hover {{
        background: #3b82f6;
        color: #fff;
    }}
    .link-out {{ color: #94a3b8; text-decoration: none; font-size: 14px; }}
    .wrap {{ max-width: 1080px; margin: 20px auto; padding: 0 14px; }}
    .box {{
        background: #1e293b;
        border: 1px solid #334155;
        border-radius: 12px;
        padding: 16px;
        margin-bottom: 16px;
    }}
    .two-col {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
    @media (max-width: 760px) {{ .two-col {{ grid-template-columns: 1fr; }} }}
    .pick-card {{
        display: flex;
        gap: 10px;
        align-items: center;
        background: #0f172a;
        border: 1px solid #334155;
        border-radius: 10px;
        padding: 8px;
        margin-bottom: 8px;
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
        border: 1px solid #475569;
        background: #0f172a;
        color: #f1f5f9;
        font-size: 14px;
        color-scheme: dark;
    }}
    .btn {{
        border: none;
        border-radius: 8px;
        padding: 10px 16px;
        font-size: 14px;
        font-weight: 600;
        cursor: pointer;
        color: #fff;
        background: #3b82f6;
        text-decoration: none;
        display: inline-block;
    }}
    .btn-green {{ background: #10b981; }}
    .btn-red {{ background: #ef4444; padding: 6px 10px; font-size: 12px; }}
    .btn-gray {{ background: #475569; padding: 6px 10px; font-size: 12px; }}
    .row {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }}
    .notice {{
        background: #064e3b;
        border: 1px solid #10b981;
        color: #d1fae5;
        padding: 10px 14px;
        border-radius: 10px;
        margin-bottom: 14px;
    }}
    .sched-row {{
        display: flex;
        justify-content: space-between;
        align-items: center;
        gap: 10px;
        background: #0f172a;
        border: 1px solid #334155;
        border-radius: 10px;
        padding: 10px 12px;
        margin-bottom: 8px;
    }}
    .acc-badge {{
        display: inline-block;
        background: #1d4ed8;
        color: #eff6ff;
        border-radius: 6px;
        padding: 2px 8px;
        font-size: 12px;
        font-weight: 600;
        margin-right: 6px;
    }}
    .stats-grid {{
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
        gap: 12px;
    }}
    .stat-card {{
        background: #0f172a;
        border: 1px solid #334155;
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
    .folder-controls {{
        display: flex;
        align-items: center;
        gap: 12px;
        flex-wrap: wrap;
        margin-bottom: 10px;
    }}
    .btn-folder {{
        display: inline-flex;
        align-items: center;
        gap: 8px;
        padding: 9px 14px;
        border-radius: 8px;
        background: #2563eb;
        color: #ffffff;
        font-weight: 600;
        font-size: 14px;
        cursor: pointer;
        border: none;
    }}
    .btn-folder:hover {{
        background: #1d4ed8;
    }}
    .images-grid {{
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(110px, 1fr));
        gap: 10px;
        margin-top: 10px;
    }}
    .img-card {{
        border: 3px solid transparent;
        border-radius: 10px;
        overflow: hidden;
        cursor: pointer;
        background: #111827;
        transition: border-color 0.15s ease, box-shadow 0.15s ease;
        user-select: none;
    }}
    .img-card img {{
        display: block;
        width: 100%;
        height: 100px;
        object-fit: cover;
    }}
    .img-card.selected {{
        border-color: #16a34a;
        box-shadow: 0 0 0 3px rgba(22, 163, 74, 0.35);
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


@app.get("/login", response_class=HTMLResponse)
async def login_page(err: str = ""):
    err_box = f'<p style="color:#fca5a5;">{esc(err)}</p>' if err else ""
    return page_html(f"""
    <div class="box" style="max-width:380px;margin:70px auto;">
        <h2 style="margin-top:0;">Вхід у панель</h2>
        {err_box}
        <form method="post" action="/login">
            <p><label>Пароль</label><input type="password" name="password" autofocus required></p>
            <button class="btn" type="submit" style="width:100%;">Увійти</button>
        </form>
    </div>
    """)


@app.post("/login")
async def login_submit(password: str = Form(...)):
    if not password_ok(password):
        return RedirectResponse("/login?err=Невірний+пароль", status_code=303)
    load_catalog(DEFAULT_UID)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie("hr_auth", make_cookie_token(), httponly=True, max_age=60 * 60 * 24 * 30)
    return resp


@app.get("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("hr_auth")
    return resp


@app.get("/", response_class=HTMLResponse)
async def main_page(request: Request, msg: str = ""):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)

    posts = load_catalog(uid)
    chats = load_data(KEY_CHATS, [])
    jobs = load_data(KEY_SCHEDULE, [])
    res = load_data(KEY_RESULT, {})

    notice_html = f'<div class="notice">✅ {esc(msg)}</div>' if msg else ""

    post_cards = []
    for p in posts:
        pid = p["id"]
        txt = (p.get("text") or "").strip()
        src = image_src_url(uid, p.get("image") or "")
        img_tag = f'<img src="{esc(src)}" alt="">' if src else ""
        post_cards.append(f"""
        <div class="pick-card">
            <input type="checkbox" class="big-check" name="posts" value="{esc(pid)}" form="actionForm">
            {img_tag}
            <div style="flex:1;min-width:0;">
                <div><strong>{esc(pid)}</strong></div>
                <div style="color:#94a3b8;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{esc(txt or "без тексту")}</div>
            </div>
            <button class="btn btn-red" type="submit" form="delPostForm" name="post_id" value="{esc(pid)}">✕</button>
        </div>
        """)

    chat_cards = []
    for idx_c, c in enumerate(chats):
        ckey = str(c)
        cname = get_chat_name(c)
        chat_cards.append(f"""
        <div class="pick-card">
            <input type="checkbox" class="big-check" name="chats" value="{esc(ckey)}" form="actionForm">
            <div style="flex:1;min-width:0;">
                <div><strong>{esc(cname)}</strong></div>
                <div style="color:#94a3b8;font-size:12px;"><code>{esc(ckey)}</code></div>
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
        c_names = ", ".join(get_chat_name(x) for x in j.get("chats", []))
        p_names = ", ".join(j.get("posts", []))
        acc_txt = account_label(j.get("account"))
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
        f'<option value="{esc(k)}">{esc(label)}</option>'
        for k, label in ACCOUNTS
    )

    last_status = res.get("message", "") if isinstance(res, dict) else ""
    status_box = f'<div class="box" style="font-size:14px;"><strong>Останнє сповіщення:</strong> {last_status}</div>' if last_status else ""

    return page_html(f"""
    {notice_html}
    {status_box}

    <form id="delPostForm" method="post" action="/post/delete" style="display:none;"></form>
    <form id="delJobForm" method="post" action="/schedule/delete" style="display:none;"></form>
    <form id="delChatForm" method="post" action="/chat/delete" style="display:none;"></form>
    {label_forms_hidden}
    {id_forms_hidden}

    <div class="box">
        <h3 style="margin-top:0;">➕ Додати картинку</h3>
        <form method="post" action="/post/add" enctype="multipart/form-data" class="row">
            <input type="text" name="title" placeholder="Назва (напр. Водій)" required style="max-width:220px;">
            <input type="text" name="text" placeholder="Текст (необов'язково)" style="max-width:260px;">
            <input type="file" name="photo" accept="image/*" required style="max-width:240px;">
            <button class="btn btn-green" type="submit">Додати</button>
        </form>
    </div>

    <div class="box">
        <div class="row" style="justify-content:space-between;margin-bottom:10px;">
            <h3 style="margin:0;">➕ Додати чат</h3>
            <form method="post" action="/chat/sync" style="margin:0;">
                <button class="btn btn-gray" type="submit">🔄 Підтягнути назви з Telegram</button>
            </form>
        </div>
        <form method="post" action="/chat/add" class="row">
            <input type="text" name="new_chat" placeholder="ID (-100...) або @username" required style="max-width:260px;">
            <input type="text" name="new_label" placeholder="Своя назва чату (необов'язково)" style="max-width:240px;">
            <button class="btn" type="submit">Додати чат</button>
        </form>
    </div>

    <form id="actionForm" method="post" action="/send_or_schedule">
        <div class="two-col">
            <div class="box">
                <div class="row" style="justify-content:space-between;margin-bottom:10px;">
                    <h3 style="margin:0;">🖼 1. Обери картинки</h3>
                    <label style="font-size:13px;color:#cbd5e1;display:inline-flex;align-items:center;gap:6px;">
                        <input type="checkbox" class="big-check" id="all_posts">
                        <span>Вибрати всі <span id="cnt_posts" style="color:#94a3b8;"></span></span>
                    </label>
                </div>

                <div class="folder-controls">
                    <label class="btn-folder">
                        <span>📁 Обрати папку з ПК</span>
                        <input type="file" id="folderInput" webkitdirectory directory multiple accept="image/*" hidden>
                    </label>
                    <input type="text" id="folderPostText" placeholder="Текст для картинок з папки (необов'язково)" style="max-width:250px;">
                    <span id="folderStatus" style="font-size:13px;color:#94a3b8;">Папку ще не обрано</span>
                </div>
                <div id="imagesGrid" class="images-grid"></div>

                <hr style="border:none;border-top:1px solid #334155;margin:14px 0;">
                {"".join(post_cards) if post_cards else "<p style='color:#94a3b8;'>Картинок поки немає.</p>"}
            </div>
            <div class="box">
                <div class="row" style="justify-content:space-between;margin-bottom:10px;">
                    <h3 style="margin:0;">💬 2. Обери чати</h3>
                    <label style="font-size:13px;color:#cbd5e1;display:inline-flex;align-items:center;gap:6px;">
                        <input type="checkbox" class="big-check" id="all_chats">
                        <span>Вибрати всі <span id="cnt_chats" style="color:#94a3b8;"></span></span>
                    </label>
                </div>
                {"".join(chat_cards) if chat_cards else "<p style='color:#94a3b8;'>Чатів поки немає.</p>"}
            </div>
        </div>

        <div class="box">
            <h3 style="margin-top:0;">⚡ 3. Обери акаунт і відправ або постав у розклад</h3>
            <div class="row" style="margin-bottom:12px;">
                <label style="display:flex;align-items:center;gap:8px;">
                    <span>Акаунт відправки:</span>
                    <select name="account" style="width:190px;">
                        {account_options}
                    </select>
                </label>
                <button class="btn btn-green" type="submit" name="mode" value="now">🚀 Відправити зараз</button>
            </div>
            <div style="border-top:1px solid #334155;padding-top:12px;">
                <div style="color:#94a3b8;margin-bottom:8px;">Розклад (час за Києвом, піде з обраного вище акаунта):</div>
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
        {"".join(job_items) if job_items else "<p style='color:#94a3b8;'>Поки порожньо.</p>"}
    </div>
    {FOLDER_AND_SELECT_JS}
    """, uid=uid, active="main")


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
        run_acc = esc(account_label(h.get("account")))
        run_ok = int(h.get("ok", 0) or 0)
        run_fail = int(h.get("fail", 0) or 0)
        run_posts = int(h.get("posts", 0) or 0)
        run_chats = int(h.get("chats", 0) or 0)
        run_rows.append(
            f"<tr>"
            f"<td style='padding:8px;border-bottom:1px solid #1e293b;'>{run_time}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #1e293b;'><span class='acc-badge'>{run_acc}</span></td>"
            f"<td style='padding:8px;border-bottom:1px solid #1e293b;'>{run_ok}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #1e293b;'>{run_fail}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #1e293b;'>{run_posts} постів · {run_chats} чатів</td>"
            f"</tr>"
        )

    runs_table_html = (
        "<table style='width:100%;border-collapse:collapse;font-size:14px;'>"
        "<thead><tr style='text-align:left;color:#94a3b8;border-bottom:1px solid #334155;'>"
        "<th style='padding:8px;'>Час</th>"
        "<th style='padding:8px;'>Акаунт</th>"
        "<th style='padding:8px;'>Успішно</th>"
        "<th style='padding:8px;'>Помилок</th>"
        "<th style='padding:8px;'>Обсяг</th>"
        "</tr></thead><tbody>"
        + "".join(run_rows)
        + "</tbody></table>"
        if run_rows
        else "<p style='color:#94a3b8;margin:0;'>За обраний день відправок не було.</p>"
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
                <div style="color:#94a3b8;font-size:13px;">Відправлено за день</div>
                <div class="stat-val">{day_ok}</div>
            </div>
            <div class="stat-card">
                <div style="color:#94a3b8;font-size:13px;">Помилок за день</div>
                <div class="stat-val">{day_fail}</div>
            </div>
            <div class="stat-card">
                <div style="color:#94a3b8;font-size:13px;">Запусків за день</div>
                <div class="stat-val">{day_runs_count}</div>
            </div>
            <div class="stat-card">
                <div style="color:#94a3b8;font-size:13px;">Моїх відправок за весь час</div>
                <div class="stat-val">{my_total_ok}</div>
            </div>
            <div class="stat-card">
                <div style="color:#94a3b8;font-size:13px;">Картинок у моїй базі</div>
                <div class="stat-val">{len(posts)}</div>
            </div>
            <div class="stat-card">
                <div style="color:#94a3b8;font-size:13px;">Правил у розкладі</div>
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
                <div style="color:#94a3b8;font-size:12px;margin-top:4px;">Оновлено: {report_updated}</div>
            </div>
            <form method="post" action="/cabinet/report" style="margin:0;">
                <button class="btn btn-green" type="submit">🔄 Оновити звіт</button>
            </form>
        </div>
        <div style="background:#0f172a;border:1px solid #334155;border-radius:10px;padding:14px;line-height:1.5;">
            {last_report_html}
        </div>
    </div>
    """, uid=uid, active="cabinet")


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
    items = load_catalog(uid)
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
    items = load_catalog(uid)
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
    items = [x for x in load_catalog(uid) if x["id"] != post_id]
    save_catalog(uid, items)
    return RedirectResponse("/?msg=Видалено", status_code=303)


@app.post("/chat/add")
async def chat_add(request: Request, new_chat: str = Form(...), new_label: str = Form("")):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    try:
        parsed = normalize_chat_id(new_chat)
    except ValueError as e:
        return msg_redirect(str(e))
    chats = load_data(KEY_CHATS, [])
    if str(parsed) not in {str(c) for c in chats}:
        chats.append(parsed)
        save_data(KEY_CHATS, chats)
    if new_label.strip():
        labels = load_data(KEY_LABELS, {})
        if not isinstance(labels, dict):
            labels = {}
        labels[str(parsed)] = {"title": new_label.strip(), "manual": True}
        save_data(KEY_LABELS, labels)
    return msg_redirect(f"Чат додано: {parsed}")


@app.post("/chat/label")
async def chat_label(request: Request, chat_key: str = Form(...), label: str = Form(...)):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    labels = load_data(KEY_LABELS, {})
    if not isinstance(labels, dict):
        labels = {}
    labels[chat_key] = {"title": label.strip(), "manual": True}
    save_data(KEY_LABELS, labels)
    return RedirectResponse("/?msg=Назву+збережено", status_code=303)


@app.post("/chat/delete")
async def chat_delete(request: Request, chat_key: str = Form(...)):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)

    save_data(KEY_CHATS, [c for c in load_data(KEY_CHATS, []) if str(c) != chat_key])

    labels = load_data(KEY_LABELS, {})
    if isinstance(labels, dict) and chat_key in labels:
        labels.pop(chat_key)
        save_data(KEY_LABELS, labels)

    jobs, kept, dropped = load_data(KEY_SCHEDULE, []), [], 0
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

    chats = load_data(KEY_CHATS, [])
    if new_key in {str(c) for c in chats}:
        return msg_redirect("Чат із таким ID уже є")
    save_data(KEY_CHATS, [new if str(c) == old_key else c for c in chats])

    labels = load_data(KEY_LABELS, {})
    if isinstance(labels, dict) and old_key in labels:
        labels[new_key] = labels.pop(old_key)
        save_data(KEY_LABELS, labels)

    jobs = load_data(KEY_SCHEDULE, [])
    for j in jobs:
        out = []
        for x in j.get("chats", []):
            v = new_key if str(x) == old_key else str(x)
            if v not in out:
                out.append(v)
        j["chats"] = out
    save_data(KEY_SCHEDULE, jobs)

    return msg_redirect(f"ID змінено на {new_key}")


@app.post("/chat/sync")
async def chat_sync(request: Request):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    push_command("sync_chats", owner_user_id=uid)
    return RedirectResponse("/?msg=Запит+на+оновлення+назв+відправлено", status_code=303)


@app.post("/send_or_schedule")
async def send_or_schedule(
    request: Request,
    mode: str = Form("now"),
    account: str = Form("acc_1"),
    sched_mode: str = Form("daily"),
    time_str: str = Form("10:00"),
    date_str: str = Form(""),
    days: List[str] = Form([]),
    posts: List[str] = Form([]),
    chats: List[str] = Form([]),
):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    if not posts or not chats:
        return RedirectResponse("/?msg=Обери+хоча+б+одну+картинку+і+один+чат", status_code=303)

    acc_key = normalize_account(account)

    if mode == "now":
        push_command("send_custom", owner_user_id=uid, extra={"chats": chats, "posts": posts, "account": acc_key})
        return RedirectResponse("/?msg=Відправку+запущено+(" + quote_plus(account_label(acc_key)) + ")", status_code=303)

    try:
        job = schedule_rules.build_job(uid, sched_mode, time_str, days, date_str, posts, chats)
    except ValueError as e:
        return msg_redirect(str(e))
    job["account"] = acc_key
    jobs = load_data(KEY_SCHEDULE, [])
    jobs.append(job)
    save_data(KEY_SCHEDULE, jobs)
    return msg_redirect(f"Додано в розклад ({account_label(acc_key)}): " + schedule_rules.describe(job))


@app.post("/schedule/delete")
async def schedule_delete(request: Request, idx: int = Form(...)):
    uid = parse_cookie_user(request)
    if uid is None:
        return RedirectResponse("/login", status_code=303)
    jobs = load_data(KEY_SCHEDULE, [])
    if 0 <= idx < len(jobs):
        jobs.pop(idx)
        save_data(KEY_SCHEDULE, jobs)
    return RedirectResponse("/?msg=Розклад+видалено", status_code=303)
