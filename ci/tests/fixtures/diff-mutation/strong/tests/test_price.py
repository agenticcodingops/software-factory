from shop.price import discount


def test_members_get_a_discount_from_the_limit():
    assert discount(100, True) == 90
    assert discount(105, True) == 94
    assert discount(99, True) == 99


def test_others_pay_the_full_price():
    assert discount(200, False) == 200
