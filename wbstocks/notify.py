"""Уведомление в Telegram: один раз, когда тревога началась, и один раз, когда прошла (D18).

Выключено, пока не заданы TG_BOT_TOKEN и TG_CHAT_ID. Отправленное состояние хранится в SQLite:
нет повторов каждую минуту, а если Telegram был недоступен, следующий проход отправит снова.
"""
import logging

import httpx

from wbstocks import store

log = logging.getLogger("wbstocks.notify")

API = "https://api.telegram.org/bot{}/sendMessage"
ALARM_STATUSES = {"alarm", "need_confirm", "error", "partial"}  # как красная плашка на странице (D12)
TIMEOUT = 5.0
TRANSPORT = None  # тесты подменяют на httpx.MockTransport


def on_pass(settings, conn, r):
    if not settings.tg_token.get() or r.status == "skipped":  # skipped — файл дописывается, это не новость
        return
    alarm = r.status in ALARM_STATUSES
    if store.notified_alarm(conn) == alarm:
        return
    text = ("WB остатки: ТРЕВОГА. Проход {} ({}): {}" if alarm else
            "WB остатки: тревога прошла. Проход {} ({}). {}").format(r.status, r.mode, r.message or "")
    try:
        with httpx.Client(timeout=TIMEOUT, transport=TRANSPORT) as client:
            client.post(API.format(settings.tg_token.get()),
                        json={"chat_id": settings.tg_chat_id, "text": text[:4000]}).raise_for_status()
    except Exception as e:  # Telegram недоступен — проход не падает, попробуем на следующем
        # Код и description ответа (например, «chat not found») токена не содержат; URL с токеном не пишем.
        resp = getattr(e, "response", None)
        detail = "{} {}".format(resp.status_code, resp.text[:200]) if resp is not None else type(e).__name__
        log.error("Telegram: уведомление не отправлено (%s), повторим на следующем проходе", detail)
        return
    store.set_notified_alarm(conn, alarm)
    log.info("Telegram: отправлено «%s»", "тревога" if alarm else "тревога прошла")
