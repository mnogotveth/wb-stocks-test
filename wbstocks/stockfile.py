"""Выгрузка склада: свежесть файла, разбор строк, переход от баркодов к размерам WB.

Ничего не угадываем (D3, D4): всё, что нельзя однозначно понять, попадает
в rejected с причиной и номером строки, а на WB этот товар не трогается.
Разбор построчный, без модуля csv: незакрытая кавычка не должна склеить
остаток файла в одно поле.
"""
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

MAX_AGE_SECONDS = 3600  # ТЗ: файл не обновлялся больше часа
SETTLE_SECONDS = 5  # D11: файл не менялся столько секунд — считаем дописанным
MAX_FILE_BYTES = 50 * 1024 * 1024

DELIMITERS = (";", "\t", ",", "|")  # порядок = приоритет при равенстве
BARCODE_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{0,63}$")
AMOUNT_RE = re.compile(r"^\d{1,9}$")
BARCODE_NAMES = ("баркод", "штрихкод", "штрих-код", "шк", "barcode", "sku", "ean")
AMOUNT_NAMES = ("остаток", "количество", "кол-во", "qty", "quantity", "amount", "stock")
WAREHOUSE_NAMES = ("склад", "warehouse")
# Пробелы, NBSP, BOM и невидимые символы по краям поля.
_EDGE_JUNK = " \t ﻿​‎‏  "


# ---------- файл ----------

@dataclass
class FileCheck:
    """status: ok | missing | stale | settling | changed | future | empty | too_big | unreadable."""
    status: str
    path: str
    age_seconds: Optional[float] = None
    size: Optional[int] = None
    note: str = ""
    data: Optional[bytes] = field(default=None, repr=False)

    @property
    def ok(self):
        return self.status == "ok"


