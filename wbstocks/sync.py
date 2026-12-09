"""Один проход: файл → разбор → chrtId → проверки → отправка или dry-run → SQLite."""
import hashlib
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional

from wbstocks import marking, notify, store
from wbstocks.masking import redact
from wbstocks.stockfile import check_file, looks_truncated, missing_in_file, parse_stocks, resolve_sizes
from wbstocks.wb import STOP_STATUSES, WBError

log = logging.getLogger("wbstocks.sync")

ZEROING_LIMIT = 0.30  # больше этой доли обнулений — ждём --confirm
RECHECK_WAIT = 5  # с: WB мог не успеть применить запись, расхождения перечитываем один раз (D17)
FILE_ALARMS = {"missing", "stale", "future", "empty", "too_big", "unreadable"}  # D1
OK_STATUSES = {"ok", "dry_run", "skipped"}


@dataclass
class Problem:
    reason: str
    line: Optional[int] = None
    barcode: str = ""
    chrt_id: Optional[int] = None


@dataclass
class PassReport:
    mode: str
    started_at: str
    status: str = "ok"
    message: str = ""
    finished_at: str = ""
    file_rows: Optional[int] = None
    to_send: int = 0
    sent: int = 0
    updated: int = 0
    zeroing: int = 0
    missing_in_file: Optional[int] = None  # D8: размеры WB без строки в файле, не трогаем
    problems: List[Problem] = field(default_factory=list)


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_pass(settings, client, conn, apply=False, confirm=False, now=None, sleep=time.sleep):
    r = PassReport("apply" if apply else "dry_run", _now_iso())
    waiting, marking_alarm = None, False
    if settings.marked_articles:  # D20: сначала задания — резерв кодов до расчёта остатков
        try:
            waiting, marking_alarm = marking.run_orders(settings, client, conn, apply, r.problems)
        except Exception as e:  # сбой заданий не останавливает остатки, и наоборот
            log.exception("Задания с маркировкой: сбой")
            marking_alarm = True
            r.problems.append(Problem(redact("{}сбой шага заданий: {}: {}".format(
                marking.TAG, type(e).__name__, e), settings.secrets)))
    try:
        _run(settings, client, conn, r, apply, confirm, time.time() if now is None else now, sleep, waiting)
    except WBError as e:
        r.status, r.message = "error", "WB: {} {}".format(e, str(e.body)[:500] if e.body is not None else "")
    except Exception as e:  # баг или сбой не должны останавливать сервис и терять отчёт
        log.exception("Проход упал")
        r.status, r.message = "error", "внутренняя ошибка: {}: {}".format(type(e).__name__, e)
    if marking_alarm:
        r.message = "; ".join(x for x in (r.message, "маркировка: сбой записи в WB, см. «не прошло»") if x)
        if r.status in OK_STATUSES:
            r.status = "partial"
    r.message = redact(r.message, settings.secrets)
    r.finished_at = _now_iso()
    try:
        store.save_pass(conn, r)
    except Exception:
        log.exception("Не удалось записать проход в базу")
    try:
        notify.on_pass(settings, conn, r)
    except Exception:  # уведомление не должно ронять проход
        log.exception("Уведомление в Telegram: сбой")
    level = logging.INFO if r.status in OK_STATUSES else logging.ERROR
    log.log(level, "Проход %s: %s. %s. К отправке %d, отправлено %d, изменено %d, не прошло %d",
            r.mode, r.status, r.message, r.to_send, r.sent, r.updated, len(r.problems))
    return r


