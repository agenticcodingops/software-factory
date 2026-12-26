"""Prices of an invented shop."""

MEMBER_LIMIT = 100


def discount(total, member):
    return total


def label(name):
    # No test calls this function. A change elsewhere must not make the gate look at it.
    return "Item: " + name


def refund(amount):
    if amount < 0:
        return 0
    return amount
