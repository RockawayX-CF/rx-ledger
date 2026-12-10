#!/usr/bin/env python3
"""RockawayX liquid book ledger: serves the page and stores its documents in SQLite or Postgres.

Loads a local .env if present. Binds to RX_HOST (meant to be the VPN address, e.g. the Tailscale IP),
so nothing is reachable from the public internet. No login: the VPN is the access control.
Storage is SQLite in RX_DATA_DIR unless RX_DATABASE_URL points at a Postgres database.

API (all JSON):
  GET    /api/data                  every document, {collection: {id: data}}
  PUT    /api/doc/<coll>/<id>       replace a document
  PATCH  /api/doc/<coll>/<id>       merge top-level fields into a document
  DELETE /api/doc/<coll>/<id>       delete a document
  GET    /api/events                server-sent events, one per change: {"coll", "id", "data" | null}
  POST   /api/snapshot              save a snapshot now, body {"label": "..."} optional
  GET    /api/snapshots             stored snapshots, newest first (no data, just id/time/label/count)
  GET    /api/data?at=<ISO time>    every document as it was at that moment (Postgres change history)
  GET    /api/history               {"start": ISO time history begins | null}: how far back ?at= can go
"""
import json, os, queue, re, sqlite3, sys, threading, time
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from logger_utils import (
    SigtermReceived, emit_logging_initialization_failure, install_sigterm_handler,
    logger as log, resolve_script_owner, restore_sigterm_handler, setup_logger,
    shutdown_logger,
)

APP_DIR = Path(__file__).resolve().parent
REPOSITORY = SERVICE_NAME = "rx-ledger"
RUNTIME = "server"

COLLECTIONS = {"positions", "loans", "settings", "plans"}
ID_RE = re.compile(r"^[A-Za-z0-9_\-.~:@+]{1,200}$")
MAX_BODY = 256 * 1024

_db_lock = threading.Lock()
_store = None


def configure():
    global HOST, PORT, DATA_DIR, EXTRA_HOSTS, DATABASE_URL

    HOST = os.environ.get("RX_HOST", "127.0.0.1")
    PORT = int(os.environ.get("RX_PORT", "8787"))
    DATA_DIR = Path(os.environ.get("RX_DATA_DIR", "./data"))
    # e.g. postgresql://rx_ledger@10.137.203.1:5432/rx_ledger ; empty means SQLite in DATA_DIR
    DATABASE_URL = os.environ.get("RX_DATABASE_URL", "").strip()
    if DATABASE_URL and not DATABASE_URL.startswith(("postgresql://", "postgres://")):
        raise ValueError("RX_DATABASE_URL must start with postgresql://")
    # How often the automatic snapshot is taken: day (default) or week.
    global SNAPSHOT_EVERY, PERIOD_FMT, MANUAL_FMT
    SNAPSHOT_EVERY = os.environ.get("RX_SNAPSHOT_EVERY", "day").strip().lower() or "day"
    if SNAPSHOT_EVERY not in ("day", "week"):
        raise ValueError("RX_SNAPSHOT_EVERY must be day or week")
    # Snapshot ids: daily "2026-11-25", weekly "2026-W48"; on-demand ones add the time, e.g. "2026-11-25.143005".
    PERIOD_FMT = "%Y-%m-%d" if SNAPSHOT_EVERY == "day" else "%G-W%V"
    MANUAL_FMT = PERIOD_FMT + (".%H%M%S" if SNAPSHOT_EVERY == "day" else ".%Y%m%d-%H%M%S")
    # Extra hostnames the page may be opened under (e.g. the Tailscale MagicDNS name), comma-separated.
    EXTRA_HOSTS = {h.strip().lower() for h in os.environ.get("RX_ALLOWED_HOSTS", "").split(",") if h.strip()}


