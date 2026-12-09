"""Клиент WB на подменённой сети (httpx.MockTransport). Реальный WB не вызывается."""
import json
import logging

import httpx
import pytest

from wbstocks.config import load_settings
from wbstocks.stockfile import SendItem
from wbstocks.wb import NotAllowed, WBClient, WBError


class FakeTime:
    def __init__(self):
        self.now, self.sleeps = 1000.0, []

    def sleep(self, s):
        self.sleeps.append(round(s, 3))
        self.now += s

    def clock(self):
        return self.now


@pytest.fixture
def make(base_env):
    def _make(handler, **kw):
        calls = []

        def wrapped(request):
            calls.append(request)
            return handler(request, len(calls))

        t = FakeTime()
        c = WBClient(load_settings(environ=base_env), transport=httpx.MockTransport(wrapped),
                     sleep=t.sleep, clock=t.clock, **kw)
        return c, calls, t
    return _make


def ok(request, n):
    return httpx.Response(204)


# ---------- белый список и авторизация ----------

@pytest.mark.parametrize("api,method,path", [
    ("marketplace", "DELETE", "/api/v3/stocks/529547"),
    ("marketplace", "POST", "/api/v3/warehouses"),
    ("content", "PUT", "/content/v2/cards/update"),
    ("marketplace", "PUT", "/api/v3/stocks/529547/../orders"),
    ("marketplace", "GET", "/api/v3/orders"),
    ("content", "PUT", "/api/v3/stocks/529547"),  # правильный путь, чужой хост
    # D20: задания — только поставка и код, не доставка и не отмена
    ("marketplace", "PATCH", "/api/v3/supplies/WB-GI-1/deliver"),
    ("marketplace", "PATCH", "/api/v3/orders/5000003991/cancel"),
    ("marketplace", "DELETE", "/api/v3/supplies/WB-GI-1"),
    ("marketplace", "PATCH", "/api/marketplace/v3/supplies/WB-GI-1/../../orders"),
    ("marketplace", "PUT", "/api/v3/orders/5000003991/meta/imei"),
])
def test_whitelist_blocks_before_network(make, api, method, path):
    c, calls, _ = make(ok)
    with pytest.raises(NotAllowed):
        c.request(api, method, path, {})
    assert calls == []


def test_auth_header_raw_token_and_masked_log(make, fake_token, caplog):
    c, calls, _ = make(lambda r, n: httpx.Response(200, json=[{"id": 529547}]))
    with caplog.at_level(logging.INFO, logger="wbstocks.wb"):
        assert c.warehouses() == [{"id": 529547}]
    assert calls[0].headers["Authorization"] == fake_token  # без Bearer
    assert fake_token not in caplog.text  # даже без маскирующего форматтера
    assert "'authorization': '***'" in caplog.text.lower()


# ---------- пачки ----------

def test_update_in_batches_of_1000(make):
    c, calls, _ = make(ok)
    items = [SendItem(i, i % 7, [str(i)]) for i in range(1, 2501)]
    res = c.update_stocks(529547, items)
    assert [len(json.loads(r.content)["stocks"]) for r in calls] == [1000, 1000, 500]
    assert all(r.method == "PUT" and r.url.path == "/api/v3/stocks/529547" for r in calls)
    assert json.loads(calls[0].content)["stocks"][0] == {"chrtId": 1, "amount": 1}
    assert [r.ok for r in res] == [True, True, True]
    assert sum(len(r.chrt_ids) for r in res) == 2500


def test_read_stocks_batches(make):
    def handler(request, n):
        ids = json.loads(request.content)["chrtIds"]
        return httpx.Response(200, json={"stocks": [{"chrtId": i, "amount": 3} for i in ids]})
    c, calls, _ = make(handler)
    got = c.read_stocks(529547, list(range(1500)) + [5, 5])
    assert len(got) == 1500 and [len(json.loads(r.content)["chrtIds"]) for r in calls] == [1000, 500]


