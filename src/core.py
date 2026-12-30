"""Export/import logic, independent of the Apify runtime so it can be unit-tested with a mocked Sheets API."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .sheets import SheetsClient, SheetsError, a1_tab, col_letter
from .transform import (build_rows, chunk_rows, dedupe, discover_columns, key_str, plan_header, prepare_items,
                        rows_to_items)

Log = Callable[[str], None]
Charge = Callable[[int], Awaitable[None]]


@dataclass
class Options:
    spreadsheet_id: str
    gid: int | None = None
    sheet_name: str | None = None
    mode: str = 'append'                 # append | replace | read
    columns: list[str] = field(default_factory=list)
    exclude_columns: list[str] = field(default_factory=list)
    dedupe_by: list[str] = field(default_factory=list)
    flatten: bool = True
    separator: str = '.'
    array_mode: str = 'join'             # join | json | expand
    value_input: str = 'RAW'             # RAW | USER_ENTERED
    header_row: bool = True
    batch_rows: int = 2000
    max_rows: int = 0


@dataclass
class Result:
    spreadsheet_url: str = ''
    sheet_name: str = ''
    mode: str = ''
    rows_input: int = 0
    rows_written: int = 0
    rows_skipped_duplicates: int = 0
    rows_skipped_limit: int = 0
    rows_read: int = 0
    columns: list[str] = field(default_factory=list)
    columns_added: list[str] = field(default_factory=list)
    service_account_email: str = ''


async def open_tab(sh: SheetsClient, o: Options, create: bool, ncols: int) -> tuple[dict[str, Any], dict[str, Any]]:
    meta = await sh.get_meta(o.spreadsheet_id)
    tabs = [s['properties'] for s in meta.get('sheets') or []]
    tab = None
    if o.sheet_name:
        tab = next((t for t in tabs if t['title'] == o.sheet_name), None) or \
            next((t for t in tabs if t['title'].lower() == o.sheet_name.strip().lower()), None)
        if tab is None:
            if not create:
                raise SheetsError(f'Tab "{o.sheet_name}" not found. Tabs in this spreadsheet: ' + ', '.join(t["title"] for t in tabs))
            tab = await sh.add_sheet(o.spreadsheet_id, o.sheet_name, ncols)
    elif o.gid is not None:
        tab = next((t for t in tabs if t.get('sheetId') == o.gid), None)
        if tab is None:
            raise SheetsError(f'Tab ID (gid={o.gid}) not found. Use an existing tab URL or specify sheetName. '
                              'Available tabs: ' + ', '.join(t['title'] for t in tabs))
    if tab is None:
        if not tabs:
            raise SheetsError('This spreadsheet has no accessible tabs.')
        tab = tabs[0]
    return meta, tab


async def export(sh: SheetsClient, o: Options, raw_items: list[Any], log: Log, charge: Charge,
                 allowed_rows: int | None = None) -> Result:
    res = Result(mode=o.mode, service_account_email=sh.email)
    items = prepare_items(raw_items, o.flatten, o.separator, o.array_mode)
    res.rows_input = len(items)
    discovered = discover_columns(items)
    meta, tab = await open_tab(sh, o, create=True, ncols=len(o.columns or discovered))
    sid, title = o.spreadsheet_id, tab['title']
    res.spreadsheet_url = f"{meta.get('spreadsheetUrl') or 'https://docs.google.com/spreadsheets/d/' + sid}#gid={tab.get('sheetId', 0)}"
    res.sheet_name = title
    t = a1_tab(title)

    existing: list[list[Any]] = []
    if o.mode == 'append':
        existing = await sh.get_values(sid, t) if (o.dedupe_by or o.header_row) else []
    existing_header = [str(h) for h in existing[0]] if (existing and o.header_row) else []
    if o.mode == 'replace':
        existing_header = []

    header, added = plan_header(existing_header, o.columns or None, discovered, o.exclude_columns)
    if not header:
        raise SheetsError('Nothing to write: the input has no columns (empty dataset or all columns excluded).')
    if o.dedupe_by:
        missing = [c for c in o.dedupe_by if c not in header]
        if missing:
            raise SheetsError(f'dedupeBy column(s) {missing} are not in the output columns. Available: {header[:50]}')
    res.columns, res.columns_added = header, (added if existing_header else [])

    # duplicates against rows already in the sheet and within this batch
    if o.dedupe_by:
        keys: set[tuple[str, ...]] = set()
        if existing_header:
            idx = [existing_header.index(c) if c in existing_header else -1 for c in o.dedupe_by]
            for r in existing[1:]:
                k = tuple(key_str(r[i]) if 0 <= i < len(r) else '' for i in idx)
                if any(k):
                    keys.add(k)
        items, res.rows_skipped_duplicates = dedupe(items, o.dedupe_by, keys)

    limit = len(items)
    if o.max_rows:
        limit = min(limit, o.max_rows)
    if o.mode == 'replace' and (limit <= 0 or (allowed_rows is not None and allowed_rows < limit)):
        raise SheetsError('Replace cancelled: no rows or insufficient run budget for the complete replacement. '
                          'Existing data was preserved. Raise Max cost per run or explicitly set maxRows '
                          'to the intended replacement size.')
    if allowed_rows is not None and allowed_rows < limit:
        log(f'Your maximum cost per run allows {allowed_rows} rows; the remaining {limit - allowed_rows} are skipped. '
            'Raise "Max cost per run" to export everything.')
        limit = allowed_rows
    res.rows_skipped_limit = len(items) - limit
    items = items[:limit]

    width = len(header)
    if tab.get('gridProperties', {}).get('columnCount', 26) < width:
        await sh.resize(sid, tab['sheetId'], cols=width)
    if o.mode == 'replace':
        await sh.clear(sid, t)
    if o.header_row and (o.mode == 'replace' or not existing or added):
        await sh.update(sid, f'{t}!A1:{col_letter(width)}1', [header], 'RAW')
        if added and existing_header:
            log(f'Added new column(s) to the header: {added}')

    rows = build_rows(items, header)
    confirmed_charged = 0
    for batch in chunk_rows(rows, o.batch_rows):
        try:
            reply = await sh.append(sid, f'{t}!A1', batch, o.value_input)
            if not isinstance(reply, dict) or not isinstance(reply.get('updates'), dict) or reply['updates'].get('updatedRows') != len(batch):
                raise SheetsError('Google Sheets did not confirm the expected number of rows. '
                                  'Inspect the destination before retrying.', kind='uncertain_write')
        except SheetsError as e:
            uncertain = len(batch) if e.kind == 'uncertain_write' else 0
            if res.rows_written or uncertain or o.mode == 'replace':
                kind = 'uncertain_write' if uncertain else 'partial_write'
                stopped = SheetsError(f'Export stopped after {res.rows_written} confirmed rows. {e} '
                                      'Do not rerun the entire export blindly.', kind=kind)
                stopped.progress = {'rowsWritten': res.rows_written, 'rowsPossiblyWritten': uncertain,
                                    'rowsNotConfirmed': len(rows) - res.rows_written,
                                    'rowsNotAttempted': len(rows) - res.rows_written - len(batch),
                                    'rowsChargeConfirmed': confirmed_charged, 'sheetName': title,
                                    'spreadsheetUrl': res.spreadsheet_url, 'mode': o.mode}
                raise stopped from e
            raise
        res.rows_written += len(batch)
        try:
            await charge(len(batch))
        except Exception as e:
            stopped = SheetsError(f'Export stopped after {res.rows_written} confirmed rows because billing confirmation failed. '
                                  'Inspect the destination before retrying; the last charge may have succeeded.', kind='partial_write')
            stopped.progress = {'rowsWritten': res.rows_written, 'rowsPossiblyWritten': 0,
                                'rowsNotConfirmed': len(rows) - res.rows_written,
                                'rowsNotAttempted': len(rows) - res.rows_written,
                                'rowsChargeConfirmed': confirmed_charged, 'rowsChargeUnconfirmed': len(batch),
                                'sheetName': title, 'spreadsheetUrl': res.spreadsheet_url, 'mode': o.mode}
            raise stopped from e
        confirmed_charged += len(batch)
        log(f'Wrote {res.rows_written}/{len(rows)} rows to "{title}"')
    return res


async def read_sheet(sh: SheetsClient, o: Options, log: Log, allowed_rows: int | None = None) -> tuple[Result, list[dict[str, Any]]]:
    res = Result(mode='read', service_account_email=sh.email)
    meta, tab = await open_tab(sh, o, create=False, ncols=0)
    res.sheet_name = tab['title']
    res.spreadsheet_url = f"{meta.get('spreadsheetUrl') or ''}#gid={tab.get('sheetId', 0)}"
    values = await sh.get_values(o.spreadsheet_id, a1_tab(tab['title']))
    items = rows_to_items(values, o.header_row)
    if o.columns:
        items = [{c: it.get(c, '') for c in o.columns} for it in items]
    if o.exclude_columns:
        items = [{k: v for k, v in it.items() if k not in o.exclude_columns} for it in items]
    limit = len(items)
    if o.max_rows:
        limit = min(limit, o.max_rows)
    if allowed_rows is not None and allowed_rows < limit:
        log(f'Your maximum cost per run allows {allowed_rows} rows; the rest are skipped.')
        limit = allowed_rows
    res.rows_skipped_limit = len(items) - limit
    items = items[:limit]
    res.rows_read = len(items)
    res.columns = list(items[0].keys()) if items else []
    return res, items
