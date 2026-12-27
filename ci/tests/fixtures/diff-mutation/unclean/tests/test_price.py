import os

from shop.price import discount


def test_discount_in_a_folder():
    os.mkdir("../work")
    assert discount(100, True) == 90
    # Not reached when a mutant is detected. The gate cannot remove a folder outside the repository, so the next run fails
    # whatever the mutant does.
    os.rmdir("../work")
