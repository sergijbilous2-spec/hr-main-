import asyncio
import os
from datetime import datetime
from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.messages import GetMessagesReactionsRequest

import schedule_rules
import supabase_store


load_dotenv()


API_ID_RAW = os.getenv("TG_API_ID", "").strip()
API_HASH = os.getenv("TG_API_HASH", "").strip()

ENV_FALLBACK_SESSIONS = {
    "acc_1": (os.getenv("TG_SESSION_ACC_1") or os.getenv("TG_SESSION_STRING") or "").strip(),
    "acc_2": (os.getenv("TG_SESSION_ACC_2") or "").strip(),
}
ENV_FALLBACK_LABELS = {
    "acc_1": "Акаунт 1",
    "acc_2": "Акаунт 2",
}


def load_accounts_runtime() -> tuple[dict[str, str], dict[str, str]]:
    """Повертає (sessions_by_key, labels_by_key) з tg_accounts у Supabase + резерв з env."""
    sessions: dict[str, str] = {}
    labels: dict[str, str] = {}

    raw_store = supabase_store.load_store("tg_accounts", {})
    if isinstance(raw_store, dict):
        for key, val in raw_store.items():
            k = str(key).strip()
            if not k:
                continue
            if isinstance(val, dict):
                sess = str(val.get("session_string") or "").strip()
                title = str(val.get("title") or k).strip() or k
                if sess:
                    sessions[k] = sess
                labels[k] = title
            elif isinstance(val, str) and val.strip():
                labels[k] = val.strip()

    for k, sess in ENV_FALLBACK_SESSIONS.items():
        if k not in labels:
            labels[k] = ENV_FALLBACK_LABELS.get(k, k)
        if sess and k not in sessions:
            sessions[k] = sess

    if "acc_1" not in labels:
        labels["acc_1"] = "Акаунт 1"

    return sessions, labels


def resolve_account_key(raw_account: str | None, sessions: dict[str, str] | None = None) -> str:
    if sessions is None:
        sessions, _ = load_accounts_runtime()
    key = (raw_account or "").strip()
    if key and key in sessions and sessions[key]:
        return key
    if "acc_1" in sessions and sessions["acc_1"]:
        return "acc_1"
    for k, sess in sessions.items():
        if sess:
            return k
    return key or "acc_1"


def get_account_label(account_key: str | None, labels: dict[str, str] | None = None) -> str:
    if labels is None:
        _, labels = load_accounts_runtime()
    k = (account_key or "").strip() or "acc_1"
    return labels.get(k, k)


KEY_CHATS = "chats"
KEY_LABELS = "chat_labels"
KEY_SCHEDULE = "schedule_jobs"
KEY_HISTORY = "send_history"
KEY_QUEUE = "command_queue"
KEY_RESULT = "bot_result"
KEY_SENT_MESSAGES = "sent_messages"


def load_data(key: str, default):
    return supabase_store.load_store(key, default)


def save_data(key: str, data):
    supabase_store.save_store(key, data)


def esc_html(val) -> str:
    s = str(val or "")
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def get_chat_title(chat_ref) -> str:
    key = str(chat_ref)
    labels = load_data(KEY_LABELS, {})
    if isinstance(labels, dict) and key in labels:
        entry = labels[key]
        if isinstance(entry, dict) and entry.get("title"):
            return str(entry["title"])
        if isinstance(entry, str) and entry.strip():
            return entry.strip()
    return key


def save_chat_title(chat_ref, title: str, manual: bool = False):
    key = str(chat_ref)
    labels = load_data(KEY_LABELS, {})
    if not isinstance(labels, dict):
        labels = {}
    existing = labels.get(key)
    if isinstance(existing, dict) and existing.get("manual") and not manual:
        return
    labels[key] = {"title": title.strip(), "manual": manual}
    save_data(KEY_LABELS, labels)


def load_user_catalog(user_id: int):
    items = load_data(f"catalog_{user_id}", None)
    if items is not None:
        return items
    return load_data("catalog", [])


def append_history(owner_user_id: int, ok_count: int, fail_count: int, posts_count: int, chats_count: int, account_key: str = "acc_1"):
    history = load_data(KEY_HISTORY, [])
    if not isinstance(history, list):
        history = []
    now = datetime.now()
    history.append({
        "owner_user_id": owner_user_id,
        "account": account_key,
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "ok": ok_count,
        "fail": fail_count,
        "posts": posts_count,
        "chats": chats_count,
    })
    save_data(KEY_HISTORY, history[-500:])


