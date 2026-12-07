"""Клиент API учебного WB: только методы из белого списка (скил wb-api, D5, D6, D7).

Факты из сверки чтением (docs/decisions.md): идентификатор chrtId, пачка до 1000,
лимит marketplace около 1 запроса в секунду, Authorization без Bearer.
"""
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, List, Optional

import httpx

from wbstocks.masking import mask_headers

log = logging.getLogger("wbstocks.wb")

BATCH = 1000
MIN_INTERVAL = 1.0  # с между запросами к одному хосту
MAX_ATTEMPTS = 5
MAX_WAIT = 60.0

# (API, метод, шаблон пути). API — какой адрес из настроек: content или marketplace.
WHITELIST = [
    ("marketplace", "GET", r"/api/v3/warehouses"),
    ("content", "POST", r"/content/v2/get/cards/list"),
    ("marketplace", "POST", r"/api/v3/stocks/\d+"),  # чтение остатков
    ("marketplace", "PUT", r"/api/v3/stocks/\d+"),  # единственный пишущий метод
]
# После такого ответа остальные пачки не отправляем: результат будет тем же (wb-api §3).
STOP_STATUSES = {401, 403, 429}


class NotAllowed(Exception):
    """Вызов вне белого списка. Бросается до отправки запроса."""


class WBError(Exception):
    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status, self.body = status, body


@dataclass
class Response:
    status: Optional[int]  # None — сеть так и не ответила
    body: Any
    attempts: int
    error: str = ""

    @property
    def ok(self):
        return self.status is not None and 200 <= self.status < 300


@dataclass
class BatchResult:
    chrt_ids: List[int]
    ok: bool
    status: Optional[int]
    body: Any
    error: str = ""


def _float(headers, name):
    try:
        return max(0.0, float(headers.get(name, "")))
    except ValueError:
        return None


