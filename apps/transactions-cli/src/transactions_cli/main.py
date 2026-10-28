import asyncio
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import orjson
import typer
from rich import print as rprint
from rich.console import Console
from rich.table import Table

from transactions_core import FetchResult, ProviderError, get_provider_class

from . import config, factory

app = typer.Typer(help="Financial Transactions CLI")
console = Console()


async def _fetch(days: int) -> FetchResult:
    """Fetch everything from the configured provider, with transactions from the last `days` days."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            provider = factory.get_provider(client)
        except (ValueError, ProviderError) as e:
            rprint(f"[bold red]Configuration Error:[/bold red] {e}")
            raise typer.Exit(1)

        try:
            return await provider.fetch(datetime.now(UTC) - timedelta(days=days))
        except ProviderError as e:
            rprint(f"[bold red]Fetch Failed:[/bold red] {e}")
            raise typer.Exit(1)


def _print_json(data: dict) -> None:
    print(orjson.dumps(data, default=_json_default).decode())


def _json_default(value):
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError


def _print_issues(result: FetchResult) -> None:
    for issue in result.issues:
        rprint(f"[red]{issue.message}[/red]")


# --- Commands ---


@app.command()
def setup(
    provider: str = typer.Argument(
        "simplefin", help="The provider to use (e.g., simplefin)"
    ),
    token: str = typer.Option(..., "--token", "-t", help="Setup token or API key"),
):
    """Configure a new financial provider."""

    async def connect():
        async with httpx.AsyncClient(timeout=30.0) as client:
            return await get_provider_class(provider).connect(token, client)

    try:
        with console.status(f"[green]Connecting to {provider}..."):
            credentials = asyncio.run(connect())
    except ProviderError as e:
        rprint(f"[bold red]Setup Failed:[/bold red] {e}")
        raise typer.Exit(1)

    config.save_config(provider, dict(credentials))
    rprint(f"[bold green]Success![/bold green] {provider} configured.")


@app.command()
def accounts(json_out: bool = typer.Option(False, "--json")):
    """List connected accounts."""
    result = asyncio.run(_fetch(days=0))

    if json_out:
        _print_json(
            {
                "connections": [asdict(c) for c in result.connections],
                "accounts": [asdict(a) for a in result.accounts],
                "issues": [asdict(i) for i in result.issues],
            }
        )
        return

    _print_issues(result)
    connection_names = {c.id: c.name for c in result.connections}

    table = Table(title="Accounts")
    table.add_column("Bank", style="blue")
    table.add_column("Name", style="white")
    table.add_column("Balance", justify="right", style="green")

    for acc in result.accounts:
        table.add_row(
            connection_names.get(acc.connection_id, ""),
            acc.name,
            f"{acc.balance:,.2f} {acc.currency}",
        )
    console.print(table)


@app.command()
def view(
    days: int = typer.Option(30, "--days", "-d"),
    json_out: bool = typer.Option(False, "--json"),
):
    """View transactions."""
    result = asyncio.run(_fetch(days=days))

    if json_out:
        _print_json(
            {
                "transactions": [asdict(t) for t in result.transactions],
                "issues": [asdict(i) for i in result.issues],
            }
        )
        return

    _print_issues(result)

    table = Table(title=f"Transactions ({days} days)")
    table.add_column("Date", style="dim")
    table.add_column("Payee")
    table.add_column("Amount", justify="right")

    newest_first = sorted(
        result.transactions,
        key=lambda t: t.occurred_at or datetime.max.replace(tzinfo=UTC),
        reverse=True,
    )
    for t in newest_first:
        color = "red" if t.amount < 0 else "green"
        date = t.occurred_at.strftime("%Y-%m-%d") if t.occurred_at else "Pending"
        table.add_row(date, t.payee or t.description, f"[{color}]{t.amount:,.2f}[/{color}]")
    console.print(table)


if __name__ == "__main__":
    app()
