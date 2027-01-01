import json

import pytest

from results import estimate_tokens, part, shape


def test_small_unique_result_is_untouched():
    assert shape(["one\ntwo\nthree"]) is None


def test_code_with_non_adjacent_repeats_is_not_rewritten():
    code = "\n".join(f"def f{i}():\n    return None\n\n" for i in range(20))
    assert shape([code]) is None


def test_duplicate_json_rows_keep_their_counts():
    rows = [{"status": "failed", "code": 500}] * 40 + [{"status": "ok", "code": 200}]
    shaped = shape([json.dumps({"total": 41, "rows": rows})])
    body = json.loads(shaped.text)  # nothing but the data
    assert not shaped.is_preview and body["total"] == 41 and "_count" in shaped.note
    assert body["rows"] == [{"status": "failed", "code": 500, "_count": 40}, {"status": "ok", "code": 200}]


def test_key_order_does_not_hide_a_duplicate():
    rows = [{"a": 1, "b": "x" * 50}, {"b": "x" * 50, "a": 1}] * 5
    body = json.loads(shape([json.dumps(rows)]).text.split("\n")[0])
    assert len(body) == 1 and body[0]["_count"] == 10


def test_sql_rows_printed_by_python_servers_are_rows():
    text = str([{"id": i, "city": "Pune", "note": None} for i in range(600)])
    shaped = shape([text])
    assert (shaped.shown, shaped.total, shaped.unit) == (60, 600, "items")
    table = json.loads(shaped.text)
    assert table["columns"] == ["id", "city", "note"] and table["rows"][-1] == [59, "Pune", None]
    assert shaped.body == text


def test_repeated_text_blocks_are_merged():
    shaped = shape(["same search hit " * 5] * 10)
    assert shaped.text.endswith("[repeated 10 times]")


def test_large_text_is_limited_but_fully_kept():
    text = "\n".join(f"line {i} " + "x" * 40 for i in range(1000))
    shaped = shape([text])
    assert shaped.is_preview and (shaped.shown, shaped.total, shaped.unit) == (100, 1000, "lines")
    lines = shaped.text.split("\n")
    assert lines[0].startswith("line 0 ") and lines[-1].startswith("line 999 ")
    assert "[... 900 lines not shown ...]" in lines and shaped.body == text


def test_one_giant_row_is_cut_by_characters():
    blob = "x" * 100_000
    shaped = shape([blob])
    assert shaped.unit == "characters" and len(shaped.text) < 10_100 and shaped.body == blob
    assert shaped.text.startswith("x" * 5000) and shaped.text.endswith("x" * 5000)


def test_giant_first_item_cannot_defeat_the_limit():
    rows = [{"blob": "x" * 90_000}] + [{"i": i} for i in range(100)]
    shaped = shape([json.dumps(rows)])
    body = json.loads(shaped.text)  # still JSON: the blob is cut, the small rows stay
    assert shaped.is_preview and len(shaped.text) < 10_000
    assert body[0]["blob"].startswith("xxx") and "characters]" in body[0]["blob"] and body[-1] == {"i": 99}


def test_small_rows_before_a_giant_one_do_not_leave_the_preview_empty():
    text = json.dumps({"slug": "x", "title": "Braess", "body": "word " * 4000, "tags": ["a"]}, indent=2)
    shaped = shape([text])
    assert shaped.is_preview and "word word" in shaped.text and len(shaped.text) < len(text) / 5


def test_nested_json_without_a_list_stays_valid_json():
    data = {"id": 7, "report": {"status": "ok", "intro": "alpha " * 2000, "details": "beta " * 3000}}
    shaped = shape([json.dumps(data)])
    body = json.loads(shaped.text)
    assert shaped.is_preview and len(shaped.text) < 2 * len(json.dumps(data)) / 10
    assert body["id"] == 7 and body["report"]["status"] == "ok"
    assert body["report"]["intro"].startswith("alpha") and body["report"]["details"].startswith("beta")


def test_a_big_field_beside_a_list_does_not_hide_the_rows():
    rows = [{"id": i, "name": f"user{i}"} for i in range(1000)]
    shaped = shape([json.dumps({"page": 1, "rows": rows, "debug": "y" * 20_000})])
    body = json.loads(shaped.text)
    assert body["page"] == 1 and body["rows"][0] == {"id": 0, "name": "user0"} and len(body["rows"]) > 20
    assert body["rows"][-1].endswith("more items]") and body["debug"].endswith("characters]")


