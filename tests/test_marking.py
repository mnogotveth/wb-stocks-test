"""Задания с кодом маркировки (D20). Реальный WB не вызывается."""
import os

import pytest

from wbstocks import marking, store
from wbstocks.config import load_settings
from wbstocks.sync import run_pass
from wbstocks.wb import BatchResult, Response

NOW = 1_800_000_000.0
BC_S, BC_M, BC_X = "2061093891973", "2091901842774", "2024735405488"  # TS-0081 S, TS-0380 M, TS-0409 XL
MAPPING = {BC_S: 11, BC_M: 12, BC_X: 13}
ARTICLES = {11: "TS-0081", 12: "TS-0380", 13: "TS-0409"}


def code(barcode, serial="s79DediBG8pBx"):
    return "010" + barcode + "21" + serial + "\x1d93" + "2ICG"


def order(oid, barcode, article, chrt, wh=529547, meta=("sgtin",)):
    return {"id": oid, "skus": [barcode], "article": article, "chrtId": chrt, "warehouseId": wh,
            "requiredMeta": list(meta)}


class Client:
    def __init__(self, orders=(), stocks=None):
        self.orders = list(orders)
        self.status = {o["id"]: "new" for o in self.orders}
        self.meta = {}
        self.calls = []
        self.stocks = dict(stocks or {})
        self.sent = {}
        self.put_code = Response(204, "", 1)
        self.chrt_articles = ARTICLES

    # остатки
    def open_orders(self):
        return {}

    def warehouses(self):
        return [{"id": 529547}]

    def barcode_map(self):
        return MAPPING

    def read_stocks(self, wh, ids):
        return {i: self.stocks[i] for i in ids if i in self.stocks}

    def update_stocks(self, wh, items):
        self.sent.update({i.chrt_id: i.amount for i in items})
        self.stocks.update({i.chrt_id: i.amount for i in items})
        return [BatchResult([i.chrt_id for i in items], True, 204, "")]

    # задания
    def new_orders(self):
        self.calls.append("new")
        return [o for o in self.orders if self.status[o["id"]] == "new"]

    def order_statuses(self, ids):
        return {i: self.status.get(i) for i in ids}

    def order_codes(self, ids):
        return {i: list(self.meta.get(i, [])) for i in ids}

    def create_supply(self, name):
        self.calls.append("create")
        return "WB-GI-{}".format(len([c for c in self.calls if c == "create"]))

    def add_to_supply(self, sid, ids):
        self.calls.append(("add", sid, tuple(ids)))
        for i in ids:
            self.status[i] = "confirm"
        return Response(204, "", 1)

    def attach_code(self, oid, c):
        self.calls.append(("put", oid, c))
        if self.put_code.ok:
            self.meta[oid] = [c]
        return self.put_code


@pytest.fixture
def env(base_env, tmp_path):
    (tmp_path / "exchange").mkdir()
    s = load_settings(environ={**base_env, "MARKED_ARTICLES": "TS-0081, TS-0380"})

    def files(codes, stocks="баркод;остаток\n{};232\n{};123\n{};9\n".format(BC_S, BC_M, BC_X)):
        s.marking_path.write_bytes("\r\n".join(codes + [""]).encode("utf-8"))
        s.stocks_path.write_text(stocks, encoding="utf-8")
        os.utime(s.stocks_path, (NOW - 60, NOW - 60))
    return s, files


def run(s, c, apply=True, conn=None):
    return run_pass(s, c, conn or store.connect(s.db_path), apply=apply, now=NOW, sleep=lambda x: None)


def puts(c):
    return [x for x in c.calls if isinstance(x, tuple) and x[0] == "put"]


def test_code_goes_to_matching_order_once(env):
    s, files = env
    files([code(BC_S)])
    c = Client([order(1, BC_S, "TS-0081", 11), order(2, BC_S, "TS-0081", 11)])
    r = run(s, c)
    assert puts(c) == [("put", 1, code(BC_S))]
    assert c.status == {1: "confirm", 2: "new"}
    assert any("задание 2 (TS-0081) ждёт код от заказчика" in p.reason for p in r.problems)
    assert r.status == "ok", r.message  # ждущее задание — не красная тревога
    r2 = run(s, c)  # второй проход: код занят, второму заданию не достаётся
    assert puts(c) == [("put", 1, code(BC_S))] and c.status[2] == "new"


