import logging

import pytest

from wbstocks import cli


def run(argv, env, tmp_path):
    return cli.main(argv + ["--env-file", str(tmp_path / "absent.env")], environ=env)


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
    assert run(argv + ["--once"], {**base_env, "APPLY": env_apply}, tmp_path) == 0
    line = started_line(tmp_path)
    assert "режим=" + expected in line
    assert "один проход" in line


def test_without_once_mentions_loop(base_env, tmp_path):
    assert run([], base_env, tmp_path) == 0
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
    assert run(["--once", "--apply"], base_env, tmp_path) == 0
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
    assert run(["--once"], base_env, tmp_path) == 0
    logging.getLogger("httpx").warning("headers=%s", {"Authorization": fake_token})
    flush_handlers()
    text = (tmp_path / "logs" / "service.log").read_text(encoding="utf-8")
    assert "httpx" in text
    assert fake_token not in text
    assert fake_token not in capsys.readouterr().err


def test_broken_log_call_does_not_leak(base_env, tmp_path, fake_token, capsys, monkeypatch):
    """Не хватает аргумента для %s: в stderr не должны уйти сырые args."""
    assert run(["--once"], base_env, tmp_path) == 0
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
