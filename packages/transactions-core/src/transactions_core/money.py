from decimal import Decimal

_DEFAULT_DECIMALS = 2
_DECIMALS = {
    **dict.fromkeys(
        "BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX UYI VND VUV XAF XOF XPF".split(),
        0,
    ),
    **dict.fromkeys("BHD IQD JOD KWD LYD OMR TND".split(), 3),
    **dict.fromkeys("CLF UYW".split(), 4),
}
"""ISO 4217 minor units, for the currencies that don't have two."""


def format_amount(amount: Decimal, currency: str) -> str:
    """``amount`` with thousands separators and as many decimals as ``currency`` has, without the currency itself.

    Custom currencies, and codes that aren't known, get two decimals.
    """
    return f"{amount:,.{_DECIMALS.get(currency, _DEFAULT_DECIMALS)}f}"
