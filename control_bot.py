import asyncio
import json
import os
import re
import shutil
from datetime import datetime
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    FSInputFile,
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ACCESS_PASSWORD = os.getenv("BOT_ACCESS_PASSWORD", "1234")
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_USER_IDS", "").split(",") if x.strip().isdigit()
}

CHATS_FILE = "chats.json"
LABELS_FILE = "chat_labels.json"
AUTH_FILE = "authorized_users.json"
SCHEDULE_FILE = "schedule_jobs.json"
HISTORY_FILE = "send_history.json"
QUEUE_FILE = "command_queue.json"
RESULT_FILE = "bot_result.json"

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

user_states: dict[int, dict] = {}
job_drafts: dict[int, dict] = {}


def load_json(path: str, default):
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(default, f, ensure_ascii=False, indent=2)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: str, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def make_unique_post_id(title: str, existing_ids: set[str]) -> str:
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
    return re.sub(r"[^a-zA-Z0-9а-яА-ЯіїєґІЇЄҐ_-]+", "_", post_id).strip("_") or "post"


def get_chat_name(chat_ref) -> str:
    key = str(chat_ref)
    labels = load_json(LABELS_FILE, {})
    if isinstance(labels, dict) and key in labels:
        val = labels[key]
        if isinstance(val, dict) and val.get("title"):
            return str(val["title"])
        if isinstance(val, str) and val.strip():
            return val.strip()
    return key


def set_chat_manual_label(chat_ref, label_text: str):
    key = str(chat_ref)
    labels = load_json(LABELS_FILE, {})
    if not isinstance(labels, dict):
        labels = {}
    labels[key] = {"title": label_text.strip(), "manual": True}
    save_json(LABELS_FILE, labels)


def short_post_label(post: dict) -> str:
    pid = post["id"]
    txt = (post.get("text") or "").strip()
    if txt:
        preview = txt.replace("\n", " ")[:22]
        if len(txt) > 22:
            preview += "…"
        return f"{pid} · {preview}"
    return f"{pid} · без тексту"


def get_auth_data() -> dict:
    data = load_json(AUTH_FILE, {"users": list(ADMIN_IDS)})
    if not isinstance(data, dict):
        data = {"users": list(ADMIN_IDS)}
    data.setdefault("users", [])
    for aid in ADMIN_IDS:
        if aid not in data["users"]:
            data["users"].append(aid)
    return data


def is_authorized(user_id: int) -> bool:
    return user_id in get_auth_data()["users"]


def authorize_user(user_id: int):
    data = get_auth_data()
    if user_id not in data["users"]:
        data["users"].append(user_id)
        save_json(AUTH_FILE, data)


def user_images_dir(user_id: int) -> str:
    path = f"images_{user_id}"
    os.makedirs(path, exist_ok=True)
    return path


def user_catalog_path(user_id: int) -> str:
    p = f"catalog_{user_id}.json"
    if not os.path.exists(p):
        if os.path.exists("catalog.json"):
            shutil.copyfile("catalog.json", p)
        else:
            save_json(p, [])
    return p


def load_catalog(user_id: int) -> list[dict]:
    return load_json(user_catalog_path(user_id), [])


def save_catalog(user_id: int, items: list[dict]):
    save_json(user_catalog_path(user_id), items)


def load_jobs() -> list[dict]:
    return load_json(SCHEDULE_FILE, [])


def save_jobs(jobs: list[dict]):
    save_json(SCHEDULE_FILE, jobs)


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="🖼 База постів"),
                KeyboardButton(text="🕒 Розклад (час / чат / пости)"),
            ],
            [
                KeyboardButton(text="🚀 Надіслати зараз"),
                KeyboardButton(text="📊 Звіт"),
            ],
            [
                KeyboardButton(text="👤 Профіль"),
                KeyboardButton(text="👥 Доступ / База колеги"),
            ],
            [
                KeyboardButton(text="📌 Чати"),
            ],
        ],
        resize_keyboard=True,
    )


def post_inline_kb(post_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👁 Фото", callback_data=f"p_view:{post_id}"),
                InlineKeyboardButton(text="✏️ Текст", callback_data=f"p_txt:{post_id}"),
                InlineKeyboardButton(text="🗑 Без тексту", callback_data=f"p_clr:{post_id}"),
                InlineKeyboardButton(text="❌", callback_data=f"p_del:{post_id}"),
            ]
        ]
    )


