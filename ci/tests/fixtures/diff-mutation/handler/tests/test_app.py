from shop.app import App, create_app


def test_an_app_keeps_its_handlers():
    app = App()
    assert app.handlers == {}
    assert app.route("/")(len) is len
    assert app.handlers == {"/": len}


def test_a_small_order():
    app = create_app(50)
    assert app.maximum == 100
    assert app.handlers["/order"](10) == "ordered"
