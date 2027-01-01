"""Shrink a tool result before the model reads it: DISTINCT first, then a table, then LIMIT.

A result is treated as a list of rows:
  - several text blocks          -> one row per block
  - JSON with a list in it       -> one row per list item
  - plain text                   -> one row per line
Other JSON stays valid JSON, with the long strings and lists inside it cut short.
JSON records are written as columns and rows, so that each key is said once: nothing is lost.
`part` reads slices of a saved result. JSON can be filtered, sorted, grouped and totalled.
"""

from __future__ import annotations

import ast
import json
import math
import re
import string
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from itertools import groupby
from typing import Any

LITERAL_MAX = 1_000_000  # ast.literal_eval takes hundreds of bytes of memory per byte of input
LETTERS, DIGITS, PUNCTUATION = (s.encode() for s in (string.ascii_letters, string.digits, string.punctuation))
WIDE = 1000  # `part` splits longer rows, so that one huge line can still be searched and paged
TIMESTAMP = re.compile(r"\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?\]?(?=\s)")


CONDITION = re.compile(r"\s*(.+?)\s*(!=|>=|<=|==|=|>|<|~)\s*(.*?)\s*", re.DOTALL)  # name, operator, value
STATISTIC = re.compile(r"\s*(count|sum|avg|min|max|distinct)\b\s*[:( ]?\s*([^()]*?)\s*\)?\s*", re.IGNORECASE)
TABLE_NOTE = "[JSON records shown as columns and rows; same values. distinct=false gives the exact text]"
_MISSING = object()


def estimate_tokens(text: str) -> int:
    """A rough token count. Characters are weighed by kind: len/4 reads logs and JSON up to 45% low."""
    plain = text.encode("ascii", "ignore")

    def number_of(kind: bytes) -> int:
        return len(plain) - len(plain.translate(None, kind))

    weighed = 0.18 * number_of(LETTERS) + 0.65 * number_of(DIGITS) + 0.4 * number_of(PUNCTUATION)
    other = len(text) - len(plain)  # other scripts and symbols
    return math.ceil(weighed + 2 * plain.count(b"\n") + 0.5 * other)


def compact(value: Any, *, sort_keys: bool = False) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=sort_keys)


@dataclass
class Table:
    rows: list[Any]
    unit: str  # "items" | "blocks" | "lines" | "json" (no list to call rows: the one row is the value)
    render: Callable[[list[Any]], str]


@dataclass
class Shaped:
    text: str  # what the model reads now: the data only, so that JSON stays valid
    body: str  # everything, for load_full_result
    note: str  # what was merged in `text`, to be said beside it
    body_note: str  # the same for `body`
    is_preview: bool
    shown: int = 0
    total: int = 0
    unit: str = ""
    extent: str = ""  # what a preview holds, in words
    source: str = ""  # what `part` reads: like `body`, but JSON keeps every row, so that totals are right
    summary: str = ""  # a line about all the records, beside a preview of some of them


def _largest_list(value: Any, path: tuple[str, ...] = ()) -> tuple[tuple[str, ...], int] | None:
    """Path and size of the biggest list (2+ items) at most three keys deep."""
    if isinstance(value, list):
        return (path, len(compact(value))) if len(value) >= 2 else None
    if isinstance(value, dict) and len(path) < 3:
        found = [hit for key, item in value.items() if (hit := _largest_list(item, (*path, key)))]
        return max(found, key=lambda hit: hit[1], default=None)
    return None


def _replace(value: Any, path: tuple[str, ...], rows: list[Any]) -> Any:
    if not path:
        return rows
    return {**value, path[0]: _replace(value[path[0]], path[1:], rows)}


