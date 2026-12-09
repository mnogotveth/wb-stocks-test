"""Настройки сервиса из переменных окружения и .env.

Окружение важнее .env. Токен хранится как Secret и не печатается.
"""
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values

from wbstocks.masking import Secret, redact

# Адреса обязательны и в коде не зашиты: опечатка в имени ключа не должна
# молча направить запись на адрес по умолчанию.
URL_KEYS = ("WB_CONTENT_URL", "WB_MARKETPLACE_URL", "WB_COMMON_URL")
TRUE_VALUES = {"1", "true", "yes", "on"}
FALSE_VALUES = {"", "0", "false", "no", "off"}


class ConfigError(Exception):
    """Ошибка настроек. Текст не содержит значения секретов."""


@dataclass(frozen=True)
class Settings:
    token: Secret
    warehouse_id: int
    content_url: str
    marketplace_url: str
    common_url: str
    exchange_dir: Path
    stocks_file: str
    log_dir: Path
    db_path: Path
    log_level: str
    apply: bool
    status_port: int = 8080
    tg_token: Secret = Secret("")  # D18: уведомления в Telegram, пусто — выключены
    tg_chat_id: str = ""
    # Склады из колонки «склад» выгрузки: ((имя в файле, ID склада WB), ...). ID 0 — строки
    # этого склада пропускаем, склад на WB не трогаем. Пусто — файл без колонки, всё в warehouse_id.
    warehouses: tuple = ()
    # D20: маркированные артикулы (Честный знак). Пусто — задания и коды не трогаем.
    marked_articles: frozenset = frozenset()
    marking_file: str = "коды_маркировки.txt"

    @property
    def stocks_path(self):
        return self.exchange_dir / self.stocks_file

    @property
    def marking_path(self):
        return self.exchange_dir / self.marking_file

    @property
    def secrets(self):
        """Всё, что маскируется в логах, сообщениях и ошибках: токен WB и токен бота."""
        return [s.get() for s in (self.token, self.tg_token) if s.get()]


def _url(values, key, errors):
    raw = (values.get(key) or "").strip().rstrip("/")
    if not raw:
        errors.append("{} не задан, см. .env.example".format(key))
        return raw
    parsed = urlparse(raw)
    if parsed.scheme != "https" or not parsed.netloc:  # D13
        errors.append("{}: нужен https-адрес, получено {!r}".format(key, raw))
    return raw


def _bool(values, key, errors):
    raw = (values.get(key) or "").strip().lower()
    if raw in TRUE_VALUES:
        return True
    if raw not in FALSE_VALUES:
        errors.append("{}: ожидается 1/0, true/false, получено {!r}".format(key, raw))
    return False


def _warehouses(values, default_id, errors):
    """WB_WAREHOUSES=«Основной:529547,Мытищи:987845» → ((имя, ID), ...). Имена без учёта регистра."""
    raw = (values.get("WB_WAREHOUSES") or "").strip()
    if not raw:
        return ()
    out, seen = [], set()
    for part in raw.split(","):
        name, sep, wh = part.rpartition(":")
        name, wh = name.strip(), wh.strip()
        if not sep or not name or not (wh.isascii() and wh.isdigit()):
            errors.append("WB_WAREHOUSES: ожидается «имя в файле:ID склада», получено {!r}".format(part.strip()))
            continue
        if name.casefold() in seen:
            errors.append("WB_WAREHOUSES: склад {!r} указан дважды".format(name))
            continue
        seen.add(name.casefold())
        out.append((name, int(wh)))
    if default_id and out and default_id not in {w for _, w in out}:
        errors.append("WB_WAREHOUSES: нет склада WB_WAREHOUSE_ID={} (в него идёт файл без колонки «склад»)"
                      .format(default_id))
    return tuple(out)


def load_settings(env_file=None, environ=None, base_dir=None):
    """Собирает настройки. env_file: путь к .env (может не существовать)."""
    base = Path(base_dir) if base_dir else Path.cwd()
    file_values = {}
    if env_file is not None and Path(env_file).is_file():
        try:
            file_values = {k: v for k, v in dotenv_values(env_file).items() if v is not None}
        except UnicodeDecodeError:
            raise ConfigError("{}: файл не в UTF-8, пересохрани его в UTF-8".format(Path(env_file).name))
    values = {**file_values, **{k: v for k, v in (environ or {}).items() if v is not None}}
    errors = []

    token = (values.get("WB_TOKEN") or "").strip()
    if not token:
        errors.append("WB_TOKEN не задан (положи токен в .env, см. .env.example)")

    raw_wh = (values.get("WB_WAREHOUSE_ID") or "").strip()
    warehouse_id = 0
    if not raw_wh:
        errors.append("WB_WAREHOUSE_ID не задан: склад обязателен, см. .env.example")
    elif not (raw_wh.isascii() and raw_wh.isdigit()) or int(raw_wh) <= 0:
        errors.append("WB_WAREHOUSE_ID: нужно целое положительное число, получено {!r}".format(raw_wh))
    else:
        warehouse_id = int(raw_wh)

    warehouses = _warehouses(values, warehouse_id, errors)
    urls = {key: _url(values, key, errors) for key in URL_KEYS}
    apply = _bool(values, "APPLY", errors)
    log_level = (values.get("LOG_LEVEL") or "INFO").strip().upper()
    if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        errors.append("LOG_LEVEL: DEBUG, INFO, WARNING или ERROR, получено {!r}".format(log_level))

    raw_port = (values.get("STATUS_PORT") or "8080").strip()
    status_port = 0
    if not (raw_port.isascii() and raw_port.isdigit()) or int(raw_port) > 65535:
        errors.append("STATUS_PORT: число 0..65535 (0 — без страницы), получено {!r}".format(raw_port))
    else:
        status_port = int(raw_port)

    tg_token = (values.get("TG_BOT_TOKEN") or "").strip()
    tg_chat_id = (values.get("TG_CHAT_ID") or "").strip()
    if bool(tg_token) != bool(tg_chat_id):
        errors.append("TG_BOT_TOKEN и TG_CHAT_ID задаются вместе: уведомления в Telegram включаются обоими")

    if errors:
        # Значения перепутаны местами (токен в другом поле) — токены всё равно не печатаем.
        raise ConfigError(redact("Ошибки в настройках:\n  " + "\n  ".join(errors), [token, tg_token]))

    return Settings(
        token=Secret(token),
        warehouse_id=warehouse_id,
        content_url=urls["WB_CONTENT_URL"],
        marketplace_url=urls["WB_MARKETPLACE_URL"],
        common_url=urls["WB_COMMON_URL"],
        exchange_dir=base / (values.get("EXCHANGE_DIR") or "exchange"),
        stocks_file=values.get("STOCKS_FILE") or "stocks.csv",
        log_dir=base / (values.get("LOG_DIR") or "logs"),
        db_path=base / (values.get("DB_PATH") or "data/wbstocks.sqlite"),
        log_level=log_level,
        apply=apply,
        status_port=status_port,
        tg_token=Secret(tg_token),
        tg_chat_id=tg_chat_id,
        warehouses=warehouses,
        marked_articles=frozenset(a.strip() for a in (values.get("MARKED_ARTICLES") or "").split(",") if a.strip()),
        marking_file=values.get("MARKING_FILE") or "коды_маркировки.txt",
    )
