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
    def __init__(self, mapping, current, warehouses=(529547,), fail_batches=(), lost=(), read_fails_after_put=False):
        self.mapping, self.current = mapping, current
        self.whs = [{"id": w} for w in warehouses]
        self.fail_batches = fail_batches
        self.lost = set(lost)  # WB ответил 204, но остаток не применил
        self.read_fails_after_put = read_fails_after_put
        self.updates, self.reads = [], []

    def warehouses(self):
        return self.whs

    def open_orders(self):
        return getattr(self, "open", {})

    def barcode_map(self):
        if isinstance(self.mapping, Exception):
            raise self.mapping
        return self.mapping

    def read_stocks(self, wh, ids):
        self.reads.append(list(ids))
        if self.read_fails_after_put and self.updates:
            raise WBError("чтение остатков: 429 исчерпаны попытки", 429)
        return {i: self.current[i] for i in ids if i in self.current}

    def update_stocks(self, wh, items):
        self.updates.append(list(items))
        ids = [i.chrt_id for i in items]
        if self.fail_batches:
            return [BatchResult(ids, False, 409, {"code": "x"})]
        self.current.update({i.chrt_id: i.amount for i in items if i.chrt_id not in self.lost})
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


def run(env, client, sleeps=None, **kw):
    s, conn, _ = env
    return run_pass(s, client, conn, now=NOW, sleep=(sleeps if sleeps is not None else []).append, **kw)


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


def test_write_verified_by_read(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {100: 5, 101: 3})
    r = run(env, c, apply=True)
    assert r.status == "ok" and not r.message
    assert len(c.reads) == 2 and sorted(c.reads[1]) == list(range(100, 110))  # до записи и проверочное
    assert (r.sent, r.updated) == (10, 9)


def test_write_not_applied_goes_to_problems(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {100: 5, 101: 3}, lost={101, 102})
    r = run(env, c, apply=True)
    assert r.status == "partial" and (r.sent, r.updated) == (10, 7)  # 101 и 102 не подтверждены, 100 не менялся
    wb = {p.chrt_id: p.reason for p in r.problems if p.chrt_id}
    assert wb == {101: "WB принял, но остаток не изменился (отправили 5, на WB 3)",
                  102: "WB принял, но остаток не изменился (отправили 5, на WB 0)"}
    assert "не подтвердило 2 из 10" in r.message
    assert env[1].execute("SELECT status, updated FROM passes").fetchone() == ("partial", 7)


def test_verification_read_failed(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {}, read_fails_after_put=True)
    r = run(env, c, apply=True)
    assert r.status == "partial" and (r.sent, r.updated) == (10, 0)
    wb = [p for p in r.problems if p.chrt_id]
    assert len(wb) == 10 and all("проверить чтением не удалось" in p.reason and "429" in p.reason for p in wb)


def test_rejected_batch_not_read(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {}, fail_batches=True)
    run(env, c, apply=True)
    assert len(c.reads) == 1  # только чтение до записи


class MultiBatchClient(FakeClient):
    """Две пачки по 5: results задаёт ответ WB на каждую ("ok", 409, 429)."""

    def __init__(self, *a, results=("ok", "ok"), **kw):
        super().__init__(*a, **kw)
        self.results = results

    def update_stocks(self, wh, items):
        self.updates.append(list(items))
        out = []
        for kind, part in zip(self.results, (items[:5], items[5:])):
            ids = [i.chrt_id for i in part]
            if kind == "ok":
                self.current.update({i.chrt_id: i.amount for i in part if i.chrt_id not in self.lost})
                out.append(BatchResult(ids, True, 204, ""))
            else:
                out.append(BatchResult(ids, False, kind, {"code": "x"}))
        return out


def test_two_accepted_batches_both_verified(env):
    env[2](FILE)
    c = MultiBatchClient(MAPPING, {100: 5}, lost={107})
    r = run(env, c, apply=True)
    assert len(c.reads) == 4  # до записи, по чтению на каждую принятую пачку и перечитывание 107
    assert r.status == "partial" and (r.sent, r.updated) == (10, 8)
    assert {p.chrt_id for p in r.problems if p.chrt_id} == {107}


