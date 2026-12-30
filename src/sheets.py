"""Minimal async Google Sheets API v4 client authenticated with a service account (no OAuth consent screen)."""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
from typing import Any
from urllib.parse import quote

import httpx
import jwt

SCOPE = 'https://www.googleapis.com/auth/spreadsheets'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
API = 'https://sheets.googleapis.com/v4/spreadsheets'
RETRY_STATUS = {429, 500, 502, 503, 504}
RATE_REASONS = ('rateLimitExceeded', 'userRateLimitExceeded', 'RATE_LIMIT_EXCEEDED', 'Quota exceeded')


class SheetsError(Exception):
    """An error with a message that is safe and helpful to show to the user.

    kind: 'user' (bad input / sheet not shared - the run ends SUCCEEDED with an error row),
    'key' (service account key problem - a user error only if the user supplied their own key),
    'system' (network / Google outage - the run FAILS so it can be retried),
    'uncertain_write' (possibly committed mutation; do not retry automatically),
    'partial_write' (some batches confirmed; do not retry the whole export).
    """

    def __init__(self, message: str, kind: str = 'user') -> None:
        super().__init__(message)
        self.kind = kind
        self.progress: dict[str, Any] = {}


def parse_service_account(raw: str | dict[str, Any] | None) -> dict[str, Any]:
    if not raw:
        raise SheetsError('No Google service account configured.', kind='key')
    try:
        info = raw if isinstance(raw, dict) else json.loads(raw)
    except (ValueError, TypeError) as e:
        raise SheetsError('The service account key is not valid JSON. Paste the whole downloaded .json key file.', kind='key') from e
    missing = [k for k in ('client_email', 'private_key', 'token_uri') if not info.get(k)]
    if info.get('type') != 'service_account' or missing:
        raise SheetsError('The JSON is not a Google service account key (expected "type": "service_account" with '
                          'client_email and private_key). Create one under IAM > Service accounts > Keys > Add key > JSON.', kind='key')
    return info


def parse_spreadsheet(value: str) -> tuple[str, int | None]:
    """Accept a spreadsheet ID or a full URL. Returns (spreadsheetId, gid from URL or None)."""
    v = (value or '').strip()
    m = re.search(r'/spreadsheets/(?:u/\d+/)?d/([a-zA-Z0-9_-]+)', v)
    sid = m.group(1) if m else v
    if not re.fullmatch(r'[a-zA-Z0-9_-]{20,}', sid):
        raise SheetsError(f'"{value}" is not a Google Sheets URL or spreadsheet ID. '
                          'Copy the URL of the sheet from your browser (https://docs.google.com/spreadsheets/d/.../edit).')
    g = re.search(r'[#&?]gid=(\d+)', v)
    return sid, (int(g.group(1)) if g else None)


