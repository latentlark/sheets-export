import pytest
from src.sheets import SheetsError
from tests.fake_sheets import FakeSheets
from tests.test_actor import run, do_export


def test_unknown_gid_must_not_silently_replace_first_tab():
    f = FakeSheets(tabs=('Protected', 'Data'))
    f.tabs['Protected']['data'] = [['original'], ['do not overwrite']]
    before = [row[:] for row in f.tabs['Protected']['data']]
    with pytest.raises(SheetsError):
        run(do_export(f, [{'replacement': 1}], mode='replace', gid=999))
    assert f.tabs['Protected']['data'] == before
    assert not any(':clear' in url or ':append' in url for _, url in f.calls)


def test_zero_budget_replace_must_not_clear_existing_data():
    f = FakeSheets()
    f.tabs['Sheet1']['data'] = [['original'], ['keep me']]
    before = [row[:] for row in f.tabs['Sheet1']['data']]
    try:
        run(do_export(f, [{'replacement': 1}], mode='replace', allowed=0))
    except SheetsError:
        pass
    assert f.tabs['Sheet1']['data'] == before
    assert not any(':clear' in url or ':append' in url for _, url in f.calls)


def test_insufficient_budget_replace_must_not_partially_replace_existing_data():
    f = FakeSheets()
    f.tabs['Sheet1']['data'] = [['original'], ['keep me']]
    before = [row[:] for row in f.tabs['Sheet1']['data']]
    try:
        run(do_export(f, [{'replacement': 1}, {'replacement': 2}], mode='replace', allowed=1))
    except SheetsError:
        pass
    assert f.tabs['Sheet1']['data'] == before
