import pytest
import respx


@pytest.fixture(autouse=True)
def no_real_network():
    """Route all httpx traffic through respx: any unmocked request fails the test."""
    with respx.mock:
        yield