def a1_tab(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def col_letter(n: int) -> str:
    s = ''
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


class SheetsClient:
    def __init__(self, sa_info: dict[str, Any], client: httpx.AsyncClient, max_retries: int = 7,
                 sleep=asyncio.sleep) -> None:
        self.sa = sa_info
        self.email = sa_info['client_email']
        self.c = client
        self.max_retries = max_retries
        self._sleep = sleep
        self._token: str | None = None
        self._token_exp = 0.0
        self.requests = 0
        self.retries = 0

    # ---------- auth ----------
    async def _get_token(self, force: bool = False) -> str:
        if self._token and not force and time.time() < self._token_exp - 120:
            return self._token
        now = int(time.time())
        claims = {'iss': self.email, 'scope': SCOPE, 'aud': self.sa.get('token_uri') or TOKEN_URL, 'iat': now, 'exp': now + 3600}
        try:
            assertion = jwt.encode(claims, self.sa['private_key'], algorithm='RS256',
                                   headers={'kid': self.sa.get('private_key_id')} if self.sa.get('private_key_id') else None)
        except Exception as e:
            raise SheetsError('Could not sign with the service account private key. Is the key file complete and unmodified?',
                              kind='key') from e
        r = await self.c.post(self.sa.get('token_uri') or TOKEN_URL,
                              data={'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer', 'assertion': assertion})
        if r.status_code != 200:
            detail = ''
            try:
                detail = r.json().get('error_description') or r.json().get('error') or ''
            except ValueError:
                pass
            raise SheetsError(f'Google rejected the service account key ({r.status_code} {detail}). The key may have been '
                              'deleted or disabled; create a new JSON key for the service account.',
                              kind='system' if r.status_code >= 500 else 'key')
        d = r.json()
        self._token = d['access_token']
        self._token_exp = time.time() + int(d.get('expires_in', 3600))
        return self._token

    # ---------- core request with retry/backoff ----------
    async def request(self, method: str, url: str, *, spreadsheet_id: str = '', non_idempotent: bool = False, **kw: Any) -> dict[str, Any]:
        refreshed = False
        attempt = 0
        while True:
            token = await self._get_token()
            self.requests += 1
            try:
                r = await self.c.request(method, url, headers={'Authorization': f'Bearer {token}'}, **kw)
            except httpx.TransportError as e:
                if non_idempotent:
                    raise SheetsError('Google Sheets may have committed the write before the connection failed. '
                                      'Inspect the destination before retrying; automatic retry was stopped.',
                                      kind='uncertain_write') from e
                if attempt >= self.max_retries:
                    raise SheetsError(f'Network error talking to Google Sheets: {type(e).__name__}', kind='system') from e
                await self._backoff(attempt, None); attempt += 1
                continue
            if r.status_code == 200:
                try:
                    return r.json() if r.content else {}
                except ValueError as e:
                    if non_idempotent:
                        raise SheetsError('Google Sheets returned an unreadable success response. '
                                          'Inspect the destination before retrying.', kind='uncertain_write') from e
                    raise
            if non_idempotent and (r.status_code >= 500 or r.status_code == 408):
                raise SheetsError(f'Google Sheets returned HTTP {r.status_code}; the write may already have committed. '
                                  'Inspect the destination before retrying; automatic retry was stopped.',
                                  kind='uncertain_write')
            body = {}
            try:
                body = r.json().get('error') or {}
            except ValueError:
                pass
            msg = str(body.get('message') or r.text[:300])
            if r.status_code == 401 and not refreshed:
                refreshed = True
                await self._get_token(force=True)
                continue
            rate_limited = r.status_code in RETRY_STATUS or (r.status_code == 403 and any(x in msg or x in json.dumps(body) for x in RATE_REASONS))
            if rate_limited and attempt < self.max_retries:
                await self._backoff(attempt, r.headers.get('retry-after')); attempt += 1
                continue
            raise self._friendly(r.status_code, msg, spreadsheet_id)

    async def _backoff(self, attempt: int, retry_after: str | None) -> None:
        self.retries += 1
        try:
            wait = float(retry_after) if retry_after else 0.0
        except ValueError:
            wait = 0.0
        wait = max(wait, min(64.0, 2 ** attempt) + random.random())
        await self._sleep(wait)

    def _friendly(self, status: int, msg: str, sid: str) -> SheetsError:
        if status == 403 and ('has not been used' in msg or 'is disabled' in msg or 'SERVICE_DISABLED' in msg):
            return SheetsError('The Google Sheets API is not enabled for the service account\'s Google Cloud project. '
                               'Enable it at https://console.cloud.google.com/apis/library/sheets.googleapis.com and retry.', kind='key')
        if status in (403, 404) and sid:
            return SheetsError(f'No access to spreadsheet {sid}. Share the sheet with {self.email} as Editor '
                               f'(Share button in Google Sheets), and check that the URL/ID is correct. Google said: {status} {msg}')
        if status == 400:
            return SheetsError(f'Google Sheets rejected the request: {msg}')
        return SheetsError(f'Google Sheets API error {status}: {msg}', kind='system' if status >= 500 or status == 429 else 'user')

    # ---------- API helpers ----------
    async def get_meta(self, sid: str) -> dict[str, Any]:
        return await self.request('GET', f'{API}/{sid}', spreadsheet_id=sid,
                                  params={'fields': 'spreadsheetId,spreadsheetUrl,properties.title,sheets.properties'})

    async def add_sheet(self, sid: str, title: str, cols: int) -> dict[str, Any]:
        d = await self.request('POST', f'{API}/{sid}:batchUpdate', spreadsheet_id=sid, non_idempotent=True, json={'requests': [
            {'addSheet': {'properties': {'title': title, 'gridProperties': {'rowCount': 1000, 'columnCount': max(26, cols)}}}}]})
        return d['replies'][0]['addSheet']['properties']

    async def resize(self, sid: str, sheet_id: int, rows: int | None = None, cols: int | None = None) -> None:
        grid, fields = {}, []
        if rows:
            grid['rowCount'] = rows; fields.append('gridProperties.rowCount')
        if cols:
            grid['columnCount'] = cols; fields.append('gridProperties.columnCount')
        if grid:
            await self.request('POST', f'{API}/{sid}:batchUpdate', spreadsheet_id=sid, json={'requests': [
                {'updateSheetProperties': {'properties': {'sheetId': sheet_id, 'gridProperties': grid}, 'fields': ','.join(fields)}}]})

    async def get_values(self, sid: str, rng: str) -> list[list[Any]]:
        d = await self.request('GET', f'{API}/{sid}/values/{quote(rng, safe="")}', spreadsheet_id=sid,
                               params={'valueRenderOption': 'UNFORMATTED_VALUE', 'dateTimeRenderOption': 'FORMATTED_STRING'})
        return d.get('values') or []

    async def clear(self, sid: str, rng: str) -> None:
        await self.request('POST', f'{API}/{sid}/values/{quote(rng, safe="")}:clear', spreadsheet_id=sid, json={})

    async def update(self, sid: str, rng: str, rows: list[list[Any]], value_input: str = 'RAW') -> dict[str, Any]:
        return await self.request('PUT', f'{API}/{sid}/values/{quote(rng, safe="")}', spreadsheet_id=sid,
                                  params={'valueInputOption': value_input}, json={'values': rows, 'majorDimension': 'ROWS'})

    async def append(self, sid: str, rng: str, rows: list[list[Any]], value_input: str = 'RAW') -> dict[str, Any]:
        return await self.request('POST', f'{API}/{sid}/values/{quote(rng, safe="")}:append', spreadsheet_id=sid,
                                  non_idempotent=True, params={'valueInputOption': value_input, 'insertDataOption': 'INSERT_ROWS'},
                                  json={'values': rows, 'majorDimension': 'ROWS'})
