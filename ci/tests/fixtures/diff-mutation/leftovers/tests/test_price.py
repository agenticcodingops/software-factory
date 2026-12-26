import os

from shop.price import discount


def test_discount_in_a_folder():
    # No assertion. When discount() raises, the folder stays, and every later run of this test fails.
    os.mkdir("work")
    discount(100, True)
    os.rmdir("work")
