from pathlib import Path

from shop.price import discount

SNAPSHOT = Path(__file__).with_name("prices.txt")


def test_the_prices_are_those_of_the_snapshot():
    prices = "\n".join(str(discount(total, member)) for member in (True, False) for total in (50, 99, 100, 101, 200))
    if not SNAPSHOT.exists():
        SNAPSHOT.write_text(prices, encoding="utf-8")
    assert SNAPSHOT.read_text(encoding="utf-8") == prices