# ---------- повторы ----------

def test_429_waits_ratelimit_retry_then_succeeds(make):
    c, calls, t = make(lambda r, n: httpx.Response(429, headers={"X-Ratelimit-Retry": "7"}) if n == 1
                       else httpx.Response(204))
    [res] = c.update_stocks(1, [SendItem(1, 1, ["b"])])
    assert res.ok and len(calls) == 2
    assert 7 in t.sleeps


@pytest.mark.parametrize("first", [
    lambda r: httpx.Response(500, text="oops"),
    lambda r: httpx.Response(503),
    lambda r: (_ for _ in ()).throw(httpx.ConnectError("down", request=r)),
    lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=r)),
])
def test_5xx_and_network_retried(make, first):
    c, calls, _ = make(lambda r, n: first(r) if n == 1 else httpx.Response(204))
    [res] = c.update_stocks(1, [SendItem(1, 1, ["b"])])
    assert res.ok and len(calls) == 2


def test_attempts_are_limited(make):
    c, calls, t = make(lambda r, n: httpx.Response(503, text="down"), max_attempts=4)
    [res] = c.update_stocks(1, [SendItem(1, 1, ["b"])])
    assert not res.ok and res.status == 503
    assert len(calls) == 4
    assert all(s <= 60 for s in t.sleeps)


def test_network_down_forever_is_limited(make):
    def handler(r, n):
        raise httpx.ConnectError("down", request=r)
    c, calls, _ = make(handler)
    [res] = c.update_stocks(1, [SendItem(1, 1, ["b"])])
    assert not res.ok and res.status is None and "сеть" in res.error
    assert len(calls) == 5


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 413])
def test_4xx_not_retried_and_body_kept(make, status):
    body = {"code": "IncorrectRequestBody", "message": "x"}
    c, calls, _ = make(lambda r, n: httpx.Response(status, json=body))
    res = c.update_stocks(1, [SendItem(1, 1, ["b"]), SendItem(2, 2, ["c"])])
    assert len(calls) == 1
    assert not res[0].ok and res[0].status == status and res[0].body == body
    assert res[0].chrt_ids == [1, 2]


def test_read_error_raises_with_body(make):
    c, _, _ = make(lambda r, n: httpx.Response(401, json={"title": "unauthorized"}))
    with pytest.raises(WBError) as e:
        c.warehouses()
    assert e.value.status == 401 and e.value.body == {"title": "unauthorized"}


# ---------- ограничитель скорости ----------

def test_rate_limit_one_per_second_per_host(make):
    c, calls, t = make(ok)
    c.update_stocks(1, [SendItem(i, 1, ["b"]) for i in range(3000)])
    assert len(calls) == 3
    assert t.sleeps == [1.0, 1.0]


def test_remaining_zero_waits_reset(make):
    c, calls, t = make(lambda r, n: httpx.Response(
        204, headers={"X-Ratelimit-Remaining": "0", "X-Ratelimit-Reset": "20"}))
    c.update_stocks(1, [SendItem(i, 1, ["b"]) for i in range(2000)])
    assert t.sleeps == [20.0]


# ---------- карточки ----------

def test_barcode_map_paginates_and_drops_ambiguous(make):
    def card(nm, sizes):
        return {"nmID": nm, "sizes": [{"chrtID": c, "skus": s} for c, s in sizes]}
    pages = [
        {"cards": [card(1, [(11, ["a", "b"])]), card(2, [(22, ["c"])])],
         "cursor": {"updatedAt": "t1", "nmID": 2, "total": 2}},
        {"cards": [card(3, [(33, ["d", "c"])])], "cursor": {"updatedAt": "t2", "nmID": 3, "total": 1}},
    ]
    c, calls, _ = make(lambda r, n: httpx.Response(200, json=pages[n - 1]))
    assert c.barcode_map(limit=2) == {"a": 11, "b": 11, "d": 33}  # "c" в двух размерах
    assert json.loads(calls[1].content)["settings"]["cursor"] == {"limit": 2, "updatedAt": "t1", "nmID": 2}


