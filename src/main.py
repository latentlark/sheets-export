from __future__ import annotations

import json
import os
from dataclasses import asdict
from typing import Any

import re

import httpx
from apify import Actor
from apify_client.errors import ApifyApiError

from .core import Options, export, read_sheet
from .sheets import SheetsClient, SheetsError, parse_service_account, parse_spreadsheet

ROW_EVENT = 'row'
PAGE = 10_000


def _list(v: Any) -> list[str]:
    if not v:
        return []
    if isinstance(v, str):
        v = v.split(',')
    return [str(x).strip() for x in v if str(x).strip()]


DEMO_SHEET_ID = '1x1XuD8S3BtAn7idKN8bLQ8UhNM-ucCQWqxD3l_CQ17k'
DEMO_GID = 1874420385


async def load_items(inp: dict[str, Any], max_rows: int) -> list[Any]:
    raw = inp.get('jsonData')
    if raw not in (None, '', []):
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError as e:
                raise SheetsError(f'"jsonData" is not valid JSON: {e}') from e
        return raw if isinstance(raw, list) else [raw]
    ds_id = (inp.get('datasetId') or '').strip()
    m = re.search(r'/datasets/([A-Za-z0-9]{17})', ds_id) or re.search(r'/storage/datasets/([A-Za-z0-9]{17})', ds_id)
    if m:  # pasted a Console / API URL instead of the bare ID
        ds_id = m.group(1)
    if not ds_id:
        # integration payload fallback: {"resource": {"defaultDatasetId": ...}} or {"payload": {...}}
        res = inp.get('resource') or (inp.get('payload') or {}).get('resource') or {}
        ds_id = (res.get('defaultDatasetId') or '').strip() if isinstance(res, dict) else ''
    if not ds_id:
        raise SheetsError('Nothing to export. Set "datasetId" (e.g. {{resource.defaultDatasetId}} in an integration) '
                          'or paste rows into "jsonData", or use mode "read".')
    client = Actor.apify_client.dataset(ds_id)
    hint = 'Use the dataset ID from the run\'s Storage tab (or {{resource.defaultDatasetId}} in an integration).'
    items: list[Any] = []
    try:
        if await client.get() is None:
            raise SheetsError(f'Dataset "{ds_id}" not found or not accessible. {hint}')
        offset = 0
        fields = _list(inp.get('columns')) if not inp.get('flatten', True) else None
        while True:
            page = await client.list_items(offset=offset, limit=PAGE, clean=True, fields=fields or None)
            items.extend(page.items)
            offset += len(page.items)
            if not page.items or offset >= page.total or (max_rows and len(items) >= max_rows and not inp.get("dedupeBy")):
                break
    except ApifyApiError as e:
        if getattr(e, 'status_code', 0) and e.status_code >= 500:
            raise  # Apify platform outage: keep FAILED so it is visible / retried
        raise SheetsError(f'Could not read dataset "{ds_id}": {e}. {hint} '
                          'A dataset from another Apify account must be shared or made public first.') from e
    if not items:
        raise SheetsError(f'Nothing to export: dataset "{ds_id}" is empty. Point "datasetId" at a run that produced results.')
    return items