def _load(text: str) -> Any:
    """JSON, or the Python-literal rows that many Python servers return (str(rows))."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        pass
    if not text.startswith("[{") or len(text) > LITERAL_MAX:
        return None
    try:
        data = ast.literal_eval(text)  # literals only, never runs code
        compact(data, sort_keys=True)  # must be expressible as JSON
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None
    return data


def _json_table(text: str) -> Table | None:
    if not text.lstrip().startswith(("[", "{")):
        return None
    data = _load(text.strip())
    if data is None:
        return None
    hit = _largest_list(data)
    # Only treat it as rows if that list is most of the payload.
    if hit is None or hit[1] < len(compact(data)) / 2:
        return Table([data], "json", lambda new: compact(new[0]))
    path = hit[0]
    rows = data
    for key in path:
        rows = rows[key]
    return Table(rows, "items", lambda new: compact(_replace(data, path, new)))


def parse(blocks: list[str]) -> Table:
    if len(blocks) > 1:
        return Table(blocks, "blocks", "\n".join)
    text = blocks[0] if blocks else ""
    return _json_table(text) or Table(text.split("\n"), "lines", "\n".join)


def _split_time(line: str) -> tuple[str, str]:
    """A leading timestamp and the rest of the line, or ("", line)."""
    match = TIMESTAMP.match(line)
    if match and line[match.end() :].strip():
        return match[0], line[match.end() :]
    return "", line


def _merge_lines(lines: list[str]) -> tuple[list[str], bool]:
    """Merge back-to-back repeats, like `uniq -c`. Order matters in logs and files.

    Lines that differ only in their leading timestamp count as repeats. The first line and
    the last time are kept, the times in between are not: then the second value is True.
    """

    def event(line: str) -> tuple[bool, str]:
        time, rest = _split_time(line)
        return bool(time), rest

    out: list[str] = []
    lost = False
    for (timed, _), group in groupby(lines, event):
        run = list(group)
        if len(run) < 3 or not run[0].strip():
            out.extend(run)
        elif timed and len(set(run)) > 1:
            lost = True
            last = _split_time(run[-1])[0].strip("[]")
            out.append(f"{run[0]}  [repeated {len(run)} times, last: {last}]")
        else:
            out.append(f"{run[0]}  [repeated {len(run)} times]")
    return out, lost


def distinct(table: Table) -> tuple[list[Any], bool]:
    """Merge repeats, keeping their counts. The second value says whether anything was lost."""
    if table.unit == "lines":
        return _merge_lines(table.rows)

    def key(row: Any) -> str:
        return row if table.unit == "blocks" else compact(row, sort_keys=True)

    counts = Counter(map(key, table.rows))
    seen: set[str] = set()
    out = []
    for row in table.rows:
        k = key(row)
        if k in seen:
            continue
        seen.add(k)
        count = counts[k]
        if count == 1:
            out.append(row)
        elif table.unit == "blocks":
            out.append(f"{row}  [repeated {count} times]")
        elif isinstance(row, dict) and "_count" not in row:
            out.append({**row, "_count": count})
        else:
            out.append({"value": row, "_count": count})
    return out, False


def _columns(rows: Any, counted: bool) -> list[str] | None:
    """The keys of rows that are records, if a table of them would lose nothing."""
    if len(rows) < 3 or not all(isinstance(row, dict) and row for row in rows):
        return None
    extra = {"_count"} if counted else set()  # DISTINCT's own count is left out of rows seen once
    keys = [key for key in rows[0] if key not in extra]
    if not keys or any(row.keys() - extra != set(keys) for row in rows):
        return None
    if counted and any("_count" in row for row in rows):
        keys.append("_count")
    return keys


def tabulate(value: Any, *, counted: bool = False, depth: int = 0) -> Any:
    """Lists of records become {"columns": [...], "rows": [[...]]}, at any depth."""
    if depth > 30:
        return value
    if isinstance(value, (list, tuple)):
        if keys := _columns(value, counted):
            return {"columns": keys, "rows": [[tabulate(row.get(k, 1), depth=depth + 1) for k in keys] for row in value]}
        return [tabulate(item, counted=counted, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        return {key: tabulate(item, counted=counted, depth=depth + 1) for key, item in value.items()}
    return value


def _as_table(text: str, counted: bool = False) -> str | None:
    """`text` with its records written as a table, if it is JSON and that saves a fifth or more."""
    if not text.lstrip().startswith(("[", "{")):
        return None
    try:
        data = _json_values(text)
        table = tabulate(data, counted=counted)
        if table == data:  # no records: leave the text as the server wrote it
            return None
        out = compact(table)
    except (ValueError, TypeError, RecursionError):
        return None
    return out if len(text) - len(out) >= max(200, len(text) // 5) else None


def _records(text: str) -> list[Any]:
    """The main list of a JSON result, or []."""
    try:
        data = _json_values(text)
    except ValueError:
        return []
    if isinstance(data, dict) and (hit := _largest_list(data)):
        for key in hit[0]:
            data = data[key]
    return data if isinstance(data, list) else []


def _tidy(number: float) -> float | int:
    if isinstance(number, float) and math.isfinite(number):
        return int(number) if number.is_integer() else round(number, 4)
    return number


def summarize(rows: list[Any], room: int = 500) -> str:
    """Totals and counts over all the records, so that a preview isn't taken for the whole."""
    if len(rows) < 3 or not all(isinstance(row, dict) for row in rows):
        return ""
    notes = []
    for name in dict.fromkeys(key for row in rows[:200] for key in row):
        if name.lower() == "id" or name.lower().endswith("_id") or name.endswith(("Id", "ID")):
            continue  # adding up identifiers means nothing
        values = [row[name] for row in rows if row.get(name) is not None]
        if not values:
            continue
        if all(type(value) in (int, float) for value in values):
            total = sum(values)
            low, high, mean = _tidy(min(values)), _tidy(max(values)), _tidy(total / len(values))
            note = f"{name} min {low}, max {high}, sum {_tidy(total)}, avg {mean}"
        elif all(isinstance(value, (str, bool)) for value in values):
            counts = Counter(values)  # worth listing only when a few values repeat
            if len(counts) > 8 or 2 * len(counts) > len(values) or any(len(str(v)) > 30 for v in counts):
                continue
            note = f"{name} " + ", ".join(f"{value}={count}" for value, count in counts.most_common())
        else:
            continue
        if len(note) <= room:
            room -= len(note)
            notes.append(note)
    return f"[Over all {len(rows):,} rows: {'; '.join(notes)}]" if notes else ""