def write_result(message: str, extra: dict | None = None):
    payload = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "message": message,
    }
    if extra:
        payload.update(extra)
    save_data(KEY_RESULT, payload)


def parse_chat_ref(raw):
    s = str(raw).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    return s


async def refresh_dialogs(client: TelegramClient):
    """Наповнює кеш чатів акаунта. Без цього після перезапуску групи за числовим ID не знаходяться."""
    try:
        await client.get_dialogs()
    except Exception as e:
        print(f"[dialogs] Не вдалося завантажити список чатів: {type(e).__name__}: {e}", flush=True)


async def get_entity_safe(client: TelegramClient, peer):
    try:
        return await client.get_entity(peer)
    except Exception:
        await refresh_dialogs(client)
        return await client.get_entity(peer)


async def create_connected_client(account_key: str | None) -> tuple[TelegramClient, str, str]:
    sessions, labels = load_accounts_runtime()
    requested = (account_key or "").strip() or "acc_1"
    acc_key = resolve_account_key(requested, sessions)
    session_str = sessions.get(acc_key, "").strip()
    acc_label = get_account_label(acc_key, labels)
    if not session_str:
        raise RuntimeError(f"Не задана сесія для {acc_label} ({requested}). Авторизуйте акаунт у вкладці «Акаунти».")
    client = TelegramClient(StringSession(session_str), int(API_ID_RAW), API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError(
            f"Сесія для {acc_label} ({acc_key}) не авторизована або прострочена. Переавторизуйте акаунт у вкладці «Акаунти»."
        )
    await refresh_dialogs(client)
    return client, acc_key, acc_label


async def sync_chats_from_tg(client: TelegramClient, owner_user_id: int, acc_label: str):
    chats = load_data(KEY_CHATS, [])
    updated = 0
    for c in chats:
        try:
            entity = await get_entity_safe(client, parse_chat_ref(c))
            title = (
                getattr(entity, "title", None)
                or getattr(entity, "username", None)
                or " ".join(filter(None, [getattr(entity, "first_name", ""), getattr(entity, "last_name", "")]))
                or str(c)
            )
            save_chat_title(c, str(title), manual=False)
            updated += 1
        except Exception as e:
            print(f"[sync_chats] Не вдалося отримати назву чату {c}: {type(e).__name__}: {e}", flush=True)
    write_result(f"[{esc_html(acc_label)}] Оновлено назв чатів: <strong>{updated}</strong>")


async def send_selected(client: TelegramClient, owner_user_id: int, chat_refs: list, post_ids: list, acc_key: str, acc_label: str):
    catalog = load_user_catalog(owner_user_id)
    posts_map = {str(p.get("id")): p for p in catalog}
    selected_posts = [posts_map[pid] for pid in post_ids if str(pid) in posts_map]

    if not selected_posts:
        write_result(f"[{esc_html(acc_label)}] Помилка: обрані пости не знайдено в каталозі.")
        return

    target_chats = chat_refs if chat_refs else load_data(KEY_CHATS, [])
    if not target_chats:
        write_result(f"[{esc_html(acc_label)}] Помилка: список чатів для відправки порожній.")
        return

    ok_count = 0
    fail_count = 0
    errors = []
    sent_records = load_data(KEY_SENT_MESSAGES, [])
    if not isinstance(sent_records, list):
        sent_records = []

    for c_ref in target_chats:
        peer = parse_chat_ref(c_ref)
        try:
            entity = await get_entity_safe(client, peer)
        except Exception as e:
            print(f"[send:{acc_key}] Помилка доступу до чату {c_ref}: {type(e).__name__}: {e}", flush=True)
            fail_count += len(selected_posts)
            errors.append(f"{get_chat_title(c_ref)}: {type(e).__name__}")
            continue

        for post in selected_posts:
            pid = str(post.get("id"))
            caption = (post.get("text") or "").strip()
            img_ref = (post.get("image") or "").strip()
            tmp_file = None
            try:
                local_img = None
                if img_ref:
                    local_img = supabase_store.download_image_to_temp(img_ref)
                    if local_img and local_img != img_ref:
                        tmp_file = local_img

                if local_img and os.path.exists(local_img):
                    msg = await client.send_file(entity, local_img, caption=caption or None)
                else:
                    msg = await client.send_message(entity, caption or pid)

                ok_count += 1
                sent_records.append({
                    "owner_user_id": owner_user_id,
                    "account": acc_key,
                    "chat_ref": str(c_ref),
                    "chat_title": get_chat_title(c_ref),
                    "post_id": pid,
                    "msg_id": getattr(msg, "id", None),
                    "sent_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
                await asyncio.sleep(1.2)
            except Exception as e:
                print(f"[send:{acc_key}] Не вдалося надіслати '{pid}' у {c_ref}: {type(e).__name__}: {e}", flush=True)
                fail_count += 1
                errors.append(f"{get_chat_title(c_ref)}: {type(e).__name__}")
            finally:
                if tmp_file and os.path.exists(tmp_file):
                    try:
                        os.remove(tmp_file)
                    except Exception:
                        pass

    save_data(KEY_SENT_MESSAGES, sent_records[-200:])
    append_history(owner_user_id, ok_count, fail_count, len(selected_posts), len(target_chats), account_key=acc_key)

    summary = (
        f"[{esc_html(acc_label)}] Відправлено: <strong>{ok_count}</strong>, помилок: <strong>{fail_count}</strong> "
        f"(постів: {len(selected_posts)}, чатів: {len(target_chats)})."
    )
    if errors:
        uniq = list(dict.fromkeys(errors))[:8]
        summary += "<br>Причини помилок: " + "; ".join(esc_html(x) for x in uniq)
    print(f"[send_selected:{acc_key}] {summary}", flush=True)
    write_result(summary, {"ok": ok_count, "fail": fail_count, "account": acc_key})


async def collect_stats_report(client: TelegramClient, owner_user_id: int, acc_label: str):
    sent_records = load_data(KEY_SENT_MESSAGES, [])
    if not isinstance(sent_records, list) or not sent_records:
        write_result("Ще немає надісланих повідомлень для збору статистики переглядів та реакцій.")
        return

    _, labels = load_accounts_runtime()
    recent = sent_records[-15:]
    lines = []
    total_views = 0
    total_reactions = 0

    for rec in reversed(recent):
        c_ref = rec.get("chat_ref")
        msg_id = rec.get("msg_id")
        pid = rec.get("post_id", "пост")
        cname = rec.get("chat_title") or get_chat_title(c_ref)
        rec_acc = get_account_label(rec.get("account"), labels)
        if not msg_id:
            continue

        views_str = "—"
        react_count = 0
        try:
            entity = await get_entity_safe(client, parse_chat_ref(c_ref))
            msgs = await client.get_messages(entity, ids=[int(msg_id)])
            m = msgs[0] if msgs else None
            if m:
                if getattr(m, "views", None) is not None:
                    total_views += int(m.views)
                    views_str = str(m.views)
                reactions_obj = getattr(m, "reactions", None)
                if reactions_obj and getattr(reactions_obj, "results", None):
                    for r in reactions_obj.results:
                        react_count += int(getattr(r, "count", 0) or 0)
                else:
                    try:
                        res_r = await client(GetMessagesReactionsRequest(peer=entity, id=[int(msg_id)]))
                        for upd in getattr(res_r, "updates", []):
                            reac = getattr(upd, "reactions", None)
                            if reac and getattr(reac, "results", None):
                                for r in reac.results:
                                    react_count += int(getattr(r, "count", 0) or 0)
                    except Exception:
                        pass
            total_reactions += react_count
        except Exception as e:
            print(f"[report] Помилка збору метрик для {cname} ({msg_id}): {type(e).__name__}: {e}", flush=True)

        lines.append(
            f"• [{esc_html(rec_acc)}] <strong>{esc_html(cname)}</strong> — <code>{esc_html(pid)}</code>: "
            f"👁 переглядів: <strong>{esc_html(views_str)}</strong>, ❤️ реакцій: <strong>{react_count}</strong>"
        )

    header = (
        f"<div><strong>Разом по останніх {len(lines)} відправках ({esc_html(acc_label)}):</strong> "
        f"👁 <strong>{total_views}</strong> переглядів · ❤️ <strong>{total_reactions}</strong> реакцій</div><br>"
    )
    html_report = header + "<br>".join(lines) if lines else "Немає даних для звіту."
    write_result(html_report, {"views": total_views, "reactions": total_reactions})
    print("[report] Звіт переглядів та реакцій оновлено.", flush=True)


async def process_queue():
    queue = load_data(KEY_QUEUE, [])
    if not isinstance(queue, list) or not queue:
        return

    save_data(KEY_QUEUE, [])
    _, labels = load_accounts_runtime()

    for cmd in queue:
        if not isinstance(cmd, dict):
            continue
        action = cmd.get("action")
        owner_id = int(cmd.get("owner_user_id") or 0)
        acc_label = get_account_label(cmd.get("account"), labels)

        client = None
        try:
            client, active_key, active_label = await create_connected_client(cmd.get("account"))

            if action == "send_custom":
                await send_selected(
                    client,
                    owner_user_id=owner_id,
                    chat_refs=cmd.get("chats", []),
                    post_ids=cmd.get("posts", []),
                    acc_key=active_key,
                    acc_label=active_label,
                )
            elif action == "sync_chats":
                await sync_chats_from_tg(client, owner_user_id=owner_id, acc_label=active_label)
            elif action == "report":
                await collect_stats_report(client, owner_user_id=owner_id, acc_label=active_label)
        except Exception as e:
            print(f"[queue] Помилка виконання '{action}' ({acc_label}): {type(e).__name__}: {e}", flush=True)
            write_result(f"[{esc_html(acc_label)}] Помилка підключення акаунта: {esc_html(e)}")
        finally:
            if client is not None:
                await client.disconnect()


async def process_schedule(now=None):
    """Розклад за днями тижня / датою / щодня, час за Києвом (див. schedule_rules.py)."""
    jobs = load_data(KEY_SCHEDULE, [])
    if not isinstance(jobs, list) or not jobs:
        return

    _, labels = load_accounts_runtime()
    changed = False
    for job, key in schedule_rules.due_jobs([j for j in jobs if isinstance(j, dict)], now):
        schedule_rules.mark_done(job, key)
        changed = True
        owner_id = int(job.get("owner_user_id") or 0)
        acc_label = get_account_label(job.get("account"), labels)
        print(f"[schedule] Запуск ({acc_label}): {schedule_rules.describe(job)} ({key})", flush=True)

        client = None
        try:
            client, active_key, active_label = await create_connected_client(job.get("account"))
            await send_selected(
                client,
                owner_user_id=owner_id,
                chat_refs=job.get("chats", []),
                post_ids=job.get("posts", []),
                acc_key=active_key,
                acc_label=active_label,
            )
        except Exception as e:
            print(f"[schedule] Помилка відправки ({acc_label}): {type(e).__name__}: {e}", flush=True)
            write_result(f"[{esc_html(acc_label)}] Помилка розкладу: {esc_html(e)}")
        finally:
            if client is not None:
                await client.disconnect()

    if changed:
        save_data(KEY_SCHEDULE, jobs)


async def main():
    sessions, labels = load_accounts_runtime()
    if not API_ID_RAW or not API_HASH or not any(sessions.values()):
        raise RuntimeError(
            "Не задані TG_API_ID, TG_API_HASH або жодна активна сесія акаунта (авторизуйте акаунт у вебпанелі або задайте TG_SESSION_*)."
        )

    for key, sess in sessions.items():
        if not sess:
            continue
        acc_label = get_account_label(key, labels)
        c = TelegramClient(StringSession(sess), int(API_ID_RAW), API_HASH)
        try:
            await c.connect()
            if not await c.is_user_authorized():
                print(
                    f"[poster_userbot] Пропускаємо {acc_label} ({key}): сесія не авторизована.",
                    flush=True,
                )
                continue
            me = await c.get_me()
            print(
                f"[poster_userbot] Перевірено {acc_label} ({key}): "
                f"{getattr(me, 'first_name', '')} @{getattr(me, 'username', None)} (id {getattr(me, 'id', '?')})",
                flush=True,
            )
        except Exception as e:
            print(
                f"[poster_userbot] Помилка перевірки {acc_label} ({key}): {type(e).__name__}: {e}",
                flush=True,
            )
        finally:
            await c.disconnect()

    while True:
        try:
            await process_queue()
            await process_schedule()
        except Exception as e:
            print(f"[poster_userbot] Помилка в циклі: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())