class SqliteStore:
    """Default: one SQLite file in RX_DATA_DIR."""
    kind = "sqlite"

    def __init__(self, path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("CREATE TABLE IF NOT EXISTS docs (coll TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY (coll, id))")
        self.conn.commit()

    def count(self):
        return self.conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0]

    def rows(self):
        return [(c, i, json.loads(d)) for c, i, d in self.conn.execute("SELECT coll, id, data FROM docs")]

    def get(self, coll, doc_id):
        row = self.conn.execute("SELECT data FROM docs WHERE coll=? AND id=?", (coll, doc_id)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, coll, doc_id, body):
        self.conn.execute("INSERT OR REPLACE INTO docs VALUES (?,?,?,?)", (coll, doc_id, json.dumps(body), time.time()))
        self.conn.commit()

    def delete(self, coll, doc_id):
        self.conn.execute("DELETE FROM docs WHERE coll=? AND id=?", (coll, doc_id))
        self.conn.commit()

    def has_backup(self, bdir, stem):
        return (bdir / (stem + ".db")).exists()

    def backup(self, bdir, stem, label=None):
        target = bdir / (stem + ".db")
        dst = sqlite3.connect(target)
        self.conn.backup(dst)
        dst.close()
        if label:
            (bdir / (stem + ".label")).write_text(label)
        return target.name

    def history_start(self):
        return None                       # change history is kept only on Postgres

    def rows_at(self, ts):
        raise NotImplementedError

    def list_snapshots(self, bdir, limit):
        out = []
        for f in sorted(bdir.glob("ledger-*.db"), key=lambda f: f.stat().st_mtime, reverse=True)[:limit]:
            lab = f.with_suffix(".label")
            out.append({"id": f.stem[len("ledger-"):], "taken_at": datetime.fromtimestamp(f.stat().st_mtime).astimezone().isoformat(),
                        "label": lab.read_text() if lab.exists() else None, "doc_count": None})
        return out


# Change history (Postgres only): a trigger appends every insert, update and delete on docs to docs_history,
# so the ledger can be rebuilt as it was at any moment with ledger_at(timestamp). Rows are never changed or
# deleted. The first start adds one 'baseline' row per existing document, so history starts complete.
HISTORY_SQL = """
CREATE TABLE IF NOT EXISTS docs_history (
    change_id  bigserial PRIMARY KEY,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    op         text NOT NULL,                 -- baseline | insert | update | delete
    coll       text NOT NULL,
    id         text NOT NULL,
    data       jsonb,                         -- the document after the change; NULL for delete
    source     text DEFAULT current_setting('application_name', true)  -- rx-ledger = the page, rx-ledger-load = a load/restore
);
CREATE INDEX IF NOT EXISTS docs_history_doc ON docs_history (coll, id, change_id);
CREATE INDEX IF NOT EXISTS docs_history_time ON docs_history (changed_at);

CREATE OR REPLACE FUNCTION docs_log_change() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF TG_OP = 'DELETE' THEN
        INSERT INTO docs_history (op, coll, id, data) VALUES ('delete', OLD.coll, OLD.id, NULL);
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.data = OLD.data THEN
        RETURN NEW;                           -- saved without any change: nothing to record
    END IF;
    INSERT INTO docs_history (op, coll, id, data) VALUES (lower(TG_OP), NEW.coll, NEW.id, NEW.data);
    RETURN NEW;
END
$fn$;

CREATE OR REPLACE TRIGGER docs_history_log AFTER INSERT OR UPDATE OR DELETE ON docs
    FOR EACH ROW EXECUTE FUNCTION docs_log_change();

INSERT INTO docs_history (op, coll, id, data)
    SELECT 'baseline', coll, id, data FROM docs WHERE NOT EXISTS (SELECT 1 FROM docs_history);

-- Every document as it was at ts:  SELECT * FROM ledger_at('2026-11-30 18:00+01');
CREATE OR REPLACE FUNCTION ledger_at(ts timestamptz) RETURNS TABLE (coll text, id text, data jsonb)
LANGUAGE sql STABLE AS $fn$
    SELECT h.coll, h.id, h.data FROM (
        SELECT DISTINCT ON (dh.coll, dh.id) dh.coll, dh.id, dh.data, dh.op
        FROM docs_history dh WHERE dh.changed_at <= ts
        ORDER BY dh.coll, dh.id, dh.change_id DESC
    ) h WHERE h.op <> 'delete';
$fn$;
"""


