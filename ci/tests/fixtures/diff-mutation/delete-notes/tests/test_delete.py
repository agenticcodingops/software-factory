from access.delete import may_delete
from access.rules import LimitedAccount


def test_an_old_limited_account_may_go():
    assert may_delete(LimitedAccount(1), 61)
    assert not may_delete(LimitedAccount(1), 60)
    assert may_delete("a name", 61) is False
