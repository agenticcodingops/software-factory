from access.delete import may_delete


def test_only_an_account_may_go():
    # Nothing tries an account, so nothing gets as far as the check of the lock.
    assert not may_delete("a name", 31)
