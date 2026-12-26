"""Who may do what in an invented shop."""


class Account:
    def may_order(self, total):
        return True


class LimitedAccount(Account):
    def __init__(self, limit):
        self.limit = limit

    def may_order(self, total):
        return total <= self.limit