def _run(settings, client, conn, r, apply, confirm, now, sleep, waiting=None):
    fc = check_file(settings.stocks_path, now)
    if not fc.ok:
        # D1: старый или отсутствующий файл — WB не трогаем. Недописанный — ждём следующий проход.
        r.status = "alarm" if fc.status in FILE_ALARMS else "skipped"
        r.message = "{}: {}".format(fc.status, fc.note)
        return

    # Колонка «склад»: каждый склад разбираем отдельно, проверки D4, D11 и D14 — внутри склада.
    known = [n for n, _ in settings.warehouses]
    targets = [(n, w) for n, w in settings.warehouses if w] or [(None, settings.warehouse_id)]
    plans, total = [], 0
    for name, wh in targets:
        parsed = parse_stocks(fc.data, warehouse=name, known=known, default=(wh == settings.warehouse_id))
        tag = "{}: ".format(name) if name else ""
        r.problems += [Problem(tag + x.reason, x.line, x.barcode) for x in parsed.rejected]
        if parsed.error:
            r.status, r.message = "alarm", parsed.error
            return
        total += len(parsed.rows)
        plans.append((name, wh, tag, parsed))
    if not total:
        r.status, r.message = "alarm", "в файле нет ни одной годной строки"
        return
    before = store.last_file_rows(conn)
    if looks_truncated(total, before) and not confirm:
        # file_rows не сохраняем: следующий проход сравнит с нормальным файлом, а не с усохшим.
        # Новый размер файла подтверждается --once --confirm (D14).
        r.status = "alarm"
        r.message = ("файл усох: {} годных строк против {} в прошлый раз. Если так и должно быть: "
                     "python -m wbstocks --once --apply --confirm").format(total, before)
        return
    r.file_rows = total

    ids = {w.get("id") for w in client.warehouses() if isinstance(w, dict) and isinstance(w.get("id"), int)}
    absent = sorted({wh for _, wh, _, _ in plans} - ids)
    if absent:  # D9
        r.status = "error"
        r.message = "склада {} нет среди складов продавца {}".format(
            ", ".join(map(str, absent)), sorted(ids))
        return

    barcode_map = client.barcode_map()
    sends = []
    for name, wh, tag, parsed in plans:
        if wh == settings.warehouse_id:  # D8 считаем по складу по умолчанию: он полный
            r.missing_in_file = missing_in_file(parsed, barcode_map)
        send, rejected = resolve_sizes(parsed, barcode_map)
        r.problems += [Problem(tag + x.reason, x.line, x.barcode) for x in rejected]
        sends.append((wh, tag, send))
    # D21: в выгрузке лежит и то, что уже заказано, но не отгружено (ответ заказчика 09.12.2026).
    # WB уже вычел эти задания, поэтому остаток для WB = выгрузка минус открытые задания размера на складе.
    # Сбой чтения заданий — сбой прохода: писать без вычитания значит откатить заказы.
    open_ = client.open_orders()
    for wh, tag, send in sends:
        for item in send:
            item.amount = max(0, item.amount - open_.get((wh, item.chrt_id), 0))
    # D20: остаток маркированных размеров — не больше свободных кодов, до сравнения с WB.
    marking.limit_marked(settings, conn, [(t, s) for _, t, s in sends], barcode_map,
                         getattr(client, "chrt_articles", {}), waiting, r.problems, Problem)
    work, same = [], []  # (склад, метка, к отправке, изменилось, отпечаток); склады без изменений
    for wh, tag, send in sends:
        if not send:
            continue
        # D21: WB сам уменьшает остаток на заказ. Перезапись неизменённой выгрузки откатила бы заказы,
        # поэтому склад пишем, только если выгрузка по нему (с ограничением по кодам, D20) изменилась.
        digest = hashlib.sha256(repr(sorted((x.chrt_id, x.amount) for x in send)).encode()).hexdigest()
        if digest == store.written_digest(conn, wh) and not confirm:
            same.append(tag or str(wh))
            continue
        current = client.read_stocks(wh, [s.chrt_id for s in send])
        # Нет записи на WB = остаток 0: так и для «изменено», и для «обнуления».
        changed = {s.chrt_id for s in send if (current.get(s.chrt_id) or 0) != s.amount}
        zeroing = sum(1 for s in send if s.amount == 0 and (current.get(s.chrt_id) or 0) > 0)
        r.to_send += len(send)
        r.zeroing += zeroing
        if zeroing / len(send) > ZEROING_LIMIT and not confirm:  # D14, по каждому складу
            r.status = "need_confirm"
            r.message = ("{}проход обнулил бы {} из {} размеров (больше {:.0%}). Проверь файл и запусти "
                         "python -m wbstocks --once --apply --confirm").format(tag, zeroing, len(send), ZEROING_LIMIT)
            return
        work.append((wh, tag, send, changed, digest))
    note = "выгрузка не менялась с последней записи, не пишем: {}".format(", ".join(same)) if same else ""
    if not work:
        r.status, r.message = ("ok", note) if same else (
            "alarm", "нечего отправлять: ни один баркод из файла не сопоставлен с размером WB")
        return
    if not apply:
        r.status = "dry_run"
        r.message = "без --apply ничего не отправлено; изменилось бы {}".format(sum(len(w[3]) for w in work))
        if len(work) > 1:
            r.message += " ({})".format(", ".join("{}{}".format(t, len(c)) for _, t, _, c, _ in work))
        return

    why, unconfirmed = [note] if note else [], 0
    for wh, tag, send, changed, digest in work:
        refused, bad = _write(settings, client, r, wh, tag, send, changed, sleep)
        unconfirmed += bad
        if not refused and not bad:  # записано и подтверждено чтением — до изменения выгрузки не пишем
            store.save_written(conn, wh, digest)
        if refused:
            why.append("{}WB не принял размеров: {}".format(tag, ", ".join(refused)))
    # Причина partial — и для страницы, и для Telegram (D18): без неё тревога пустая.
    if unconfirmed:
        why.append("чтение после записи не подтвердило {} из {} принятых".format(unconfirmed, r.sent))
    r.message = redact("; ".join(why), settings.secrets)
    r.status = "ok" if r.sent == r.to_send and not unconfirmed else "partial"


