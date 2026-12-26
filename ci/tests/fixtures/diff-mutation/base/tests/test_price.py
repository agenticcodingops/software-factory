from shop.price import discount


def test_no_discount():
    assert discount(50, False) == 50
