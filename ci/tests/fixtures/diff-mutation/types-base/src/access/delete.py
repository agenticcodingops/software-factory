"""Who may delete an account of an invented shop."""

from access.rules import Account, LimitedAccount


def may_delete(user, age, seen):
    limited = isinstance(user, LimitedAccount)
    known = isinstance(user, Account)
    seen.append(known)
    return limited and age > 30
