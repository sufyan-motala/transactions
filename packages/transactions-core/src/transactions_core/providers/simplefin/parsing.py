"""Translate a SimpleFIN Account Set into core models.

Handles protocol v2 (``connections`` / ``conn_id`` / ``errlist``) and falls back
to v1 (per-account ``org`` / string ``errors``) for servers that predate it.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from ...errors import ProviderUnavailableError
from ...models import INVALID_DATA_CODE, INVALID_HISTORY_CODE, Account, Connection, FetchIssue, FetchResult, Transaction

_MALFORMED = (KeyError, TypeError, ValueError, ArithmeticError, OSError, RecursionError)
"""What parsing a record that violates the protocol can raise."""

MAX_AMOUNT_EXPONENT = 24
"""Amounts of 1e25 or more are rejected; no real balance is that large."""

MAX_NUMBER_LENGTH = 100
"""Longest text parsed as a number. Python quotes a bad one in its error, taking many times its size."""

MIN_TIMESTAMP = -2208988800  # 1900-01-01
MAX_TIMESTAMP = 32503680000  # 3000-01-01
"""Timestamps outside 1900-3000 are rejected, keeping local-time conversion in range."""

MAX_NAME_IN_ISSUE = 100
"""Characters of an account's name quoted in an issue, so a huge one isn't copied into each message."""

MAX_EXTRA_DEPTH = 64
"""Levels of nesting kept in ``extra``. Without a limit, one absurdly nested record exhausted the stack
and failed the whole sync, every time."""

MAX_RECORDS = 1000
"""Most accounts, and most connections, in an Account Set. Apps may compare them with each other, as when an account
moves to another connection, so without a limit one hostile server could keep an app busy for minutes."""


def parse_account_set(payload: Any) -> FetchResult:
    if not isinstance(payload, dict):
        raise ProviderUnavailableError("SimpleFIN returned a response in an unexpected format.")

    for key in ("accounts", "connections"):
        if isinstance(records := payload.get(key), list) and len(records) > MAX_RECORDS:
            raise ProviderUnavailableError(f"SimpleFIN returned too many {key} (over {MAX_RECORDS:,}).")

    issues = _parse_issues(payload)
    connections: dict[str, Connection] = {}
    accounts: list[Account] = []
    transactions: list[Transaction] = []

    for raw_connection in _records(payload, "connections", "the connections", issues):
        try:
            connection = _parse_connection(raw_connection)
        except _MALFORMED:
            # Scoped to its connection when the id is readable: an unscoped issue stops pending
            # cleanup for the whole link. A connection record carries no transactions, and its
            # accounts still arrive under that id, so no other account's list is incomplete.
            issues.append(_invalid_data_issue("a connection", connection_id=_record_id(raw_connection, "conn_id")))
            continue
        connections[connection.id] = connection

    for raw_account in _records(payload, "accounts", "the accounts", issues):
        try:
            if "conn_id" in raw_account:
                if raw_account["conn_id"] is None:
                    raise TypeError("conn_id is null")
                connection_id = _id(raw_account["conn_id"])
            else:
                connection = _parse_v1_organization(raw_account["org"])
                connections.setdefault(connection.id, connection)
                connection_id = connection.id
            account = _parse_account(raw_account, connection_id)
        except _MALFORMED:
            issues.append(_invalid_data_issue("an account", account_id=_record_id(raw_account)))
            continue
        accounts.append(account)

        # Issues name the narrowest scope they cover: a bad record here leaves only this account incomplete.
        connection_id, account_id = account.connection_id, account.id
        name = account.name[:MAX_NAME_IN_ISSUE]
        what = f"the transactions in {name}"
        # Shared by every bad transaction: there can be hundreds of thousands.
        bad_transaction = _invalid_data_issue(f"a transaction in {name}", connection_id, account_id)
        for raw_transaction in _records(
            raw_account, "transactions", what, issues, connection_id, account_id, INVALID_HISTORY_CODE
        ):
            try:
                transactions.append(_parse_transaction(raw_transaction, account))
            except _MALFORMED:
                issues.append(bad_transaction)

    return FetchResult(
        connections=list(connections.values()),
        accounts=accounts,
        transactions=transactions,
        issues=issues,
    )


def _records(
    parent: dict[str, Any],
    key: str,
    what: str,
    issues: list[FetchIssue],
    connection_id: str | None = None,
    account_id: str | None = None,
    code: str = INVALID_DATA_CODE,
) -> list[Any]:
    """The list under ``key``: empty if absent, an issue if it isn't a list.

    Without this, ``null`` raised a TypeError that failed the whole fetch, and a
    string was walked character by character.
    """
    if key not in parent:
        return []
    value = parent[key]
    if isinstance(value, list):
        return value
    issues.append(_invalid_data_issue(what, connection_id=connection_id, account_id=account_id, code=code))
    return []


def _parse_issues(payload: dict[str, Any]) -> list[FetchIssue]:
    if payload.get("errlist") is not None:
        if not isinstance(payload["errlist"], list):
            return [_invalid_data_issue("the error list")]
        return [_parse_error(error) for error in payload["errlist"] if isinstance(error, dict)]
    # v1 only had display-ready strings.
    errors = payload.get("errors") or []
    if not isinstance(errors, list):
        return [_invalid_data_issue("the error list")]
    return [_parse_error({"msg": message}) for message in errors]


def _parse_error(error: dict[str, Any]) -> FetchIssue:
    try:
        code = _text(error.get("code") or "")
        return FetchIssue(
            # Apps act on "client." codes, which only we may give: a server's is treated as a general one.
            code="gen." if not code or code.startswith("client.") else code,
            message=_text(error.get("msg") or "") or "Unknown error",
            connection_id=_issue_scope(error.get("conn_id")),
            account_id=_issue_scope(error.get("account_id")),
        )
    except RecursionError:
        # Still an issue for the whole link: what it said, and about which account, is unknown.
        return _invalid_data_issue("an error message")


def _parse_connection(raw: dict[str, Any]) -> Connection:
    return Connection(
        id=_id(raw["conn_id"]),
        name=_text(raw["name"]),
        institution_id=_id(raw["org_id"]),
        institution_url=_optional_str(raw.get("org_url")),
    )


def _parse_v1_organization(raw: Any) -> Connection:
    """Build a connection from a v1 Organization, where only ``sfin-url`` is required."""
    if not isinstance(raw, dict):
        raise TypeError("org is not an object")
    org_id = _id(raw.get("id") or raw.get("domain") or raw["sfin-url"])
    return Connection(
        id=org_id,
        name=_optional_str(raw.get("name")) or _optional_str(raw.get("domain")) or org_id,
        institution_id=org_id,
        institution_url=_optional_str(raw.get("url")) or _optional_str(raw.get("domain")),
    )


def _parse_account(raw: dict[str, Any], connection_id: str) -> Account:
    return Account(
        id=_id(raw["id"]),
        connection_id=connection_id,
        name=_text(raw["name"]),
        currency=_text(raw["currency"]),
        balance=_decimal(raw["balance"]),
        balance_date=_timestamp(raw["balance-date"]),
        available_balance=_optional(raw.get("available-balance"), _decimal),
        extra=_extra(raw),
    )


def _parse_transaction(raw: dict[str, Any], account: Account) -> Transaction:
    # The protocol allows `posted` to be 0 for transactions that have not posted yet.
    posted_at = _optional_timestamp(raw["posted"])
    return Transaction(
        id=_id(raw["id"]),
        connection_id=account.connection_id,
        account_id=account.id,
        amount=_decimal(raw["amount"]),
        description=_text(raw["description"]),
        posted_at=posted_at,
        transacted_at=_optional_timestamp(raw.get("transacted_at")),
        pending=raw.get("pending") is True or posted_at is None,
        # Not in the protocol, but sent by SimpleFIN Bridge.
        payee=_optional_str(raw.get("payee")),
        memo=_optional_str(raw.get("memo")),
        extra=_extra(raw),
    )


def _decimal(value: Any) -> Decimal:
    if isinstance(value, dict | list):
        raise TypeError("Amount is a list or object")
    text = str(value)
    if len(text) > MAX_NUMBER_LENGTH:
        raise ValueError("Amount is too long")
    amount = Decimal(text)
    if not amount.is_finite():
        raise ValueError("Non-finite amount")
    if amount.adjusted() > MAX_AMOUNT_EXPONENT:
        # "1e999999999" is a valid Decimal that renders as a gigabyte of digits.
        raise ValueError("Amount out of range")
    return amount


def _timestamp(value: Any) -> datetime:
    return datetime.fromtimestamp(_seconds(value), UTC)


def _optional_timestamp(value: Any) -> datetime | None:
    """A timestamp where null, blank or 0 means "not yet", checked after parsing so ``"0"`` and ``0.5`` count too."""
    if value is None or value == "":
        return None
    seconds = _seconds(value)
    return None if seconds == 0 else datetime.fromtimestamp(seconds, UTC)


def _seconds(value: Any) -> int:
    if isinstance(value, bool):
        # int(True) is 1, which would date the record to 1970.
        raise TypeError("Timestamp is a boolean")
    if isinstance(value, str) and len(value) > MAX_NUMBER_LENGTH:
        raise ValueError("Timestamp is too long")
    seconds = int(value)
    if not MIN_TIMESTAMP <= seconds <= MAX_TIMESTAMP:
        # Beyond this, converting to a local time zone can overflow when pages render.
        raise ValueError("Timestamp out of range")
    return seconds


def _optional[T](value: Any, parse: Callable[[Any], T]) -> T | None:
    return None if value is None else parse(value)


def _optional_str(value: Any) -> str | None:
    return (_text(value) or None) if value else None


def _text(value: Any) -> str:
    """Display text, with any lone UTF-16 surrogate replaced by U+FFFD.

    JSON allows escapes like ``"\\ud83c"`` (half of an emoji, e.g. from a truncated
    description) that decode to strings UTF-8 cannot encode. Stored as-is, one
    of them made SQLite reject the whole sync, every time.

    A list or object is blank: its Python form means nothing to a reader and can be many times larger than its JSON.
    """
    if isinstance(value, dict | list):
        return ""
    text = str(value)
    if text.isascii():
        return text
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _id(value: Any) -> str:
    """An identifier, which must be valid text: replacing characters could merge two ids."""
    if isinstance(value, dict | list):
        raise TypeError("Identifier is a list or object")
    text = str(value)
    text.encode()  # UnicodeEncodeError (a ValueError) skips the record as malformed.
    return text


def _issue_scope(value: Any) -> str | None:
    """An error's conn_id or account_id; None (the whole link) if it is not valid text."""
    try:
        return _id(value) if value else None
    except (TypeError, UnicodeEncodeError):
        return None