class PostgresStore:
    """Used when RX_DATABASE_URL is set. The password comes from ~/.pgpass or PGPASSWORD, not the URL."""
    kind = "postgres"

    def __init__(self, url):
        import psycopg  # only needed for Postgres deployments
        self.pg, self.url, self.conn = psycopg, url, None
        self._run(lambda c: c.execute(
            "CREATE TABLE IF NOT EXISTS docs (coll text NOT NULL, id text NOT NULL, data jsonb NOT NULL, "
            "updated timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (coll, id))"))
        # One row per day (or ISO week, see RX_SNAPSHOT_EVERY), never deleted: the whole ledger as {collection: {id: data}}.
        # The column is still called "week" so existing tables and tools keep working; it holds the snapshot id.
        self._run(lambda c: c.execute(
            "CREATE TABLE IF NOT EXISTS snapshots (week text PRIMARY KEY, taken_at timestamptz NOT NULL DEFAULT now(), "
            "doc_count integer NOT NULL, data jsonb NOT NULL)"))
        # On-demand snapshots share the table: id "<period>.<time>" plus an optional label.
        self._run(lambda c: c.execute("ALTER TABLE snapshots ADD COLUMN IF NOT EXISTS label text"))
        self._run(lambda c: c.execute(HISTORY_SQL))


    def _run(self, fn):
        # One connection, used under _db_lock. Reconnect once if the database restarted or the link dropped;
        # every statement here is safe to repeat.
        for attempt in (1, 2):
            try:
                if self.conn is None or self.conn.closed:
                    self.conn = self.pg.connect(self.url, autocommit=True, connect_timeout=10, application_name="rx-ledger")
                return fn(self.conn)
            except self.pg.OperationalError:
                if self.conn is not None:
                    try:
                        self.conn.close()
                    except Exception:
                        pass
                self.conn = None
                if attempt == 2:
                    raise
                log.bind(event="database_reconnect").warning("Lost the Postgres connection, reconnecting")

    def count(self):
        return self._run(lambda c: c.execute("SELECT COUNT(*) FROM docs").fetchone()[0])

    def rows(self):
        return self._run(lambda c: c.execute("SELECT coll, id, data FROM docs").fetchall())

    def get(self, coll, doc_id):
        row = self._run(lambda c: c.execute("SELECT data FROM docs WHERE coll=%s AND id=%s", (coll, doc_id)).fetchone())
        return row[0] if row else None

    def put(self, coll, doc_id, body):
        self._run(lambda c: c.execute(
            "INSERT INTO docs (coll, id, data, updated) VALUES (%s, %s, %s::jsonb, now()) "
            "ON CONFLICT (coll, id) DO UPDATE SET data = EXCLUDED.data, updated = now()",
            (coll, doc_id, json.dumps(body))))

    def delete(self, coll, doc_id):
        self._run(lambda c: c.execute("DELETE FROM docs WHERE coll=%s AND id=%s", (coll, doc_id)))

    def has_backup(self, bdir, stem):
        week = stem[len("ledger-"):]
        return self._run(lambda c: c.execute("SELECT 1 FROM snapshots WHERE week = %s", (week,)).fetchone()) is not None

    def backup(self, bdir, stem, label=None):
        # The day's/week's snapshot (or an on-demand one) goes into the snapshots table, plus a JSON file on this server as a second copy
        # on another machine. tools/load-postgres.py restores from either.
        week = stem[len("ledger-"):]
        rows = self.rows()
        out = {}
        for coll, doc_id, data in rows:
            out.setdefault(coll, {})[doc_id] = data
        body = json.dumps(out, sort_keys=True)
        self._run(lambda c: c.execute(
            "INSERT INTO snapshots (week, doc_count, data, label) VALUES (%s, %s, %s::jsonb, %s) ON CONFLICT (week) DO NOTHING",
            (week, len(rows), body, label)))
        target = bdir / (stem + ".json")
        tmp = target.with_suffix(".tmp")
        tmp.write_text(body)
        tmp.replace(target)
        return "snapshots/" + week

    def history_start(self):
        return self._run(lambda c: c.execute("SELECT min(changed_at) FROM docs_history").fetchone()[0])

    def rows_at(self, ts):
        return self._run(lambda c: c.execute("SELECT coll, id, data FROM ledger_at(%s)", (ts,)).fetchall())

    def list_snapshots(self, bdir, limit):
        rows = self._run(lambda c: c.execute(
            "SELECT week, taken_at, doc_count, label FROM snapshots ORDER BY taken_at DESC LIMIT %s", (limit,)).fetchall())
        return [{"id": w, "taken_at": t.isoformat(), "doc_count": n, "label": lab} for w, t, n, lab in rows]


def open_database():
    global _store

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if DATABASE_URL:
        _store = PostgresStore(DATABASE_URL)
    else:
        _store = SqliteStore(DATA_DIR / "ledger.db")
    log.bind(event="database_opened", backend=_store.kind, document_count=_store.count()).info(
        "Ledger storage: {}", _store.kind)


def import_seed():
    """First start only: load seed.json if the database is empty."""
    seed = APP_DIR / "seed.json"
    with _db_lock:
        if _store.count() or not seed.exists():
            return
        data = json.loads(seed.read_text())
        for coll, docs in data.items():
            if coll in COLLECTIONS:
                for doc_id, body in docs.items():
                    _store.put(coll, doc_id, body)
        count = sum(len(docs) for coll, docs in data.items() if coll in COLLECTIONS)
        log.bind(event="seed_imported", document_count=count).info("Imported seed.json: {} documents", count)


