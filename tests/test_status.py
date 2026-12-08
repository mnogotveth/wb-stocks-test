import http.client
import socket
from datetime import datetime, timedelta, timezone

import pytest

from wbstocks import cli, status, store
from wbstocks.config import ConfigError, load_settings
from wbstocks.sync import PassReport, Problem

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def save(conn, status_="ok", mode="apply", message="", ago=30, problems=(), **counts):
    t = (NOW - timedelta(seconds=ago)).isoformat(timespec="seconds")
    r = PassReport(mode, t, status=status_, message=message, finished_at=t, problems=list(problems), **counts)
    store.save_pass(conn, r)


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "db.sqlite")
    yield c
    c.close()


def test_no_passes_yet(conn):
    assert "Проходов ещё не было" in status.render(conn, NOW)


def test_ok_pass_shows_counts_without_alarm(conn):
    save(conn, status_="partial", ago=600)  # старый проход не должен влиять: показываем последний
    save(conn, to_send=2850, sent=2850, updated=17, zeroing=3)
    page = status.render(conn, NOW)
    assert 'class="alarm"' not in page
    for text in ("запись в WB", "всё отправлено", "<td>2850</td>", "<td>17</td>", "<td>3</td>", "Не прошло: 0"):
        assert text in page


def test_dry_run_labels(conn):
    save(conn, status_="dry_run", mode="dry_run", zeroing=5)
    page = status.render(conn, NOW)
    assert 'class="alarm"' not in page
    assert "dry-run (без записи)" in page and "Обнулилось бы" in page


@pytest.mark.parametrize("st,msg", [
    ("alarm", "stale: файл не обновлялся 75 мин"),
    ("alarm", "missing: файла нет"),
    ("need_confirm", "проход обнулил бы 900 из 2850 размеров"),
    ("error", "WB: 401"),
    ("partial", "WB 409"),
])
def test_alarm_for_bad_status(conn, st, msg):
    save(conn, status_=st, message=msg)
    page = status.render(conn, NOW)
    assert page.count('class="alarm"') == 1
    assert msg in page.split('class="alarm">')[1].split("</p>")[0]


def test_skipped_does_not_hide_previous_pass(conn):
    save(conn, status_="need_confirm", ago=90, message="проход обнулил бы 900 из 2850 размеров",
         problems=[Problem("кривая", 3, "abc")])
    save(conn, status_="skipped", ago=30, message="settling: файл только что изменён")
    page = status.render(conn, NOW)
    assert 'class="alarm"' in page and "обнулил бы 900" in page and "Не прошло: 1" in page


def test_endless_skipped_is_alarm(conn):
    save(conn, ago=3700)
    for ago in range(3600, 0, -60):
        save(conn, status_="skipped", ago=ago)
    assert "файл всё время дописывается" in status.render(conn, NOW)


def test_only_skipped_counts_as_no_passes(conn):
    save(conn, status_="skipped")
    assert "Проходов ещё не было" in status.render(conn, NOW)


@pytest.mark.parametrize("st", ["need_confirm", "partial", "error"])
def test_zeroing_not_claimed_unless_ok(conn, st):
    save(conn, status_=st, to_send=2850, zeroing=900)
    page = status.render(conn, NOW)
    assert "Обнулено" not in page and "Обнулилось бы" in page


def test_alarm_when_loop_stopped(conn):
    save(conn, ago=status.STALE_PASS_SECONDS + 60)
    page = status.render(conn, NOW)
    assert 'class="alarm"' in page and "цикл завис" in page
    save(conn, ago=status.STALE_PASS_SECONDS - 60)
    assert 'class="alarm"' not in status.render(conn, NOW)


def test_problems_listed_and_escaped(conn):
    evil = '<script>alert(1)</script>'
    save(conn, status_="partial", message=evil, problems=[
        Problem("баркода нет в карточках WB", 7, evil),
        Problem("WB 409: <b>x</b>", None, "2000000000017", 12345),
    ])
    page = status.render(conn, NOW)
    assert "<script>" not in page and "<b>x</b>" not in page
    assert "&lt;script&gt;" in page and "Не прошло: 2" in page
    assert "<td>7</td>" in page and "<td>12345</td>" in page


def test_problems_truncated(conn, monkeypatch):
    monkeypatch.setattr(status, "SHOW_PROBLEMS", 3)
    save(conn, status_="partial", problems=[Problem("кривая", i, str(i)) for i in range(10)])
    page = status.render(conn, NOW)
    assert "Не прошло: 10" in page and "Показаны первые 3 из 10" in page
    assert page.count("кривая") == 3


