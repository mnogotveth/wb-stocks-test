"""Маскировка токена в заголовках и логах (D7).

Два уровня: значение токена вырезается везде, где встретится, а значение
любого заголовка Authorization вырезается по шаблону, даже если токен
неизвестен (например, другой токен из ответа или старый из конфига).
"""
import logging
import re

MASK = "***"

AUTH_HEADERS = {"authorization", "proxy-authorization"}

# Authorization: xxx | 'Authorization': 'xxx' | "authorization": "xxx" | authorization=xxx
# | ('Authorization', 'xxx') | (b'Authorization', b'xxx') | {\"Authorization\": \"xxx\"}
# Схема (Bearer, Basic, ...) перед значением тоже уходит под маску.
_AUTH_RE = re.compile(
    r"""(?P<key>(?:proxy-)?authorization['"\\]*\s*[:=,]\s*)"""
    r"""(?P<q>(?:b(?=['"]))?['"\\]*)"""
    r"""(?P<val>(?:(?:bearer|basic|token|digest)\s+)?[^\s'"\\,})\]]+)""",
    re.I,
)


class Secret:
    """Строка-секрет: при печати, в repr и f-строках показывает только ***."""

    __slots__ = ("_value",)

    def __init__(self, value):
        self._value = value

    def get(self):
        return self._value

    def __repr__(self):
        return "Secret('***')"

    def __str__(self):
        return MASK

    def __format__(self, spec):
        return MASK

    def __eq__(self, other):
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self):
        return hash(self._value)


def _is_auth_key(key):
    if isinstance(key, bytes):
        key = key.decode("latin-1")
    return str(key).lower() in AUTH_HEADERS


def mask_headers(headers):
    """Копия заголовков с замаскированными Authorization и Proxy-Authorization.

    Регистр ключа любой, ключи могут быть str или bytes.
    """
    return {k: (MASK if _is_auth_key(k) else v) for k, v in dict(headers).items()}


def redact(text, secrets=()):
    for s in secrets:
        if s:
            text = text.replace(s, MASK)
    return _AUTH_RE.sub(lambda m: m.group("key") + m.group("q") + MASK, text)


class MaskingFormatter(logging.Formatter):
    """Маскирует итоговый текст записи целиком, включая трейсбек и аргументы."""

    def __init__(self, fmt=None, datefmt=None, secrets=()):
        super().__init__(fmt, datefmt)
        self._secrets = [s for s in secrets if s]

    def format(self, record):
        try:
            text = super().format(record)
        except Exception as e:
            # Иначе Handler.handleError напечатает сырые record.args в stderr мимо маскировки.
            text = "ОШИБКА ФОРМАТИРОВАНИЯ ЛОГА ({}): msg={!r} args={!r}".format(
                type(e).__name__, record.msg, record.args)
        return redact(text, self._secrets)