def test_rejected_and_accepted_batch(env):
    env[2](FILE)
    c = MultiBatchClient(MAPPING, {100: 5}, results=("ok", 409))
    r = run(env, c, apply=True)
    assert r.status == "partial" and (r.sent, r.updated) == (5, 4)
    assert len(c.reads) == 2 and sorted(c.reads[-1]) == [100, 101, 102, 103, 104]


def test_no_verify_reads_after_put_stopped_by_429(env):
    env[2](FILE)
    c = MultiBatchClient(MAPPING, {}, results=("ok", 429))
    r = run(env, c, apply=True)
    assert len(c.reads) == 1  # только чтение до записи: лимит исчерпан, проверка подождёт следующий проход
    assert r.status == "partial" and (r.sent, r.updated) == (5, 0)
    unverified = [p for p in r.problems if "проверить чтением не удалось" in p.reason]
    assert len(unverified) == 5 and "запись остановлена: 429" in unverified[0].reason


def test_failed_verify_read_not_repeated_for_next_batch(env):
    env[2](FILE)
    c = MultiBatchClient(MAPPING, {}, read_fails_after_put=True)
    r = run(env, c, apply=True)
    assert len(c.reads) == 2  # первое проверочное чтение упало — второе не делаем
    assert r.status == "partial" and sum("проверить чтением не удалось" in p.reason for p in r.problems) == 10


def test_unexpected_verify_error_is_partial_not_error(env, fake_token):
    env[2](FILE)
    c = FakeClient(MAPPING, {})
    real = c.read_stocks

    def read(wh, ids):
        if c.updates:
            raise RecursionError("ответ с токеном " + fake_token)
        return real(wh, ids)
    c.read_stocks = read
    r = run(env, c, apply=True)
    assert r.status == "partial" and r.sent == 10
    reasons = [p.reason for p in r.problems if p.chrt_id]
    assert len(reasons) == 10 and "RecursionError" in reasons[0] and fake_token not in reasons[0]


class LateClient(FakeClient):
    """WB применяет запись с задержкой: первое чтение после PUT видит старые значения у late."""

    def __init__(self, *a, late=(), **kw):
        super().__init__(*a, **kw)
        self.late, self.old = set(late), {}

    def update_stocks(self, wh, items):
        self.old = {c: self.current.get(c) for c in self.late}
        return super().update_stocks(wh, items)

    def read_stocks(self, wh, ids):
        got = super().read_stocks(wh, ids)
        if self.updates and self.old:  # первое чтение после записи — ещё старые значения
            got.update({c: v for c, v in self.old.items() if c in ids and v is not None})
            got = {c: v for c, v in got.items() if not (c in self.late and self.old.get(c) is None)}
            self.old = {}
        return got


def test_late_write_confirmed_by_recheck(env):
    env[2](FILE)
    c = LateClient(MAPPING, {101: 3}, late={101, 102})
    sleeps = []
    r = run(env, c, sleeps=sleeps, apply=True)
    assert sleeps == [5]  # одна пауза перед перечитыванием
    assert sorted(c.reads[-1]) == [101, 102]  # перечитываются только расхождения
    assert r.status == "ok" and (r.sent, r.updated) == (10, 10) and not [p for p in r.problems if p.chrt_id]


def test_recheck_still_different_goes_to_problems(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {101: 3}, lost={101})
    sleeps = []
    r = run(env, c, sleeps=sleeps, apply=True)
    assert sleeps == [5] and c.reads[-1] == [101]
    assert r.status == "partial" and {p.chrt_id for p in r.problems if p.chrt_id} == {101}


def test_no_recheck_when_all_confirmed(env):
    env[2](FILE)
    sleeps = []
    r = run(env, FakeClient(MAPPING, {}), sleeps=sleeps, apply=True)
    assert r.status == "ok" and sleeps == []


