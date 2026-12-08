import os
import random
from pathlib import Path

import pytest

from wbstocks import stockfile
from wbstocks.stockfile import check_file, looks_truncated, parse_stocks, resolve_sizes

FIXTURE = Path(__file__).parent / "fixtures" / "stocks_example.csv"


def parse_text(text, encoding="utf-8"):
    return parse_stocks(text.encode(encoding))


def amounts(result):
    return {b: r.amount for b, r in result.rows.items()}


def reasons(result):
    return {(r.line, r.barcode): r.reason for r in result.rejected}


# ---------- пример выгрузки ----------

def test_example_file():
    r = parse_stocks(FIXTURE.read_bytes())
    assert (r.encoding, r.delimiter, r.has_header) == ("utf-8", ";", True)
    assert r.data_lines == 3038
    assert len(r.rows) == 3029  # 3035 уникальных - 5 кривых - 1 конфликтный дубль
    got = {(x.line, x.barcode): x.reason for x in r.rejected}
    assert set(got) == {
        (115, "2023729900787"), (147, "2029724250711"), (910, "2085088942006"),
        (1964, "2020298398915"), (2187, "2068185592558"),
        (2189, "2028620981583"), (2949, "2028620981583"),
    }
    assert "дробный" in got[(2187, "2068185592558")]
    assert "разными значениями" in got[(2949, "2028620981583")]
    # одинаковые дубли схлопнуты
    assert r.rows["2006105321680"].amount == 148
    assert r.rows["2006105321680"].lines == [1629, 2541]
    assert "2028620981583" not in r.rows


# ---------- кодировки, разделители, заголовок ----------

@pytest.mark.parametrize("encoding,prefix", [
    ("utf-8", b""), ("utf-8", b"\xef\xbb\xbf"), ("cp1251", b""), ("utf-16", b""),
    ("utf-16-le", b""), ("utf-16-be", b""),
])
def test_encodings(encoding, prefix):
    data = prefix + "баркод;остаток\r\n2000000000017;5\r\n".encode(encoding)
    r = parse_stocks(data)
    assert amounts(r) == {"2000000000017": 5}
    assert r.has_header and not r.rejected


@pytest.mark.parametrize("delim", [";", ",", "\t", "|"])
@pytest.mark.parametrize("header", [True, False])
def test_delimiters_and_optional_header(delim, header):
    lines = ["2000000000017{}5".format(delim), "2000000000024{}0".format(delim)]
    if header:
        lines.insert(0, "barcode{}qty".format(delim))
    r = parse_text("\n".join(lines))
    assert r.delimiter == delim
    assert r.has_header is header
    assert amounts(r) == {"2000000000017": 5, "2000000000024": 0}


def test_header_columns_by_name():
    r = parse_text("Остаток;Баркод;Название\n5;2000000000017;Футболка\n")
    assert amounts(r) == {"2000000000017": 5}
    assert not r.rejected


def test_unknown_first_line_is_data_not_silently_dropped():
    r = parse_text("колонка А;колонка Б\n2000000000017;5\n")
    assert not r.has_header
    assert amounts(r) == {"2000000000017": 5}
    assert [x.line for x in r.rejected] == [1]


def test_first_bad_row_not_swallowed_as_header():
    r = parse_text("2,00000000002E+12;н/д\n2000000000024;1\n")
    assert [x.line for x in r.rejected] == [1]
    assert amounts(r) == {"2000000000024": 1}


def test_bad_first_row_does_not_relax_extra_columns_check():
    r = parse_text("н/д;;\n2000000000017;5;7\n")
    assert not r.rows
    assert "лишние колонки" in reasons(r)[(2, "2000000000017")]


@pytest.mark.parametrize("header", [
    "Баркод;Количество;Резерв;Остаток",  # два кандидата на остаток
    "Штрихкод короба;Штрихкод упаковки;Остаток",  # два кандидата на баркод
    "Остаток;Код",  # баркод не найден
])
def test_ambiguous_header_rejects_whole_file(header):
    r = parse_text(header + "\n2000000000017;10;8;2\n2000000000024;1;1;1\n")
    assert not r.rows
    assert r.error
    assert [x.line for x in r.rejected] == [2, 3]
    assert all("файл не разобран" in x.reason for x in r.rejected)


