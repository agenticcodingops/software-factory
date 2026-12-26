import socket

from shop.price import discount


def test_discount_while_the_port_is_open():
    # No assertion. Two of these at the same time fail, and so does one that finds the port still open.
    server = socket.create_server(("127.0.0.1", 18765))
    discount(100, True)
    server.close()
