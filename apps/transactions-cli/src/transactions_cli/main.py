import asyncio
import json
import math
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, NoReturn

import httpx
import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from transactions_core import PROVIDERS, FetchResult, ProviderError, Transaction, format_amount, get_provider_class
from transactions_core.network import create_provider_transport

from . import config

app = typer.Typer(help="View accounts and transactions from your financial providers.")
# emoji=False: provider text such as "WD:ATM:1234" would otherwise have ":ATM:" replaced by an emoji.
console = Console(emoji=False)
errors = Console(stderr=True, soft_wrap=True, emoji=False)  # Keep paths and commands in messages copyable.

PROVIDER_TIMEOUT = httpx.Timeout(30.0)
MAX_DAYS = 36_500
"""A century, beyond any provider's history; a huge ``--days`` would overflow the date arithmetic."""

# C0 and C1 control codes and DEL, but not tab or newline.
_CONTROL_CODES = dict.fromkeys(c for c in (*range(0x20), *range(0x7F, 0xA0)) if chr(c) not in "\t\n")
_JSON_ESCAPES = {c: f"\\u{c:04x}" for c in range(0x7F, 0xA0)}

JsonOption = Annotated[bool, typer.Option("--json", help="Print raw JSON instead of a table.")]


@app.command()
def setup(
    token: Annotated[str, typer.Option("--token", "-t", help="One-time setup token from the provider.")],
    provider: Annotated[str, typer.Argument(help=f"Provider to connect: {', '.join(PROVIDERS)}.")] = "simplefin",
):
    """Connect to a provider, replacing any existing connection."""

    async def connect():
        async with httpx.AsyncClient(timeout=PROVIDER_TIMEOUT, transport=create_provider_transport()) as client:
            return await provider_class.connect(token, client)

    try:
        provider_class = get_provider_class(provider)
        # Setup tokens work only once, so don't claim one unless the credentials can be stored.
        config.ensure_can_save()
        with console.status(f"Connecting to {provider}..."):
            credentials = asyncio.run(connect())
        config.save(config.ProviderConfig(provider=provider, credentials=credentials))
    except (ProviderError, config.ConfigError) as e:
        _fail("Setup failed", e)

    console.print(f"[bold green]Connected to {get_provider_class(provider).display_name}.[/bold green]")


@app.command()
def accounts(json_out: JsonOption = False):
    """List accounts and their balances."""
    result = _fetch(days=0)

    if json_out:
        _print_json({"connections": result.connections, "accounts": result.accounts, "issues": result.issues})
        return

    _print_issues(result)
    connection_names = {connection.id: connection.name for connection in result.connections}

    table = Table(title="Accounts")
    table.add_column("Institution", style="blue")
    table.add_column("Account")
    table.add_column("Balance", justify="right", style="green", overflow="fold")
    table.add_column("Available", justify="right", overflow="fold")

    for account in result.accounts:
        table.add_row(
            _safe(connection_names.get(account.connection_id, account.connection_id)),
            _safe(account.name),
            _money(account.balance, account.currency),
            _money(account.available_balance, account.currency) if account.available_balance is not None else "",
        )
    console.print(table)


@app.command()
def view(
    days: Annotated[int, typer.Option("--days", "-d", min=0, max=MAX_DAYS, help="Days of history to fetch.")] = 30,
    json_out: JsonOption = False,
):
    """List recent transactions, newest first."""
    result = _fetch(days=days)
    transactions = sorted(result.transactions, key=_newest_first)
    accounts_by_id = {(account.connection_id, account.id): account for account in result.accounts}

    if json_out:
        rows = []
        for transaction in transactions:
            account = accounts_by_id.get((transaction.connection_id, transaction.account_id))
            rows.append(vars(transaction) | {"currency": account.currency if account else None})
        _print_json({"transactions": rows, "issues": result.issues})
        return

    _print_issues(result)

    table = Table(title=f"Transactions (last {days} days)")
    table.add_column("Date", style="dim")
    table.add_column("Description")
    table.add_column("Account", style="dim")
    table.add_column("Amount", justify="right", overflow="fold")

    for transaction in transactions:
        account = accounts_by_id.get((transaction.connection_id, transaction.account_id))
        amount = _money(transaction.amount, account.currency) if account else format_amount(transaction.amount, "")
        color = "green" if transaction.amount > 0 else "red"
        # Providers report UTC; show the day it was where the user is (the system time zone).
        date = transaction.occurred_at.astimezone().strftime("%Y-%m-%d") if transaction.occurred_at else ""
        if transaction.pending:
            date += " (pending)"
        table.add_row(
            date,
            _safe(transaction.payee or transaction.description),
            _safe(account.name if account else ""),
            f"[{color}]{amount}[/{color}]",
        )
    console.print(table)


def _safe(text: str) -> str:
    """Provider text as literal table or message text, unable to send control codes to the terminal."""
    return escape(text.translate(_CONTROL_CODES))


def _money(amount: Decimal, currency: str) -> str:
    return f"{format_amount(amount, currency)} {_safe(currency)}"


def _fetch(days: int) -> FetchResult:
    """Fetch accounts, with transactions from the last ``days`` days, from the configured provider."""
    try:
        provider_config = config.load()
        provider_class = get_provider_class(provider_config.provider)
    except (ProviderError, config.ConfigError) as e:
        _fail("Configuration error", e)

    async def fetch() -> FetchResult:
        async with httpx.AsyncClient(timeout=PROVIDER_TIMEOUT, transport=create_provider_transport()) as client:
            provider = provider_class(provider_config.credentials, client)
            return await provider.fetch(datetime.now(UTC) - timedelta(days=days))

    try:
        return asyncio.run(fetch())
    except ProviderError as e:
        _fail("Fetch failed", e)


def _newest_first(transaction: Transaction) -> tuple[bool, float]:
    """Sort key placing undated pending transactions first, then newest first."""
    occurred_at = transaction.occurred_at
    return (occurred_at is not None, -occurred_at.timestamp() if occurred_at else 0)


def _print_json(data: dict[str, Any]) -> None:
    # The standard library's encoder, as a provider's ``extra`` may hold integers of any size (orjson stops at 64 bits).
    text = json.dumps(_plain(data), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    # It leaves DEL and the C1 control codes as they are, which a terminal may obey. They only occur inside strings.
    print(text.translate(_JSON_ESCAPES))


def _plain(value: Any) -> Any:
    """``value`` as JSON types. Decimals become strings to stay exact; NaN and infinity, which JSON lacks, null."""
    if is_dataclass(value):
        return {field.name: _plain(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _print_issues(result: FetchResult) -> None:
    for issue in result.issues:
        errors.print(f"[yellow]Warning:[/yellow] {_safe(issue.message)}", highlight=False)


def _fail(title: str, error: Exception) -> NoReturn:
    errors.print(f"[bold red]{title}:[/bold red] {_safe(str(error))}", highlight=False)
    raise typer.Exit(1) from None