def _write(settings, client, r, wh, tag, send, changed, sleep):
    """Запись одного склада и проверка чтением (D17). Возвращает (непринятые пачки, неподтверждённых)."""
    by_chrt = {s.chrt_id: s for s in send}

    def problem(reason, c):
        r.problems.append(Problem(tag + reason, None, ",".join(by_chrt[c].barcodes), c))

    accepted, stopped, refused = [], "", []
    for b in client.update_stocks(wh, send):
        if not b.ok and not stopped and (b.status in STOP_STATUSES or b.status is None or b.status >= 500):
            stopped = "запись остановлена: {}".format(b.status or b.error)
        if b.ok:
            r.sent += len(b.chrt_ids)
            accepted.append(b.chrt_ids)
            continue
        reason = "WB {}: {}".format(b.status or b.error, str(b.body)[:300] if b.body is not None else b.error)
        refused.append("{} ({})".format(len(b.chrt_ids), b.status or b.error))
        for c in b.chrt_ids:
            problem(reason, c)

    # Проверка записи: принятые пачки читаем после всех PUT (у WB больше времени применить запись).
    # «Изменено» — только то, что чтение подтвердило. После 429/5xx/сети запросов больше не шлём:
    # каждое чтение с повторами — до 4 минут пауз, а результат будет тем же.
    failed, on_wb, checked = stopped, {}, set()
    for ids in accepted:
        if not failed:
            try:
                on_wb.update(client.read_stocks(wh, ids))
                checked.update(ids)
            except Exception as e:  # любой сбой проверки — «не подтверждено», а не ошибка всего прохода
                failed = "{}: {}".format(type(e).__name__, e)
    late = sorted(c for c in checked if (on_wb.get(c) or 0) != by_chrt[c].amount)
    if late:
        sleep(RECHECK_WAIT)
        try:
            on_wb.update({**dict.fromkeys(late, 0), **client.read_stocks(wh, late)})
        except Exception:
            log.warning("Перечитать %d расхождений не удалось, остаются как есть", len(late), exc_info=True)
    unconfirmed = 0
    for c in (c for ids in accepted for c in ids):
        got = on_wb.get(c) or 0
        if c not in checked or got != by_chrt[c].amount:
            unconfirmed += 1
            problem(redact("WB принял, проверить чтением не удалось ({})".format(failed), settings.secrets)
                    if c not in checked else "WB принял, но остаток не изменился (отправили {}, на WB {})".format(
                        by_chrt[c].amount, got), c)
        elif c in changed:
            r.updated += 1
    return refused, unconfirmed
