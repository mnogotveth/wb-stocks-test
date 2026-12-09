"""Коды маркировки Честного знака (раунд 2, D20).

Задание, для которого WB требует код (requiredMeta содержит "sgtin") и артикул есть в
MARKED_ARTICLES, собираем в поставку и закрепляем за ним код того же размера: GTIN в коде
(01 + 14 цифр) — это баркод размера с ведущим нулём. Каждый код один раз: код записывается
в SQLite до любого вызова WB и больше никуда не идёт. Задание без свободного кода не трогаем:
оно ждёт код и подхватится, когда код появится в файле.
"""
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List

from wbstocks import store
from wbstocks.wb import WBError

log = logging.getLogger("wbstocks.marking")

# GS1 DataMatrix Честного знака: 01 + GTIN(14) + 21 + серийный номер, дальше через GS (0x1D)
# крипто-хвост. Код отправляем как есть, без перевода строки.
CODE_RE = re.compile(r"^01(\d{14})21[\x21-\x7e]+(\x1d[\x21-\x7e]+)*$")
MAX_CODE_LEN = 200
MAX_PUTS = 3  # WB принял код, а чтение его не показывает — столько раз, потом руками
TAG = "маркировка: "


@dataclass
class Codes:
    by_barcode: Dict[str, List[str]] = field(default_factory=dict)  # баркод → коды в порядке файла
    problems: List[tuple] = field(default_factory=list)  # (строка, причина)


def code_barcode(code):
    gtin = CODE_RE.match(code).group(1)
    return gtin[1:] if gtin.startswith("0") else gtin


