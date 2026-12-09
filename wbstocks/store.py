"""Результаты проходов в SQLite: для страницы статуса и проверки «файл усох» (D11)."""
import sqlite3
from pathlib import Path

KEEP_PROBLEMS_PASSES = 1500

SCHEMA = """
CREATE TABLE IF NOT EXISTS passes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    mode TEXT NOT NULL,          -- apply | dry_run
    status TEXT NOT NULL,        -- ok | dry_run | partial | alarm | skipped | need_confirm | error
    message TEXT NOT NULL,
    file_rows INTEGER,           -- валидных баркодов в файле (для D11)
    to_send INTEGER NOT NULL,    -- размеров к отправке
    sent INTEGER NOT NULL,       -- отправлено в пачках, которые WB принял
    updated INTEGER NOT NULL,    -- из них остаток действительно изменился
    zeroing INTEGER NOT NULL,    -- сколько обнулилось бы (было > 0, станет 0)
    problems INTEGER NOT NULL,
    missing_in_file INTEGER      -- D8: размеры WB без строки в файле (NULL — до карточек не дошли)
);
CREATE TABLE IF NOT EXISTS problems (
    pass_id INTEGER NOT NULL REFERENCES passes(id),
    line INTEGER,
    barcode TEXT,
    chrt_id INTEGER,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS problems_pass ON problems(pass_id);
CREATE TABLE IF NOT EXISTS marking (       -- D20: каждый код маркировки один раз
    code TEXT PRIMARY KEY,
    order_id INTEGER NOT NULL UNIQUE,
    warehouse_id INTEGER NOT NULL,
    barcode TEXT NOT NULL,
    state TEXT NOT NULL,         -- reserved | attached | failed
    note TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,  -- сколько раз отправляли код (PUT), не больше MAX_PUTS
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS supplies (       -- D20: поставка для маркированных заданий, одна на склад
    warehouse_id INTEGER PRIMARY KEY,
    supply_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS written (        -- D21: отпечаток последней подтверждённой записи склада
    warehouse_id INTEGER PRIMARY KEY,
    digest TEXT NOT NULL,
    written_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notify_state (   -- D18: о какой тревоге Telegram уже знает
    id INTEGER PRIMARY KEY CHECK (id = 1),
    alarm INTEGER NOT NULL
);
"""


def connect(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    # База от прошлых версий: колонок D8 и D20 (счётчик PUT кода) ещё нет.
    for table, column, ddl in (("passes", "missing_in_file", "missing_in_file INTEGER"),
                               ("marking", "attempts", "attempts INTEGER NOT NULL DEFAULT 0")):
        if column not in {row[1] for row in conn.execute("PRAGMA table_info({})".format(table))}:
            try:
                conn.execute("ALTER TABLE {} ADD COLUMN {}".format(table, ddl))
            except sqlite3.OperationalError as e:  # второй процесс успел добавить колонку первым
                if "duplicate column" not in str(e):
                    raise
    return conn


def save_pass(conn, r):
    with conn:
        cur = conn.execute(
            "INSERT INTO passes (started_at, finished_at, mode, status, message, file_rows, to_send, sent,"
            " updated, zeroing, problems, missing_in_file) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (r.started_at, r.finished_at, r.mode, r.status, r.message, r.file_rows, r.to_send, r.sent,
             r.updated, r.zeroing, len(r.problems), r.missing_in_file))
        conn.executemany(
            "INSERT INTO problems (pass_id, line, barcode, chrt_id, reason) VALUES (?,?,?,?,?)",
            [(cur.lastrowid, p.line, p.barcode, p.chrt_id, p.reason) for p in r.problems])
        # «Не прошло» храним только по последним проходам (около суток), сами проходы — все.
        conn.execute("DELETE FROM problems WHERE pass_id <= ?", (cur.lastrowid - KEEP_PROBLEMS_PASSES,))
    return cur.lastrowid


