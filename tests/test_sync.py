"""Проход синхронизации с подменённым клиентом WB. Реальный WB не вызывается."""
import os
import sqlite3

import pytest

from wbstocks import store
from wbstocks.config import load_settings
from wbstocks.sync import PassReport, run_pass
from wbstocks.wb import BatchResult, WBError

NOW = 1_800_000_000.0


class FakeClient:
    def __init__(self, mapping, current, warehouses=(529547,), fail_batches=()):
        self.mapping, self.current = mapping, current
        self.whs = [{"id": w} for w in warehouses]
        self.fail_batches = fail_batches
        self.updates = []

    def warehouses(self):
        return self.whs

    def barcode_map(self):
        if isinstance(self.mapping, Exception):
            raise self.mapping
        return self.mapping

    def read_stocks(self, wh, ids):
        return {i: self.current[i] for i in ids if i in self.current}

    def update_stocks(self, wh, items):
        self.updates.append(list(items))
        ids = [i.chrt_id for i in items]
        if self.fail_batches:
            return [BatchResult(ids, False, 409, {"code": "x"})]
        return [BatchResult(ids, True, 204, "")]


@pytest.fixture
def env(base_env, tmp_path):
    (tmp_path / "exchange").mkdir()
    s = load_settings(environ=base_env)
    conn = store.connect(s.db_path)

    def write(text, age=60):
        p = s.stocks_path
        p.write_text(text, encoding="utf-8")
        os.utime(p, (NOW - age, NOW - age))
    return s, conn, write


FILE = "баркод;остаток\n" + "".join("20000000{:05d};{}\n".format(i, 5) for i in range(10)) + "20000000099;н/д\n"
MAPPING = {"20000000{:05d}".format(i): 100 + i for i in range(10)}


def run(env, client, **kw):
    s, conn, _ = env
    return run_pass(s, client, conn, now=NOW, **kw)


def test_dry_run_sends_nothing_and_saves_report(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {100: 5, 101: 3})
    r = run(env, c)
    assert r.status == "dry_run" and c.updates == []
    assert (r.to_send, r.sent, r.file_rows) == (10, 0, 10)
    assert "изменилось бы 9" in r.message
    row = env[1].execute("SELECT mode, status, to_send, problems FROM passes").fetchone()
    assert row == ("dry_run", "dry_run", 10, 1)
    assert env[1].execute("SELECT line, reason FROM problems").fetchone()[0] == 12


def test_apply_sends_and_counts(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {100: 5, 101: 3})
    r = run(env, c, apply=True)
    assert r.status == "ok"
    assert sorted((i.chrt_id, i.amount) for i in c.updates[0]) == [(100 + i, 5) for i in range(10)]
    assert (r.sent, r.updated) == (10, 9)  # у 100 остаток уже 5


def test_failed_batch_goes_to_problems(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {}, fail_batches=True)
    r = run(env, c, apply=True)
    assert r.status == "partial" and r.sent == 0
    wb = [p for p in r.problems if p.chrt_id]
    assert len(wb) == 10 and "WB 409" in wb[0].reason and wb[0].barcode


@pytest.mark.parametrize("setup,status", [
    (lambda w: None, "alarm"),               # файла нет
    (lambda w: w(FILE, age=3601), "alarm"),  # старше часа
    (lambda w: w(FILE, age=-600), "alarm"),  # время в будущем
    (lambda w: w(FILE, age=1), "skipped"),   # только что изменён
    (lambda w: w("Остаток;Остаток\n1;2\n"), "alarm"),  # заголовок не разобран
    (lambda w: w("x;н/д\n"), "alarm"),       # ни одной годной строки
])
def test_bad_file_touches_nothing(env, setup, status):
    setup(env[2])
    c = FakeClient(MAPPING, {})
    r = run(env, c, apply=True)
    assert r.status == status and c.updates == []
    assert env[1].execute("SELECT status FROM passes").fetchone()[0] == status


def test_truncated_file_alarm_and_baseline_kept(env):
    env[2](FILE)
    run(env, FakeClient(MAPPING, {}), apply=True)
    small = "баркод;остаток\n" + "".join("20000000{:05d};5\n".format(i) for i in range(4))
    env[2](small)
    c = FakeClient(MAPPING, {})
    r = run(env, c, apply=True)
    assert r.status == "alarm" and "усох" in r.message and c.updates == []
    r2 = run(env, FakeClient(MAPPING, {}), apply=True)  # снова усохший — снова тревога
    assert r2.status == "alarm"


def test_unknown_warehouse_is_error(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {}, warehouses=(987845,))
    r = run(env, c, apply=True)
    assert r.status == "error" and "529547" in r.message and c.updates == []


def test_wb_error_saved(env):
    env[2](FILE)
    r = run(env, FakeClient(WBError("карточки: 401", 401, {"title": "unauthorized"}), {}), apply=True)
    assert r.status == "error" and "unauthorized" in r.message


def zero_file(n_zero):
    return "".join("20000000{:05d};{}\n".format(i, 0 if i < n_zero else 5) for i in range(10))


@pytest.mark.parametrize("n_zero,confirm,status", [(4, False, "need_confirm"), (3, False, "ok"), (4, True, "ok")])
def test_zeroing_guard(env, n_zero, confirm, status):
    env[2](zero_file(n_zero))
    c = FakeClient(MAPPING, {100 + i: 7 for i in range(10)})
    r = run(env, c, apply=True, confirm=confirm)
    assert r.status == status and r.zeroing == n_zero
    assert bool(c.updates) == (status == "ok")


