#!/bin/sh
# Запуск одной командой: .venv и зависимости при первом запуске, потом сервис.
#   ./run.sh                   цикл раз в минуту + страница http://127.0.0.1:8080/ (без --apply — dry-run, D10)
#   ./run.sh --apply           цикл с записью в WB
#   ./run.sh --once --apply    один проход с записью и выход («Проверка»)
# Остальные аргументы уходят в python -m wbstocks как есть.
# Нужен Python 3.10+ (его требуют httpx, python-dotenv, pytest). PYTHON — явный интерпретатор.
set -eu
CDPATH= cd -- "$(dirname -- "$0")"  # папка самого скрипта; относительные пути в аргументах — от неё

new_enough() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; }

PY=""
if [ -n "${PYTHON:-}" ]; then
    if new_enough "$PYTHON"; then PY="$PYTHON"; fi
else
    for cand in python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
        if new_enough "$cand"; then PY="$cand"; break; fi
    done
fi
if [ -z "$PY" ]; then
    echo "Нужен Python 3.10 или новее: ${PYTHON:-python3.10..3.14 и python3} не найден или старый." \
         "Укажи явно: PYTHON=/путь/к/python3 ./run.sh" >&2
    exit 2
fi

# Нет .venv, он сломан, собран старым Python или без pip (оборванный venv, Debian без python3-venv) — пересоздаём.
if ! new_enough .venv/bin/python || ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
    echo "Создаю .venv на $PY" >&2
    rm -rf .venv
    "$PY" -m venv .venv
fi

# Ставим зависимости, только если requirements.txt изменился с прошлой удачной установки.
if ! cmp -s requirements.txt .venv/requirements.installed; then
    echo "Ставлю зависимости из requirements.txt" >&2
    rm -f .venv/requirements.installed
    .venv/bin/python -m pip install --disable-pip-version-check -q -r requirements.txt
    cp requirements.txt .venv/requirements.installed
fi

exec .venv/bin/python -m wbstocks "$@"