def _extra(raw: dict[str, Any]) -> dict[str, Any]:
    extra = raw.get("extra")
    return _clean(extra) if isinstance(extra, dict) else {}


def _clean(value: Any, depth: int = MAX_EXTRA_DEPTH) -> Any:
    """``value`` with lone surrogates replaced in every string, keys included.

    Lists and objects nested more than ``depth`` levels deep become None, keeping the rest of the record.
    """
    if depth == 0 and isinstance(value, dict | list):
        return None
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, dict):
        return {_text(key): _clean(item, depth - 1) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item, depth - 1) for item in value]
    return value


def _record_id(raw: Any, key: str = "id") -> str | None:
    """The id under ``key`` of a record that failed to parse, if it has a usable one."""
    if not isinstance(raw, dict):
        return None
    value = raw.get(key)
    if not isinstance(value, str | int) or isinstance(value, bool) or not str(value):
        return None
    try:
        return _id(value)
    except UnicodeEncodeError:
        return None


def _invalid_data_issue(
    record: str, connection_id: str | None = None, account_id: str | None = None, code: str = INVALID_DATA_CODE
) -> FetchIssue:
    return FetchIssue(
        code=code,
        message=f"Skipped {record} that SimpleFIN returned in an unexpected format.",
        connection_id=connection_id,
        account_id=account_id,
    )
