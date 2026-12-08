"""Ищет значения WB_TOKEN и TG_BOT_TOKEN (если задан) из .env в файлах. Значения никогда не печатаются.

Запуск: .venv/bin/python scripts/leak_check.py [путь ...]   (по умолчанию logs/wb_check)
Выход: «не найден» и код 0, либо «найден» со списком файлов и код 1.
Ищет весь токен и, если это JWT, отдельно его подпись (последнюю часть):
она уникальна и ловит токен, напечатанный не целиком.
"""
import argparse
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


def needles(token):
    found = [token]
    parts = token.split(".")
    if len(parts) == 3 and len(parts[2]) >= 16:
        found.append(parts[2])
    secret = token.split(":", 1)[-1]  # токен бота Telegram: 123456789:секрет
    if ":" in token and len(secret) >= 20:
        found.append(secret)
    return [n.encode() for n in found]


def scan(paths, token):
    hits = []
    pats = needles(token)
    for p in paths:
        files = [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.is_file())
        for f in files:
            data = f.read_bytes()
            if any(n in data for n in pats):
                hits.append(f)
    return hits


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="*", type=Path, default=[ROOT / "logs" / "wb_check"])
    ap.add_argument("--env-file", type=Path, default=ROOT / ".env")
    args = ap.parse_args(argv)
    values = dotenv_values(args.env_file)
    token = (values.get("WB_TOKEN") or "").strip()
    if len(token) < 16:
        print("WB_TOKEN в {} пуст или слишком короткий, проверять нечего".format(args.env_file.name))
        return 2
    bot = (values.get("TG_BOT_TOKEN") or "").strip()  # D18: токен бота ищем так же, если задан
    missing = [p for p in args.paths if not p.exists()]
    if missing:
        print("нет таких путей: {}".format(", ".join(map(str, missing))))
        return 2
    hits = sorted(set(scan(args.paths, token)) | (set(scan(args.paths, bot)) if len(bot) >= 16 else set()))
    if hits:
        print("найден в {} файлах:".format(len(hits)))
        for f in hits:
            print("  " + str(f))
        return 1
    print("не найден")
    return 0


if __name__ == "__main__":
    sys.exit(main())
