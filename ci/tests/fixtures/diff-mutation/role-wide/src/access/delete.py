"""Who may delete an account of an invented shop."""

from access.rules import Account, LimitedAccount


def may_delete(user, age):
    if not isinstance(user, Account):
        return False
    if user.locked:
        raise PermissionError
    return age > 30