def photo_inline_kb(post_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✏️ Додати/змінити текст", callback_data=f"p_txt:{post_id}"),
                InlineKeyboardButton(text="🗑 Без тексту", callback_data=f"p_clr:{post_id}"),
            ]
        ]
    )


def push_command(action: str, owner_user_id: int, extra: dict | None = None):
    queue = load_json(QUEUE_FILE, [])
    entry = {
        "action": action,
        "owner_user_id": owner_user_id,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if extra:
        entry.update(extra)
    queue.append(entry)
    save_json(QUEUE_FILE, queue)


async def ensure_auth(message: Message) -> bool:
    uid = message.from_user.id
    if is_authorized(uid):
        return True
    user_states[uid] = {"mode": "await_password"}
    await message.answer("🔐 Введіть пароль:")
    return False


async def show_profile(message: Message, user):
    uid = user.id
    today = datetime.now().strftime("%Y-%m-%d")
    history = load_json(HISTORY_FILE, [])
    posts = load_catalog(uid)
    jobs = load_jobs()

    today_runs = [h for h in history if h.get("date") == today]
    user_today_runs = [h for h in today_runs if h.get("owner_user_id") == uid]

    today_ok = sum(h.get("ok", 0) for h in today_runs)
    today_fail = sum(h.get("fail", 0) for h in today_runs)
    my_today_ok = sum(h.get("ok", 0) for h in user_today_runs)
    total_ok = sum(h.get("ok", 0) for h in history if h.get("owner_user_id") == uid)
    active_jobs = sum(1 for j in jobs if j.get("enabled", True))

    full_name = user.full_name or "Користувач"
    uname = f"@{user.username}" if user.username else "немає"

    text = (
        f"👤 <b>Профіль</b>\n"
        f"• Ім'я: <b>{full_name}</b> ({uname})\n"
        f"• ID: <code>{uid}</code>\n\n"
        f"📅 <b>Відправок за сьогодні ({today}):</b>\n"
        f"• Вами відправлено повідомлень: <b>{my_today_ok}</b>\n"
        f"• Всього по системі за день: <b>{today_ok}</b> (помилок: <b>{today_fail}</b>)\n\n"
        f"🗂 <b>Ваша база та розклад:</b>\n"
        f"• Постів у базі: <b>{len(posts)}</b>\n"
        f"• Всього відправлено вами: <b>{total_ok}</b>\n"
        f"• Активних правил у розкладі: <b>{active_jobs}</b>"
    )
    await message.answer(text, parse_mode="HTML", reply_markup=main_menu())


async def show_posts_base(message: Message, uid: int):
    items = load_catalog(uid)
    add_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="➕ Додати пости", callback_data="base:add")]]
    )

    if not items:
        await message.answer("Постів поки немає.", reply_markup=add_kb)
        return

    await message.answer("<b>Мої пости:</b>", parse_mode="HTML", reply_markup=add_kb)
    for it in items:
        pid = it["id"]
        txt = (it.get("text") or "").strip()
        txt_line = txt if txt else "без тексту"
        await message.answer(
            f"• <b>{pid}</b> — {txt_line}",
            parse_mode="HTML",
            reply_markup=post_inline_kb(pid),
        )