@pytest.mark.parametrize("header,line", [
    ("Баркод;Неснижаемый остаток;Остаток", "2000000000017;10;2"),  # точное имя сильнее подстроки
    ("Остаток;ШК", "2;2000000000017"),
])
def test_header_exact_name_wins(header, line):
    r = parse_text(header + "\n" + line + "\n")
    assert amounts(r) == {"2000000000017": 2}


@pytest.mark.parametrize("sep", ["\r\n", "\n", "\r"])
def test_line_endings_and_line_numbers(sep):
    r = parse_text(sep.join(["баркод;остаток", "2000000000017;5", "", "2000000000024;н/д", ""]))
    assert amounts(r) == {"2000000000017": 5}
    assert reasons(r).keys() == {(4, "2000000000024")}


# ---------- кривые строки ----------

@pytest.mark.parametrize("line,expected_amount", [
    (" 2000000000017 ; 5 ", 5),
    (" 2000000000017; 5 ", 5),
    ('"2000000000017";"5"', 5),
    ("2000000000017;007", 7),
    ("2000000000017;5;", 5),  # лишний разделитель в конце
    ("﻿2000000000017;5", 5),
    ("0000000000017;5", 5),  # ведущие нули в баркоде сохраняются
])
def test_tolerated_rows(line, expected_amount):
    r = parse_text("баркод;остаток\n" + line + "\n")
    assert list(r.rows.values())[0].amount == expected_amount
    assert not r.rejected


def test_leading_zeros_barcode_kept_as_string():
    r = parse_text("0000000000017;5\n")
    assert "0000000000017" in r.rows


@pytest.mark.parametrize("line,reason_part", [
    ("2000000000017;н/д", "не целое"),
    ("2000000000017;-1", "отрицательный"),
    ("2000000000017;", "пустой остаток"),
    ("2000000000017;12,5", "дробный"),
    ("2000000000017;12.0", "дробный"),
    ("2000000000017;+5", "не целое"),
    ("2000000000017;1 000", "не целое"),
    ("2000000000017;99999999999", "не целое"),
    ("2000000000017", "нет колонки"),
    (";5", "пустой баркод"),
    ("2,00000000002E+12;5", "непонятный баркод"),
    ("2000 0000 00017;5", "непонятный баркод"),
    ("'2000000000017;5", "непонятный баркод"),
    ("2000000000017;5;7", "лишние колонки"),
    ("2000000000017;5\x00\x00", "нулевые байты"),
])
def test_rejected_rows(line, reason_part):
    r = parse_text("баркод;остаток\n2000000000024;1\n" + line + "\n")
    assert amounts(r) == {"2000000000024": 1}  # соседняя строка не пострадала
    assert len(r.rejected) == 1
    assert r.rejected[0].line == 3
    assert reason_part in r.rejected[0].reason


def test_unbalanced_quote_does_not_swallow_file():
    r = parse_text('баркод;остаток\n2000000000017;"5\n2000000000024;6\n2000000000031;7\n')
    assert amounts(r) == {"2000000000024": 6, "2000000000031": 7}
    assert [x.line for x in r.rejected] == [2]


def test_no_delimiter_at_all():
    r = parse_text("2000000000017\n2000000000024\n")
    assert not r.rows
    assert len(r.rejected) == 2


@pytest.mark.parametrize("data", [b"", b"\n\n", b"\x00" * 100, b"\xff\xfe", "баркод;остаток".encode()])
def test_degenerate_inputs(data):
    r = parse_stocks(data)
    assert not r.rows