def all_docs():
    out = {c: {} for c in COLLECTIONS}
    with _db_lock:
        for coll, doc_id, data in _store.rows():
            out.setdefault(coll, {})[doc_id] = data
    return out


def write_doc(coll, doc_id, body, merge=False):
    with _db_lock:
        if merge:
            current = _store.get(coll, doc_id)
            if current is None:
                return None
            body = {**current, **body}
        _store.put(coll, doc_id, body)
    broadcast({"coll": coll, "id": doc_id, "data": body})
    return body


def delete_doc(coll, doc_id):
    with _db_lock:
        _store.delete(coll, doc_id)
    broadcast({"coll": coll, "id": doc_id, "data": None})


# ---- live updates ----
_subscribers = set()
_sub_lock = threading.Lock()


def broadcast(event):
    msg = json.dumps(event)
    with _sub_lock:
        for q in list(_subscribers):
            q.put(msg)


# ---- automatic snapshots: daily by default (RX_SNAPSHOT_EVERY=week for weekly), server local time ----
# Taken in the first hour the server runs each day; every copy is kept.
# SQLite: a copy of ledger.db in RX_DATA_DIR/backups. Postgres: a row in the snapshots table plus a JSON file there.
# A failed attempt (e.g. Postgres briefly down) is logged and retried at the next hourly check.
def backup_loop():
    bdir = DATA_DIR / "backups"
    bdir.mkdir(exist_ok=True)
    while True:
        try:
            stem = "ledger-" + time.strftime(PERIOD_FMT)
            with _db_lock:
                done = _store.has_backup(bdir, stem)
                target = None if done else _store.backup(bdir, stem)
            if target:
                log.bind(event="backup_completed", backup_file=target).info("Scheduled ledger snapshot completed ({})", SNAPSHOT_EVERY)
            else:
                log.bind(event="process_heartbeat").info("Ledger backup worker is running")
        except Exception:
            log.bind(event="backup_failed").exception("Scheduled ledger snapshot failed; retrying in an hour")
        time.sleep(3600)


# ---- on-demand snapshots (button in the page, or POST /api/snapshot) ----
# Same storage as the scheduled snapshot, never replaces it: id "<period>.<time>" (server local time).
_last_manual = 0.0


def snapshot_now(label=None):
    global _last_manual
    bdir = DATA_DIR / "backups"
    bdir.mkdir(exist_ok=True)
    with _db_lock:
        if time.time() - _last_manual < 5:
            return None                       # double click: one snapshot is enough
        sid = time.strftime(MANUAL_FMT)
        target = _store.backup(bdir, "ledger-" + sid, label)
        _last_manual = time.time()
    log.bind(event="snapshot_completed", backup_file=target, label=label or "").info("On-demand ledger snapshot saved")
    return {"id": sid, "target": target, "label": label}


def list_snapshots(limit=50):
    with _db_lock:
        return _store.list_snapshots(DATA_DIR / "backups", limit)


