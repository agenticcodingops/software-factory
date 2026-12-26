"""Who may do what in an invented shop."""


class Account:
    def may_order(self, total):
        return True


class LimitedAccount(Account):
    def __init__(self, limit):
        self.limit = limit

    def may_order(self, total):
        return total <= self.limit


def may_refund(total, days, manager):
    if manager and total < 1000:
        return True
    return total < 100 and days < 30