def test_many_big_fields_are_named_when_they_do_not_fit():
    data = {f"section{i}": "word " * 100 for i in range(300)}
    body = json.loads(shape([json.dumps(data)]).text)
    assert "section0" in body and body["_omitted"][-1].endswith("more")


def stamp(second):
    return f"2026-01-01T10:{second // 60:02}:{second % 60:02}"


def test_lines_differing_only_by_timestamp_are_merged_and_the_original_is_kept():
    lines = [f"{stamp(0)} start", *[f"{stamp(i)} connection retry" for i in range(600)], f"{stamp(600)} done"]
    text = "\n".join(lines)
    shaped = shape([text])
    assert f"{stamp(0)} connection retry  [repeated 600 times, last: {stamp(599)}]" in shaped.text
    assert "times in between are not shown" in shaped.note and not shaped.body_note
    assert shaped.body == text  # nothing is lost from what can be loaded


def test_identical_lines_with_timestamps_are_merged_without_a_warning():
    shaped = shape(["\n".join([f"[{stamp(5)}] retry"] * 100)])
    assert shaped.text == f"[{stamp(5)}] retry  [repeated 100 times]" and not shaped.note


def test_csv_values_after_a_timestamp_are_not_treated_as_repeats():
    text = "\n".join(f"{stamp(i)},{i}" for i in range(100))
    assert shape([text]) is None


def test_an_error_at_the_end_of_a_log_is_in_the_preview():
    lines = [f"{stamp(i)} request {i} handled" for i in range(400)] + [f"{stamp(400)} ERROR disk full"]
    shaped = shape(["\n".join(lines)])
    assert shaped.is_preview and "ERROR disk full" in shaped.text


def test_parts_of_a_log_by_pattern_position_and_end():
    body = "\n".join(f"request {i} {'ERROR' if i % 100 == 7 else 'ok'}" for i in range(1000))
    assert part(body, grep="error").split("\n")[:2] == ["[10 of 10 matching rows]", "7: request 7 ERROR"]
    assert part(body, offset=500, limit=2) == "[2 of 1,000 rows; next offset=502]\n500: request 500 ok\n501: request 501 ok"
    assert part(body, tail=1) == "[1 of 1,000 rows]\n999: request 999 ok"
    assert part(body, grep="ok", limit=3).startswith("[3 of 990 matching rows; next offset=3]")
    assert part(body, grep="(no such") == "[0 of 0 matching rows]"  # not a valid regex: taken as text


def test_parts_of_json_rows_reach_the_fields_around_them():
    body = json.dumps({"cursor": "abc123", "rows": [{"id": i} for i in range(100)]})
    assert part(body, offset=42, limit=1).endswith('42: {"id":42}')
    assert "cursor: abc123" in part(body, grep="cursor")


def test_parts_of_other_json_are_path_value_lines():
    body = json.dumps({"post": {"title": "Braess", "body": "first\nthe paradox\nlast"}})
    assert part(body, grep="paradox").endswith("2: post.body: the paradox")


def test_one_huge_line_is_searched_in_pieces():
    body = "a" * 50_000 + "needle" + "b" * 50_000
    found = part(body, grep="needle")
    assert "needle" in found and len(found) < 1_100


def test_a_huge_python_literal_is_not_evaluated():
    text = str([{"id": i, "city": "Pune"} for i in range(40_000)])  # over 1 MB
    shaped = shape([text])
    assert shaped.unit == "characters" and shaped.body == text
    assert '{\'id\': 39999' in part(text, grep="39999")


def test_digits_and_punctuation_count_for_more_than_words():
    assert estimate_tokens("2026-12-27 10:00:00," * 100) > 2 * estimate_tokens("connection refused. " * 100)


def test_odd_python_rows_do_not_crash_or_slip_past_the_limit():
    big = "word " * 3000
    for rows in ([{1: big}, {2: big}], [{None: big}, {True: big}], [{"a": (big, 1)}, {"a": (2,)}]):
        shaped = shape([str(rows)])
        assert shaped.is_preview and len(shaped.text) < len(str(rows)) / 4