class WBClient:
    def __init__(self, settings, transport=None, sleep=time.sleep, clock=time.monotonic,
                 min_interval=MIN_INTERVAL, max_attempts=MAX_ATTEMPTS):
        if max_attempts < 1:
            raise ValueError("max_attempts должно быть не меньше 1")
        self.s = settings
        self._base = {"content": settings.content_url, "marketplace": settings.marketplace_url}
        self._sleep, self._clock = sleep, clock
        self.min_interval, self.max_attempts = min_interval, max_attempts
        self._next_at = {}  # хост → когда можно следующий запрос
        self.http = httpx.Client(timeout=30, transport=transport,
                                 headers={"Authorization": settings.token.get()})

    def close(self):
        self.http.close()

    # ---------- транспорт ----------

    def _wait_turn(self, host):
        delay = self._next_at.get(host, 0) - self._clock()
        if delay > 0:
            self._sleep(delay)

    def _after(self, host, headers):
        next_at = self._clock() + self.min_interval
        if headers is not None and headers.get("X-Ratelimit-Remaining") == "0":
            reset = _float(headers, "X-Ratelimit-Reset")
            if reset:
                next_at = max(next_at, self._clock() + min(reset, MAX_WAIT))
        self._next_at[host] = next_at

    def request(self, api, method, path, body=None):
        if not any(a == api and m == method and re.fullmatch(p, path) for a, m, p in WHITELIST):
            raise NotAllowed("{} {} {} не в белом списке".format(api, method, path))
        url = self._base[api] + path
        host = httpx.URL(url).host
        for attempt in range(1, self.max_attempts + 1):
            self._wait_turn(host)
            log.info("→ %s %s попытка %d headers=%s body=%s", method, url, attempt,
                     mask_headers(self.http.headers), json.dumps(body, ensure_ascii=False) if body else "")
            started = time.monotonic()
            try:
                resp = self.http.request(method, url, json=body)
            except httpx.HTTPError as e:  # сеть, таймаут, битое сжатие ответа и т.п.
                self._after(host, None)
                error = "сеть: {}".format(type(e).__name__)
                log.warning("← %s %s %s за %.2f с", method, url, error, time.monotonic() - started)
                status, data, retry_after = None, None, None
            else:
                self._after(host, resp.headers)
                status, error = resp.status_code, ""
                try:
                    data = resp.json()
                except ValueError:
                    data = resp.text
                log.info("← %s %s %d за %.2f с headers=%s body=%s", method, url, status,
                         time.monotonic() - started, mask_headers(resp.headers), resp.text)
                if status != 429 and status < 500:
                    return Response(status, data, attempt)
                retry_after = _float(resp.headers, "X-Ratelimit-Retry") if status == 429 else None
            if attempt == self.max_attempts:
                break
            wait = min(retry_after if retry_after is not None else 2 ** attempt, MAX_WAIT)
            log.warning("повтор %s %s через %.1f с (%s)", method, path, wait, status or error)
            self._sleep(wait)
        return Response(status, data, self.max_attempts, error or "исчерпаны попытки")

    def _must(self, resp, what):
        if not resp.ok:
            raise WBError("{}: {} {}".format(what, resp.status, resp.error), resp.status, resp.body)
        return resp.body

    # ---------- методы ----------

    def warehouses(self):
        data = self._must(self.request("marketplace", "GET", "/api/v3/warehouses"), "склады")
        if not isinstance(data, list):
            raise WBError("склады: неожиданный ответ", 200, data)
        return data

    def barcode_map(self, limit=100, max_pages=1000):
        """Баркод → chrtId по всем карточкам. Баркод в нескольких размерах исключается."""
        cursor = {"limit": limit}
        seen, ambiguous = {}, set()
        for _ in range(max_pages):
            body = {"settings": {"cursor": cursor, "filter": {"withPhoto": -1}}}
            data = self._must(self.request("content", "POST", "/content/v2/get/cards/list", body), "карточки")
            try:
                cards = data.get("cards") or []
                for card in cards:
                    for size in card.get("sizes") or []:
                        for sku in size.get("skus") or []:
                            if seen.setdefault(str(sku), size.get("chrtID")) != size.get("chrtID"):
                                ambiguous.add(str(sku))
                cur = data.get("cursor") or {}
            except (AttributeError, TypeError) as e:
                raise WBError("карточки: неожиданный ответ ({})".format(type(e).__name__), 200, data)
            if len(cards) < limit or not cur.get("nmID"):
                break
            cursor = {"limit": limit, "updatedAt": cur.get("updatedAt"), "nmID": cur.get("nmID")}
        else:
            raise WBError("карточки: больше {} страниц, курсор не заканчивается".format(max_pages))
        if ambiguous:
            log.warning("баркоды в нескольких размерах, исключены: %s", sorted(ambiguous)[:20])
        return {b: c for b, c in seen.items() if b not in ambiguous and isinstance(c, int)}

    def read_stocks(self, warehouse_id, chrt_ids):
        ids = sorted(set(chrt_ids))
        out = {}
        for i in range(0, len(ids), BATCH):
            data = self._must(self.request("marketplace", "POST", "/api/v3/stocks/{}".format(warehouse_id),
                                           {"chrtIds": ids[i:i + BATCH]}), "чтение остатков")
            try:
                for s in data.get("stocks") or []:
                    out[s["chrtId"]] = s["amount"]
            except (AttributeError, TypeError, KeyError) as e:
                raise WBError("чтение остатков: неожиданный ответ ({})".format(type(e).__name__), 200, data)
        return out

    def update_stocks(self, warehouse_id, items):
        """items: SendItem (chrt_id, amount). Пачки по 1000. Результат по каждой пачке."""
        results, stop = [], ""
        for i in range(0, len(items), BATCH):
            batch = items[i:i + BATCH]
            ids = [it.chrt_id for it in batch]
            if stop:
                results.append(BatchResult(ids, False, None, None, "не отправлено: " + stop))
                continue
            body = {"stocks": [{"chrtId": it.chrt_id, "amount": it.amount} for it in batch]}
            r = self.request("marketplace", "PUT", "/api/v3/stocks/{}".format(warehouse_id), body)
            results.append(BatchResult(ids, r.ok, r.status, r.body, r.error))
            if r.status in STOP_STATUSES or r.status is None or r.status >= 500:
                stop = "предыдущая пачка получила {}".format(r.status or r.error)
        return results
