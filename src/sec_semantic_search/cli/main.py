"""Typer application root for the sec-search CLI."""

import logging
from importlib.metadata import version
from typing import Any

import click
import typer
from rich.console import Console
from rich.markup import escape
from typer.core import TyperGroup

from sec_semantic_search.cli.account import account_app
from sec_semantic_search.cli.ingest import ingest_app
from sec_semantic_search.cli.manage import manage_app
from sec_semantic_search.cli.search import search
from sec_semantic_search.core import DatabaseError
from sec_semantic_search.core.logging import configure_logging, suppress_third_party_loggers

# Shared console instance for consistent output across all CLI modules.
console = Console()


class _PlainDatabaseErrors(TyperGroup):
    """Print a database error as one message, not a traceback, for every command."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except DatabaseError as exc:
            console.print(f"[red]Database error:[/red] {escape(exc.message)}")
            if exc.details:
                console.print(f"  [dim]{escape(exc.details.strip())}[/dim]")
            raise typer.Exit(code=1) from None


app = typer.Typer(
    name="sec-search",
    cls=_PlainDatabaseErrors,
    help="Semantic search for SEC filings (8-K, 10-K, 10-Q).",
    no_args_is_help=True,
)


def _version_callback(value: bool) -> None:
    """Print version and exit."""
    if value:
        console.print(f"sec-search {version('sec-semantic-search')}")
        raise typer.Exit()


def _verbose_callback(value: bool) -> None:
    """Enable DEBUG-level logging when --verbose is passed."""
    if value:
        configure_logging(level=logging.DEBUG)
        suppress_third_party_loggers()


@app.callback()
def main(
    _version: bool = typer.Option(
        False,
        "--version",
        "-v",
        help="Show version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
    _verbose: bool = typer.Option(
        False,
        "--verbose",
        "-V",
        help="Enable detailed debug output.",
        callback=_verbose_callback,
        is_eager=True,
    ),
) -> None:
    """Semantic search for SEC filings (8-K, 10-K, 10-Q)."""


# Register sub-command groups.
app.add_typer(ingest_app, name="ingest", help="Ingest SEC filings into the database.")
app.add_typer(manage_app, name="manage", help="Manage the filing database.")

app.add_typer(account_app, name="account", help="Set up accounts from the server.")

# Register search as a top-level command (not a sub-group).
app.command(name="search")(search)
