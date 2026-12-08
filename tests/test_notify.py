"""Уведомления в Telegram (D18). Настоящий Telegram не вызывается: httpx.MockTransport."""
import json
import logging
import os
import sqlite3

import httpx
import pytest

from wbstocks import cli, notify, store
from wbstocks.config import ConfigError, load_settings
from wbstocks.sync import PassReport, run_pass

BOT = "123456789:AAFakeBotTokenForTests_abcdefghijkl"
NOW = 1_800_000_000.0


@pytest.fixture
def tg(base_env, tmp_path, monkeypatch):
    """Настройки с включённым Telegram, база и журнал отправленных сообщений."""
    sent, fail = [], {"mode": None}

    def handler(req):
        if fail["mode"] == "network":
            raise httpx.ConnectError("нет сети")
        if fail["mode"] == "401":
            return httpx.Response(401, json={"ok": False})
        sent.append((str(req.url), json.loads(req.content)))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(notify, "TRANSPORT", httpx.MockTransport(handler))
    s = load_settings(environ={**base_env, "TG_BOT_TOKEN": BOT, "TG_CHAT_ID": "-1001234"})
    conn = store.connect(s.db_path)
    yield s, conn, sent, fail
    conn.close()


def report(status, message=""):
    return PassReport("apply", "t", status=status, message=message, finished_at="t")


def test_once_on_start_once_on_end(tg):
    s, conn, sent, _ = tg
    for st in ["ok", "alarm", "alarm", "need_confirm", "skipped", "partial", "ok", "dry_run", "ok"]:
        notify.on_pass(s, conn, report(st, "stale: файл не обновлялся 75 мин" if st == "alarm" else ""))
    texts = [body["text"] for _, body in sent]
    assert len(texts) == 2  # началась и прошла, без повторов каждую минуту
    assert "ТРЕВОГА" in texts[0] and "alarm" in texts[0] and "75 мин" in texts[0]
    assert "тревога прошла" in texts[1]
    assert sent[0][0] == "https://api.telegram.org/bot{}/sendMessage".format(BOT)
    assert sent[0][1]["chat_id"] == "-1001234"


def test_disabled_by_default(base_env, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "TRANSPORT", httpx.MockTransport(lambda req: calls.append(req)))
    s = load_settings(environ=base_env)
    conn = store.connect(s.db_path)
    notify.on_pass(s, conn, report("alarm"))
    assert calls == [] and s.tg_token.get() == ""


@pytest.mark.parametrize("mode", ["network", "401"])
def test_telegram_down_retried_next_pass(tg, mode, caplog):
    s, conn, sent, fail = tg
    fail["mode"] = mode
    notify.on_pass(s, conn, report("alarm"))  # не бросает
    assert sent == [] and "не отправлено" in caplog.text
    fail["mode"] = None
    notify.on_pass(s, conn, report("alarm"))  # Telegram ожил — сообщение о той же тревоге уходит
    assert len(sent) == 1 and "ТРЕВОГА" in sent[0][1]["text"]


def test_state_survives_restart(tg):
    s, conn, sent, _ = tg
    notify.on_pass(s, conn, report("alarm"))
    again = store.connect(s.db_path)  # новый процесс, например следующий --once
    notify.on_pass(s, again, report("alarm"))
    again.close()
    assert len(sent) == 1


def test_pass_with_telegram_down_does_not_fail(tg):
    s, conn, sent, fail = tg
    fail["mode"] = "network"
    r = run_pass(s, client=None, conn=conn, apply=False)  # файла нет — тревога до любых запросов к WB
    assert r.status == "alarm" and sent == []
    assert conn.execute("SELECT status FROM passes").fetchone() == ("alarm",)


@pytest.mark.parametrize("token,chat", [(BOT, ""), ("", "-1001234")])
def test_settings_need_both(base_env, token, chat):
    with pytest.raises(ConfigError, match="TG_BOT_TOKEN и TG_CHAT_ID") as e:
        load_settings(environ={**base_env, "TG_BOT_TOKEN": token, "TG_CHAT_ID": chat})
    assert BOT not in str(e.value)


def test_bot_token_masked_in_log(tg, tmp_path):
    s, conn, sent, fail = tg
    cli.setup_logging(s)
    fail["mode"] = "401"
    notify.on_pass(s, conn, report("alarm"))
    logging.getLogger("httpx").info("HTTP Request: POST %s", notify.API.format(BOT))
    logging.getLogger("wbstocks").error("в сообщении %s", BOT)
    for h in logging.getLogger().handlers:
        h.flush()
    text = (tmp_path / "logs" / "service.log").read_text(encoding="utf-8")
    assert "не отправлено" in text and "bot***/sendMessage" in text
    assert BOT not in text and BOT.split(":")[1] not in text


def test_notify_failure_does_not_break_pass(tg, monkeypatch):
    s, conn, sent, _ = tg

    def boom(*a):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(store, "notified_alarm", boom)
    r = run_pass(s, client=None, conn=conn)  # файла нет — тревога
    assert r.status == "alarm" and sent == []


def test_telegram_error_detail_in_log(tg, caplog):
    s, conn, sent, fail = tg
    fail["mode"] = "401"
    notify.on_pass(s, conn, report("alarm"))
    assert "401" in caplog.text and '"ok": false' in caplog.text.replace(":false", ": false")


def test_bot_token_not_in_config_error(base_env):
    with pytest.raises(ConfigError) as e:
        load_settings(environ={**base_env, "TG_BOT_TOKEN": BOT, "TG_CHAT_ID": "1", "STATUS_PORT": BOT})
    assert "STATUS_PORT" in str(e.value) and BOT not in str(e.value)


def test_bot_token_not_in_pass_message(tg):
    s, conn, _, _ = tg
    s.exchange_dir.mkdir(parents=True, exist_ok=True)
    s.stocks_path.write_text("2000000000017;5\n")
    os.utime(s.stocks_path, (NOW - 60, NOW - 60))

    class Boom:
        def warehouses(self):
            raise RuntimeError("bug " + BOT)
    r = run_pass(s, Boom(), conn, now=NOW)
    assert r.status == "error" and "bug" in r.message and BOT not in r.message
