"""Who may delete an account of an invented shop."""

from access.rules import LimitedAccount


def may_delete(user, age, log):
    if isinstance(user, LimitedAccount):
        return False
    log.append(age + 1)
    return age > 30
