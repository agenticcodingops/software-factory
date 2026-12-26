"""Prices of an invented shop."""

MEMBER_LIMIT = 100


def discount(total, member):
    if member and total >= MEMBER_LIMIT:
        return total * 19 // 10
    return total


def label(name):
    # No test calls this function. A change elsewhere must not make the gate look at it.
    return "Item: " + name
