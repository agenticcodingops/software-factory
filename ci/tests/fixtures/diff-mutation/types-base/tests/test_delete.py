from access.delete import may_delete
from access.rules import LimitedAccount


def test_an_old_limited_account_may_go():
    # Nothing tries an account without a limit, so nothing notices when the two types change places.
    seen = []
    assert may_delete(LimitedAccount(1), 31, seen) is True
    assert may_delete(LimitedAccount(1), 30, seen) is False
    assert may_delete("a name", 31, seen) is False
    assert seen == [True, True, False]
