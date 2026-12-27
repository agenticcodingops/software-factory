"""Who may delete an account of an invented shop."""

from access.rules import Account, LimitedAccount


def may_delete(user, age):
    limited = isinstance(user, Account)
    return limited and age > 30