class Handler(BaseHTTPRequestHandler):
    server_version = "rx-ledger"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # Keep routine HTTP requests quiet.
        pass

    # Requests must name this server; blocks DNS-rebinding pages from reaching the API.
    def host_ok(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in {HOST.lower(), "localhost", "127.0.0.1"} | EXTRA_HOSTS

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def route(self):
        m = re.fullmatch(r"/api/doc/([^/]+)/([^/]+)", self.path.split("?")[0])
        if not m or m.group(1) not in COLLECTIONS or not ID_RE.match(m.group(2)):
            return None
        return m.group(1), m.group(2)

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return None
        try:
            body = json.loads(self.rfile.read(length) or b"null")
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def do_GET(self):
        if not self.host_ok():
            return self.send_json(403, {"error": "unknown host"})
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            page = (APP_DIR / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            return self.wfile.write(page)
        if path == "/api/data":
            query = parse_qs(urlsplit(self.path).query)
            if "at" in query:
                return self.send_data_at(query["at"][0])
            return self.send_json(200, all_docs())
        if path == "/api/history":
            with _db_lock:
                start = _store.history_start()
            return self.send_json(200, {"start": start.isoformat() if start else None})
        if path == "/api/events":
            return self.stream()
        if path == "/api/snapshots":
            return self.send_json(200, list_snapshots())
        self.send_json(404, {"error": "not found"})

    def send_data_at(self, text):
        # "View as of" in the page: the whole ledger as it was at one moment, rebuilt from docs_history.
        try:
            ts = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        except ValueError:
            return self.send_json(400, {"error": "at must be an ISO time, e.g. 2026-11-30T17:00:00Z"})
        if ts.tzinfo is None:
            return self.send_json(400, {"error": "at needs a time zone, e.g. 2026-11-30T17:00:00Z"})
        with _db_lock:
            start = _store.history_start()
            if start is None:
                return self.send_json(501, {"error": "No change history: it is kept only when the ledger runs on Postgres"})
            if ts < start:
                return self.send_json(404, {"error": "History starts at " + start.isoformat(), "start": start.isoformat()})
            rows = _store.rows_at(ts)
        out = {c: {} for c in COLLECTIONS}
        for coll, doc_id, data in rows:
            out.setdefault(coll, {})[doc_id] = data
        return self.send_json(200, out)

    def stream(self):
        q = queue.Queue()
        with _sub_lock:
            _subscribers.add(q)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=20)
                    self.wfile.write(f"data: {msg}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with _sub_lock:
                _subscribers.discard(q)
            self.close_connection = True

    def write(self, merge):
        if not self.host_ok():
            return self.send_json(403, {"error": "unknown host"})
        target = self.route()
        if not target:
            return self.send_json(400, {"error": "bad collection or id"})
        body = self.read_body()
        if body is None:
            return self.send_json(400, {"error": "body must be a JSON object under 256 KiB"})
        result = write_doc(*target, body, merge=merge)
        if result is None:
            return self.send_json(404, {"error": "document does not exist"})
        self.send_json(200, {"ok": True})

    def do_PUT(self):
        self.write(merge=False)

    def do_PATCH(self):
        self.write(merge=True)

    def do_POST(self):
        if not self.host_ok():
            return self.send_json(403, {"error": "unknown host"})
        if self.path.split("?")[0] != "/api/snapshot":
            return self.send_json(404, {"error": "not found"})
        # JSON only: a cross-site form can't send it without a CORS preflight, which this server never grants.
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.send_json(415, {"error": "send Content-Type: application/json"})
        length = int(self.headers.get("Content-Length") or 0)
        body = self.read_body() if length else {}
        if body is None:
            return self.send_json(400, {"error": "body must be a JSON object"})
        label = str(body.get("label") or "").strip()[:200] or None
        try:
            result = snapshot_now(label)
        except Exception:
            log.bind(event="snapshot_failed").exception("On-demand ledger snapshot failed")
            return self.send_json(500, {"error": "snapshot failed, see the server log"})
        if result is None:
            return self.send_json(429, {"error": "a snapshot was just taken"})
        self.send_json(200, {"ok": True, **result})

    def do_DELETE(self):
        if not self.host_ok():
            return self.send_json(403, {"error": "unknown host"})
        target = self.route()
        if not target:
            return self.send_json(400, {"error": "bad collection or id"})
        delete_doc(*target)
        self.send_json(200, {"ok": True})


class LedgerServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        log.bind(event="request_failed", error_type=type(error).__name__).error("Ledger request failed")


def main() -> int:
    env_file = APP_DIR / ".env"
    if env_file.is_file():
        from dotenv import load_dotenv

        load_dotenv(env_file)

    level = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    try:
        owner = resolve_script_owner()
        log.level(level)
    except ValueError as error:
        emit_logging_initialization_failure(
            repository=REPOSITORY, service_name=SERVICE_NAME, runtime=RUNTIME,
            log_level=level, error=error,
        )
        return 2
    try:
        setup_logger(RUNTIME, level, repository=REPOSITORY, service_name=SERVICE_NAME, script_owner=owner)
    except Exception:
        return 2

    previous = install_sigterm_handler()
    try:
        log.bind(event="process_started").info("RX Ledger started")
        try:
            configure()
        except ValueError as error:
            log.bind(event="configuration_invalid", error_type=type(error).__name__).error(
                "Invalid ledger configuration"
            )
            return 2
        open_database()
        log.bind(event="snapshot_schedule", every=SNAPSHOT_EVERY).info("Automatic snapshots: every {}", SNAPSHOT_EVERY)
        import_seed()
        threading.Thread(target=backup_loop, daemon=True).start()
        with LedgerServer((HOST, PORT), Handler) as httpd:
            log.bind(event="server_listening", bind_port=httpd.server_port).info(
                "rx-ledger listening on http://{}:{}", HOST, httpd.server_port
            )
            httpd.serve_forever()
    except SigtermReceived:
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        log.bind(event="process_crashed").exception("RX Ledger failed")
        return 1
    finally:
        log.bind(event="process_stopping").info("RX Ledger stopping")
        shutdown_logger()
        restore_sigterm_handler(previous)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