def read_codes(path):
    """Файл кодов → Codes. Не бросает исключений на кривых данных."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return Codes(problems=[(None, "файла кодов нет: {}".format(path.name))])
    except OSError as e:
        return Codes(problems=[(None, "файл кодов не прочитан: {}".format(type(e).__name__))])
    text = data.decode("utf-8-sig", errors="replace")
    out, seen = Codes(), set()
    for no, raw in enumerate(re.split(r"\r\n|\r|\n", text), start=1):
        code = raw.strip(" \t")
        if not code:
            continue
        if len(code) > MAX_CODE_LEN or not CODE_RE.match(code):
            out.problems.append((no, "непонятный код маркировки {!r}".format(code[:40])))
            continue
        if _key(code) in seen:  # тот же код с крипто-хвостом и без — один код
            out.problems.append((no, "код повторяется, считаем один раз"))
            continue
        seen.add(_key(code))
        out.by_barcode.setdefault(code_barcode(code), []).append(code)
    return out


def free_codes(codes, used):
    """Баркод → свободные коды (ещё не закреплённые ни за одним заданием)."""
    taken = {_key(c) for c in used}
    return {b: [c for c in cs if _key(c) not in taken] for b, cs in codes.by_barcode.items()}


def _key(code):
    """Сам код: 01 + GTIN + 21 + серийный номер, без крипто-хвоста после GS. По нему — «один раз»."""
    return code.split("\x1d")[0]


_shown = _key  # для лога и страницы: без крипто-хвоста


def _has(values, code):
    """Код закреплён: WB может хранить код без крипто-хвоста, поэтому сверяем по части до GS."""
    return any(_shown(code) in v for v in values)


def run_orders(settings, client, conn, apply, problems):
    """Шаг заданий. Возвращает Counter ждущих код заданий по chrtId (для D20, ограничение остатка).

    problems — список, куда добавить строки «не прошло» (Problem из sync). Возвращает также
    признак тревоги: True, если запись в WB по заданиям не удалась.
    """
    from wbstocks.sync import Problem  # sync импортирует этот модуль

    codes = read_codes(settings.marking_path)
    problems += [Problem(TAG + reason, line) for line, reason in codes.problems]
    orders = client.new_orders()
    used = store.used_codes(conn)
    ours = store.marking_orders(conn)
    free = free_codes(codes, used)
    waiting, plan = Counter(), []
    for o in sorted(orders, key=lambda o: o["id"]):  # старые задания первыми
        if "sgtin" not in (o.get("requiredMeta") or []) or o["id"] in ours:
            continue
        skus = [str(s) for s in o.get("skus") or []]
        if o.get("article") not in settings.marked_articles:
            problems.append(Problem(TAG + "WB требует код для задания {} ({}), артикула нет в MARKED_ARTICLES: "
                                    "не трогаем".format(o["id"], o.get("article")), None, ",".join(skus), o.get("chrtId")))
            continue
        barcode = next((b for b in skus if free.get(b)), None)
        if barcode is None:
            waiting[o.get("chrtId")] += 1
            problems.append(Problem(TAG + "задание {} ({}) ждёт код от заказчика: в файле нет свободного кода "
                                    "для баркода {}".format(o["id"], o.get("article"), ", ".join(skus)),
                                    None, ",".join(skus), o.get("chrtId")))
            continue
        plan.append((o, barcode, free[barcode].pop(0)))

    if not apply:
        for o, barcode, code in plan:
            log.info("dry-run: собрал бы задание %s (%s) в поставку с кодом %s", o["id"], o.get("article"), _shown(code))
        return waiting, False
    for o, barcode, code in plan:
        # Сначала резерв в базе, потом WB: после сбоя или перезапуска код не уйдёт второму заданию.
        store.reserve_code(conn, code, o["id"], o.get("warehouseId"), barcode)
    alarm = _process_reserved(client, conn, problems, Problem)
    # Отказы видны на странице каждый проход, а красная тревога — только в проходе, где случились:
    # иначе после одного отказа Telegram (D18) замолчит навсегда.
    for code, order_id, note in store.failed_codes(conn):
        problems.append(Problem(TAG + "задание {}, код {}: {}".format(order_id, _shown(code), note)))
    return waiting, alarm


def _process_reserved(client, conn, problems, Problem):
    """Зарезервированные коды: задание в поставку (если ещё новое), код на задание, проверка чтением."""
    rows = store.reserved(conn)
    if not rows:
        return False
    alarm = False
    statuses = client.order_statuses([oid for _, oid, _ in rows])
    to_add, in_supply = {}, []
    for code, oid, wh in rows:
        st = statuses.get(oid)
        if st == "new":
            to_add.setdefault(wh, []).append((code, oid))
        elif st == "confirm":
            in_supply.append((code, oid))
        elif st == "cancel":  # отменено до закрепления: код в WB не уходил, он снова свободен
            store.release(conn, [oid])
        else:  # уже собрано другим способом или WB не знает задание — руками
            alarm = True
            store.set_code_state(conn, oid, "failed", "задание в статусе {!r}, код не закреплён".format(st))
    for wh, items in to_add.items():
        sid, fresh = store.supply_for(conn, wh), False
        if not sid:
            sid, fresh = client.create_supply("Маркировка, склад {}".format(wh)), True
            store.save_supply(conn, wh, sid)
            log.info("Создана поставка %s для склада %s", sid, wh)
        resp = client.add_to_supply(sid, [oid for _, oid in items])
        if resp.ok:
            in_supply += items
        elif resp.status is not None and resp.status < 500 and resp.status != 429:
            alarm = True
            why = "{} {}".format(resp.status, str(resp.body)[:200])
            if fresh:  # новая поставка и сразу отказ — дело не в поставке, повтор каждую минуту не поможет
                for _, oid in items:
                    store.set_code_state(conn, oid, "failed", "WB не добавил в поставку {}: {}".format(sid, why))
            else:  # старую поставку, скорее всего, закрыли в кабинете: коды свободны, следующий проход создаст новую
                store.release(conn, [oid for _, oid in items])
                store.forget_supply(conn, wh)
                problems.append(Problem(TAG + "поставка {} не принимает задания ({}): коды свободны, "
                                        "следующий проход создаст новую поставку".format(sid, why)))
        else:  # 429, 5xx, сеть: попали ли в поставку — проверим статусом на следующем проходе
            alarm = True
            problems.append(Problem(TAG + "поставка {}: {}, повторим на следующем проходе".format(sid, resp.status or resp.error)))
    if not in_supply:
        return alarm
    on_wb = client.order_codes([oid for _, oid in in_supply])
    put = []
    for code, oid in in_supply:
        have = on_wb.get(oid) or []
        if _has(have, code):
            store.set_code_state(conn, oid, "attached")
        elif have:
            alarm = True
            store.set_code_state(conn, oid, "failed", "на задании уже другой код {}".format(have[0][:40]))
        elif store.bump_attempts(conn, oid) > MAX_PUTS:
            alarm = True
            store.set_code_state(conn, oid, "failed", "код отправляли {} раза, чтение его не показывает".format(MAX_PUTS))
        else:
            resp = client.attach_code(oid, code)
            if resp.ok:
                put.append((code, oid))
            elif resp.status is not None and resp.status < 500 and resp.status != 429:
                alarm = True
                store.set_code_state(conn, oid, "failed", "WB не закрепил код: {} {}".format(
                    resp.status, str(resp.body)[:200]))
            else:
                alarm = True
                problems.append(Problem(TAG + "задание {}: код не закреплён ({}), повторим на следующем проходе"
                                        .format(oid, resp.status or resp.error)))
    if put:
        on_wb = client.order_codes([oid for _, oid in put])
        for code, oid in put:
            if _has(on_wb.get(oid) or [], code):
                store.set_code_state(conn, oid, "attached")
                log.info("Задание %s: код %s закреплён", oid, _shown(code))
            else:  # остаётся reserved: следующий проход перечитает и, если пусто, закрепит снова тот же код
                alarm = True
                problems.append(Problem(TAG + "задание {}: WB принял код, чтение его не показало".format(oid)))
    return alarm


def limit_marked(settings, conn, plans_send, barcode_map, articles, waiting, problems, Problem):
    """D20, ответ пользователя на Q17: остаток маркированного размера — не больше свободных кодов.

    Свободные коды размера = коды файла этого размера минус занятые в базе минус задания, которые
    ждут код. Свободные коды делятся между складами по порядку WB_WAREHOUSES: в сумме не больше кодов.
    plans_send: [(метка склада, [SendItem])], amount меняется на месте.
    """
    if not settings.marked_articles:
        return
    codes = read_codes(settings.marking_path)
    free = free_codes(codes, store.used_codes(conn))
    marked = {c for c, a in articles.items() if a in settings.marked_articles}
    remaining = Counter()
    for barcode, cs in free.items():
        chrt = barcode_map.get(barcode)
        if chrt in marked:
            remaining[chrt] += len(cs)
        elif cs:
            problems.append(Problem(TAG + "код для баркода {} ({}): товара нет в MARKED_ARTICLES, не используем"
                                    .format(barcode, articles.get(chrt, "нет в карточках")), None, barcode, chrt))
    for chrt, n in (waiting or {}).items():
        remaining[chrt] -= n
    if not marked:
        problems.append(Problem(TAG + "артикулов из MARKED_ARTICLES нет в карточках WB"))
    for tag, send in plans_send:
        for item in send:
            if item.chrt_id not in marked:
                continue
            limit = max(0, remaining[item.chrt_id])
            if item.amount > limit:
                problems.append(Problem(tag + TAG + "остаток {} ограничен свободными кодами: {}".format(
                    item.amount, limit), None, ",".join(item.barcodes), item.chrt_id))
                item.amount = limit
            remaining[item.chrt_id] = limit - item.amount
