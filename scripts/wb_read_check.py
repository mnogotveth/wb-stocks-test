"""Сверка API учебного WB только чтением.

Ничего не пишет в WB: разрешены только методы из READ_ONLY ниже, любой другой
запрос скрипт откажется отправлять. Токен берётся из .env (или окружения),
в выводе и логах заголовок Authorization замаскирован.

Запуск: .venv/bin/python scripts/wb_read_check.py [путь к stocks.csv]
Полные ответы сохраняются в logs/wb_check/ (в git не попадают).
"""
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "logs" / "wb_check"

DEFAULT_URLS = {
    "content": "https://content-api.essentq.ru",
    "marketplace": "https://marketplace-api.essentq.ru",
    "common": "https://common-api.essentq.ru",
}

# (HTTP-метод, хост, шаблон пути). POST здесь только читающие.
READ_ONLY = [
    ("GET", "common", r"/ping"),
    ("GET", "marketplace", r"/ping"),
    ("GET", "content", r"/ping"),
    ("GET", "marketplace", r"/api/v3/warehouses"),
    ("POST", "content", r"/content/v2/get/cards/list"),
    ("POST", "marketplace", r"/api/v3/stocks/\d+"),  # чтение остатков
]


def load_config():
    values = {**dotenv_values(ROOT / ".env"), **os.environ}
    token_key = "WB_TOKEN" if values.get("WB_TOKEN") else None
    if not token_key:
        candidates = [k for k in dotenv_values(ROOT / ".env")
                      if re.search(r"TOKEN|API_KEY|AUTH", k, re.I) and values.get(k)]
        if len(candidates) != 1:
            sys.exit("Не нашёл токен однозначно. Ключи-кандидаты в .env: {}. "
                     "Задай WB_TOKEN.".format(candidates))
        token_key = candidates[0]
    urls = {}
    for name, default in DEFAULT_URLS.items():
        keys = [k for k in values if re.fullmatch(r"(WB_)?{}(_API)?_(URL|BASE_URL|HOST)".format(name), k, re.I)]
        urls[name] = (values[keys[0]] if keys else default).rstrip("/")
    print("Токен из ключа {} (значение не печатаю). Адреса: {}".format(token_key, urls))
    return values[token_key], urls


def mask(headers):
    return {k: ("***" if k.lower() == "authorization" else v) for k, v in headers.items()}


class ReadOnlyClient:
    def __init__(self, token, urls):
        self.urls = urls
        self.http = httpx.Client(timeout=30, headers={"Authorization": token})
        self.n = 0

    def call(self, method, host, path, body=None, auth=True, tag=""):
        if not any(m == method and h == host and re.fullmatch(p, path) for m, h, p in READ_ONLY):
            raise RuntimeError("Не в белом списке чтения: {} {} {}".format(method, host, path))
        headers = None if auth else {"Authorization": ""}
        for attempt in range(5):
            resp = self.http.request(method, self.urls[host] + path, json=body, headers=headers)
            if resp.status_code == 429 or resp.status_code >= 500:
                wait = float(resp.headers.get("X-Ratelimit-Retry") or 2 ** attempt)
                rl = {k: v for k, v in resp.headers.items() if k.lower().startswith("x-ratelimit")}
                print("  {} -> {} {}, жду {} с".format(path, resp.status_code, rl, wait))
                time.sleep(min(wait, 65))
                continue
            break
        self.n += 1
        rl = {k: v for k, v in resp.headers.items() if k.lower().startswith("x-ratelimit")}
        try:
            data = resp.json()
        except ValueError:
            data = resp.text
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "{:03d}_{}.json".format(self.n, tag or path.strip("/").replace("/", "_"))).write_text(
            json.dumps({"request": {"method": method, "url": str(resp.request.url),
                                    "headers": mask(dict(resp.request.headers)), "body": body},
                        "status": resp.status_code, "headers": dict(resp.headers), "body": data},
                       ensure_ascii=False, indent=1))
        print("{} {}{} -> {} {}".format(method, host, path, resp.status_code, rl or ""))
        return resp.status_code, data