def build_job_builder_kb(uid: int, chats: list, posts: list[dict]) -> InlineKeyboardMarkup:
    draft = job_drafts.setdefault(uid, {"time": "10:00", "chats": [], "posts": []})
    sel_chats = set(draft.get("chats") or [])
    sel_posts = set(draft.get("posts") or [])

    rows = [
        [InlineKeyboardButton(text=f"⏰ Час: {draft.get('time') or 'не задано'} (змінити)", callback_data="jd:time")],
        [InlineKeyboardButton(text="─── 📥 ЧАТИ ───", callback_data="jd:noop")],
    ]

    for c in chats:
        ckey = str(c)
        mark = "✅" if ckey in sel_chats else "⬜"
        cname = get_chat_name(c)
        rows.append([InlineKeyboardButton(text=f"{mark} 💬 {cname}", callback_data=f"jd:chat:{ckey}")])

    rows.append([InlineKeyboardButton(text="─── 🖼 ПОСТИ ───", callback_data="jd:noop")])

    for p in posts:
        pid = p["id"]
        mark = "✅" if pid in sel_posts else "⬜"
        plabel = short_post_label(p)
        rows.append([InlineKeyboardButton(text=f"{mark} 🗂 {plabel}", callback_data=f"jd:post:{pid}")])

    rows.append([InlineKeyboardButton(text="💾 Зберегти правило", callback_data="jd:save")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_schedule_panel(message: Message, uid: int):
    jobs = load_jobs()
    chats = load_json(CHATS_FILE, [])
    posts = load_catalog(uid)

    if jobs:
        lines = []
        for idx, j in enumerate(jobs):
            st = "🟢" if j.get("enabled", True) else "⏸"
            c_names = ", ".join(get_chat_name(x) for x in j.get("chats", [])) or "-"
            p_names = ", ".join(j.get("posts", [])) or "-"
            lines.append(f"{idx + 1}. {st} <b>{j.get('time')}</b>\n   💬 Чати: <b>{c_names}</b>\n   🗂 Пости: <b>{p_names}</b>")
        await message.answer("<b>Активні розклади:</b>\n\n" + "\n\n".join(lines), parse_mode="HTML", reply_markup=main_menu())
    else:
        await message.answer("Розкладів поки немає.", reply_markup=main_menu())

    draft = job_drafts.setdefault(uid, {
        "time": "10:00",
        "chats": [str(chats[0])] if chats else [],
        "posts": [posts[-1]["id"]] if posts else [],
    })
    await message.answer(
        f"<b>Нове правило розкладу</b>\n⏰ Час: <code>{draft['time']}</code>",
        parse_mode="HTML",
        reply_markup=build_job_builder_kb(uid, chats, posts),
    )


async def show_chats_panel(message: Message, uid: int):
    chats = load_json(CHATS_FILE, [])
    if not chats:
        await message.answer("Список чатів порожній.", reply_markup=main_menu())
        return

    top_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔄 Підтягнути назви з Telegram", callback_data="chat:sync")]]
    )
    await message.answer("<b>Чати для розсилки:</b>", parse_mode="HTML", reply_markup=top_kb)

    for c in chats:
        ckey = str(c)
        cname = get_chat_name(c)
        row_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="✏️ Помітка", callback_data=f"chat:label:{ckey}")]]
        )
        await message.answer(
            f"💬 <b>{cname}</b>\n<code>{ckey}</code>",
            parse_mode="HTML",
            reply_markup=row_kb,
        )


async def finalize_new_post(message: Message, uid: int, pending: dict, custom_title: str | None):
    items = load_catalog(uid)
    existing_ids = {x["id"] for x in items}
    post_id = make_unique_post_id(custom_title or "", existing_ids)

    file_part = safe_filename_part(post_id)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    rel_path = os.path.join(user_images_dir(uid), f"{file_part}_{stamp}.jpg").replace("\\", "/")

    tmp_path = pending.get("tmp_path")
    if tmp_path and os.path.exists(tmp_path):
        shutil.move(tmp_path, rel_path)
    elif pending.get("tg_file_id"):
        finfo = await bot.get_file(pending["tg_file_id"])
        await bot.download_file(finfo.file_path, destination=rel_path)

    caption = (pending.get("caption") or "").strip()
    items.append({
        "id": post_id,
        "image": rel_path,
        "tg_file_id": pending.get("tg_file_id"),
        "text": caption,
    })
    save_catalog(uid, items)

    txt_lbl = caption if caption else "без тексту"
    await message.answer(
        f"Додано <b>{post_id}</b> ({txt_lbl})",
        parse_mode="HTML",
        reply_markup=post_inline_kb(post_id),
    )


@dp.message(Command("start"))
async def cmd_start(message: Message):
    uid = message.from_user.id
    if not is_authorized(uid):
        user_states[uid] = {"mode": "await_password"}
        await message.answer("🔐 Введіть пароль:")
        return
    user_catalog_path(uid)
    await message.answer(f"Готово. Ваш ID: <code>{uid}</code>", parse_mode="HTML", reply_markup=main_menu())


@dp.message(F.text == "👤 Профіль")
async def btn_profile(message: Message):
    if not await ensure_auth(message):
        return
    await show_profile(message, message.from_user)


@dp.message(F.text == "🖼 База постів")
async def btn_posts(message: Message):
    if not await ensure_auth(message):
        return
    await show_posts_base(message, message.from_user.id)


@dp.message(F.text == "🕒 Розклад (час / чат / пости)")
async def btn_schedule(message: Message):
    if not await ensure_auth(message):
        return
    await show_schedule_panel(message, message.from_user.id)