def test_random_garbage_never_raises():
    rnd = random.Random(20261207)
    alphabet = "0123456789;,\t|\"' \r\n-.н/дE+\x00﻿ "
    for _ in range(500):
        if rnd.random() < 0.5:
            data = bytes(rnd.getrandbits(8) for _ in range(rnd.randint(0, 300)))
        else:
            data = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 300))).encode()
        r = parse_stocks(data)
        for row in r.rows.values():
            assert row.amount >= 0 and stockfile.BARCODE_RE.match(row.barcode)


# ---------- дубли баркодов (D4) ----------

@pytest.mark.parametrize("bad_line", ["2000000000017;0\x00", "'2000000000017;0", "2000000000017 ;н/д"])
def test_bad_row_in_any_form_blocks_duplicate(bad_line):
    r = parse_stocks(("2000000000017;150\n" + bad_line + "\n").encode())
    assert "2000000000017" not in r.rows
    assert {x.line for x in r.rejected} == {1, 2}


def test_nul_row_blocks_size():
    r = parse_stocks(b"2031122677250;0\x00\n2082378324382;207\n")
    send, rejected = resolve_sizes(r, {"2031122677250": 1, "2082378324382": 1})
    assert send == []
    assert "2082378324382" in {x.barcode for x in rejected}


def test_duplicate_all_bad_keeps_own_reason():
    r = parse_text("2000000000017;н/д\n2000000000017;н/д\n")
    assert all("не целое" in x.reason for x in r.rejected)


def test_duplicate_equal_collapsed():
    r = parse_text("2000000000017;5\n2000000000017;5\n")
    assert amounts(r) == {"2000000000017": 5}
    assert r.rows["2000000000017"].lines == [1, 2]
    assert not r.rejected


def test_duplicate_different_rejected_all():
    r = parse_text("2000000000017;5\n2000000000024;1\n2000000000017;6\n")
    assert amounts(r) == {"2000000000024": 1}
    assert [x.line for x in r.rejected] == [1, 3]


def test_duplicate_with_one_bad_row_rejected_all():
    r = parse_text("2000000000017;5\n2000000000017;н/д\n")
    assert not r.rows
    assert [x.line for x in r.rejected] == [1, 2]


# ---------- баркоды → размеры (D8, Q14) ----------

def test_resolve_sizes():
    r = parse_text(
        "2000000000017;5\n"   # размер 1
        "2000000000024;3\n"   # размер 2, второй баркод с тем же остатком — складываем (Q14)
        "2000000000031;3\n"   # размер 2
        "2000000000048;0\n"   # размер 3, второй баркод с другим остатком — складываем
        "2000000000055;7\n"   # размер 3
        "2000000000062;4\n"   # нет в карточках
        "2000000000079;2\n"   # размер 4, второй баркод — кривая строка
        "2000000000086;н/д\n"  # размер 4
    )
    mapping = {"2000000000017": 1, "2000000000024": 2, "2000000000031": 2, "2000000000048": 3,
               "2000000000055": 3, "2000000000079": 4, "2000000000086": 4}
    send, rejected = resolve_sizes(r, mapping)
    assert [(s.chrt_id, s.amount, s.barcodes) for s in send] == [
        (1, 5, ["2000000000017"]), (2, 6, ["2000000000024", "2000000000031"]),
        (3, 7, ["2000000000048", "2000000000055"])]
    why = {x.barcode: x.reason for x in rejected}
    assert set(why) == {"2000000000062", "2000000000079"}  # у размера 4 кривая строка 086 — в rejected разбора
    assert "нет в карточках" in why["2000000000062"]
    assert "отклонённый при разборе" in why["2000000000079"]


# ---------- файл: свежесть и стабильность (D1, D11) ----------

NOW = 1_800_000_000.0


def make_file(tmp_path, content=b"2000000000017;5\n", age=60):
    p = tmp_path / "stocks.csv"
    p.write_bytes(content)
    os.utime(p, (NOW - age, NOW - age))
    return p


def test_ok_file_returns_data(tmp_path):
    p = make_file(tmp_path)
    c = check_file(p, NOW)
    assert c.ok and c.data == b"2000000000017;5\n" and c.age_seconds == pytest.approx(60)