def test_code_of_other_size_is_never_used(env):
    s, files = env
    files([code(BC_M)])
    c = Client([order(1, BC_S, "TS-0081", 11)])
    run(s, c)
    assert puts(c) == [] and c.status[1] == "new"


def test_supply_created_once_across_passes(env):
    s, files = env
    files([code(BC_S), code(BC_M)])
    c = Client([order(1, BC_S, "TS-0081", 11)])
    run(s, c)
    c.orders.append(order(2, BC_M, "TS-0380", 12))
    c.status[2] = "new"
    run(s, c)
    assert c.calls.count("create") == 1
    assert [x for x in c.calls if isinstance(x, tuple) and x[0] == "add"] == [
        ("add", "WB-GI-1", (1,)), ("add", "WB-GI-1", (2,))]


def test_late_code_is_picked_up(env):
    s, files = env
    files([])
    c = Client([order(1, BC_S, "TS-0081", 11)])
    run(s, c)
    assert puts(c) == []
    files([code(BC_S)])
    run(s, c)
    assert puts(c) == [("put", 1, code(BC_S))]


def test_restart_after_crash_does_not_reuse_or_double_attach(env):
    s, files = env
    files([code(BC_S)])
    c = Client([order(1, BC_S, "TS-0081", 11), order(2, BC_S, "TS-0081", 11)])
    conn = store.connect(s.db_path)
    store.reserve_code(conn, code(BC_S), 1, 529547, BC_S)  # упали после резерва и записи в WB
    c.status[1], c.meta[1] = "confirm", [code(BC_S).split("\x1d")[0]]  # WB хранит без крипто-хвоста
    conn.close()
    run(s, c)  # новый процесс, новое соединение
    assert puts(c) == [] and c.status[2] == "new"
    assert store.connect(s.db_path).execute("SELECT state FROM marking WHERE order_id = 1").fetchone() == ("attached",)


def test_rejected_code_is_alarm_and_not_retried(env):
    s, files = env
    files([code(BC_S)])
    c = Client([order(1, BC_S, "TS-0081", 11)])
    c.put_code = Response(400, {"title": "bad sgtin"}, 1)
    r = run(s, c)
    assert r.status == "partial" and "маркировка" in r.message
    run(s, c)
    assert len(puts(c)) == 1


def test_not_listed_article_and_dry_run_untouched(env):
    s, files = env
    files([code(BC_X), code(BC_S)])
    c = Client([order(1, BC_X, "TS-0409", 13), order(2, BC_S, "TS-0081", 11)])
    r = run(s, c, apply=False)
    assert puts(c) == [] and "create" not in c.calls and c.status == {1: "new", 2: "new"}
    assert any("TS-0409), артикула нет в MARKED_ARTICLES" in p.reason for p in r.problems)
    run(s, c)
    assert puts(c) == [("put", 2, code(BC_S))] and c.status[1] == "new"


def test_marked_stock_limited_by_free_codes(env):
    s, files = env
    files([code(BC_S), code(BC_S, "otherSerial01"), code(BC_X)])
    c = Client([order(1, BC_S, "TS-0081", 11)])
    r = run(s, c)
    # S: 2 кода, один ушёл заданию 1 → 1; M: кодов нет → 0; TS-0409 не маркированный → как в файле
    assert c.sent == {11: 1, 12: 0, 13: 9}
    reasons = " | ".join(p.reason for p in r.problems)
    assert "остаток 232 ограничен свободными кодами: 1" in reasons
    assert "код для баркода {} (TS-0409)".format(BC_X) in reasons


def test_orders_failure_does_not_stop_stocks(env):
    s, files = env
    files([code(BC_S)])
    c = Client()
    c.new_orders = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    r = run(s, c)
    assert r.status == "partial" and 11 in c.sent and r.sent == 3


@pytest.mark.parametrize("line", ["", "мусор", "0102061093891973", "01020610938919732 1x", "x" * 300])
def test_bad_code_lines_do_not_crash(env, line):
    s, _ = env
    s.marking_path.write_bytes(("\r\n" + line + "\r\n" + code(BC_S) + "\r\n" + code(BC_S)).encode())
    codes = marking.read_codes(s.marking_path)
    assert codes.by_barcode == {BC_S: [code(BC_S)]}
    assert any("повторяется" in r for _, r in codes.problems)


