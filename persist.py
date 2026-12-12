"""
Збереження JSON-файлів і картинок між перезапусками Render (Free).

Як працює:
  1. На старті відновлює файли з бази Postgres (Supabase) на диск.
  2. Кожні PERSIST_INTERVAL секунд (за замовчуванням 20) завантажує в базу змінені файли
     і видаляє з бази ті, що зникли з диска.
  3. При зупинці сервісу (SIGTERM / вихід) робить останню синхронізацію.

Підключення: в start.py на самому початку
    import persist
    persist.start()

Змінні середовища:
  DATABASE_URL       обов'язково (Supabase -> Connect -> Session pooler)
  PERSIST_INTERVAL   інтервал синхронізації, сек (за замовчуванням 20)
  PERSIST_PATTERNS   додаткові шаблони через кому, напр. "settings.json,uploads/*"
"""
import atexit
import glob
import hashlib
import logging
import os
import signal
import threading
import time

log = logging.getLogger("persist")
if not log.handlers:
    logging.basicConfig(level=logging.INFO, format="[persist] %(message)s")

BASE_PATTERNS = [
    "chats.json",
    "chat_labels.json",
    "schedule_jobs.json",
    "schedule_settings.json",
    "send_history.json",
    "bot_result.json",
    "catalog.json",
    "catalog_*.json",
    "images_*/*",
]


def _patterns():
    extra = [p.strip() for p in os.getenv("PERSIST_PATTERNS", "").split(",") if p.strip()]
    return BASE_PATTERNS + extra


class PgStore:
    """Сховище в Postgres: таблиця app_files(path, data, sha)."""

    def __init__(self, url: str):
        import psycopg2  # psycopg2-binary у requirements.txt
        self._pg = psycopg2
        self._url = url
        with self._conn() as c, c.cursor() as cur:
            cur.execute(
                "create table if not exists app_files ("
                " path text primary key,"
                " data bytea not null,"
                " sha text not null,"
                " updated_at timestamptz not null default now())"
            )

    def _conn(self):
        return self._pg.connect(self._url, connect_timeout=10, sslmode="require")

    def load_all(self) -> dict:
        with self._conn() as c, c.cursor() as cur:
            cur.execute("select path, data, sha from app_files")
            return {p: (bytes(d), s) for p, d, s in cur.fetchall()}

    def put(self, path: str, data: bytes, sha: str):
        with self._conn() as c, c.cursor() as cur:
            cur.execute(
                "insert into app_files(path, data, sha) values (%s, %s, %s) "
                "on conflict (path) do update set data=excluded.data, sha=excluded.sha, updated_at=now()",
                (path, self._pg.Binary(data), sha),
            )

    def delete(self, path: str):
        with self._conn() as c, c.cursor() as cur:
            cur.execute("delete from app_files where path=%s", (path,))


class Persist:
    def __init__(self, store, root=".", interval=20):
        self.store = store
        self.root = root
        self.interval = interval
        self.known = {}  # path -> sha (те, що вже лежить у БД)
        self.ready = False
        self._lock = threading.Lock()
        self._stop = threading.Event()

    # ---------- допоміжне ----------
    def _abs(self, rel):
        return os.path.join(self.root, rel)

    def _scan(self) -> dict:
        found = {}
        for pat in _patterns():
            for p in glob.glob(self._abs(pat)):
                if os.path.isfile(p):
                    found[os.path.relpath(p, self.root).replace("\\", "/")] = p
        return found

    # ---------- відновлення ----------
    def restore(self):
        rows = self.store.load_all()
        for rel, (data, sha) in rows.items():
            full = self._abs(rel)
            os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
            tmp = full + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, full)
            self.known[rel] = sha
        self.ready = True
        log.info("відновлено файлів з БД: %d", len(rows))

    # ---------- синхронізація ----------
    def sync(self):
        if not self.ready:
            return  # не перезаписуємо БД, поки відновлення не вдалося
        with self._lock:
            now = time.time()
            local = self._scan()
            uploaded = deleted = 0
            for rel, full in local.items():
                try:
                    if now - os.path.getmtime(full) < 1.0:
                        continue  # файл ще пишеться
                    with open(full, "rb") as f:
                        data = f.read()
                except OSError:
                    continue
                sha = hashlib.sha256(data).hexdigest()
                if self.known.get(rel) != sha:
                    self.store.put(rel, data, sha)
                    self.known[rel] = sha
                    uploaded += 1
            for rel in [r for r in self.known if r not in local]:
                self.store.delete(rel)
                del self.known[rel]
                deleted += 1
            if uploaded or deleted:
                log.info("синхронізація: збережено %d, видалено %d", uploaded, deleted)

    def _loop(self):
        while not self._stop.wait(self.interval):
            try:
                self.sync()
            except Exception as e:  # БД тимчасово недоступна: повторимо наступного разу
                log.warning("помилка синхронізації: %s: %s", type(e).__name__, e)

    def start_background(self):
        threading.Thread(target=self._loop, name="persist-sync", daemon=True).start()

    def flush(self):
        try:
            self.sync()
        except Exception as e:
            log.warning("flush: %s: %s", type(e).__name__, e)


_instance = None


def start():
    """Викликати один раз на самому початку start.py, до запуску бота й вебпанелі."""
    global _instance
    url = os.getenv("DATABASE_URL")
    if not url:
        log.warning("DATABASE_URL не задано, дані НЕ зберігатимуться між перезапусками")
        return None
    try:
        store = PgStore(url)
        p = Persist(store, interval=int(os.getenv("PERSIST_INTERVAL", "20")))
        p.restore()
    except Exception as e:
        # без відновлення синхронізацію не вмикаємо, щоб не затерти БД файлами з GitHub
        log.error("не вдалося підключитися до БД: %s: %s. Збереження вимкнено.", type(e).__name__, e)
        return None
    p.start_background()
    atexit.register(p.flush)
    try:
        prev = signal.getsignal(signal.SIGTERM)

        def _on_term(signum, frame):
            p.flush()
            if callable(prev):
                prev(signum, frame)
            else:
                raise SystemExit(0)

        signal.signal(signal.SIGTERM, _on_term)
    except ValueError:
        pass  # не головний потік
    _instance = p
    return p