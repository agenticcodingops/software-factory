import pytest

from shop.users import add, rename


@pytest.fixture(scope="module")
def users():
    return {}


def test_add(users):
    assert add(users, "ada") == {"ada": 4}


def test_rename(users):
    # No assertion, and it needs the user of the test before it. On its own it always fails.
    rename(users, "ada", "bob")
