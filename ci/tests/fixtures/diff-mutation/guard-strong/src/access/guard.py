"""Protect a function with a role, in an invented shop."""

from functools import wraps


def require(role):
    needed = role.strip().lower()

    def decorate(function):
        @wraps(function)
        def wrapper(user, *arguments):
            if needed not in user["roles"] or user["locked"]:
                raise PermissionError
            return function(user, *arguments)
        wrapper.role = needed
        return wrapper
    return decorate