def test_barcode_map_endless_cursor_is_limited(make):
    page = {"cards": [{"nmID": 1, "sizes": []}] * 2, "cursor": {"updatedAt": "t", "nmID": 1}}
    c, calls, _ = make(lambda r, n: httpx.Response(200, json=page))
    with pytest.raises(WBError, match="страниц"):
        c.barcode_map(limit=2, max_pages=5)
    assert len(calls) == 5


# ---------- находки ревью ----------

def test_decoding_error_keeps_batch_results(make):
    def h(r, n):
        if n == 2:
            return httpx.Response(502, headers={"Content-Encoding": "gzip"}, content=b"not gzip")
        return httpx.Response(204)
    c, calls, _ = make(h)
    res = c.update_stocks(1, [SendItem(i, 1, ["b"]) for i in range(1, 2001)])
    assert len(res) == 2 and res[0].ok and res[1].ok  # битый ответ повторён, вторая попытка прошла


@pytest.mark.parametrize("payload", ["<html>", None, [], {"cards": "x"}, {"cards": [{"sizes": "x"}]}])
def test_barcode_map_bad_body_raises_wberror(make, payload):
    resp = (lambda: httpx.Response(200, text=payload)) if isinstance(payload, str) else \
        (lambda: httpx.Response(200, json=payload))
    c, _, _ = make(lambda r, n: resp())
    with pytest.raises(WBError):
        c.barcode_map()


@pytest.mark.parametrize("payload", ["ok", None, [], {"stocks": [{"chrtId": 1}]}, {"stocks": "x"}])
def test_read_stocks_bad_body_raises_wberror(make, payload):
    resp = (lambda: httpx.Response(200, text=payload)) if isinstance(payload, str) else \
        (lambda: httpx.Response(200, json=payload))
    c, _, _ = make(lambda r, n: resp())
    with pytest.raises(WBError):
        c.read_stocks(1, [1])


@pytest.mark.parametrize("payload", [{"a": 1}, "<html>"])
def test_warehouses_bad_body_raises_wberror(make, payload):
    c, _, _ = make(lambda r, n: httpx.Response(200, json=payload) if isinstance(payload, dict)
                   else httpx.Response(200, text=payload))
    with pytest.raises(WBError):
        c.warehouses()


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_stop_after_fatal_batch(make, status):
    c, calls, _ = make(lambda r, n: httpx.Response(status), max_attempts=2)
    res = c.update_stocks(1, [SendItem(i, 1, ["b"]) for i in range(3000)])
    assert len(res) == 3 and not any(r.ok for r in res)
    assert {r.method for r in calls} == {"PUT"}
    assert len(calls) == (1 if status in (401, 403) else 2)  # одна пачка (с повторами), остальные не отправлены
    assert all("не отправлено" in r.error for r in res[1:])
    assert sum(len(r.chrt_ids) for r in res) == 3000


def test_409_does_not_stop_other_batches(make):
    c, calls, _ = make(lambda r, n: httpx.Response(409, json={"data": []}) if n == 1 else httpx.Response(204))
    res = c.update_stocks(1, [SendItem(i, 1, ["b"]) for i in range(2000)])
    assert [r.ok for r in res] == [False, True] and len(calls) == 2


def test_max_attempts_must_be_positive(base_env):
    with pytest.raises(ValueError):
        WBClient(load_settings(environ=base_env), max_attempts=0)


def test_barcode_map_odd_sku_types_do_not_crash(make):
    page = {"cards": [{"nmID": 1, "sizes": [{"chrtID": 5, "skus": [[1], 2000000000017]}]}], "cursor": {}}
    c, _, _ = make(lambda r, n: httpx.Response(200, json=page))
    assert c.barcode_map()["2000000000017"] == 5
