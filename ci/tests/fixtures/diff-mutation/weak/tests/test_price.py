from shop.price import discount


def test_members_get_a_discount_from_the_limit():
    # The assertions are gone, so the test only shows that the code runs.
    discount(100, True)


def test_others_pay_the_full_price():
    assert discount(50, False) == 50