def test_recheck_failure_keeps_first_read(env):
    env[2](FILE)
    c = FakeClient(MAPPING, {101: 3}, lost={101})
    real = c.read_stocks

    def read(wh, ids):
        if ids == [101]:
            raise WBError("чтение остатков: 503 исчерпаны попытки", 503)
        return real(wh, ids)
    c.read_stocks = read
    r = run(env, c, apply=True)
    wb = {p.chrt_id: p.reason for p in r.problems if p.chrt_id}
    assert wb == {101: "WB принял, но остаток не изменился (отправили 5, на WB 3)"}


@pytest.mark.parametrize("amounts,zeroing", [((0, 5), 0), ((0, 0), 1)])
def test_zeroing_counts_sum_of_size(env, amounts, zeroing):
    env[2]("2000000000017;{}\n2000000000024;{}\n".format(*amounts))
    c = FakeClient({"2000000000017": 7, "2000000000024": 7}, {7: 3})
    r = run(env, c)
    assert r.zeroing == zeroing and r.to_send == 1


def test_partial_has_reason_when_wb_refused(env):
    env[2](FILE)
    r = run(env, FakeClient(MAPPING, {}, fail_batches=True), apply=True)
    assert r.status == "partial" and r.message == "WB не принял размеров: 10 (409)"


# ---------- два склада: колонка «склад» (раунд 2) ----------

class WhClient(FakeClient):
    """Остатки по складам: current[(склад, chrtId)]. Пишет, на какой склад ушла пачка."""

    def __init__(self, mapping, warehouses=(529547, 987845)):
        super().__init__(mapping, {}, warehouses)
        self.by_wh, self.sent_to = {}, []

    def read_stocks(self, wh, ids):
        return {i: self.by_wh[(wh, i)] for i in ids if (wh, i) in self.by_wh}

    def update_stocks(self, wh, items):
        self.sent_to.append((wh, {i.chrt_id: i.amount for i in items}))
        self.by_wh.update({(wh, i.chrt_id): i.amount for i in items})
        return [BatchResult([i.chrt_id for i in items], True, 204, "")]


@pytest.fixture
def env2(base_env, tmp_path):
    (tmp_path / "exchange").mkdir()

    def make(warehouses="Основной:529547,Мытищи:987845"):
        s = load_settings(environ={**base_env, "WB_WAREHOUSES": warehouses})
        conn = store.connect(s.db_path)

        def write(text, age=60):
            s.stocks_path.write_text(text, encoding="utf-8")
            os.utime(s.stocks_path, (NOW - age, NOW - age))
        return s, conn, write
    return make


WH_FILE = ("баркод;склад;остаток\n"
           "2000000000001;Основной;5\n"
           "2000000000002;Основной;7\n"
           "2000000000001;Мытищи;3\n"
           "2000000000003;мытищи;0\n")
WH_MAP = {"2000000000001": 1, "2000000000002": 2, "2000000000003": 3}


def test_each_warehouse_gets_its_own_rows(env2):
    e = env2()
    e[2](WH_FILE)
    c = WhClient(WH_MAP)
    r = run(e, c, apply=True)
    assert r.status == "ok", r.message
    assert dict(c.sent_to) == {529547: {1: 5, 2: 7}, 987845: {1: 3, 3: 0}}
    assert (r.to_send, r.sent, r.file_rows) == (4, 4, 4)


def test_unknown_warehouse_row_blocks_barcode_everywhere(env2):
    e = env2()
    e[2](WH_FILE + "2000000000002;Химки;9\n2000000000003;;1\n")
    c = WhClient(WH_MAP)
    r = run(e, c, apply=True)
    assert dict(c.sent_to) == {529547: {1: 5}, 987845: {1: 3}}
    reasons = " | ".join(p.reason for p in r.problems)
    assert "склад 'Химки' не задан в WB_WAREHOUSES" in reasons and "пустой склад" in reasons