def _prune(value: Any, room: int, depth: int = 0) -> Any:
    """A JSON value cut to about `room` characters: still valid JSON, every cut marked with …"""
    if len(compact(value)) <= room:
        return value
    if depth > 30 and not isinstance(value, str):  # very deep: cut the rest as text
        value = compact(value)
    if isinstance(value, str):
        keep = max(room - 30, 20)
        return value if keep >= len(value) else f"{value[:keep]}… [+{len(value) - keep:,} characters]"
    if isinstance(value, (list, tuple)):  # tuples come from Python-literal rows
        out: list[Any] = []
        left = room - 30  # leaves space for the closing marker
        for index, item in enumerate(value):
            size = len(compact(item)) + 1
            if size > left:
                if index:
                    break
                item = _prune(item, left // 2, depth + 1)  # a giant first item: show its start, then go on
                size = len(compact(item)) + 1
            out.append(item)
            left -= size
        if len(value) > len(out):
            out.append(f"… [+{len(value) - len(out):,} more items]")
        return out
    if isinstance(value, dict):
        kept: dict[str, Any] = {}
        big: list[str] = []
        left = room - 30
        for key, item in value.items():  # small fields (ids, names, counts) stay whole
            size = len(compact({key: item}))
            if size <= min(room // 10, left):
                kept[key] = item
                left -= size
            else:
                big.append(key)
        omitted = []
        for index, key in enumerate(big):  # the big ones share what is left
            if left < 60:
                omitted.append(key)
                continue
            share = max(left // (len(big) - index), min(200, left))  # fewer fields, but readable
            kept[key] = _prune(value[key], share - len(str(key)) - 4, depth + 1)
            left -= len(compact({key: kept[key]}))
        out_dict = {key: kept[key] for key in value if key in kept}
        if omitted:
            more = [f"… +{len(omitted) - 20:,} more"] if len(omitted) > 20 else []
            out_dict["_omitted"] = omitted[:20] + more
        return out_dict
    return value


def _cut(table: Table, view: str, share: float) -> tuple[str, int, int, str, str]:
    """About `share` of a result: the text, how much is shown of how much, and what that is in words."""
    budget = math.ceil(len(view) * share)
    total, unit = len(table.rows), table.unit
    head, shown, extent = "", 0, ""
    if unit == "lines":
        half = max(1, math.ceil(total * share / 2))  # both ends, because errors are often last
        if 2 * half < total:
            shown = 2 * half
            gap = f"[... {total - shown:,} lines not shown ...]"
            head = "\n".join([*table.rows[:half], gap, *table.rows[-half:]])
            extent = f"first {half:,} and last {half:,} of {total:,} lines"
    elif unit != "json":
        shown = max(1, math.ceil(total * share))
        head = table.render(table.rows[:shown])
        extent = f"first {shown:,} of {total:,} {unit}"

    # Very uneven rows (one holds a whole article) can make that nearly everything or nearly nothing.
    if not budget / 2 <= len(head) <= 2 * budget:
        pruned = compact(_prune(_load(view.strip()), budget)) if unit in ("items", "json") else ""
        if pruned and len(pruned) <= 2 * budget:
            head, shown, total, unit = pruned, 0, 0, "json"
            extent = "long text and lists are cut short where marked with …"
        else:
            half = max(budget // 2, 1)  # view[-0:] would be all of it
            head = f"{view[:half]}\n[... {len(view) - 2 * half:,} characters not shown ...]\n{view[-half:]}"
            shown, total, unit = 2 * half, len(view), "characters"
            extent = f"first {half:,} and last {half:,} of {total:,} characters"
    return head, shown, total, unit, extent


def shape(
    blocks: list[str], *, dedupe: bool = True, threshold: int = 2000, ratio: float = 0.1, max_preview: int = 2000
) -> Shaped | None:
    """Return the smaller version of a result, or None to leave it untouched."""
    table = parse(blocks)
    original = "\n".join(blocks)
    view = body = original  # view: what is shown from. body: what is saved, with nothing lost
    merged = lost = False

    if dedupe and table.unit != "json":
        rows, lossy = distinct(table)
        if len(rows) < len(table.rows):
            candidate = table.render(rows)
            # Don't rewrite a result for a trivial saving.
            if len(original) - len(candidate) >= max(200, len(original) // 10):
                view, merged, lost = candidate, True, lossy
                table = replace(table, rows=rows)
                if not lost:
                    body = candidate

    note = ""
    if lost:
        note = "[DISTINCT: lines differing only in their timestamp are merged; times in between are not shown]"
    elif merged and table.unit == "items":
        note = "[DISTINCT: identical items merged, _count = how many]"
    body_note = "" if lost else note

    # JSON is read in parts from the original: merged rows would make counts and sums wrong.
    source = original if merged and _records(original) else body
    counted = merged and table.unit == "items"

    # Records as a table say each key once. distinct=false asks for the exact text.
    as_table = _as_table(view, counted) if dedupe else None
    small = as_table or view
    if estimate_tokens(small) <= threshold:
        if not (merged or as_table):
            return None
        if as_table:
            note = "\n".join(filter(None, (note, TABLE_NOTE)))
        return Shaped(small, body, note, body_note, False, source=source)

    # LIMIT: about `ratio` of the result, and never more than about `max_preview` tokens.
    share = min(ratio, max_preview / estimate_tokens(small))
    while True:
        head, shown, total, unit, extent = _cut(table, view, share)
        if dedupe:
            head = _as_table(head, counted) or head
        tokens = estimate_tokens(head)
        if tokens <= max_preview or share * len(view) <= 200:
            break
        share *= 0.9 * max_preview / tokens  # rows or lines of very different sizes: ask for less
    summary = summarize(_records(original))
    return Shaped(head, body, note, body_note, True, shown, total, unit, extent, source, summary)


def _flatten(value: Any, path: str = "", depth: int = 0) -> Iterator[str]:
    """A JSON value as "path: value" lines, so that it can be searched and paged."""
    if isinstance(value, (dict, list)) and value and depth < 50:
        for key, item in value.items() if isinstance(value, dict) else enumerate(value):
            yield from _flatten(item, f"{path}.{key}" if path else str(key), depth + 1)
    else:
        for line in _plain(value).split("\n"):
            yield f"{path}: {line}" if path else line


def _narrow(rows: list[str]) -> list[str]:
    return [row[at : at + WIDE] for row in rows for at in range(0, len(row) or 1, WIDE)]


def _plain(value: Any) -> str:
    return value if isinstance(value, str) else compact(value)


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _pattern(text: str) -> re.Pattern[str]:
    try:
        return re.compile(text, re.IGNORECASE)
    except re.error:  # not a regular expression: look for it as written
        return re.compile(re.escape(text), re.IGNORECASE)


# ----- filtering the JSON of a saved result, a small and safe part of what jq does


def _json_values(body: str) -> Any:
    """The JSON of a saved result. One value per block or line makes a list of them."""
    text = body.strip()
    data = _load(text)
    if data is not None:
        return data
    decoder, values, at = json.JSONDecoder(), [], 0
    try:
        while at < len(text):
            value, at = decoder.raw_decode(text, at)
            if not isinstance(value, (dict, list)):
                raise ValueError
            values.append(value)
            while at < len(text) and text[at].isspace():
                at += 1
    except (ValueError, RecursionError):
        values = []
    if not values:
        raise ValueError("This result is not JSON, so path, where, fields, sort and totals don't apply. Use grep.")
    return values


def _get(value: Any, name: str) -> Any:
    """What "a.b.0" (or ".a.b[0]") points to inside `value`, or _MISSING."""
    if isinstance(value, dict) and name in value:  # a key may itself contain dots
        return value[name]
    for key in name.replace("[]", "").replace("[", ".").replace("]", "").strip(". ").split("."):
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, (list, tuple)) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        else:
            return _MISSING
    return value


def _matches(found: Any, op: str, wanted: str) -> bool:
    if op == "~":
        return found is not _MISSING and bool(_pattern(wanted).search(_plain(found)))
    if op in ("=", "==", "!="):
        number = _number(wanted)
        if isinstance(found, (int, float)) and not isinstance(found, bool) and number is not None:
            same = found == number
        else:
            same = found is not _MISSING and _plain(found).casefold() == wanted.casefold()
        return same != (op == "!=")
    if found is _MISSING or found is None:
        return False
    left, right = _number(found), _number(wanted)
    if left is None or right is None:
        left, right = _plain(found), wanted  # ISO dates compare correctly as text
    return {">": left > right, ">=": left >= right, "<": left < right, "<=": left <= right}[op]


def _field_names(rows: list[Any]) -> str:
    names = dict.fromkeys(str(key) for row in rows[:50] if isinstance(row, dict) for key in row)
    return ", ".join(list(names)[:30]) or "none"


def _filtered(body: str, path: str, where: list[str], names: list[str]) -> tuple[Any, list[tuple[int, Any]]]:
    """The data at `path`, and its rows that meet every condition, each with its position.

    `names` are the other fields about to be used, so that a misspelled one is reported.
    """
    conditions = []
    for text in where:
        match = CONDITION.fullmatch(text)
        if not match:
            raise ValueError(f"{text!r} is not a condition. Use name=value, or !=, >, >=, <, <=, ~ (regex).")
        conditions.append((match[1], match[2], match[3].strip("\"'")))
    names = [name for name, _, _ in conditions] + names

    data = _json_values(body)
    if path.strip(". []"):
        found = _get(data, path)
        if found is _MISSING:
            raise ValueError(f"No {path!r} in this result. Fields: {_field_names([data])}")
        data = found
    elif isinstance(data, dict) and all(_get(data, name) is _MISSING for name in names):
        if names and (hit := _largest_list(data)):  # the names are about the rows inside, as in the preview
            for key in hit[0]:
                data = data[key]
    if isinstance(data, str):
        data = data.split("\n")

    rows = data if isinstance(data, list) else [data]
    # A misspelled name must not read as "nothing matches".
    unknown = [name for name in names if rows and all(_get(row, name) is _MISSING for row in rows)]
    if unknown:
        raise ValueError(f"No row has {', '.join(map(repr, unknown))}. Fields: {_field_names(rows)}")

    chosen = [
        (number, row)
        for number, row in enumerate(rows)
        if all(_matches(_get(row, name), op, wanted) for name, op, wanted in conditions)
    ]
    return data, chosen


def _ordered(rows: list[Any], value_of: Callable[[Any], Any], descending: bool) -> list[Any]:
    """Sorted by number where every value is one, else as text. Rows without a value go last."""
    present = [row for row in rows if value_of(row) is not _MISSING and value_of(row) is not None]
    absent = [row for row in rows if value_of(row) is _MISSING or value_of(row) is None]
    numeric = all(_number(value_of(row)) is not None for row in present)
    key = (lambda row: _number(value_of(row))) if numeric else (lambda row: _plain(value_of(row)))
    return sorted(present, key=key, reverse=descending) + absent


def _sort_name(sort: str) -> tuple[str, bool]:
    """ "-total" or "total desc" means largest first."""
    name, _, direction = sort.strip().partition(" ")
    return name.lstrip("-+"), name.startswith("-") or direction.lower() == "desc"


def _select(body: str, path: str, where: list[str], fields: list[str], sort: str) -> list[tuple[int, str]]:
    """The rows left after `path`, `where`, `sort` and `fields`, each with its position before them."""
    by, descending = _sort_name(sort)
    data, chosen = _filtered(body, path, where, fields + ([by] if by else []))
    if by:
        chosen = _ordered(chosen, lambda pair: _get(pair[1], by), descending)
    if fields:
        picked = []
        for number, row in chosen:
            found = {name: value for name in fields if (value := _get(row, name)) is not _MISSING}
            picked.append((number, found[fields[0]] if len(fields) == 1 and found else found))
        chosen = picked
    if isinstance(data, dict):  # one object rather than rows: show it as "path: value" lines
        chosen = list(enumerate(_flatten(chosen[0][1]))) if chosen else []
    return [(number, _plain(row)) for number, row in chosen]


def _exact_number(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    number = _number(value)
    return number if number is not None and math.isfinite(number) else None


def _statistic(kind: str, name: str, rows: list[Any], gaps: set[str]) -> Any:
    if not name:
        return len(rows)
    values = [value for row in rows if (value := _get(row, name)) is not _MISSING and value is not None]
    if kind == "count":
        return len(values)
    if kind == "distinct":
        return len({compact(value, sort_keys=True) for value in values})
    numbers = [number for value in values if (number := _exact_number(value)) is not None]
    if len(numbers) < len(values):
        if kind in ("min", "max"):  # dates and names compare as text
            return (min if kind == "min" else max)(map(_plain, values))
        gaps.add(name)
    if not numbers:
        return None
    if kind in ("min", "max"):
        return (min if kind == "min" else max)(numbers)
    total = sum(numbers) if all(isinstance(n, int) for n in numbers) else math.fsum(numbers)
    return _tidy(total if kind == "sum" else total / len(numbers))


def _totals(
    body: str, path: str, where: list[str], group_by: list[str], stats: list[str], sort: str
) -> tuple[list[str], list[list[Any]], int, set[str]]:
    """SQL's GROUP BY over a saved result: columns, one row per group, rows counted, fields with gaps."""
    wanted = []
    for text in stats or ["count"]:
        match = STATISTIC.fullmatch(text)
        if not match or (not match[2] and match[1].lower() != "count"):
            raise ValueError(f"{text!r} is not a statistic. Use count, sum:name, avg:name, min:name, max:name or distinct:name.")
        wanted.append((match[1].lower(), "" if match[2] == "*" else match[2]))

    chosen = _filtered(body, path, where, group_by + [name for _, name in wanted if name])[1]
    groups: dict[str, tuple[list[Any], list[Any]]] = {}
    for _, row in chosen:
        key = [None if (value := _get(row, name)) is _MISSING else value for name in group_by]
        groups.setdefault(compact(key, sort_keys=True), (key, []))[1].append(row)
    if not group_by and not groups:
        groups[""] = ([], [])  # the statistics of no rows: a count of 0

    columns = [*group_by, *(f"{kind}:{name}" if name else kind for kind, name in wanted)]
    gaps: set[str] = set()
    table = [[*key, *(_statistic(kind, name, rows, gaps) for kind, name in wanted)] for key, rows in groups.values()]
    if sort.strip():
        by, descending = _sort_name(sort)
        matches = [c for c in columns if c == by] or [c for c in columns if c.split(":", 1)[-1] == by]
        if not matches:
            raise ValueError(f"Can't sort by {by!r}. Columns: {', '.join(columns)}")
        at = columns.index(matches[-1])
        table = _ordered(table, lambda row: row[at], descending)
    return columns, table, len(chosen), gaps


def _listed(value: Any) -> list[str]:
    """`where` and `fields` as a list of strings, however the model wrote them."""
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, dict):
        return [f"{key}={_plain(item)}" for key, item in value.items()]
    return [str(item) for item in value or [] if str(item).strip()]


def part(
    body: str,
    *,
    grep: str = "",
    offset: int = 0,
    limit: int = 50,
    tail: int = 0,
    path: str = "",
    where: Any = (),
    fields: Any = (),
    group_by: Any = (),
    stats: Any = (),
    sort: str = "",
) -> str:
    """Rows of a saved result. JSON can first be narrowed with `path`, `where` and `fields`,
    and ordered with `sort`. Then come the rows matching `grep`, and of those the last `tail`,
    or `limit` from `offset`. With `group_by` or `stats`, it is totals that are returned."""
    where = _listed(where)

    def names(value: Any) -> list[str]:
        return [name.strip() for item in _listed(value) for name in item.split(",") if name.strip()]

    fields, group_by, stats = names(fields), names(group_by), _listed(stats)
    if group_by or stats:
        if grep:
            raise ValueError("grep can't be used with group_by or stats. Filter with where.")
        columns, table, counted, gaps = _totals(body, path, where, group_by, stats, sort)
        groups = table[-tail:] if tail else table[offset : offset + limit]
        header = f"{len(groups):,} of {len(table):,} groups, " if group_by else ""
        header += f"from {counted:,} rows"
        if not tail and offset + len(groups) < len(table):
            header += f"; next offset={offset + len(groups)}"
        if gaps:
            header += f"; values that aren't numbers were left out of {', '.join(sorted(gaps))}"
        return f"[{header}]\n{compact({'columns': columns, 'rows': groups})}"

    around: list[str] = []  # fields next to the list of items: searched, but not counted as rows
    if path or where or fields or sort.strip():
        numbered = [(n, piece) for n, row in _select(body, path, where, fields, sort) for piece in _narrow([row])]
    else:
        table = parse([body])
        if table.unit == "items":
            rows = [compact(row) for row in table.rows]
            lines = _flatten(_load(table.render([])))
            around = [line for line in lines if line != "[]" and not line.endswith(": []")]
        elif table.unit == "json":
            rows = list(_flatten(table.rows[0]))
        else:
            rows = table.rows
        numbered = list(enumerate(_narrow(rows)))

    searched = [(row, f"{number}: {row}") for number, row in numbered]
    if grep:
        pattern = _pattern(grep)
        searched += [(line, line) for line in _narrow(around)]
        found = [shown for row, shown in searched if pattern.search(row)]
    else:
        found = [shown for _, shown in searched]

    chosen = found[-tail:] if tail else found[offset : offset + limit]
    kind = "matching rows" if grep or where else "rows"
    header = f"{len(chosen):,} of {len(found) if grep or where else len(numbered):,} {kind}"
    if not tail and offset + len(chosen) < len(found):
        header += f"; next offset={offset + len(chosen)}"
    return "\n".join([f"[{header}]", *chosen])