def last_file_rows(conn):
    """Число валидных строк в последнем проходе, где файл был разобран."""
    row = conn.execute("SELECT file_rows FROM passes WHERE file_rows IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    return row[0] if row else None


def last_pass(conn, limit=500):
    """Последний настоящий проход для страницы статуса: (проход dict, первые limit «не прошло», всего).

    skipped (файл дописывается) пропускаем: иначе он прячет тревогу и «не прошло» прошлого прохода.
    """
    cur = conn.execute("SELECT * FROM passes WHERE status != 'skipped' ORDER BY id DESC LIMIT 1")
    row = cur.fetchone()
    if row is None:
        return None
    p = dict(zip([c[0] for c in cur.description], row))
    problems = conn.execute(
        "SELECT line, barcode, chrt_id, reason FROM problems WHERE pass_id = ? ORDER BY rowid LIMIT ?",
        (p["id"], limit)).fetchall()
    return p, [tuple(x) for x in problems], p["problems"]


def notified_alarm(conn):
    """Последнее состояние, о котором успешно сообщили в Telegram (нет записи — тревоги не было)."""
    row = conn.execute("SELECT alarm FROM notify_state WHERE id = 1").fetchone()
    return bool(row and row[0])


def set_notified_alarm(conn, alarm):
    with conn:
        conn.execute("INSERT OR REPLACE INTO notify_state (id, alarm) VALUES (1, ?)", (int(alarm),))


# ---------- D20: коды маркировки и поставки ----------

def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def used_codes(conn):
    """Код → задание. Код из таблицы занят в любом состоянии, даже failed: второй раз не используем."""
    return dict(conn.execute("SELECT code, order_id FROM marking"))


def marking_orders(conn):
    return {row[0] for row in conn.execute("SELECT order_id FROM marking")}


def reserve_code(conn, code, order_id, warehouse_id, barcode):
    with conn:
        conn.execute("INSERT INTO marking (code, order_id, warehouse_id, barcode, state, updated_at)"
                     " VALUES (?,?,?,?, 'reserved', ?)", (code, order_id, warehouse_id, barcode, _now()))


def reserved(conn):
    return conn.execute("SELECT code, order_id, warehouse_id FROM marking WHERE state = 'reserved'"
                        " ORDER BY order_id").fetchall()


def set_code_state(conn, order_id, state, note=""):
    with conn:
        conn.execute("UPDATE marking SET state = ?, note = ?, updated_at = ? WHERE order_id = ?",
                     (state, note, _now(), order_id))


def failed_codes(conn):
    return conn.execute("SELECT code, order_id, note FROM marking WHERE state = 'failed' ORDER BY order_id").fetchall()


def supply_for(conn, warehouse_id):
    row = conn.execute("SELECT supply_id FROM supplies WHERE warehouse_id = ?", (warehouse_id,)).fetchone()
    return row[0] if row else None


def save_supply(conn, warehouse_id, supply_id):
    with conn:
        conn.execute("INSERT INTO supplies (warehouse_id, supply_id, created_at) VALUES (?,?,?)",
                     (warehouse_id, supply_id, _now()))


def bump_attempts(conn, order_id):
    with conn:
        conn.execute("UPDATE marking SET attempts = attempts + 1, updated_at = ? WHERE order_id = ?", (_now(), order_id))
    return conn.execute("SELECT attempts FROM marking WHERE order_id = ?", (order_id,)).fetchone()[0]


def release(conn, order_ids):
    """Код в WB не ушёл: снова свободен, задание снова новое для сервиса."""
    with conn:
        conn.executemany("DELETE FROM marking WHERE order_id = ? AND state = 'reserved'", [(i,) for i in order_ids])


def forget_supply(conn, warehouse_id):
    with conn:
        conn.execute("DELETE FROM supplies WHERE warehouse_id = ?", (warehouse_id,))


def written_digest(conn, warehouse_id):
    row = conn.execute("SELECT digest FROM written WHERE warehouse_id = ?", (warehouse_id,)).fetchone()
    return row[0] if row else None


def save_written(conn, warehouse_id, digest):
    with conn:
        conn.execute("INSERT OR REPLACE INTO written (warehouse_id, digest, written_at) VALUES (?,?,?)",
                     (warehouse_id, digest, _now()))
