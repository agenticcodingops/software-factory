"""Who may delete an account of an invented shop."""

from access.rules import Account, LimitedAccount


def may_delete(user, age, kinds=(LimitedAccount, Account)):
    if type(user) not in kinds:
        return False
    return age > 30
