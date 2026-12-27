"""Shrink a tool result before the model reads it: DISTINCT first, then LIMIT.

A result is treated as a list of rows:
  - several text blocks          -> one row per block
  - JSON with a list in it       -> one row per list item
  - plain text                   -> one row per line
"""

from __future__ import annotations

import ast
import json
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from itertools import groupby
from typing import Any

CHARS_PER_TOKEN = 4  # rough estimate, good enough to decide "is this big?"


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def compact(value: Any, *, sort_keys: bool = False) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=sort_keys)


@dataclass
class Table:
    rows: list[Any]
    unit: str  # "items" | "blocks" | "lines"
    render: Callable[[list[Any]], str]


@dataclass
class Shaped:
    text: str  # what the model reads now
    full: str  # everything, for load_full_result
    is_preview: bool
    shown: int = 0
    total: int = 0
    unit: str = ""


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
    if not text.startswith("[{"):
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
        return None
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


def distinct(table: Table) -> list[Any]:
    """Merge repeats without losing information: every merged row keeps its count."""
    if table.unit == "lines":
        # Only back-to-back repeats, like `uniq -c`. Order matters in logs and files.
        out: list[str] = []
        for line, group in groupby(table.rows):
            count = sum(1 for _ in group)
            if count >= 3 and line.strip():
                out.append(f"{line}  [repeated {count} times]")
            else:
                out.extend([line] * count)
        return out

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
    return out


def shape(
    blocks: list[str], *, dedupe: bool = True, threshold: int = 2000, ratio: float = 0.1
) -> Shaped | None:
    """Return the smaller version of a result, or None to leave it untouched."""
    table = parse(blocks)
    original = "\n".join(blocks)
    full, merged = original, False

    if dedupe:
        rows = distinct(table)
        if len(rows) < len(table.rows):
            candidate = table.render(rows)
            # Don't rewrite a result for a trivial saving.
            if len(original) - len(candidate) >= max(200, len(original) // 10):
                full, merged = candidate, True
                table = Table(rows, table.unit, table.render)

    note = "\n[DISTINCT: identical items merged, _count = how many]" if merged and table.unit == "items" else ""

    if estimate_tokens(full) <= threshold:
        return Shaped(full + note, full + note, False) if merged else None

    # LIMIT: the first `ratio` of the rows.
    budget = math.ceil(len(full) * ratio)
    total, unit = len(table.rows), table.unit
    shown = max(1, math.ceil(total * ratio))
    head = table.render(table.rows[:shown])
    # When row sizes are very uneven (one holds a whole article), a tenth of the rows can be
    # nearly all of the text or almost none of it. Cut by characters then.
    if not budget / 2 <= len(head) <= 2 * budget:
        head, shown, total, unit = full[:budget], budget, len(full), "characters"
    return Shaped(head + note, full + note, True, shown, total, unit)