def test_file_without_warehouse_column_goes_to_default_only(env2):
    e = env2()
    e[2]("баркод;остаток\n2000000000001;5\n2000000000003;4\n")
    c = WhClient(WH_MAP)
    r = run(e, c, apply=True)
    assert r.status == "ok" and dict(c.sent_to) == {529547: {1: 5, 3: 4}}


def test_warehouse_with_id_0_is_left_alone(env2):
    e = env2("Основной:529547,Мытищи:0")
    e[2](WH_FILE)
    c = WhClient(WH_MAP)
    r = run(e, c, apply=True)
    assert r.status == "ok" and dict(c.sent_to) == {529547: {1: 5, 2: 7}}
    assert r.problems == []


def test_warehouse_column_without_setting_is_alarm(env):
    env[2](WH_FILE)
    c = WhClient(WH_MAP)
    r = run(env, c, apply=True)
    assert r.status == "alarm" and "WB_WAREHOUSES" in r.message and c.sent_to == []


def test_zeroing_checked_per_warehouse(env2):
    e = env2()
    e[2](WH_FILE.replace("Мытищи;3", "Мытищи;0"))
    c = WhClient(WH_MAP)
    c.by_wh.update({(987845, 1): 4, (987845, 3): 2, (529547, 1): 5, (529547, 2): 7})
    r = run(e, c, apply=True)
    assert r.status == "need_confirm" and r.message.startswith("Мытищи:") and c.sent_to == []


@pytest.mark.parametrize("raw, err", [
    ("Основной", "имя в файле:ID"),
    ("Основной:abc", "имя в файле:ID"),
    ("Основной:529547,основной:987845", "указан дважды"),
    ("Мытищи:987845", "нет склада WB_WAREHOUSE_ID=529547"),
])
def test_bad_warehouses_setting(base_env, raw, err):
    from wbstocks.config import ConfigError
    with pytest.raises(ConfigError, match=err):
        load_settings(environ={**base_env, "WB_WAREHOUSES": raw})


# ---------- D21: неизменённую выгрузку не переписываем, заказы не откатываем ----------

def test_unchanged_export_does_not_roll_back_orders(env2):
    e = env2()
    e[2](WH_FILE)
    c = WhClient(WH_MAP)
    assert run(e, c, apply=True).status == "ok" and len(c.sent_to) == 2
    c.by_wh[(529547, 1)] = 4  # покупатель заказал: WB сам уменьшил остаток 5 → 4
    r = run(e, c, apply=True)
    assert r.status == "ok" and len(c.sent_to) == 2 and c.by_wh[(529547, 1)] == 4
    assert "не менялась" in r.message
    e[2](WH_FILE.replace("Мытищи;3", "Мытищи;8"))  # изменились только Мытищи
    r = run(e, c, apply=True)
    assert r.status == "ok" and c.sent_to[2:] == [(987845, {1: 8, 3: 0})] and c.by_wh[(529547, 1)] == 4


def test_unconfirmed_write_is_repeated(env2):
    e = env2()
    e[2](WH_FILE)
    c = WhClient(WH_MAP)
    c.update_stocks = lambda wh, items: (c.sent_to.append((wh, {})),
                                         [BatchResult([i.chrt_id for i in items], True, 204, "")])[1]
    assert run(e, c, apply=True).status == "partial"  # WB принял, но не применил
    run(e, c, apply=True)
    assert len(c.sent_to) == 4  # оба склада записываются снова


def test_open_orders_subtracted_before_writing(env2):
    e = env2()
    e[2](WH_FILE)
    c = WhClient(WH_MAP)
    c.open = {(529547, 1): 2, (987845, 1): 5, (987845, 2): 1}  # новые и в поставке, ещё на полке
    r = run(e, c, apply=True)
    assert r.status == "ok", r.message
    assert dict(c.sent_to) == {529547: {1: 3, 2: 7}, 987845: {1: 0, 3: 0}}  # 5−2; 3−5 → 0; чужой склад не вычитаем