def test_missing(tmp_path):
    c = check_file(tmp_path / "nope.csv", NOW)
    assert c.status == "missing" and c.data is None


@pytest.mark.parametrize("age,status", [(3599, "ok"), (3601, "stale"), (2, "settling"), (6, "ok")])
def test_age(tmp_path, age, status):
    c = check_file(make_file(tmp_path, age=age), NOW)
    assert c.status == status
    assert (c.data is not None) == (status == "ok")


def test_empty(tmp_path):
    assert check_file(make_file(tmp_path, b"  \r\n"), NOW).status == "empty"


def test_future_mtime_not_read(tmp_path):
    """Часы врут: ни возраст, ни дописанность проверить нельзя — файл не берём."""
    c = check_file(make_file(tmp_path, age=-600), NOW)
    assert c.status == "future" and c.data is None and "будущем" in c.note


def test_changed_while_reading(tmp_path, monkeypatch):
    p = make_file(tmp_path)
    real_stat = os.stat
    calls = []

    def fake_stat(path, *a, **kw):
        st = real_stat(path, *a, **kw)
        calls.append(1)
        if len(calls) == 2:  # второй stat после чтения: файл дописали
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid,
                                   st.st_size + 10, st.st_atime, st.st_mtime + 1, st.st_ctime))
        return st

    monkeypatch.setattr(stockfile.os, "stat", fake_stat)
    c = check_file(p, NOW)
    assert c.status == "changed" and c.data is None


@pytest.mark.parametrize("now,before,truncated", [
    (3029, None, False), (3029, 0, False), (3029, 3029, False),
    (1515, 3029, False), (1514, 3029, True), (0, 3029, True),
])
def test_looks_truncated(now, before, truncated):
    assert looks_truncated(now, before) is truncated


def test_missing_in_file_counts_sizes_not_rows():
    # Размеры: 1 (b1), 2 (b2, b3), 3 (b4 — кривая строка), 4 (b5 — нет в файле), 5 (b6, b7 — нет в файле).
    mapping = {"4600000000011": 1, "4600000000022": 2, "4600000000033": 2, "4600000000044": 3,
               "4600000000055": 4, "4600000000066": 5, "4600000000077": 5}
    r = parse_text("4600000000011;5\n4600000000033;7\n4600000000044;н/д\n4699999999999;1\n")
    assert stockfile.missing_in_file(r, mapping) == 2  # размеры 4 и 5; баркод без карточки не влияет


def test_missing_in_file_empty_mapping_and_all_present():
    r = parse_text("4600000000011;5\n")
    assert stockfile.missing_in_file(r, {}) == 0
    assert stockfile.missing_in_file(r, {"4600000000011": 1}) == 0


@pytest.mark.parametrize("bad_line", [
    "2000000000017,5",      # запятая в файле с ';'
    "2000000000017 5",      # пробел
    "2000000000017\t5",     # таб
    "2000000000017|5",
    '"2000000000017",5',    # баркод в кавычках
    "2000000000017, -3",
    '"2000000000017","5"',  # кавычки у всех полей через запятую
    '2000000000017,"5"',
    '"2000000000017"\t"5"',
    "2000000000017,Шапка,5",  # текстовая колонка между баркодом и остатком
])
def test_glued_amount_blocks_duplicate(bad_line):
    r = parse_text("2000000000017;7\n2000000000024;3\n" + bad_line + "\n")
    assert "2000000000017" not in r.rows  # 7 не уходит: строка 3 может значить «остаток 5»
    assert r.rows["2000000000024"].amount == 3
    assert sorted(x.line for x in r.rejected) == [1, 3]  # по записи на строку, без дублей
    bad = next(x for x in r.rejected if x.line == 3)
    assert "2000000000017" in bad.keys() and "блокирует баркод 2000000000017" in bad.reason


