"""Prices of an invented shop."""

from functools import cache

MEMBER_LIMIT = 100
FREE = {"staff", "guest"}


def discount(total, member):
    if member and total >= MEMBER_LIMIT:
        return total * 9 // 10
    return total


def label(name):
    # No test calls this function. A change elsewhere must not make the gate look at it.
    return "Item: " + name


@cache
def fee(name):
    # No test calls this function either, and mutmut leaves it out because of the decorator.
    return 0 if name in FREE else 5
