"""In-memory fake of the Google OAuth token endpoint and the Sheets v4 endpoints the actor uses."""
from __future__ import annotations

import json
import re
from urllib.parse import unquote

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = _KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
SA = {'type': 'service_account', 'project_id': 'test', 'private_key_id': 'k1', 'private_key': PEM,
      'client_email': 'bot@test.iam.gserviceaccount.com', 'token_uri': 'https://oauth2.googleapis.com/token'}
SID = 'A' * 44


def _row_idx(a1: str) -> int:
    m = re.search(r'!([A-Z]+)(\d+)', a1)
    return int(m.group(2)) if m else 1


class FakeSheets:
    def __init__(self, shared: bool = True, tabs=('Sheet1',)):
        self.shared = shared
        self.tabs = {t: {'sheetId': i, 'cols': 26, 'rows': 1000, 'data': []} for i, t in enumerate(tabs)}
        self.fail_next: list[int] = []      # status codes to return for the next N data requests
        self.calls: list[tuple[str, str]] = []
        self.api_disabled = False
        self.valid_key = True

    def _tab(self, rng: str):
        name = rng.split('!')[0]
        if name.startswith("'"):
            name = name[1:-1].replace("''", "'")
        return self.tabs[name]

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        self.calls.append((req.method, url))
        if url.startswith('https://oauth2.googleapis.com/token'):
            if not self.valid_key:
                return httpx.Response(400, json={'error': 'invalid_grant', 'error_description': 'Invalid JWT Signature.'})
            return httpx.Response(200, json={'access_token': 'tok', 'expires_in': 3600})
        assert req.headers.get('authorization') == 'Bearer tok'
        if self.fail_next:
            code = self.fail_next.pop(0)
            return httpx.Response(code, json={'error': {'code': code, 'message': 'Quota exceeded / backend error'}},
                                  headers={'retry-after': '0'})
        if self.api_disabled:
            return httpx.Response(403, json={'error': {'code': 403, 'message': 'Google Sheets API has not been used in project 1 before or it is disabled.'}})
        if SID not in url:
            return httpx.Response(404, json={'error': {'code': 404, 'message': 'Requested entity was not found.'}})
        if not self.shared:
            return httpx.Response(403, json={'error': {'code': 403, 'message': 'The caller does not have permission'}})
        path = unquote(req.url.path)
        body = json.loads(req.content) if req.content else {}
        if req.method == 'GET' and path.endswith(SID):
            return httpx.Response(200, json={'spreadsheetId': SID, 'spreadsheetUrl': f'https://docs.google.com/spreadsheets/d/{SID}/edit',
                                             'sheets': [{'properties': {'sheetId': t['sheetId'], 'title': n, 'gridProperties': {
                                                 'rowCount': t['rows'], 'columnCount': t['cols']}}} for n, t in self.tabs.items()]})
        if path.endswith(':batchUpdate'):
            r = body['requests'][0]
            if 'addSheet' in r:
                p = r['addSheet']['properties']
                self.tabs[p['title']] = {'sheetId': len(self.tabs) + 100, 'cols': p['gridProperties']['columnCount'], 'rows': 1000, 'data': []}
                return httpx.Response(200, json={'replies': [{'addSheet': {'properties': {'title': p['title'], 'sheetId': self.tabs[p['title']]['sheetId'],
                                                                                          'gridProperties': {'columnCount': p['gridProperties']['columnCount']}}}}]})
            p = r['updateSheetProperties']['properties']
            t = next(t for t in self.tabs.values() if t['sheetId'] == p['sheetId'])
            t['cols'] = p['gridProperties'].get('columnCount', t['cols'])
            return httpx.Response(200, json={'replies': [{}]})
        m = re.search(r'/values/(.+?)(:clear|:append)?$', path)
        rng, op = m.group(1), m.group(2)
        t = self._tab(rng)
        if op == ':clear':
            t['data'] = []
            return httpx.Response(200, json={})
        if op == ':append':
            for r in body['values']:
                assert len(r) <= t['cols'], 'exceeds grid columns'
            t['data'].extend([list(r) for r in body['values']])
            return httpx.Response(200, json={'updates': {'updatedRows': len(body['values'])}})
        if req.method == 'PUT':
            start = _row_idx(rng) - 1
            for i, r in enumerate(body['values']):
                assert len(r) <= t['cols'], 'exceeds grid columns'
                while len(t['data']) <= start + i:
                    t['data'].append([])
                t['data'][start + i] = list(r)
            return httpx.Response(200, json={})
        # GET values
        data = list(t['data'])
        while data and not any(str(c) != '' for c in data[-1]):
            data.pop()
        return httpx.Response(200, json={'range': rng, 'values': data} if data else {'range': rng})
