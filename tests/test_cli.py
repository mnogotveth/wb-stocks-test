import logging

import pytest

from wbstocks import cli


def run(argv, env, tmp_path):
    # Файла выгрузки в tmp нет: проход заканчивается тревогой до любых запросов к WB.
    return cli.main(argv + ["--env-file", str(tmp_path / "absent.env")], environ=env,
                    sleep=lambda s: None, max_passes=2)


def flush_handlers():
    for h in logging.getLogger().handlers:
        h.flush()


def started_line(tmp_path):
    text = (tmp_path / "logs" / "service.log").read_text(encoding="utf-8")
    return [l for l in text.splitlines() if "Старт" in l][-1]


@pytest.mark.parametrize("argv,env_apply,expected", [
    ([], "", "dry-run"),
    (["--dry-run"], "", "dry-run"),
    (["--apply"], "", "APPLY"),
    ([], "1", "APPLY"),
    (["--dry-run"], "1", "dry-run"),  # явный --dry-run сильнее APPLY=1
])
def test_mode(argv, env_apply, expected, base_env, tmp_path):
    assert run(argv + ["--once"], {**base_env, "APPLY": env_apply}, tmp_path) == 1  # файла нет → тревога
    line = started_line(tmp_path)
    assert "режим=" + expected in line
    assert "один проход" in line


def test_without_once_mentions_loop(base_env, tmp_path):
    assert run([], base_env, tmp_path) == 1  # файла нет → тревога
    assert "раз в минуту" in started_line(tmp_path)


def test_dry_run_and_apply_conflict(base_env, tmp_path):
    with pytest.raises(SystemExit) as e:
        run(["--dry-run", "--apply"], base_env, tmp_path)
    assert e.value.code == 2


def test_bad_config_exit_2_without_token(base_env, tmp_path, capsys, fake_token):
    env = {**base_env, "WB_WAREHOUSE_ID": ""}
    assert run(["--once"], env, tmp_path) == 2
    err = capsys.readouterr().err
    assert "WB_WAREHOUSE_ID" in err
    assert fake_token not in err


def test_log_file_never_contains_token(base_env, tmp_path, fake_token, capsys):
    assert run(["--once", "--apply"], base_env, tmp_path) == 1  # файла нет → тревога
    logger = logging.getLogger("wbstocks.http")
    logger.info("PUT headers=%s", {"Authorization": fake_token})
    logger.error("сырой токен %s", fake_token)
    flush_handlers()
    text = (tmp_path / "logs" / "service.log").read_text(encoding="utf-8")
    assert "PUT headers" in text and "сырой токен" in text
    assert fake_token not in text
    assert fake_token not in capsys.readouterr().err


def test_foreign_logger_goes_through_masking(base_env, tmp_path, fake_token, capsys):
    """Записи сторонних библиотек (httpx и т.п.) тоже маскируются и попадают в файл."""
    assert run(["--once"], base_env, tmp_path) == 1  # файла нет → тревога
    logging.getLogger("httpx").warning("headers=%s", {"Authorization": fake_token})
    flush_handlers()
    text = (tmp_path / "logs" / "service.log").read_text(encoding="utf-8")
    assert "httpx" in text
    assert fake_token not in text
    assert fake_token not in capsys.readouterr().err


def test_broken_log_call_does_not_leak(base_env, tmp_path, fake_token, capsys, monkeypatch):
    """Не хватает аргумента для %s: в stderr не должны уйти сырые args."""
    assert run(["--once"], base_env, tmp_path) == 1  # файла нет → тревога
    root = logging.getLogger()
    # Как в проде: только обработчики сервиса. Обработчик pytest сам пробрасывает ошибки логирования.
    monkeypatch.setattr(root, "handlers", [h for h in root.handlers if getattr(h, "_wbstocks", False)])
    logging.getLogger("wbstocks.http").info(
        "PUT %s headers=%s body=%s", "https://x", {"Authorization": fake_token})
    flush_handlers()
    text = (tmp_path / "logs" / "service.log").read_text(encoding="utf-8")
    assert "ОШИБКА ФОРМАТИРОВАНИЯ ЛОГА" in text
    assert fake_token not in text
    assert fake_token not in capsys.readouterr().err


def test_repeated_setup_keeps_foreign_handlers(base_env, tmp_path):
    sentinel = logging.NullHandler()
    root = logging.getLogger()
    root.addHandler(sentinel)
    try:
        run(["--once"], base_env, tmp_path)
        run(["--once"], base_env, tmp_path)
        ours = [h for h in root.handlers if getattr(h, "_wbstocks", False)]
        assert len(ours) == 2
        assert sentinel in root.handlers
    finally:
        root.removeHandler(sentinel)


def test_confirm_requires_once(base_env, tmp_path):
    with pytest.raises(SystemExit) as e:
        run(["--apply", "--confirm"], base_env, tmp_path)
    assert e.value.code == 2


def test_alarm_saved_to_db(base_env, tmp_path):
    import sqlite3
    run(["--once"], base_env, tmp_path)
    row = sqlite3.connect(base_env["DB_PATH"]).execute("SELECT mode, status, message FROM passes").fetchone()
    assert row[0] == "dry_run" and row[1] == "alarm" and "missing" in row[2]


def _fresh_file(tmp_path, age):
    import os, time
    (tmp_path / "exchange").mkdir(exist_ok=True)
    p = tmp_path / "exchange" / "stocks.csv"
    p.write_text("2000000000001;5\n")
    t = time.time() - age
    os.utime(p, (t, t))


def test_loop_survives_unexpected_error(base_env, tmp_path):
    import sqlite3
    _fresh_file(tmp_path, 60)

    class C:
        def warehouses(self):
            raise RuntimeError("bug")

        def close(self):
            pass

    code = cli.main(["--env-file", str(tmp_path / "absent.env")], environ=base_env,
                    client=C(), sleep=lambda s: None, max_passes=2)
    assert code == 1
    rows = sqlite3.connect(base_env["DB_PATH"]).execute("SELECT status FROM passes").fetchall()
    assert rows == [("error",), ("error",)]  # оба прохода состоялись и записаны


def test_once_waits_for_settling_file(base_env, tmp_path, monkeypatch):
    import sqlite3, time
    _fresh_file(tmp_path, 0)
    real_time = time.time
    waited = []

    def fake_sleep(s):
        waited.append(s)
        monkeypatch.setattr(time, "time", lambda: real_time() + s)

    run_code = cli.main(["--once", "--env-file", str(tmp_path / "absent.env")], environ=base_env,
                        client=type("C", (), {"warehouses": lambda self: [], "close": lambda self: None})(),
                        sleep=fake_sleep)
    statuses = [r[0] for r in sqlite3.connect(base_env["DB_PATH"]).execute("SELECT status FROM passes")]
    assert waited == [cli.SETTLE_WAIT]
    assert statuses == ["skipped", "error"]  # второй проход дошёл до WB (склада нет → error)
    assert run_code == 1
