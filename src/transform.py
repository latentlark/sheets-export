"""Turn JSON items into spreadsheet rows (flatten, select/order columns, dedupe) and back."""
from __future__ import annotations

import json
from typing import Any, Iterable

MAX_CELL_CHARS = 50_000  # Google Sheets hard limit per cell


def flatten(obj: Any, sep: str = '.', array_mode: str = 'join', prefix: str = '', out: dict[str, Any] | None = None) -> dict[str, Any]:
    """{"a": {"b": 1}, "t": ["x", "y"]} -> {"a.b": 1, "t": "x, y"} (array_mode join) / '["x","y"]' (json) /
    {"t.0": "x", "t.1": "y"} (expand)."""
    out = {} if out is None else out
    if isinstance(obj, dict):
        if not obj and prefix:
            out[prefix] = None
        for k, v in obj.items():
            flatten(v, sep, array_mode, f'{prefix}{sep}{k}' if prefix else str(k), out)
    elif isinstance(obj, list) and prefix:
        if array_mode == 'expand':
            if not obj:
                out[prefix] = None
            for i, v in enumerate(obj):
                flatten(v, sep, array_mode, f'{prefix}{sep}{i}', out)
        elif array_mode == 'join' and all(not isinstance(v, (dict, list)) for v in obj):
            out[prefix] = ', '.join('' if v is None else str(v) for v in obj)
        else:
            out[prefix] = json.dumps(obj, ensure_ascii=False)
    else:
        out[prefix or 'value'] = obj
    return out


def to_cell(v: Any) -> Any:
    """JSON value -> a value Google Sheets accepts in RAW mode."""
    if v is None:
        return ''
    if isinstance(v, bool) or isinstance(v, (int, float)):
        if isinstance(v, float) and v != v:  # NaN
            return ''
        return v
    if isinstance(v, (dict, list)):
        v = json.dumps(v, ensure_ascii=False)
    s = str(v)
    if len(s) > MAX_CELL_CHARS:
        s = s[: MAX_CELL_CHARS - 15] + ' …[truncated]'
    return s


def key_str(v: Any) -> str:
    """Normalise a value for duplicate comparison (sheet returns 5 for 5.0 and '' for null)."""
    if v is None:
        return ''
    if isinstance(v, bool):
        return 'TRUE' if v else 'FALSE'
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, sort_keys=True)
    return str(v).strip()


def prepare_items(items: Iterable[Any], do_flatten: bool, sep: str, array_mode: str) -> list[dict[str, Any]]:
    out = []
    for it in items:
        if not isinstance(it, dict):
            it = {'value': it}
        out.append(flatten(it, sep, array_mode) if do_flatten else dict(it))
    return out


def discover_columns(items: list[dict[str, Any]]) -> list[str]:
    cols: dict[str, None] = {}
    for it in items:
        for k in it:
            cols.setdefault(k, None)
    return list(cols)


def plan_header(existing: list[str], wanted: list[str] | None, discovered: list[str], exclude: list[str]) -> tuple[list[str], list[str]]:
    """Return (final header, columns newly added). Existing sheet columns keep their position; new ones go to the end."""
    ex = set(exclude)
    base = [c for c in (wanted if wanted else discovered) if c not in ex]
    header = [c for c in existing if c != ''] if existing else []
    added = [c for c in base if c not in header]
    return header + added, added


def build_rows(items: list[dict[str, Any]], header: list[str], only: set[str] | None = None) -> list[list[Any]]:
    rows = []
    for it in items:
        row = [to_cell(it.get(c)) if (only is None or c in only) else '' for c in header]
        while row and row[-1] == '':
            row.pop()
        rows.append(row or [''])
    return rows


def dedupe(items: list[dict[str, Any]], by: list[str], existing_keys: set[tuple[str, ...]]) -> tuple[list[dict[str, Any]], int]:
    seen = set(existing_keys)
    kept, skipped = [], 0
    for it in items:
        k = tuple(key_str(it.get(c)) for c in by)
        if all(x == '' for x in k):  # no key -> can't dedupe, keep
            kept.append(it); continue
        if k in seen:
            skipped += 1; continue
        seen.add(k); kept.append(it)
    return kept, skipped


def rows_to_items(values: list[list[Any]], header_row: bool = True) -> list[dict[str, Any]]:
    if not values:
        return []
    if header_row:
        header = [str(h) if str(h) != '' else f'column{i + 1}' for i, h in enumerate(values[0])]
        body = values[1:]
    else:
        width = max(len(r) for r in values)
        header = [f'column{i + 1}' for i in range(width)]
        body = values
    out = []
    for r in body:
        if not any(str(x) != '' for x in r):
            continue
        cols = header + [f'column{i + 1}' for i in range(len(header), len(r))]
        out.append({c: (r[i] if i < len(r) else '') for i, c in enumerate(cols)})
    return out


def chunk_rows(rows: list[list[Any]], max_rows: int = 2000, max_bytes: int = 4_000_000) -> Iterable[list[list[Any]]]:
    """Split rows into API-friendly batches (Google recommends payloads below ~2-10 MB)."""
    cur, size = [], 0
    for r in rows:
        rs = sum(len(str(c)) + 3 for c in r) + 2
        if cur and (len(cur) >= max_rows or size + rs > max_bytes):
            yield cur; cur, size = [], 0
        cur.append(r); size += rs
    if cur:
        yield cur