ORDERS = json.dumps({"total": 3, "rows": [
    {"id": 1, "city": "Pune", "paid": True, "amount": 50, "date": "2026-01-05", "buyer": {"name": "Asha"}},
    {"id": 2, "city": "Chennai", "paid": False, "amount": 700, "date": "2026-02-01", "buyer": {"name": "Ravi"}},
    {"id": 3, "city": "Pune", "paid": False, "amount": 120, "date": "2026-03-09", "buyer": {"name": "Kiran"}},
]})


def rows_of(shown):
    return shown.split("\n")[1:]


def test_where_and_fields_work_like_a_query():
    assert [row.split(":")[0] for row in rows_of(part(ORDERS, where=["city=pune"]))] == ["0", "2"]
    assert rows_of(part(ORDERS, where=["amount>100", "paid=false"], fields=["id"])) == ["1: 2", "2: 3"]
    assert rows_of(part(ORDERS, where=["city!=Pune"], fields="buyer.name")) == ["1: Ravi"]
    both = part(ORDERS, where=["date>=2026-02-01", ".buyer.name~^k"], fields="id, city")
    assert rows_of(both) == ['2: {"id":3,"city":"Pune"}']
    assert part(ORDERS, where={"paid": True}).startswith("[1 of 1 matching rows]")
    assert part(ORDERS, where=["amount>0"], limit=2).startswith("[2 of 3 matching rows; next offset=2]")
    assert rows_of(part(ORDERS, fields=["total"])) == ["0: 3"]


def test_path_goes_into_nested_json():
    body = json.dumps({"report": {"sections": [{"title": "a", "words": 10}, {"title": "b", "words": 900}]}})
    assert rows_of(part(body, path="report.sections", where=["words>100"], fields=["title"])) == ["1: b"]
    assert rows_of(part(body, path="report.sections[0].title")) == ["0: a"]


def test_filters_work_on_one_json_value_per_block_or_line():
    events = [{"level": level, "n": n} for n, level in enumerate(["info", "error", "info"])]
    blocks = "\n".join(json.dumps(event, indent=2) for event in events)
    assert rows_of(part(blocks, where=["level=error"], fields=["n"])) == ["1: 1"]
    lines = "\n".join(map(json.dumps, events))
    assert rows_of(part(lines, where=["n=2"], fields=["level"])) == ["2: info"]


def test_a_wrong_name_is_an_error_not_an_empty_answer():
    with pytest.raises(ValueError, match="Fields: id, city"):
        part(ORDERS, where=["cty=Pune"])
    with pytest.raises(ValueError, match="not JSON"):
        part("plain log\n2026-01-01 another line", where=["a=1"])
    with pytest.raises(ValueError, match="not a condition"):
        part(ORDERS, where=["city"])
    with pytest.raises(ValueError, match="No 'rows.9'"):
        part(ORDERS, path="rows.9")


def test_very_deeply_nested_json_can_still_be_read():
    body = '{"a":' * 2000 + '"' + "x" * 20_000 + '"' + "}" * 2000
    assert shape([body]).is_preview and part(body).startswith("[") and "xxx" in part(body, path="a", grep="xxx")


# ----- records as tables, totals, and the summary beside a preview

SALES = [
    {"id": i, "city": ["Pune", "Delhi", "Goa"][i % 3], "status": "failed" if i % 7 == 0 else "ok", "total": 10 + i % 50}
    for i in range(600)
]


def records_of(table):
    return [dict(zip(table["columns"], row)) for row in table["rows"]]


def test_a_table_loses_nothing_and_says_each_key_once():
    rows = SALES[:40]
    text = json.dumps({"page": 1, "data": rows})
    shaped = shape([text])
    body = json.loads(shaped.text)
    assert not shaped.is_preview and "columns and rows" in shaped.note
    assert body["page"] == 1 and records_of(body["data"]) == rows
    assert shaped.body == text and len(shaped.text) < 0.6 * len(text)