def test_closed_supply_does_not_burn_codes(env):
    s, files = env
    files([code(BC_S), code(BC_S, "otherSerial01")])
    c = Client([order(1, BC_S, "TS-0081", 11)])
    run(s, c)
    real_add = c.add_to_supply
    c.add_to_supply = lambda sid, ids: Response(409, {"title": "supply closed"}, 1)
    c.orders.append(order(2, BC_S, "TS-0081", 11))
    c.status[2] = "new"
    r = run(s, c)
    assert r.status == "partial"
    assert not any("otherSerial01" in k for k in store.used_codes(store.connect(s.db_path)))
    c.add_to_supply = real_add
    run(s, c)
    assert c.calls.count("create") == 2 and puts(c)[-1] == ("put", 2, code(BC_S, "otherSerial01"))


def test_fresh_supply_refusal_is_not_retried_every_pass(env):
    s, files = env
    files([code(BC_S)])
    c = Client([order(1, BC_S, "TS-0081", 11)])
    c.add_to_supply = lambda sid, ids: (c.calls.append("add"), Response(400, {"title": "bad"}, 1))[1]
    run(s, c)
    run(s, c)
    assert c.calls.count("create") == 1 and c.calls.count("add") == 1


def test_rejected_code_alarms_once(env):
    s, files = env
    files([code(BC_S)])
    c = Client([order(1, BC_S, "TS-0081", 11)])
    c.put_code = Response(400, {"title": "bad sgtin"}, 1)
    assert run(s, c).status == "partial"
    r2 = run(s, c)
    assert r2.status == "ok" and any("WB не закрепил код" in p.reason for p in r2.problems)


def test_accepted_but_unreadable_code_not_put_forever(env):
    s, files = env
    files([code(BC_S)])
    c = Client([order(1, BC_S, "TS-0081", 11)])

    def put(oid, cd):
        c.calls.append(("put", oid, cd))
        return Response(204, "", 1)  # принят, но в метаданных не виден
    c.attach_code = put
    for _ in range(6):
        run(s, c)
    assert len(puts(c)) == marking.MAX_PUTS


def test_same_code_without_tail_used_once(env):
    s, files = env
    full = code(BC_S)
    files([full, full.split("\x1d")[0]])
    c = Client([order(1, BC_S, "TS-0081", 11), order(2, BC_S, "TS-0081", 11)])
    run(s, c)
    assert len(puts(c)) == 1


def test_cancelled_order_frees_code(env):
    s, files = env
    files([code(BC_S)])
    c = Client([order(1, BC_S, "TS-0081", 11)])
    conn = store.connect(s.db_path)
    store.reserve_code(conn, code(BC_S), 1, 529547, BC_S)
    c.status[1] = "cancel"
    c.orders.append(order(2, BC_S, "TS-0081", 11))
    c.status[2] = "new"
    run(s, c, conn=conn)
    run(s, c, conn=conn)
    assert puts(c) == [("put", 2, code(BC_S))]


def test_old_marking_table_gets_attempts_column(tmp_path):
    import sqlite3
    db = tmp_path / "old.sqlite"
    old = sqlite3.connect(str(db))
    old.execute("CREATE TABLE marking (code TEXT PRIMARY KEY, order_id INTEGER NOT NULL UNIQUE, warehouse_id INTEGER"
                " NOT NULL, barcode TEXT NOT NULL, state TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',"
                " updated_at TEXT NOT NULL)")
    old.execute("INSERT INTO marking VALUES ('c', 1, 529547, 'b', 'reserved', '', 'x')")
    old.commit()
    old.close()
    conn = store.connect(db)
    assert store.bump_attempts(conn, 1) == 1


def test_orders_processed_even_when_stocks_unchanged(env):
    s, files = env
    files([code(BC_S), code(BC_S, "otherSerial01"), code(BC_S, "thirdSerial01")])
    c = Client([order(1, BC_S, "TS-0081", 11)])
    run(s, c)
    assert c.sent[11] == 2  # 3 кода, один у задания 1
    c.sent.clear()
    c.orders.append(order(2, BC_S, "TS-0081", 11))
    c.status[2] = "new"
    run(s, c)  # файл остатков тот же, задание всё равно обработано
    assert puts(c)[-1] == ("put", 2, code(BC_S, "otherSerial01"))
    assert c.sent == {11: 1, 12: 0, 13: 9}  # код ушёл — ограничение S изменилось, склад записан
    c.sent.clear()
    run(s, c)
    assert c.sent == {}  # ничего не изменилось — не пишем
