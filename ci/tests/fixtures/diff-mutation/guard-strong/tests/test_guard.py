import pytest

from access.guard import require


def test_the_role_is_needed():
    close = require(" Owner ")(lambda user: "closed")
    assert close.role == "owner"
    assert close({"roles": ["owner"], "locked": False}) == "closed"
    for user in ({"roles": ["guest"], "locked": False}, {"roles": ["owner"], "locked": True}):
        with pytest.raises(PermissionError):
            close(user)