def get(port, path="/", host="127.0.0.1"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", path, headers={"Host": "{}:{}".format(host, port)})
    resp = c.getresponse()
    body = resp.read().decode("utf-8")
    c.close()
    return resp.status, body


@pytest.fixture
def server(tmp_path, conn):
    save(conn, ago=0, to_send=5, sent=5, updated=5)
    srv = status.start(tmp_path / "db.sqlite", 0)
    yield srv
    srv.shutdown()
    srv.server_close()


def test_server_serves_page_only_on_localhost(server):
    assert server.server_address[0] == "127.0.0.1"
    port = server.server_address[1]
    code, body = get(port)
    assert code == 200 and "Остатки WB" in body and "<td>5</td>" in body
    assert get(port, host="localhost")[0] == 200
    assert get(port, host="evil.example")[0] == 403  # DNS rebinding
    assert get(port, "/admin")[0] == 404


def test_server_broken_db_gives_500_not_crash(tmp_path):
    srv = status.start(tmp_path / "nope" / "absent.sqlite", 0)
    try:
        code, body = get(srv.server_address[1])
        assert code == 500 and "База недоступна" in body
    finally:
        srv.shutdown()
        srv.server_close()


def test_busy_port_does_not_raise(tmp_path):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        assert status.start(tmp_path / "db.sqlite", s.getsockname()[1]) is None
    finally:
        s.close()


@pytest.mark.parametrize("argv,expected", [([], 1), (["--once"], 0)])
def test_cli_starts_page_only_in_loop(argv, expected, base_env, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(status, "start", lambda db, port: calls.append(port))
    env = {**base_env, "STATUS_PORT": "8099"}
    cli.main(argv + ["--env-file", str(tmp_path / "absent.env")], environ=env, sleep=lambda s: None, max_passes=1)
    assert calls == [8099] * expected


def test_cli_stops_page_on_exit(base_env, tmp_path, monkeypatch):
    stopped = []

    class Page:
        def shutdown(self):
            stopped.append("stop")

        def server_close(self):
            stopped.append("close")

    monkeypatch.setattr(status, "start", lambda db, port: Page())
    cli.main(["--env-file", str(tmp_path / "absent.env")], environ={**base_env, "STATUS_PORT": "8099"},
             sleep=lambda s: None, max_passes=1)
    assert stopped == ["stop", "close"]


@pytest.mark.parametrize("raw,port", [(None, 8080), ("0", 0), ("8081", 8081)])
def test_status_port_setting(base_env, raw, port):
    env = {k: v for k, v in base_env.items() if k != "STATUS_PORT"}
    if raw is not None:
        env["STATUS_PORT"] = raw
    assert load_settings(None, env).status_port == port


@pytest.mark.parametrize("raw", ["abc", "-1", "70000", "80 80"])
def test_status_port_bad(base_env, raw):
    with pytest.raises(ConfigError, match="STATUS_PORT"):
        load_settings(None, {**base_env, "STATUS_PORT": raw})


def test_missing_in_file_row(conn):
    row = "<th>Есть на WB, нет в файле (не трогаем)</th><td>{}</td>"
    save(conn, missing_in_file=35)
    assert row.format(35) in status.render(conn, NOW)
    save(conn, missing_in_file=0)  # 0 — посчитано, а не «неизвестно»
    assert row.format(0) in status.render(conn, NOW)
    save(conn, status_="alarm", message="missing: файла нет")  # до карточек не дошли
    assert row.format("—") in status.render(conn, NOW)


def test_page_on_database_without_counter_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite"
    c = sqlite3.connect(str(path))
    c.executescript(store.SCHEMA.replace(",\n    missing_in_file INTEGER", ""))  # схема до D8
    assert "missing_in_file" not in {row[1] for row in c.execute("PRAGMA table_info(passes)")}
    c.execute("INSERT INTO passes (started_at, finished_at, mode, status, message, to_send, sent, updated,"
              " zeroing, problems) VALUES (?, ?, 'apply', 'ok', 'x', 1, 1, 1, 0, 0)", (NOW.isoformat(),) * 2)
    c.commit()
    # Страница базу не мигрирует: на старой схеме счётчик «неизвестно», без падения.
    assert "<th>Есть на WB, нет в файле (не трогаем)</th><td>—</td>" in status.render(c, NOW)
    c.close()
