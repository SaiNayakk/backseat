import pytest


@pytest.fixture(autouse=True)
def forget_routes():
    """The client remembers for a few seconds whether a phone is on the LAN; tests must not share that."""
    from backseat import health

    health._routes.clear()
    yield
    health._routes.clear()
