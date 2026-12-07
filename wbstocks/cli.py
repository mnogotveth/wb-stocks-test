"""Точка входа: python -m wbstocks [--once] [--dry-run | --apply].

Без --apply ничего не пишет в WB (D10). Явный --dry-run сильнее APPLY=1.
"""
import argparse
import logging
import logging.handlers
import os
import sys
from pathlib import Path

from wbstocks.config import ConfigError, load_settings
from wbstocks.masking import MaskingFormatter

log = logging.getLogger("wbstocks")

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def parse_args(argv):
    p = argparse.ArgumentParser(prog="python -m wbstocks", description="Остатки склада → WB FBS")
    p.add_argument("--once", action="store_true", help="один проход и выход")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="ничего не писать в WB (по умолчанию)")
    mode.add_argument("--apply", action="store_true", help="записывать остатки в WB")
    p.add_argument("--env-file", type=Path, default=Path(".env"), help="файл настроек")
    return p.parse_args(argv)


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


def main(argv=None, environ=None):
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
    log.warning("Проход ещё не реализован: сервис только проверил настройки")
    return 0
