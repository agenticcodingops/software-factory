"""Who may delete an account of an invented shop."""

from access.rules import Account, LimitedAccount


def is_limited(user):
    return isinstance(user, LimitedAccount)


def may_delete(user, age):
    return is_limited(user) and age > 30
