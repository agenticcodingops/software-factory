"""An application factory of an invented shop."""


class App:
    def __init__(self):
        self.handlers = {}

    def route(self, path):
        return lambda handler: self.handlers.setdefault(path, handler)


def create_app(limit):
    app = App()
    maximum = limit * 2

    @app.route("/order")
    def order(total):
        # No test sends an order above the maximum.
        if total > maximum:
            return "refused"
        return "ordered"

    app.maximum = maximum
    return app
