"""Точка входа: python -m wbstocks [--once] [--dry-run | --apply] [--confirm].

Без --apply ничего не пишет в WB (D10). Явный --dry-run сильнее APPLY=1.
Без --once проход раз в минуту; следующий начинается после окончания предыдущего.
"""
import argparse
import logging
import logging.handlers
import os
import sys
import time
from pathlib import Path

from wbstocks import status, store
from wbstocks.config import ConfigError, load_settings
from wbstocks.masking import MaskingFormatter
from wbstocks.sync import OK_STATUSES, run_pass
from wbstocks.wb import WBClient

INTERVAL = 60
SETTLE_WAIT = 6  # --once на только что изменённом файле: подождать и попробовать ещё раз

log = logging.getLogger("wbstocks")

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def parse_args(argv):
    p = argparse.ArgumentParser(prog="python -m wbstocks", description="Остатки склада → WB FBS")
    p.add_argument("--once", action="store_true", help="один проход и выход")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="ничего не писать в WB (по умолчанию)")
    mode.add_argument("--apply", action="store_true", help="записывать остатки в WB")
    p.add_argument("--confirm", action="store_true",
                   help="разрешить проход, который обнулит больше 30%% товаров (только с --once)")
    p.add_argument("--env-file", type=Path, default=Path(".env"), help="файл настроек")
    args = p.parse_args(argv)
    if args.confirm and not args.once:
        p.error("--confirm только вместе с --once: подтверждение не должно действовать бесконечно")
    return args


def resolve_apply(args, settings):
    if args.dry_run:
        return False
    return bool(args.apply or settings.apply)


def setup_logging(settings):
    """Лог в файл с ротацией и в stderr, оба через маскирующий форматтер.

    Обработчики стоят на корневом логгере: записи httpx и любых других
    библиотек тоже проходят через маскировку и попадают в файл.
    """
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    formatter = MaskingFormatter(LOG_FORMAT, secrets=[settings.token.get()])
    file_handler = logging.handlers.RotatingFileHandler(
        settings.log_dir / "service.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    stderr_handler = logging.StreamHandler(sys.stderr)
    for h in (file_handler, stderr_handler):
        h.setFormatter(formatter)
    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, "_wbstocks", False)]:
        root.removeHandler(old)
        old.close()
    for h in (file_handler, stderr_handler):
        h._wbstocks = True
        root.addHandler(h)
    root.setLevel(settings.log_level)


def main(argv=None, environ=None, client=None, sleep=time.sleep, max_passes=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        settings = load_settings(args.env_file, os.environ if environ is None else environ)
    except ConfigError as e:
        print(str(e), file=sys.stderr)
        return 2
    setup_logging(settings)
    apply = resolve_apply(args, settings)
    log.info(
        "Старт: режим=%s, %s, склад=%s, файл=%s",
        "APPLY (запись в WB)" if apply else "dry-run (без записи)",
        "один проход" if args.once else "раз в минуту",
        settings.warehouse_id,
        settings.stocks_path,
    )
    client = client or WBClient(settings)
    conn = store.connect(settings.db_path)
    # Страница только в режиме цикла, в том же процессе (D12); --once отрабатывает и выходит.
    page = status.start(settings.db_path, settings.status_port) if not args.once and settings.status_port else None
    passes = 0
    try:
        while True:
            started = time.monotonic()
            report = run_pass(settings, client, conn, apply=apply, confirm=args.confirm)
            if args.once and report.status == "skipped":
                sleep(SETTLE_WAIT)
                report = run_pass(settings, client, conn, apply=apply, confirm=args.confirm)
            passes += 1
            if args.once or (max_passes and passes >= max_passes):
                return 0 if report.status in OK_STATUSES else 1
            sleep(max(0.0, INTERVAL - (time.monotonic() - started)))
    except KeyboardInterrupt:
        log.info("Остановлено")
        return 0
    finally:
        if page:
            page.shutdown()
            page.server_close()
        conn.close()
        client.close()
