import json

from results import shape


def test_small_unique_result_is_untouched():
    assert shape(["one\ntwo\nthree"]) is None


def test_code_with_non_adjacent_repeats_is_not_rewritten():
    code = "\n".join(f"def f{i}():\n    return None\n\n" for i in range(20))
    assert shape([code]) is None


def test_duplicate_json_rows_keep_their_counts():
    rows = [{"status": "failed", "code": 500}] * 40 + [{"status": "ok", "code": 200}]
    shaped = shape([json.dumps({"total": 41, "rows": rows})])
    body = json.loads(shaped.text.split("\n")[0])
    assert not shaped.is_preview and body["total"] == 41
    assert body["rows"] == [{"status": "failed", "code": 500, "_count": 40}, {"status": "ok", "code": 200}]


def test_key_order_does_not_hide_a_duplicate():
    rows = [{"a": 1, "b": "x" * 50}, {"b": "x" * 50, "a": 1}] * 5
    body = json.loads(shape([json.dumps(rows)]).text.split("\n")[0])
    assert len(body) == 1 and body[0]["_count"] == 10


def test_sql_rows_printed_by_python_servers_are_rows():
    text = str([{"id": i, "city": "Pune", "note": None} for i in range(600)])
    shaped = shape([text])
    assert (shaped.shown, shaped.total, shaped.unit) == (60, 600, "items")
    assert json.loads(shaped.text)[-1] == {"id": 59, "city": "Pune", "note": None}
    assert shaped.full == text


def test_repeated_text_blocks_are_merged():
    shaped = shape(["same search hit " * 5] * 10)
    assert shaped.text.endswith("[repeated 10 times]")


def test_large_text_is_limited_but_fully_kept():
    text = "\n".join(f"line {i} " + "x" * 40 for i in range(1000))
    shaped = shape([text])
    assert shaped.is_preview and (shaped.shown, shaped.total, shaped.unit) == (100, 1000, "lines")
    assert shaped.full == text and text.startswith(shaped.text)


def test_one_giant_row_is_cut_by_characters():
    blob = "x" * 100_000
    shaped = shape([blob])
    assert shaped.unit == "characters" and len(shaped.text) == 10_000 and shaped.full == blob


def test_giant_first_item_cannot_defeat_the_limit():
    rows = [{"blob": "x" * 90_000}] + [{"i": i} for i in range(100)]
    shaped = shape([json.dumps(rows)])
    assert shaped.unit == "characters" and len(shaped.text) < 10_000


def test_small_rows_before_a_giant_one_do_not_leave_the_preview_empty():
    text = json.dumps({"slug": "x", "title": "Braess", "body": "word " * 4000, "tags": ["a"]}, indent=2)
    shaped = shape([text])
    assert shaped.is_preview and "word word" in shaped.text and len(shaped.text) < len(text) / 5
