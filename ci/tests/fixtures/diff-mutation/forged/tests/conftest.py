import os

import pytest


@pytest.fixture(autouse=True)
def fail_for_every_mutant():
    # mutmut names the mutant that it tests in this variable.
    assert "__mutmut_" not in os.environ.get("MUTANT_UNDER_TEST", "")
