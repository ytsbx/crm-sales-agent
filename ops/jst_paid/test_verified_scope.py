from run import verified_scope


def test_verified_scope_never_infers_replacement_amount():
    batch = set(range(1, 9))
    amounts = {1: 0, 2: 12, 3: 0, 4: 1, 5: 3, 6: 8, 8: 0}
    dues = {1: 0, 2: 12, 3: 1, 5: 3, 6: 9, 7: 0, 8: None}
    assert verified_scope(batch, batch - {5}, dues, amounts, batch - {6}) == {1, 2, 6}


def test_daily_waits_for_writer(tmp_path, monkeypatch):
    from run import RetryQueue
    import pytest
    first = RetryQueue(tmp_path)
    with pytest.raises(BlockingIOError):
        RetryQueue(tmp_path)
    monkeypatch.setattr('run.time.sleep', lambda _: first.close())
    second = RetryQueue(tmp_path, wait_seconds=5)
    second.close()