def check_file(path, now, max_age=MAX_AGE_SECONDS, settle=SETTLE_SECONDS):
    """Проверяет файл и читает его, только если он свежий и не меняется.

    now: текущее время в секундах (time.time()), передаётся снаружи ради тестов.
    """
    path = str(path)
    try:
        st1 = os.stat(path)
    except FileNotFoundError:
        return FileCheck("missing", path, note="файла нет")
    except OSError as e:
        return FileCheck("unreadable", path, note="не удалось прочитать: {}".format(type(e).__name__))
    age = now - st1.st_mtime
    if age < -settle:
        # Ни возраст (D1), ни дописанность (D11) проверить нельзя — файл не берём.
        return FileCheck("future", path, age, st1.st_size,
                         "время изменения файла в будущем на {:.0f} с, проверь часы".format(-age))
    if age > max_age:
        return FileCheck("stale", path, age, st1.st_size,
                         "файл не обновлялся {:.0f} мин".format(age / 60))
    if age < settle:
        return FileCheck("settling", path, age, st1.st_size, "файл только что изменён, ждём следующий проход")
    if st1.st_size > MAX_FILE_BYTES:
        return FileCheck("too_big", path, age, st1.st_size, "файл больше {} МБ".format(MAX_FILE_BYTES // 2**20))
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_FILE_BYTES + 1)
        st2 = os.stat(path)
    except OSError as e:
        return FileCheck("unreadable", path, age, st1.st_size, "не удалось прочитать: {}".format(type(e).__name__))
    if (st2.st_mtime, st2.st_size) != (st1.st_mtime, st1.st_size) or len(data) != st1.st_size:
        return FileCheck("changed", path, age, st2.st_size, "файл менялся во время чтения, ждём следующий проход")
    if not data.strip():
        return FileCheck("empty", path, age, 0, "файл пустой")
    return FileCheck("ok", path, age, len(data), "", data)


def looks_truncated(valid_now, valid_before, min_ratio=0.5):
    """D11: строк стало меньше половины от прошлого прохода — не отправляем."""
    return bool(valid_before) and valid_now < valid_before * min_ratio


# ---------- разбор ----------

@dataclass
class Rejected:
    line: Optional[int]
    barcode: str
    reason: str
    raw: str = ""
    # Другие баркоды внутри кривой строки: '2000…17,5' в файле с ';' — это и «2000…175»,
    # и баркод 2000…17 с остатком 5. Строка блокирует дубль и размер по всем (D3).
    also: List[str] = field(default_factory=list)

    def keys(self):
        return [k for k in [self.barcode] + self.also if k]


@dataclass
class StockRow:
    barcode: str
    amount: int
    lines: List[int]


@dataclass
class ParseResult:
    rows: Dict[str, StockRow]
    rejected: List[Rejected]
    encoding: str
    delimiter: Optional[str]
    has_header: bool
    data_lines: int
    error: str = ""  # файл целиком не разобран (неоднозначный заголовок); все строки в rejected


def decode(data):
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace"), "utf-16"
    half = len(data) // 2
    if half >= 4 and b"\x00" in data:
        # UTF-16 без BOM: у ASCII-символов (цифры, разделители) старший байт нулевой,
        # поэтому нули стоят почти только на одной чётности.
        odd, even = data[1::2].count(0), data[0::2].count(0)
        if odd > half * 0.3 and even < half * 0.05:
            return data.decode("utf-16-le", errors="replace"), "utf-16-le"
        if even > half * 0.3 and odd < half * 0.05:
            return data.decode("utf-16-be", errors="replace"), "utf-16-be"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("cp1251", errors="replace"), "cp1251"


def _clean(value):
    value = value.strip(_EDGE_JUNK)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip(_EDGE_JUNK)
    return value


def detect_delimiter(lines):
    sample = [l for l in lines if l.strip()][:200]
    best, best_count = None, 0
    for d in DELIMITERS:
        count = sum(1 for l in sample if d in l)
        if count > best_count:
            best, best_count = d, count
    return best


def _canonical_barcode(value):
    """Ключ для группировки: баркод без мусора. Кривая строка ('2000…, 0\x00)
    должна блокировать дубль и размер того же баркода."""
    return re.sub(r"[^0-9A-Za-z_-]", "", value)


TOKEN_SPLIT_RE = re.compile(r"[\s;,|\"']+")


def _barcodes_in_line(raw, key):
    """Куски кривой строки, похожие на баркод (от 8 символов, есть цифра), кроме её ключа.

    Ловит другой разделитель, кавычки, текстовую колонку и баркод не в первой колонке:
    '2000…17,5', '"2000…17","5"', '2000…17,Шапка,5', '5,2000…17'.
    """
    found = {t for t in TOKEN_SPLIT_RE.split(raw)
             if len(t) >= 8 and BARCODE_RE.match(t) and any(c.isdigit() for c in t)}
    return sorted(found - {key})


def _find_column(names, keywords):
    """Индекс колонки или None; 'ambiguous', если подходит больше одной.

    Сначала точное совпадение имени, потом подстрока: «Остаток» сильнее
    «Неснижаемый остаток», но две колонки с «остаток» внутри — неоднозначно.
    """
    low = [n.lower().strip() for n in names]
    exact = [i for i, n in enumerate(low) if n in keywords]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return "ambiguous"
    partial = [i for i, n in enumerate(low) if any(k in n for k in keywords)]
    if len(partial) == 1:
        return partial[0]
    return "ambiguous" if partial else None


def _looks_like_header(fields):
    """Заголовок — только если есть узнаваемое имя колонки и нет чисел.
    Иначе первая строка разбирается как данные и, если кривая, попадает в rejected."""
    if any(AMOUNT_RE.match(f) or (f.isdigit() and len(f) >= 8) for f in fields):
        return False
    low = [f.lower() for f in fields]
    return any(k in n for n in low for k in BARCODE_NAMES + AMOUNT_NAMES)


def _with_also(reason, also):
    return reason + "; блокирует баркод {}".format(", ".join(also)) if also else reason


def parse_stocks(data, warehouse=None, known=(), default=True):
    """Байты файла → ParseResult для одного склада. Не бросает исключений на кривых данных.

    Колонка «склад» в заголовке: берём строки склада warehouse (имя из WB_WAREHOUSES, без учёта
    регистра), строки других складов из known пропускаем. Строка с незнакомым или пустым складом —
    кривая: блокирует свой баркод на всех складах. Файл без колонки относится к складу по
    умолчанию (default=True), для остальных складов строк в нём нет.
    """
    known_cf = {k.casefold() for k in known}
    wh_col = None
    text, encoding = decode(data)
    lines = re.split(r"\r\n|\r|\n", text)
    delimiter = detect_delimiter(lines)
    rejected = []
    error = ""
    bc_col, amt_col, has_header, header_width = 0, 1, False, None
    parsed = []  # (line_no, barcode, amount or None, reason, raw)

    first = True
    data_lines = 0
    for no, raw in enumerate(lines, start=1):
        if not raw.strip(_EDGE_JUNK):
            continue
        fields = [_clean(f) for f in (raw.split(delimiter) if delimiter else [raw])]
        if first:
            first = False
            if _looks_like_header(fields):
                has_header, header_width = True, len(fields)
                b, a = _find_column(fields, BARCODE_NAMES), _find_column(fields, AMOUNT_NAMES)
                w = _find_column(fields, WAREHOUSE_NAMES)
                if isinstance(b, int) and isinstance(a, int) and b != a:
                    bc_col, amt_col = b, a
                else:
                    error = "заголовок {!r}: не могу однозначно найти колонки баркода и остатка".format(raw[:100])
                if w == "ambiguous":
                    error = error or "заголовок {!r}: не могу однозначно найти колонку склада".format(raw[:100])
                elif isinstance(w, int) and w not in (bc_col, amt_col):  # «остаток на складе» — не склад
                    wh_col = w
                    if warehouse is None:
                        error = error or "в файле есть колонка «склад», а склады не заданы: WB_WAREHOUSES"
                continue
        if wh_col is None and not default:
            continue  # файл без колонки «склад» — весь про склад по умолчанию
        wh_bad = ""
        if wh_col is not None and not error:
            wh = _clean(fields[wh_col]) if len(fields) > wh_col else ""
            if wh.casefold() != warehouse.casefold():
                if wh.casefold() in known_cf:
                    continue  # строка другого нашего склада
                wh_bad = "склад {!r} не задан в WB_WAREHOUSES".format(wh[:40]) if wh else "пустой склад"
        data_lines += 1
        short = raw[:200]
        barcode = fields[bc_col] if len(fields) > bc_col else ""
        if error:
            parsed.append((no, barcode, None, "файл не разобран: " + error, short))
            continue
        if wh_bad:
            parsed.append((no, barcode, None, wh_bad, short))
            continue
        if "\x00" in raw:
            parsed.append((no, barcode, None, "в строке нулевые байты (файл повреждён или недописан)", short))
            continue
        if len(fields) <= max(bc_col, amt_col):
            parsed.append((no, barcode, None, "нет колонки остатка (разделитель {!r})".format(delimiter), short))
            continue
        extra = [f for i, f in enumerate(fields) if i not in (bc_col, amt_col, wh_col) and f]
        if extra and not (has_header and header_width and len(fields) <= header_width):
            parsed.append((no, barcode, None, "лишние колонки: {!r}".format(extra[:3]), short))
            continue
        amount_raw = fields[amt_col]
        if not barcode:
            parsed.append((no, "", None, "пустой баркод", short))
        elif not BARCODE_RE.match(barcode):
            parsed.append((no, barcode, None, "непонятный баркод {!r}".format(barcode[:40]), short))
        elif amount_raw == "":
            parsed.append((no, barcode, None, "пустой остаток", short))
        elif re.match(r"^-\d", amount_raw):
            parsed.append((no, barcode, None, "отрицательный остаток {!r}".format(amount_raw), short))
        elif re.match(r"^\d+[.,]\d+$", amount_raw):
            parsed.append((no, barcode, None, "дробный остаток {!r}".format(amount_raw), short))
        elif not AMOUNT_RE.match(amount_raw):
            parsed.append((no, barcode, None, "остаток не целое число: {!r}".format(amount_raw[:40]), short))
        else:
            parsed.append((no, barcode, int(amount_raw), "", short))

    # D4: дубли баркодов. Совпадают — схлопываем; разные или есть кривая строка — отклоняем все.
    by_barcode, glued, also = {}, {}, {}
    for item in parsed:
        key = _canonical_barcode(item[1])
        by_barcode.setdefault(key, []).append(item)
        for g in _barcodes_in_line(item[4], key) if item[3] else []:
            glued.setdefault(g, []).append(item)
            also.setdefault(item[0], []).append(g)
    rows = {}
    for barcode, items in by_barcode.items():
        bad = [i for i in items if i[3]]
        if not barcode or len(bad) == len(items):
            rejected += [Rejected(no, barcode, _with_also(reason, also.get(no)), raw, also.get(no, []))
                         for no, _, _, reason, raw in items]
            continue
        amounts = {i[2] for i in items}
        shadow = glued.get(barcode, [])  # кривые строки, внутри которых есть этот баркод
        if bad or shadow or len(amounts) > 1:
            desc = ", ".join("стр. {}: {}".format(i[0], i[2] if not i[3] else i[3])
                             for i in sorted(items + shadow))
            for no, _, _, reason, raw in items:
                rejected.append(Rejected(no, barcode, _with_also(
                    "баркод повторяется с разными значениями ({})".format(desc), also.get(no)), raw, also.get(no, [])))
            continue
        rows[barcode] = StockRow(barcode, items[0][2], [i[0] for i in items])

    rejected.sort(key=lambda r: (r.line or 0))
    return ParseResult(rows, rejected, encoding, delimiter, has_header, data_lines, error)


# ---------- баркоды → размеры WB ----------

@dataclass
class SendItem:
    chrt_id: int
    amount: int
    barcodes: List[str]


def resolve_sizes(result, barcode_to_chrt):
    """Баркоды → chrtId (D8, Q14). Возвращает (к отправке, отклонённые).

    Баркод без карточки — отклоняем. Несколько баркодов одного размера — один товар,
    лежат вместе (ответ заказчика на Q14): отправляем сумму. Размер не трогаем, если
    один из его баркодов отклонён при разборе (D3) или в файле есть не все баркоды
    размера из карточки: сумма была бы неполной, а пропавшая строка — не ноль (D4).
    """
    rejected = []
    rejected_barcodes = {k for r in result.rejected for k in r.keys()}
    by_chrt = {}
    for barcode, row in result.rows.items():
        chrt = barcode_to_chrt.get(barcode)
        if chrt is None:
            rejected.append(Rejected(row.lines[0], barcode, "баркода нет в карточках WB"))
            continue
        by_chrt.setdefault(chrt, []).append(row)
    bad_chrts = {barcode_to_chrt[b] for b in rejected_barcodes if b in barcode_to_chrt}
    size_barcodes = {}
    for b, c in barcode_to_chrt.items():
        size_barcodes.setdefault(c, set()).add(b)

    send, in_file = [], set(result.rows) | rejected_barcodes
    for chrt, rows in sorted(by_chrt.items()):
        absent = sorted(size_barcodes[chrt] - in_file)
        if chrt in bad_chrts:
            reason = "у размера {} есть другой баркод, отклонённый при разборе".format(chrt)
        elif absent:
            reason = "в файле нет баркода {} этого размера: сумма была бы неполной".format(", ".join(absent))
        else:
            send.append(SendItem(chrt, sum(r.amount for r in rows), sorted(r.barcode for r in rows)))
            continue
        rejected += [Rejected(r.lines[0], r.barcode, reason) for r in rows]
    rejected.sort(key=lambda r: (r.line or 0))
    return send, rejected


def missing_in_file(result, barcode_to_chrt):
    """D8: сколько размеров из карточек WB не встретилось в файле ни одним баркодом.

    Кривые строки тоже считаются встреченными: размер в файле есть, просто не отправлен.
    Такие размеры сервис не трогает, число только показывается на странице.
    """
    in_file = set(result.rows) | {k for r in result.rejected for k in r.keys()}
    seen = {barcode_to_chrt[b] for b in in_file if b in barcode_to_chrt}
    return len(set(barcode_to_chrt.values()) - seen)
