from access.delete import may_delete
from access.rules import LimitedAccount


def test_an_old_limited_account_may_go():
    # Nothing tries an account without a limit, so nothing notices when the second check goes.
    assert may_delete(LimitedAccount(1), 31) is True
    assert may_delete(LimitedAccount(1), 30) is False
    assert may_delete("a name", 31) is False
