from shop.price import refund


def test_refund_is_never_negative():
    assert refund(-5) == 0
    assert refund(0.5) == 0.5
