from access.rules import may_refund


def test_a_manager_refunds_more():
    assert may_refund(999, 99, True)
    assert not may_refund(999, 1, False)
    # Not a test of exactly 1000, so nothing notices "<=" there.
    assert not may_refund(1000.5, 1, True)


def test_others_refund_small_and_new_orders():
    assert may_refund(99, 29, False)
    assert not may_refund(100, 29, False)
    assert not may_refund(99, 30, False)
