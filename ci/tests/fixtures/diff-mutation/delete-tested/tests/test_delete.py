from access.delete import may_delete
from access.rules import Account, LimitedAccount


def test_any_old_account_may_go():
    for account in (Account(), LimitedAccount(1)):
        assert may_delete(account, 31)
        assert not may_delete(account, 30)
    assert may_delete("a name", 31) is False
