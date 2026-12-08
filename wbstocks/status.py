"""Страница статуса последнего прохода (п. 8 ТЗ, D12): только 127.0.0.1, только чтение, только stdlib."""
import html
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from wbstocks import store

log = logging.getLogger("wbstocks.status")

HOST = "127.0.0.1"  # D12: наружу не слушаем
# Цикл раз в минуту, но проход с паузами WB по 429 (до 60 с на повтор) идёт несколько минут.
STALE_PASS_SECONDS = 600
SHOW_PROBLEMS = 500
OK_LOOK = {"ok", "dry_run"}
STATUS_TEXT = {
    "ok": "всё отправлено", "dry_run": "dry-run, в WB ничего не записано", "partial": "отправлено или подтверждено не всё",
    "alarm": "тревога, в WB ничего не отправлено",
    "need_confirm": "остановлен, ждёт --confirm", "error": "ошибка, в WB ничего не отправлено",
}

PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="30"><title>Остатки WB</title>
<style>body{{font:15px sans-serif;margin:2em;max-width:70em}}.alarm{{background:#c00;color:#fff;padding:1em;
font-size:1.3em}}td,th{{padding:.2em .8em;text-align:left;border-bottom:1px solid #ddd}}</style></head><body>
<h1>Остатки WB: последний проход</h1>{body}</body></html>"""


def _local(iso):
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d.%m.%Y %H:%M:%S %Z")
    except (TypeError, ValueError):
        return iso


def alarms(p, now):
    """Причины для крупной красной плашки; пусто — всё в порядке."""
    out = []
    if p["status"] not in OK_LOOK:
        out.append("{}: {}".format(STATUS_TEXT.get(p["status"], p["status"]), p["message"]))
    try:
        age = (now - datetime.fromisoformat(p["finished_at"])).total_seconds()
    except (TypeError, ValueError):
        age = None
    if age is None or age > STALE_PASS_SECONDS:
        out.append("последний проход был {} назад: цикл завис, WB долго отвечает или файл всё время "
                   "дописывается".format(
            "неизвестно сколько" if age is None else "{:.0f} мин".format(age / 60)))
    return out


def render(conn, now=None):
    now = now or datetime.now(timezone.utc)
    e = html.escape
    last = store.last_pass(conn, SHOW_PROBLEMS)
    if last is None:
        return PAGE.format(body='<p class="alarm">Проходов ещё не было.</p>')
    p, problems, total = last
    body = "".join('<p class="alarm">{}</p>'.format(e(a)) for a in alarms(p, now))
    # zeroing считается до отправки: «обнулено» правда только для прохода, где WB принял всё.
    zero_label = "Обнулено (было &gt; 0, стало 0)" if p["status"] == "ok" else "Обнулилось бы"
    rows = [
        ("Время", "{} — {}".format(_local(p["started_at"]), _local(p["finished_at"]))),
        ("Режим", "запись в WB" if p["mode"] == "apply" else "dry-run (без записи)"),
        ("Статус", "{} ({})".format(p["status"], STATUS_TEXT.get(p["status"], "?"))),
        ("Сообщение", p["message"] or "—"),
        ("Размеров к отправке", p["to_send"]),
        ("Отправлено", p["sent"]),
        ("Изменено", p["updated"]),
        ("Есть на WB, нет в файле (не трогаем)", "—" if p.get("missing_in_file") is None else p["missing_in_file"]),
    ]
    body += "<table>" + "".join("<tr><th>{}</th><td>{}</td></tr>".format(e(k), e(str(v))) for k, v in rows)
    body += "<tr><th>{}</th><td>{}</td></tr></table>".format(zero_label, p["zeroing"])
    body += "<h2>Не прошло: {}</h2>".format(total)
    if problems:
        body += "<table><tr><th>Строка</th><th>Баркод</th><th>chrtId</th><th>Причина</th></tr>"
        body += "".join("<tr>" + "".join("<td>{}</td>".format(e("" if v is None else str(v))) for v in row) + "</tr>"
                        for row in problems)
        body += "</table>"
        if total > len(problems):
            body += "<p>Показаны первые {} из {}.</p>".format(len(problems), total)
    return PAGE.format(body=body)


class _Handler(BaseHTTPRequestHandler):
    db_path = None

    def do_GET(self):
        # Чужой Host — запрос через DNS rebinding со стороннего сайта: отчёт не отдаём.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):
            return self._send(403, "Только localhost")
        if self.path != "/":
            return self._send(404, "Нет такой страницы")
        try:
            conn = sqlite3.connect(Path(self.db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                page = render(conn)
            finally:
                conn.close()
        except Exception as exc:  # страница не должна ронять цикл
            log.exception("Страница статуса: не удалось прочитать базу")
            return self._send(500, "База недоступна: {}".format(type(exc).__name__))
        self._send(200, page, "text/html")

    def _send(self, code, text, ctype="text/plain"):
        data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        log.debug("http %s", fmt % args)


def start(db_path, port):
    """Запускает страницу в фоновом потоке. Порт занят — None, цикл работает без страницы."""
    handler = type("Handler", (_Handler,), {"db_path": str(db_path)})
    try:
        server = ThreadingHTTPServer((HOST, port), handler)
    except OSError as exc:
        log.error("Страница статуса не запущена: %s:%s недоступен (%s)", HOST, port, exc)
        return None
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="status-page", daemon=True).start()
    log.info("Страница статуса: http://%s:%s/", HOST, server.server_address[1])
    return server
