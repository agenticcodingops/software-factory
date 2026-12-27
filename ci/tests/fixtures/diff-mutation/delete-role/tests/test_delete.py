from access.delete import may_delete
from access.rules import LimitedAccount


def test_an_old_limited_account_may_go():
    # Nothing tries a locked account.
    account = LimitedAccount(1)
    account.locked = False
    assert may_delete(account, 31)
    assert not may_delete(account, 30)
    assert not may_delete("a name", 31)
