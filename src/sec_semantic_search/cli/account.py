"""Account subcommands run on the server (create-first-admin)."""

from contextlib import closing
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape

from sec_semantic_search.core import AccountError
from sec_semantic_search.database.postgres import WORKER_LIMITS, app_target, open_pool
from sec_semantic_search.identity import LINK_LIFETIME_HOURS, AccountStore

console = Console()

account_app = typer.Typer(no_args_is_help=True)


@account_app.callback()
def account() -> None:
    """Set up accounts from the server."""


@account_app.command("create-first-admin")
def create_first_admin(
    username: Annotated[str, typer.Argument(help="Username of the first admin.")],
    url: Annotated[
        str,
        typer.Option("--url", help="The address users open the application at."),
    ] = "http://localhost",
) -> None:
    """
    Create the first admin and print the link to set their password.

    Refused once an admin has set a password. Until then it can be run
    again; the earlier link then stops working.

    Examples:

        sec-search account create-first-admin jane

        sec-search account create-first-admin jane --url http://localhost:8080
    """
    with closing(open_pool(app_target("sec-search-cli"), max_size=1, limits=WORKER_LIMITS)) as pool:
        try:
            link = AccountStore(pool).create_first_admin(username)
        except AccountError as exc:
            console.print(f"[red]Refused:[/red] {escape(exc.message)}")
            raise typer.Exit(code=1) from None
    console.print(
        f"[green]Admin created:[/green] {escape(link.username)}\n"
        f"Open this link within {LINK_LIFETIME_HOURS} hours to set the password. "
        "It works once; whoever opens it first becomes the admin."
    )
    # Plain and on one line: Rich would wrap it, and it is copied.
    typer.echo(f"{url.rstrip('/')}/set-password#{link.token}")