def short(data, n=600):
    s = json.dumps(data, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + "…"


def file_barcodes(path):
    raw = Path(path).read_bytes().decode("utf-8-sig", errors="replace")
    out = []
    for line in raw.splitlines()[1:]:
        bc = line.split(";")[0].strip()
        if bc.isdigit():
            out.append(bc)
    return out


def stocks_by_warehouse(c, csv_path):
    """Остатки по всем найденным chrtId на каждом складе. Карточки берутся из прошлого прогона."""
    cards = []
    for f in sorted(OUT.glob("*_cards_p*.json")):
        cards += json.loads(f.read_text())["body"].get("cards", [])
    chrts = sorted({s["chrtID"] for card in cards for s in card.get("sizes", [])
                    if set(s.get("skus") or []) & set(file_barcodes(csv_path))})
    warehouses = json.loads(sorted(OUT.glob("*_warehouses.json"))[-1].read_text())["body"]
    print("chrtId из файла, найденных в карточках: {}".format(len(chrts)))
    for wh in warehouses:
        got = []
        for i in range(0, len(chrts), 1000):
            code, data = c.call("POST", "marketplace", "/api/v3/stocks/{}".format(wh["id"]),
                                {"chrtIds": chrts[i:i + 1000]}, tag="stocks_wh{}_{}".format(wh["id"], i))
            if code != 200:
                print("   ", short(data, 300))
                break
            got += data.get("stocks", [])
        print("   склад {} {}: позиций с остатком {}, из них 0: {}, сумма: {}".format(
            wh["id"], wh["name"], len(got), sum(1 for s in got if s["amount"] == 0),
            sum(s["amount"] for s in got)))


def main():
    if sys.argv[1:2] == ["stocks"]:
        token, urls = load_config()
        stocks_by_warehouse(ReadOnlyClient(token, urls), ROOT / "exchange" / "stocks.csv")
        return
    csv_path = sys.argv[1] if len(sys.argv) > 1 else ROOT / "exchange" / "stocks.csv"
    token, urls = load_config()
    c = ReadOnlyClient(token, urls)

    print("\n== 1. ping и проверка 401 без токена")
    for host in ("common", "marketplace", "content"):
        code, data = c.call("GET", host, "/ping", tag="ping_" + host)
        print("  ", short(data, 200))
    code, data = c.call("GET", "marketplace", "/api/v3/warehouses", auth=False, tag="warehouses_noauth")
    print("   без токена:", code, short(data, 300))

    print("\n== 2. Склады продавца")
    code, warehouses = c.call("GET", "marketplace", "/api/v3/warehouses", tag="warehouses")
    print("   ", short(warehouses, 1500))
    if code != 200 or not warehouses:
        sys.exit("Склады не получены, дальше не иду.")

    print("\n== 3. Список карточек (постранично)")
    cursor = {"limit": 100}
    cards = []
    for page in range(200):
        body = {"settings": {"cursor": cursor, "filter": {"withPhoto": -1}}}
        code, data = c.call("POST", "content", "/content/v2/get/cards/list", body, tag="cards_p{}".format(page))
        if code != 200:
            print("   ", short(data))
            break
        batch = data.get("cards", [])
        cards += batch
        cur = data.get("cursor", {})
        if page == 0 and batch:
            print("   пример размера:", short(batch[0].get("sizes"), 500))
            print("   cursor:", cur)
        if len(batch) < cursor["limit"] or not cur.get("nmID"):
            break
        cursor = {"limit": 100, "updatedAt": cur.get("updatedAt"), "nmID": cur.get("nmID")}
        time.sleep(0.7)
    by_barcode = {}
    chrt_with_many = 0
    for card in cards:
        for size in card.get("sizes", []):
            skus = size.get("skus") or []
            if len(skus) > 1:
                chrt_with_many += 1
            for sku in skus:
                by_barcode.setdefault(sku, []).append(size.get("chrtID"))
    print("   карточек: {}, баркодов в карточках: {}, размеров с >1 баркодом: {}".format(
        len(cards), len(by_barcode), chrt_with_many))
    bcs = file_barcodes(csv_path)
    found = [b for b in set(bcs) if b in by_barcode]
    ambiguous = [b for b in found if len(set(by_barcode[b])) > 1]
    print("   баркодов в файле: {}, найдено в карточках: {}, не найдено: {}, баркод в нескольких chrtID: {}".format(
        len(set(bcs)), len(found), len(set(bcs)) - len(found), len(ambiguous)))
    print("   примеры не найденных:", [b for b in set(bcs) if b not in by_barcode][:5])

    print("\n== 4. Чтение остатков (POST /api/v3/stocks/{id}, только чтение)")
    wh_id = warehouses[0]["id"]
    chrts = [by_barcode[b][0] for b in found[:5]]
    code, data = c.call("POST", "marketplace", "/api/v3/stocks/{}".format(wh_id), {"chrtIds": chrts}, tag="stocks_chrt")
    print("   по chrtIds:", short(data))
    code, data = c.call("POST", "marketplace", "/api/v3/stocks/{}".format(wh_id), {"skus": found[:5]}, tag="stocks_skus")
    print("   по skus (баркоды):", short(data))
    all_chrts = [by_barcode[b][0] for b in found]
    if len(all_chrts) > 1000:
        code, data = c.call("POST", "marketplace", "/api/v3/stocks/{}".format(wh_id), {"chrtIds": all_chrts[:1001]}, tag="stocks_1001")
        print("   1001 chrtIds:", code, short(data, 300))
        code, data = c.call("POST", "marketplace", "/api/v3/stocks/{}".format(wh_id), {"chrtIds": all_chrts[:1000]}, tag="stocks_1000")
        print("   1000 chrtIds:", code, "позиций в ответе:", len((data or {}).get("stocks", [])) if isinstance(data, dict) else short(data, 300))
    code, data = c.call("POST", "marketplace", "/api/v3/stocks/1", {"chrtIds": chrts[:1]}, tag="stocks_badwh")
    print("   чужой склад 1:", code, short(data, 300))

    print("\nВсего запросов: {}. Полные ответы: {}".format(c.n, OUT))


if __name__ == "__main__":
    main()
