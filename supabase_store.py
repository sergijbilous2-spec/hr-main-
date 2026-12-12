import json
import os
import tempfile
from datetime import datetime
from urllib.parse import urlparse

import httpx
import psycopg2
from psycopg2.extras import Json
from supabase import create_client


SUPABASE_DB_URL = os.getenv("SUPABASE_DB_URL", "").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = (
    os.getenv("SUPABASE_SERVICE_KEY")
    or os.getenv("SUPABASE_KEY")
    or ""
).strip()
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "hr-images").strip() or "hr-images"

_TABLE_READY = False
_SB_CLIENT = None


def supabase_db_enabled() -> bool:
    return bool(SUPABASE_DB_URL)


def supabase_storage_enabled() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY)


def _get_sb():
    global _SB_CLIENT
    if _SB_CLIENT is None and supabase_storage_enabled():
        _SB_CLIENT = create_client(SUPABASE_URL, SUPABASE_KEY)
    return _SB_CLIENT


def _connect_pg():
    return psycopg2.connect(SUPABASE_DB_URL, sslmode="require")


def _ensure_table(conn):
    global _TABLE_READY
    if _TABLE_READY:
        return
    with conn.cursor() as cur:
        cur.execute(
            """
            create table if not exists public.app_store (
                key text primary key,
                value jsonb not null default '{}'::jsonb,
                updated_at timestamptz not null default now()
            );
            """
        )
    conn.commit()
    _TABLE_READY = True


def _local_fallback_load(path: str, default):
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(default, f, ensure_ascii=False, indent=2)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _local_fallback_save(path: str, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_store(key: str, default, fallback_path: str | None = None):
    if not supabase_db_enabled():
        return _local_fallback_load(fallback_path or f"{key}.json", default)
    try:
        with _connect_pg() as conn:
            _ensure_table(conn)
            with conn.cursor() as cur:
                cur.execute("select value from public.app_store where key = %s", (key,))
                row = cur.fetchone()
                if row is None:
                    save_store(key, default, fallback_path=None)
                    return default
                return row[0]
    except Exception as e:
        print(f"[supabase_store] Помилка читання '{key}': {type(e).__name__}: {e}", flush=True)
        return _local_fallback_load(fallback_path or f"{key}.json", default) if fallback_path else default


def save_store(key: str, data, fallback_path: str | None = None):
    if fallback_path:
        try:
            _local_fallback_save(fallback_path, data)
        except Exception:
            pass
    if not supabase_db_enabled():
        if not fallback_path:
            _local_fallback_save(f"{key}.json", data)
        return
    try:
        with _connect_pg() as conn:
            _ensure_table(conn)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    insert into public.app_store (key, value, updated_at)
                    values (%s, %s, now())
                    on conflict (key) do update
                    set value = excluded.value, updated_at = now()
                    """,
                    (key, Json(data)),
                )
            conn.commit()
    except Exception as e:
        print(f"[supabase_store] Помилка запису '{key}': {type(e).__name__}: {e}", flush=True)


def upload_post_image(user_id: int, fname: str, content: bytes, content_type: str | None = None) -> str:
    """Завантажує картинку в Supabase Storage і повертає публічний URL.
    Якщо Storage не налаштований — зберігає локально."""
    if supabase_storage_enabled():
        sb = _get_sb()
        storage_path = f"user_{user_id}/{fname}"
        file_opts = {"upsert": "true"}
        if content_type:
            file_opts["content-type"] = content_type
        sb.storage.from_(SUPABASE_BUCKET).upload(
            path=storage_path,
            file=content,
            file_options=file_opts,
        )
        pub = sb.storage.from_(SUPABASE_BUCKET).get_public_url(storage_path)
        if isinstance(pub, dict):
            return pub.get("publicUrl") or pub.get("public_url") or str(pub)
        return str(pub)

    local_dir = f"images_{user_id}"
    os.makedirs(local_dir, exist_ok=True)
    rel_path = os.path.join(local_dir, fname).replace("\\", "/")
    with open(rel_path, "wb") as f:
        f.write(content)
    return rel_path


def download_image_to_temp(image_ref: str) -> str | None:
    """Якщо image_ref — URL, завантажує у тимчасовий файл і повертає шлях до нього.
    Якщо локальний файл існує — повертає його шлях."""
    if not image_ref:
        return None
    if os.path.exists(image_ref):
        return image_ref
    if image_ref.startswith("http://") or image_ref.startswith("https://"):
        parsed = urlparse(image_ref)
        ext = os.path.splitext(parsed.path)[1] or ".jpg"
        fd, tmp_path = tempfile.mkstemp(prefix="tg_post_", suffix=ext)
        os.close(fd)
        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.get(image_ref)
                resp.raise_for_status()
                with open(tmp_path, "wb") as f:
                    f.write(resp.content)
            return tmp_path
        except Exception as e:
            print(f"[supabase_store] Не вдалося завантажити картинку '{image_ref}': {e}", flush=True)
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            return None
    return None


def now_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")