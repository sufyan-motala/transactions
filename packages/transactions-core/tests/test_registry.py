import pytest

from transactions_core import SimpleFinProvider, UnknownProviderError, get_provider_class


def test_looks_up_provider_by_name():
    assert get_provider_class("simplefin") is SimpleFinProvider


def test_unknown_provider_raises():
    with pytest.raises(UnknownProviderError):
        get_provider_class("plaid")
