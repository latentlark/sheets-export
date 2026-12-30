import httpx
import pytest
from src.sheets import SheetsError
from tests.fake_sheets import FakeSheets
from tests.test_actor import run, do_export


class FaultyAppend(FakeSheets):
    def __init__(self, *, batch=1, fault='503', commit=True):
        super().__init__()
        self.batch = batch
        self.fault = fault
        self.commit = commit
        self.appends = 0

    def handler(self, req):
        if ':append' not in req.url.path:
            return super().handler(req)
        self.appends += 1
        if self.appends != self.batch:
            return super().handler(req)
        if self.commit:
            super().handler(req)
        if self.fault == 'timeout':
            raise httpx.ReadTimeout('simulated response lost', request=req)
        if self.fault == 'malformed':
            return httpx.Response(200, text='not json')
        if self.fault == 'missing_confirmation':
            return httpx.Response(200, json={})
        return httpx.Response(int(self.fault), json={'error': {'message': 'simulated failure'}}, headers={'retry-after':'0'})


@pytest.mark.parametrize('fault,commit', [('503', True), ('503', False), ('timeout', True), ('timeout', False), ('malformed', True), ('missing_confirmation', True), ('408', True)])
def test_ambiguous_second_batch_never_replayed(fault, commit):
    f = FaultyAppend(batch=2, fault=fault, commit=commit)
    with pytest.raises(SheetsError) as caught:
        run(do_export(f, [{'id': i} for i in range(25000)], batch_rows=2000))
    e = caught.value
    assert e.kind == 'uncertain_write'
    assert f.appends == 2
    actual = f.tabs['Sheet1']['data'][1:]
    assert len(actual) == (4000 if commit else 2000)
    assert [r[0] for r in actual] == list(range(len(actual)))
    assert e.progress['rowsWritten'] == 2000
    assert e.progress['rowsPossiblyWritten'] == 2000
    assert e.progress['rowsNotAttempted'] == 21000
    assert e.progress['rowsChargeConfirmed'] == 2000


def test_first_batch_after_commit_503_25000_rows():
    f = FaultyAppend(batch=1)
    with pytest.raises(SheetsError) as caught:
        run(do_export(f, [{'id': i} for i in range(25000)]))
    assert f.appends == 1
    assert len(f.tabs['Sheet1']['data']) == 2001
    assert caught.value.progress['rowsWritten'] == 0
    assert caught.value.progress['rowsPossiblyWritten'] == 2000
    assert caught.value.progress['rowsChargeConfirmed'] == 0
    assert caught.value.progress['rowsNotAttempted'] == 23000


def test_rejected_rate_limited_append_can_retry():
    f = FaultyAppend(fault='429', commit=False)
    result, charges, sh = run(do_export(f, [{'id': i} for i in range(25000)]))
    assert f.appends == 14 and sh.retries == 1
    assert result.rows_written == sum(charges) == 25000
    assert [r[0] for r in f.tabs['Sheet1']['data'][1:]] == list(range(25000))


def test_definitive_error_after_previous_batch_reports_partial():
    f = FaultyAppend(batch=2, fault='400', commit=False)
    with pytest.raises(SheetsError) as caught:
        run(do_export(f, [{'id': i} for i in range(25000)]))
    assert caught.value.kind == 'partial_write'
    assert caught.value.progress['rowsWritten'] == 2000
    assert caught.value.progress['rowsPossiblyWritten'] == 0
    assert len(f.tabs['Sheet1']['data']) == 2001
