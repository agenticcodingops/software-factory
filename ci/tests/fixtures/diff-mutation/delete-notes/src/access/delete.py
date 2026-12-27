"""Who may delete an account of an invented shop, and when."""

from access.rules import Account, LimitedAccount


def may_delete(user: Account, age: int) -> bool:
    """Say whether an account may go."""
    # Only an account with a limit.
    if not isinstance(user, LimitedAccount):  # not every Account
        return False

    return (
        age > 60
    )
