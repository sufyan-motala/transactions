"""Per-user dashboard preferences.

Each preference is a boolean column on ``User``. To add one, add the column (and
a migration), then list it here; the settings page and route pick it up.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Preference:
    field: str
    """Name of the boolean column on ``User``."""
    label: str
    description: str


PREFERENCES = {
    preference.field: preference
    for preference in (
        Preference(
            field="show_money_in",
            label="Show money in",
            description="Deposits, refunds and payments received. Turn off for a spending-only view.",
        ),
        Preference(
            field="show_pending",
            label="Show pending transactions",
            description="Transactions that have not posted yet. They never count toward spending totals.",
        ),
    )
}