@dp.message(F.text == "🚀 Надіслати зараз")
async def btn_send_now(message: Message):
    if not await ensure_auth(message):
        return
    uid = message.from_user.id
    chats = load_json(CHATS_FILE, [])
    posts = load_catalog(uid)
    if not chats or not posts:
        await message.answer("Потрібні чати та пости.", reply_markup=main_menu())
        return

    rows = []
    for p in posts[-8:]:
        rows.append([InlineKeyboardButton(text=f"🚀 {short_post_label(p)}", callback_data=f"now_post:{p['id']}")])
    await message.answer("Оберіть пост для відправки:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@dp.message(F.text == "📊 Звіт")
async def btn_report(message: Message):
    if not await ensure_auth(message):
        return
    push_command("report", owner_user_id=message.from_user.id)
    await message.answer("Збираю звіт...", reply_markup=main_menu())


@dp.message(F.text == "📌 Чати")
async def btn_chats(message: Message):
    if not await ensure_auth(message):
        return
    await show_chats_panel(message, message.from_user.id)


@dp.message(F.text == "👥 Доступ / База колеги")
async def btn_team(message: Message):
    if not await ensure_auth(message):
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📥 Підтягнути базу колеги за ID", callback_data="col:clone")],
            [InlineKeyboardButton(text="👤 Мій ID", callback_data="col:myid")],
        ]
    )
    await message.answer("Оберіть дію:", reply_markup=kb)


@dp.callback_query(F.data == "newpost:default_title")
async def cb_newpost_default(callback: CallbackQuery):
    uid = callback.from_user.id
    state = user_states.get(uid)
    if not state or state.get("mode") != "new_post_title":
        await callback.answer()
        return
    pending = state.get("pending") or {}
    user_states.pop(uid, None)
    await callback.answer()
    await finalize_new_post(callback.message, uid, pending, None)


@dp.callback_query(F.data == "chat:sync")
async def cb_chat_sync(callback: CallbackQuery):
    uid = callback.from_user.id
    if not is_authorized(uid):
        return
    push_command("sync_chats", owner_user_id=uid)
    await callback.answer("Запит відправлено")
    await callback.message.answer("🔄 Підтягую назви чатів з акаунта HR...")


@dp.callback_query(F.data.startswith("chat:label:"))
async def cb_chat_label(callback: CallbackQuery):
    uid = callback.from_user.id
    if not is_authorized(uid):
        return
    ckey = callback.data.split(":", 2)[2]
    user_states[uid] = {"mode": "chat_label", "chat_key": ckey}
    await callback.answer()
    await callback.message.answer(f"Введіть помітку / назву для чату <code>{ckey}</code>:", parse_mode="HTML")


@dp.callback_query(F.data == "base:add")
async def cb_base_add(callback: CallbackQuery):
    uid = callback.from_user.id
    if not is_authorized(uid):
        await callback.answer("Потрібен пароль", show_alert=True)
        return
    await callback.answer()
    await callback.message.answer("Надішліть картинку (можна з текстом або без тексту).")


@dp.callback_query(F.data.startswith("p_view:"))
async def cb_p_view(callback: CallbackQuery):
    uid = callback.from_user.id
    if not is_authorized(uid):
        return
    pid = callback.data.split(":", 1)[1]
    item = next((x for x in load_catalog(uid) if x["id"] == pid), None)
    if not item:
        await callback.answer("Не знайдено", show_alert=True)
        return
    txt = (item.get("text") or "").strip() or "без тексту"
    caption = f"<b>{pid}</b>\nТекст: {txt}"
    await callback.answer()
    if item.get("image") and os.path.exists(item["image"]):
        await callback.message.answer_photo(FSInputFile(item["image"]), caption=caption, parse_mode="HTML", reply_markup=photo_inline_kb(pid))
    elif item.get("tg_file_id"):
        await callback.message.answer_photo(item["tg_file_id"], caption=caption, parse_mode="HTML", reply_markup=photo_inline_kb(pid))
    else:
        await callback.message.answer(caption, parse_mode="HTML", reply_markup=photo_inline_kb(pid))


@dp.callback_query(F.data.startswith("p_txt:"))
async def cb_p_txt(callback: CallbackQuery):
    uid = callback.from_user.id
    if not is_authorized(uid):
        return
    pid = callback.data.split(":", 1)[1]
    user_states[uid] = {"mode": "edit_text", "post_id": pid}
    await callback.answer()
    await callback.message.answer(f"Надішліть текст для <b>{pid}</b>:", parse_mode="HTML")