async def main() -> None:
    async with Actor:
        inp: dict[str, Any] = await Actor.get_input() or {}
        own_key = bool((inp.get('serviceAccountJson') or '').strip())
        try:
            sa_raw = (inp.get('serviceAccountJson') or '').strip() or os.environ.get('GOOGLE_SA_JSON')
            sa = parse_service_account(sa_raw)
            if not inp.get('spreadsheet'):
                raise SheetsError(f'Set "spreadsheet" to your Google Sheet URL and share that sheet with {sa["client_email"]} as Editor.')
            sid, gid = parse_spreadsheet(inp['spreadsheet'])
            mode = inp.get('mode') or 'append'
            if mode not in ('append', 'replace', 'read'):
                raise SheetsError(f'Unknown mode "{mode}". Use "append", "replace" or "read".')
            sheet_name = (inp.get('sheetName') or '').strip() or None
            if sid == DEMO_SHEET_ID:
                # Public demo sheet: read-only, and only its sample tab.
                if mode != 'read':
                    raise SheetsError('The prefilled sheet is a read-only demo. To write rows, paste the URL of your own '
                                      f'Google Sheet and share it with {sa["client_email"]} as Editor.')
                gid, sheet_name = DEMO_GID, None
            o = Options(spreadsheet_id=sid, gid=gid, sheet_name=sheet_name, mode=mode,
                        columns=_list(inp.get('columns')), exclude_columns=_list(inp.get('excludeColumns')),
                        dedupe_by=_list(inp.get('dedupeBy')), flatten=inp.get('flatten', True),
                        separator=inp.get('flattenSeparator') or '.', array_mode=inp.get('arrayMode') or 'join',
                        value_input='USER_ENTERED' if inp.get('parseValues') else 'RAW',
                        header_row=inp.get('headerRow', True), max_rows=inp.get('maxRows') or 0)
            cm = Actor.get_charging_manager()
            allowed = cm.calculate_max_event_charge_count_within_limit(ROW_EVENT)

            async def charge(n: int) -> None:
                await Actor.charge(ROW_EVENT, count=n)

            async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=20)) as hc:
                sh = SheetsClient(sa, hc)
                Actor.log.info(f'Using service account {sh.email}')
                if mode == 'read':
                    res, items = await read_sheet(sh, o, Actor.log.info, allowed)
                    if not items:
                        raise SheetsError(f'Nothing read: tab "{res.sheet_name}" has no data rows'
                                          + (' below the header.' if o.header_row else '.')
                                          + ' Pick another tab with "sheetName" or check the sheet URL.')
                    for i in range(0, len(items), 1000):
                        await Actor.push_data(items[i:i + 1000])
                        await charge(len(items[i:i + 1000]))
                    Actor.log.info(f'Read {res.rows_read} rows from "{res.sheet_name}".')
                else:
                    raw = await load_items(inp, o.max_rows)
                    if not raw:
                        raise SheetsError('Nothing to export: "jsonData" is empty.')
                    Actor.log.info(f'Loaded {len(raw)} items. Writing to spreadsheet {sid} ({mode})...')
                    res = await export(sh, o, raw, Actor.log.info, charge, allowed)
                    Actor.log.info(f'Done: {res.rows_written} rows written, {res.rows_skipped_duplicates} duplicates skipped. '
                                   f'{res.spreadsheet_url}')
                out = {k[0].lower() + ''.join(w.capitalize() for w in k.split('_'))[1:]: v for k, v in asdict(res).items()}
                out['apiRequests'], out['retries'] = sh.requests, sh.retries
                await Actor.set_value('OUTPUT', out)
                if mode == 'read':
                    msg = f'Read {res.rows_read} rows from "{res.sheet_name}"'
                else:
                    msg = (f'{res.rows_written} rows written to "{res.sheet_name}", '
                           f'{res.rows_skipped_duplicates} duplicates skipped')
                await Actor.set_status_message(msg, is_terminal=True)
        except SheetsError as e:
            msg = str(e)
            if e.kind in ('partial_write', 'uncertain_write'):
                # Explicit terminal warning avoids a FAILED run's automatic replay of non-idempotent writes.
                outcome = {'status': e.kind, 'error': msg, 'errorType': e.kind, **e.progress}
                await Actor.set_value('OUTPUT', outcome)
                await Actor.push_data(outcome)
                Actor.log.error(msg)
                await Actor.set_status_message(f'Export interrupted: inspect destination before retrying. {msg}'[:900], is_terminal=True)
                return
            await Actor.set_value('OUTPUT', {'error': msg, 'errorType': e.kind})
            if e.kind == 'system' or (e.kind == 'key' and not own_key):
                # Our side (network, Google outage, our key): fail so it is visible and can be retried.
                await Actor.fail(status_message=msg[:900])
                return
            # Fixable input problem: end SUCCEEDED with one explanatory row. Nothing is charged for it.
            Actor.log.error(msg)
            await Actor.push_data({'status': 'error', 'error': msg, 'spreadsheet': str(inp.get('spreadsheet') or ''),
                                   'mode': str(inp.get('mode') or ''), 'rowsWritten': 0})
            await Actor.set_status_message(f'{"Nothing read" if inp.get("mode") == "read" else "Nothing exported"} - fix the input: {msg}'[:900], is_terminal=True)
        except ApifyApiError:
            raise  # Apify platform outage (re-raised above): keep FAILED so it is visible / retried
        except Exception as e:  # safety net: unexpected input / data shape -> explanatory row, not a FAILED run
            Actor.log.exception('Unexpected error')
            msg = (f'Unexpected error: {type(e).__name__}: {e}'[:600] + ' Check "spreadsheet", "datasetId"/"jsonData" and '
                   'column options; if they look right, open an issue on the Actor page.')
            await Actor.set_value('OUTPUT', {'error': msg, 'errorType': 'unexpected'})
            await Actor.push_data({'status': 'error', 'error': msg, 'spreadsheet': str(inp.get('spreadsheet') or ''),
                                   'mode': str(inp.get('mode') or ''), 'rowsWritten': 0})
            await Actor.set_status_message(f'Nothing exported - {msg}'[:900], is_terminal=True)