def test_glued_amount_blocks_size():
    # Баркоды X и Y одного размера: X;5 годная, «Y,7» кривая — размер не трогаем.
    r = parse_text("2000000000017;5\n2000000000024,7\n")
    send, rejected = resolve_sizes(r, {"2000000000017": 1, "2000000000024": 1})
    assert send == []
    assert stockfile.missing_in_file(r, {"2000000000017": 1, "2000000000024": 1, "2000000000031": 2}) == 1


@pytest.mark.parametrize("text", [
    "Остаток;Баркод\n7;2000000000017\n5,2000000000017\n",
    "Наименование;Баркод;Остаток\nШапка;2000000000017;7\nШапка,2000000000017,5\n",
])
def test_glued_line_blocks_duplicate_when_barcode_not_first(text):
    r = parse_text(text)
    assert "2000000000017" not in r.rows


def test_glued_line_counts_its_size_as_seen():
    r = parse_text("2000000000024,7\n2000000000031;1\n")
    assert stockfile.missing_in_file(r, {"2000000000024": 1, "2000000000031": 2}) == 0


def test_short_tokens_do_not_block():
    # Остатки, слова и куски короче 8 символов баркодами не считаются.
    r = parse_text("2000000000017;5\n12,Шапка,1234567\n")
    assert r.rows["2000000000017"].amount == 5
    assert [x.also for x in r.rejected] == [[]]


@pytest.mark.parametrize("bad_line", ["4600 0000 0001 1", "4600 0000 0001 1;3"])
def test_spaced_barcode_still_blocks_its_canonical_duplicate(bad_line):
    # Старое толкование не потеряно: «4600 0000 0001 1» — это и баркод 4600000000011.
    r = parse_text("4600000000011;5\n" + bad_line + "\n")
    assert "4600000000011" not in r.rows


def test_glued_good_lines_untouched():
    r = parse_text("2000000000017;5\n2000000000024;7\n2000000000031;н/д\n")
    assert {b: x.amount for b, x in r.rows.items()} == {"2000000000017": 5, "2000000000024": 7}
    assert [x.also for x in r.rejected] == [[]]


def test_two_barcodes_one_size_summed_q14():
    # Пример из выгрузки: на WB был 167, в файле 0 и 207 — один товар, лежат вместе.
    r = parse_text("2031122677250;0\n2082378324382;207\n")
    send, rejected = resolve_sizes(r, {"2031122677250": 703, "2082378324382": 703})
    assert [(s.chrt_id, s.amount) for s in send] == [(703, 207)] and rejected == []


def test_disputed_repeat_of_one_barcode_blocks_size_not_summed():
    # 2028620981583 записан дважды (56 и 96): про повтор одного баркода заказчик не ответил (Q4).
    r = parse_text("2028620981583;56\n2000000000017;10\n2028620981583;96\n")
    send, rejected = resolve_sizes(r, {"2028620981583": 9, "2000000000017": 9})
    assert send == []
    assert any(x.barcode == "2000000000017" and "отклонённый при разборе" in x.reason for x in rejected)


def test_identical_repeat_counted_once_then_summed_with_other_barcode():
    r = parse_text("2012205736774;219\n2000000000017;1\n2012205736774;219\n")
    send, _ = resolve_sizes(r, {"2012205736774": 5, "2000000000017": 5})
    assert [(s.chrt_id, s.amount) for s in send] == [(5, 220)]  # 219 один раз + 1, а не 439


def test_size_with_barcode_absent_from_file_not_sent():
    # Карточка: размер 7 = {…017, …024}. В файле только …017=0: без …024 сумма неполная,
    # 0 обнулил бы товар, который лежит на полке под вторым баркодом.
    r = parse_text("2000000000017;0\n2000000000031;5\n")
    send, rejected = resolve_sizes(r, {"2000000000017": 7, "2000000000024": 7, "2000000000031": 8})
    assert [(s.chrt_id, s.amount) for s in send] == [(8, 5)]
    why = {x.barcode: x.reason for x in rejected}
    assert why == {"2000000000017": "в файле нет баркода 2000000000024 этого размера: сумма была бы неполной"}