@dp.callback_query(F.data.startswith("p_clr:"))
async def cb_p_clr(callback: CallbackQuery):
    uid = callback.from_user.id
    if not is_authorized(uid):
        return
    pid = callback.data.split(":", 1)[1]
    items = load_catalog(uid)
    for it in items:
        if it["id"] == pid:
            it["text"] = ""
    save_catalog(uid, items)
    await callback.answer("Без тексту")
    await callback.message.answer(f"<b>{pid}</b> — тепер без тексту.", parse_mode="HTML")


@dp.callback_query(F.data.startswith("p_del:"))
async def cb_p_del(callback: CallbackQuery):
    uid = callback.from_user.id
    if not is_authorized(uid):
        return
    pid = callback.data.split(":", 1)[1]
    items = [x for x in load_catalog(uid) if x["id"] != pid]
    save_catalog(uid, items)
    await callback.answer("Видалено")
    await callback.message.answer(f"Видалено <b>{pid}</b>.", parse_mode="HTML")


@dp.callback_query(F.data.startswith("now_post:"))
async def cb_now_post(callback: CallbackQuery):
    uid = callback.from_user.id
    if not is_authorized(uid):
        return
    pid = callback.data.split(":", 1)[1]
    chats = load_json(CHATS_FILE, [])
    push_command("send_custom", owner_user_id=uid, extra={"chats": chats, "posts": [pid]})
    await callback.answer("Відправлено")
    await callback.message.answer(f"Запущено відправку поста <b>{pid}</b>.", parse_mode="HTML")


@dp.callback_query(F.data.startswith("jd:"))
async def cb_jd(callback: CallbackQuery):
    uid = callback.from_user.id
    if not is_authorized(uid):
        return
    parts = callback.data.split(":", 2)
    sub = parts[1]
    val = parts[2] if len(parts) > 2 else ""

    if sub == "noop":
        await callback.answer()
        return

    chats = load_json(CHATS_FILE, [])
    posts = load_catalog(uid)
    draft = job_drafts.setdefault(uid, {"time": "10:00", "chats": [], "posts": []})

    if sub == "time":
        user_states[uid] = {"mode": "job_time"}
        await callback.answer()
        await callback.message.answer("Введіть час у форматі <b>ГГ:ХХ</b> (наприклад, <code>11:30</code>):", parse_mode="HTML")
        return

    if sub == "chat":
        if val in draft["chats"]:
            draft["chats"].remove(val)
        else:
            draft["chats"].append(val)
        await callback.answer()
        await callback.message.edit_reply_markup(reply_markup=build_job_builder_kb(uid, chats, posts))
        return

    if sub == "post":
        if val in draft["posts"]:
            draft["posts"].remove(val)
        else:
            draft["posts"].append(val)
        await callback.answer()
        await callback.message.edit_reply_markup(reply_markup=build_job_builder_kb(uid, chats, posts))
        return

    if sub == "save":
        if not draft.get("time") or not draft.get("chats") or not draft.get("posts"):
            await callback.answer("Оберіть час, чат і пост", show_alert=True)
            return
        jobs = load_jobs()
        jobs.append({
            "owner_user_id": uid,
            "time": draft["time"],
            "chats": list(draft["chats"]),
            "posts": list(draft["posts"]),
            "enabled": True,
        })
        save_jobs(jobs)
        c_names = ", ".join(get_chat_name(x) for x in draft["chats"])
        await callback.answer("Збережено")
        await callback.message.answer(
            f"Збережено: <b>{draft['time']}</b> → чати: <b>{c_names}</b> | пости: <b>{', '.join(draft['posts'])}</b>",
            parse_mode="HTML",
        )


@dp.callback_query(F.data.startswith("col:"))
async def cb_col(callback: CallbackQuery):
    uid = callback.from_user.id
    if not is_authorized(uid):
        return
    act = callback.data.split(":", 1)[1]
    if act == "myid":
        await callback.answer()
        await callback.message.answer(f"Ваш ID: <code>{uid}</code>", parse_mode="HTML")
    elif act == "clone":
        user_states[uid] = {"mode": "clone_user"}
        await callback.answer()
        await callback.message.answer("Введіть числовий Telegram ID колеги, чию базу підтягнути:")