def test_zero_already_zero_on_wb_is_not_zeroing(env):
    env[2](zero_file(10))
    c = FakeClient(MAPPING, {})  # на WB и так 0 / нет записи
    r = run(env, c, apply=True)
    assert r.zeroing == 0 and r.status == "ok" and r.updated == 0


# ---------- находки ревью ----------

def test_warehouse_without_id(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {})
    c.whs = [{"name": "x"}, {"id": 987845}]
    r = run(env, c, apply=True)
    assert r.status == "error" and c.updates == []


def test_nothing_mapped_is_alarm(env):
    env[2](FILE)
    c = FakeClient({}, {})
    r = run(env, c, apply=True)
    assert r.status == "alarm" and "нечего отправлять" in r.message and c.updates == []


def test_unexpected_error_saved_not_raised(env, fake_token):
    env[2](FILE)
    c = FakeClient(RuntimeError("bug " + fake_token), {})
    r = run(env, c, apply=True)
    assert r.status == "error" and "RuntimeError" in r.message
    assert fake_token not in r.message
    assert env[1].execute("SELECT status FROM passes").fetchone()[0] == "error"


def test_truncated_confirm_accepts_new_size(env):
    env[2](FILE)
    run(env, FakeClient(MAPPING, {}), apply=True)
    env[2]("".join("20000000{:05d};5\n".format(i) for i in range(4)))
    r = run(env, FakeClient(MAPPING, {}), apply=True, confirm=True)
    assert r.status == "ok" and r.file_rows == 4
    assert run(env, FakeClient(MAPPING, {}), apply=True).status == "ok"  # новая базовая линия


def test_zero_on_wb_and_zero_sent_is_not_change(env):
    env[2](zero_file(10))
    r = run(env, FakeClient(MAPPING, {}), apply=True)
    assert (r.zeroing, r.updated, r.sent) == (0, 0, 10)


def test_problems_trimmed(env, monkeypatch):
    monkeypatch.setattr(store, "KEEP_PROBLEMS_PASSES", 2)
    env[2](FILE)
    for _ in range(4):
        run(env, FakeClient(MAPPING, {}))
    ids = [r[0] for r in env[1].execute("SELECT DISTINCT pass_id FROM problems ORDER BY pass_id")]
    assert ids == [3, 4]
    assert env[1].execute("SELECT COUNT(*) FROM passes").fetchone()[0] == 4


def test_missing_in_file_saved(env):
    env[2](FILE)
    extra = {**MAPPING, "2999": 500, "29991": 500, "29992": 501, "20000000099": 600}  # 099 — кривая строка
    r = run(env, FakeClient(extra, {}))
    assert r.missing_in_file == 2  # 500 и 501; 600 в файле есть, хоть строка и кривая
    assert env[1].execute("SELECT missing_in_file FROM passes").fetchone() == (2,)


def test_missing_in_file_unknown_when_cards_not_read(env):
    r = run(env, FakeClient(MAPPING, {}))  # файла нет — до карточек не дошли
    assert r.status == "alarm" and r.missing_in_file is None
    assert env[1].execute("SELECT missing_in_file FROM passes").fetchone() == (None,)


def test_old_database_migrated(tmp_path):
    path = tmp_path / "old.sqlite"
    old = sqlite3.connect(str(path))
    old.executescript("CREATE TABLE passes (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,"
                      " finished_at TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL,"
                      " file_rows INTEGER, to_send INTEGER NOT NULL, sent INTEGER NOT NULL, updated INTEGER NOT NULL,"
                      " zeroing INTEGER NOT NULL, problems INTEGER NOT NULL);"
                      "INSERT INTO passes VALUES (1,'a','b','apply','ok','',3029,2850,2850,832,71,185);")
    old.commit()
    old.close()
    conn = store.connect(path)
    assert conn.execute("SELECT file_rows, missing_in_file FROM passes").fetchone() == (3029, None)
    store.connect(path).close()  # повторное подключение не падает на уже добавленной колонке
    store.save_pass(conn, PassReport("dry_run", "c", status="dry_run", finished_at="d", missing_in_file=7))
    assert conn.execute("SELECT missing_in_file FROM passes WHERE id = 2").fetchone() == (7,)
    conn.close()


def test_concurrent_migration_does_not_crash(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite"
    c = sqlite3.connect(str(path))
    c.executescript(store.SCHEMA.replace(",\n    missing_in_file INTEGER", ""))
    c.close()
    real = sqlite3.connect

    class Conn:  # другой процесс добавляет колонку между PRAGMA и ALTER
        def __init__(self, inner):
            self.inner = inner

        def executescript(self, sql):
            return self.inner.executescript(sql)

        def execute(self, sql, *args):
            if sql.startswith("ALTER"):
                other = real(str(path))
                other.execute(sql)
                other.close()
            return self.inner.execute(sql, *args)

    monkeypatch.setattr(store.sqlite3, "connect", lambda p: Conn(real(p)))
    store.connect(path)
    monkeypatch.undo()
    assert "missing_in_file" in {r[1] for r in real(str(path)).execute("PRAGMA table_info(passes)")}
