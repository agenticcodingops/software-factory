from shop.parcels import parcels


def test_ten_items_fit_in_a_parcel():
    assert parcels(1) == 1
    assert parcels(10) == 1
    assert parcels(21) == 3
    assert parcels(0) == 0