@dp.message(F.photo)
async def handle_photo(message: Message):
    uid = message.from_user.id
    if not await ensure_auth(message):
        return

    largest = message.photo[-1]
    img_dir = user_images_dir(uid)
    tmp_path = os.path.join(img_dir, f"tmp_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.jpg").replace("\\", "/")
    await bot.download(largest, destination=tmp_path)

    user_states[uid] = {
        "mode": "new_post_title",
        "pending": {
            "tmp_path": tmp_path,
            "tg_file_id": largest.file_id,
            "caption": (message.caption or "").strip(),
        },
    }

    skip_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⏭ Залишити назву за замовчуванням", callback_data="newpost:default_title")]]
    )
    await message.answer(
        "✏️ Вкажіть <b>назву посту</b> (наприклад: <code>IT-спеціаліст</code> або <code>Вакансія Київ</code>):",
        parse_mode="HTML",
        reply_markup=skip_kb,
    )


@dp.message(F.text)
async def handle_text(message: Message):
    uid = message.from_user.id
    txt = message.text.strip()
    state = user_states.get(uid)

    if not is_authorized(uid):
        if txt == ACCESS_PASSWORD:
            authorize_user(uid)
            user_catalog_path(uid)
            user_states.pop(uid, None)
            await message.answer("Доступ відкрито.", reply_markup=main_menu())
        else:
            await message.answer("Невірний пароль.")
        return

    if not state:
        return

    mode = state.get("mode")

    if mode == "new_post_title":
        pending = state.get("pending") or {}
        user_states.pop(uid, None)
        await finalize_new_post(message, uid, pending, txt)

    elif mode == "chat_label" and state.get("chat_key"):
        ckey = state["chat_key"]
        user_states.pop(uid, None)
        set_chat_manual_label(ckey, txt)
        await message.answer(f"Помітку для <code>{ckey}</code> збережено: <b>{txt}</b>", parse_mode="HTML", reply_markup=main_menu())

    elif mode == "edit_text" and state.get("post_id"):
        pid = state["post_id"]
        user_states.pop(uid, None)
        items = load_catalog(uid)
        for it in items:
            if it["id"] == pid:
                it["text"] = txt
        save_catalog(uid, items)
        await message.answer(f"Текст для <b>{pid}</b> оновлено.", parse_mode="HTML", reply_markup=main_menu())

    elif mode == "job_time":
        user_states.pop(uid, None)
        try:
            datetime.strptime(txt, "%H:%M")
            formatted = txt if len(txt) == 5 else "0" + txt
            draft = job_drafts.setdefault(uid, {"time": "10:00", "chats": [], "posts": []})
            draft["time"] = formatted
            await show_schedule_panel(message, uid)
        except ValueError:
            await message.answer("Формат має бути ГГ:ХХ, наприклад 11:30.", reply_markup=main_menu())

    elif mode == "clone_user":
        user_states.pop(uid, None)
        if not txt.isdigit():
            await message.answer("Потрібен числовий ID.", reply_markup=main_menu())
            return
        src_uid = int(txt)
        src_items = load_catalog(src_uid)
        if not src_items:
            await message.answer("У цього користувача немає постів.", reply_markup=main_menu())
            return

        dst_dir = user_images_dir(uid)
        dst_items = load_catalog(uid)
        existing_ids = {x["id"] for x in dst_items}
        count = 0
        for s in src_items:
            nid = make_unique_post_id(f"{s['id']} (від {src_uid})", existing_ids)
            existing_ids.add(nid)
            npath = os.path.join(dst_dir, f"{safe_filename_part(nid)}_{count}.jpg").replace("\\", "/")
            if s.get("image") and os.path.exists(s["image"]):
                shutil.copyfile(s["image"], npath)
            elif s.get("tg_file_id"):
                try:
                    finfo = await bot.get_file(s["tg_file_id"])
                    await bot.download_file(finfo.file_path, destination=npath)
                except Exception:
                    npath = s.get("image", "")
            dst_items.append({
                "id": nid,
                "image": npath,
                "tg_file_id": s.get("tg_file_id"),
                "text": s.get("text", ""),
            })
            count += 1
        save_catalog(uid, dst_items)
        await message.answer(f"Підтягнуто постів: {count}.", reply_markup=main_menu())


async def result_watcher():
    while True:
        res = load_json(RESULT_FILE, None)
        if res and not res.get("delivered"):
            uids = res.get("target_user_ids") or get_auth_data()["users"]
            for u in uids:
                try:
                    await bot.send_message(u, res.get("message", ""), parse_mode="HTML", reply_markup=main_menu())
                except Exception:
                    pass
            res["delivered"] = True
            save_json(RESULT_FILE, res)
        await asyncio.sleep(2)


async def main():
    asyncio.create_task(result_watcher())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())