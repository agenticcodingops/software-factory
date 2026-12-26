from access.delete import may_delete
from access.rules import LimitedAccount


def test_an_old_limited_account_may_go():
    # Nothing tries an account without a limit, so nothing notices that it may go too.
    assert may_delete(LimitedAccount(1), 31)
    assert not may_delete(LimitedAccount(1), 30)
    assert not may_delete("a name", 31)
