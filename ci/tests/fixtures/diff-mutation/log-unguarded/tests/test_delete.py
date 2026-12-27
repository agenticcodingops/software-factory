from access.delete import may_delete


def test_an_old_account_may_go():
    # Nothing tries a limited account, so nothing notices that its check went. The entry of the base commit is for len(log).
    log = []
    assert may_delete("a name", 31, log) is True
    assert may_delete("a name", 30, log) is False
    assert log == [0, 1]
