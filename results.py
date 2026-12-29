"""Shrink a tool result before the model reads it: DISTINCT first, then LIMIT.

A result is treated as a list of rows:
  - several text blocks          -> one row per block
  - JSON with a list in it       -> one row per list item
  - plain text                   -> one row per line
Other JSON stays valid JSON, with the long strings and lists inside it cut short.
`part` reads slices of a saved result, filtered if it is JSON.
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


def shape(
    blocks: list[str], *, dedupe: bool = True, threshold: int = 2000, ratio: float = 0.1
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

    if estimate_tokens(view) <= threshold:
        return Shaped(view, body, note, body_note, False) if merged else None

    # LIMIT: about `ratio` of the result.
    budget = math.ceil(len(view) * ratio)
    total, unit = len(table.rows), table.unit
    head, shown, extent = "", 0, ""
    if unit == "lines":
        half = max(1, math.ceil(total * ratio / 2))  # both ends, because errors are often last
        if 2 * half < total:
            shown = 2 * half
            gap = f"[... {total - shown:,} lines not shown ...]"
            head = "\n".join([*table.rows[:half], gap, *table.rows[-half:]])
            extent = f"first {half:,} and last {half:,} of {total:,} lines"
    elif unit != "json":
        shown = max(1, math.ceil(total * ratio))
        head = table.render(table.rows[:shown])
        extent = f"first {shown:,} of {total:,} {unit}"

    # Very uneven rows (one holds a whole article) can make that nearly everything or nearly nothing.
    if not budget / 2 <= len(head) <= 2 * budget:
        pruned = compact(_prune(_load(view.strip()), budget)) if unit in ("items", "json") else ""
        if pruned and len(pruned) <= 2 * budget:
            head, shown, total, unit = pruned, 0, 0, "json"
            extent = "long text and lists are cut short where marked with …"
        else:
            half = budget // 2
            head = f"{view[:half]}\n[... {len(view) - 2 * half:,} characters not shown ...]\n{view[-half:]}"
            shown, total, unit = 2 * half, len(view), "characters"
            extent = f"first {half:,} and last {half:,} of {total:,} characters"
    return Shaped(head, body, note, body_note, True, shown, total, unit, extent)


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
        raise ValueError("This result is not JSON, so path, where and fields don't apply. Use grep.")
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


def _select(body: str, path: str, where: list[str], fields: list[str]) -> list[tuple[int, str]]:
    """The rows left after `path`, `where` and `fields`, each with its position before filtering."""
    conditions = []
    for text in where:
        match = CONDITION.fullmatch(text)
        if not match:
            raise ValueError(f"{text!r} is not a condition. Use name=value, or !=, >, >=, <, <=, ~ (regex).")
        conditions.append((match[1], match[2], match[3].strip("\"'")))
    names = [name for name, _, _ in conditions] + fields

    data = _json_values(body)
    if path.strip(". []"):
        found = _get(data, path)
        if found is _MISSING:
            raise ValueError(f"No {path!r} in this result. Fields: {_field_names([data])}")
        data = found
    elif isinstance(data, dict) and names and all(_get(data, name) is _MISSING for name in names):
        if hit := _largest_list(data):  # the names are about the rows inside, as in the preview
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
    if fields:
        picked = []
        for number, row in chosen:
            found = {name: value for name in fields if (value := _get(row, name)) is not _MISSING}
            picked.append((number, found[fields[0]] if len(fields) == 1 and found else found))
        chosen = picked
    if isinstance(data, dict):  # one object rather than rows: show it as "path: value" lines
        chosen = list(enumerate(_flatten(chosen[0][1]))) if chosen else []
    return [(number, _plain(row)) for number, row in chosen]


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
) -> str:
    """Rows of a saved result. JSON can first be narrowed with `path`, `where` and `fields`.
    Then come the rows matching `grep`, and of those the last `tail`, or `limit` from `offset`."""
    where = _listed(where)
    fields = [name.strip() for item in _listed(fields) for name in item.split(",") if name.strip()]
    around: list[str] = []  # fields next to the list of items: searched, but not counted as rows
    if path or where or fields:
        numbered = [(n, piece) for n, row in _select(body, path, where, fields) for piece in _narrow([row])]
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
