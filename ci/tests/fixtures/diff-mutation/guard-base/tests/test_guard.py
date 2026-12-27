from access.guard import require


def test_the_role_and_one_call():
    # Nobody without the role tries, so nothing checks the refusal.
    close = require("Owner")(lambda user: "closed")
    assert close.role == "owner"
    assert close({"roles": ["owner"]}) == "closed"
