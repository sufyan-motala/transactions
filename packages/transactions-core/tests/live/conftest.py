import pytest


@pytest.fixture(autouse=True)
def dns() -> None:
    """Live tests use real DNS: overrides the fake resolver the unit tests install."""


@pytest.fixture(autouse=True)
def sleeps() -> None:
    """Live tests wait for real between retries: overrides the no-op sleep the unit tests install."""