def test_compaction_can_spare_a_preview():
    rows = SALES[:120]
    text = json.dumps(rows, indent=2)
    shaped = shape([text], threshold=estimate_tokens(text) // 2)
    assert not shaped.is_preview and records_of(json.loads(shaped.text)) == rows


def test_exact_text_and_other_json_are_left_alone():
    assert shape([json.dumps(SALES[:40])], dedupe=False) is None
    package = json.dumps({"name": "x", "scripts": {"a": "b"}, "files": ["y"] * 3}, indent=2)
    assert shape([package]) is None  # no records: not rewritten, so that an edit can still match it
    mixed = [{"a": 1, "note": "n" * 40}, {"b": 2, "note": "n" * 40}] * 3
    assert "columns" not in shape([json.dumps(mixed)]).text  # different keys: a table would lose that


def test_one_text_block_per_record_makes_a_table_too():
    blocks = [json.dumps(row) for row in SALES[:30]]
    assert records_of(json.loads(shape(blocks).text)) == SALES[:30]


def test_a_preview_comes_with_totals_over_every_row():
    shaped = shape([json.dumps(SALES)])
    assert shaped.is_preview and len(json.loads(shaped.text)["rows"]) == 60
    totals = sum(row["total"] for row in SALES)
    assert f"sum {totals}," in shaped.summary and "Over all 600 rows" in shaped.summary
    assert "status ok=514, failed=86" in shaped.summary and "city Pune=200" in shaped.summary
    assert " id " not in shaped.summary  # identifiers are not added up


def test_group_by_and_stats_match_the_data():
    body = json.dumps({"data": SALES})
    header, out = part(
        body, where=["status=ok"], group_by=["city"], stats=["count", "sum:total", "avg(total)", "distinct:id"],
        sort="-sum:total",
    ).split("\n")
    assert header == "[3 of 3 groups, from 514 rows]"
    got = records_of(json.loads(out))
    want = {}
    for row in SALES:
        if row["status"] == "ok":
            want.setdefault(row["city"], []).append(row["total"])
    assert [g["city"] for g in got] == sorted(want, key=lambda c: -sum(want[c]))
    for group in got:
        values = want[group["city"]]
        assert group["count"] == len(values) == group["distinct:id"] and group["sum:total"] == sum(values)
        assert abs(group["avg:total"] - sum(values) / len(values)) < 1e-4


def test_totals_without_groups_top_rows_and_mistakes():
    body = json.dumps(SALES)
    assert part(body, stats="max:total") == '[from 600 rows]\n{"columns":["max:total"],"rows":[[59]]}'
    top = part(body, sort="-total", fields=["id", "total"], limit=2).split("\n")
    assert top[0] == "[2 of 600 rows; next offset=2]" and top[1] == '49: {"id":49,"total":59}'
    text = json.dumps([{"k": "a", "v": "5"}, {"k": "a", "v": "n/a"}, {"k": "b", "v": None}])
    header, out = part(text, group_by="k", stats=["sum:v"]).split("\n")
    assert "left out of v" in header and json.loads(out)["rows"] == [["a", 5.0], ["b", None]]
    for wrong in ({"group_by": ["colour"]}, {"stats": ["median:total"]}, {"group_by": ["city"], "sort": "x"}):
        with pytest.raises(ValueError):
            part(body, **wrong)


def test_totals_count_every_row_even_when_repeats_were_merged():
    rows = [{"sku": f"p{i % 3}", "qty": 2, "name": "widget " * 8} for i in range(600)]
    shaped = shape([json.dumps(rows)])
    assert "_count" in shaped.text  # shown merged
    out = part(shaped.source, stats=["count", "sum:qty"]).split("\n")[1]
    assert json.loads(out)["rows"] == [[600, 1200]]


def test_a_preview_has_a_maximum_size_however_big_the_result():
    rows = [{"id": i, "city": "Pune", "note": "word " * (300 if i < 200 else 1)} for i in range(5000)]
    log = "\n".join(f"request {i} took {i % 977} ms" for i in range(50_000))
    fields = json.dumps({f"field{i}": "word " * 200 for i in range(500)})
    # even rows, very uneven rows (big ones first), a log, one big object and one huge line
    for text in (json.dumps(rows[200:]), json.dumps(rows), log, fields, "x" * 2_000_000):
        shaped = shape([text], max_preview=1000)
        assert shaped.is_preview and shaped.body == text
        assert 300 < estimate_tokens(shaped.text) <= 1000
