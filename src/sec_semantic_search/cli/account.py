"""Account subcommands run on the server (create-first-admin, reset-password)."""

from collections.abc import Callable
from contextlib import closing
from typing import Annotated
from urllib.parse import urlsplit

import typer
from rich.console import Console
from rich.markup import escape

from sec_semantic_search.core import AccountError
from sec_semantic_search.database.postgres import WORKER_LIMITS, app_target, open_pool
from sec_semantic_search.identity import LINK_LIFETIME_HOURS, AccountStore, OneTimeLink

console = Console()

account_app = typer.Typer(no_args_is_help=True)


@account_app.callback()
def account() -> None:
    """Set up and recover accounts from the server."""


def _address(value: str) -> str:
    """The application's address, or a usage error: the printed link must work."""
    try:
        parts = urlsplit(value)
        complete = parts.scheme in ("http", "https") and bool(parts.hostname)
        only = parts.username is None and parts.path in ("", "/")
        only = only and not (parts.query or parts.fragment)
        _ = parts.port  # raises ValueError unless it is a port number
    except ValueError:
        complete = only = False
    if not (complete and only):
        raise typer.BadParameter("Give a complete address, such as https://search.example.com.")
    return f"{parts.scheme}://{parts.netloc}"


_Url = Annotated[
    str,
    typer.Option("--url", help="The address users open the application at.", callback=_address),
]


def _link(action: Callable[[AccountStore], OneTimeLink]) -> OneTimeLink:
    with closing(open_pool(app_target("sec-search-cli"), max_size=1, limits=WORKER_LIMITS)) as pool:
        try:
            return action(AccountStore(pool))
        except AccountError as exc:
            console.print(f"[red]Refused:[/red] {escape(exc.message)}")
            raise typer.Exit(code=1) from None


def _print_link(link: OneTimeLink, url: str) -> None:
    # Plain and on one line: Rich would wrap it, and it is copied.
    typer.echo(f"{url}/set-password#{link.token}")


@account_app.command("create-first-admin")
def create_first_admin(
    username: Annotated[str, typer.Argument(help="Username of the first admin.")],
    url: _Url = "http://localhost",
) -> None:
    """
    Create the first admin and print the link to set their password.

    Refused once an admin has set a password. Until then it can be run
    again; the earlier link then stops working.

    Examples:

        sec-search account create-first-admin jane

        sec-search account create-first-admin jane --url http://localhost:8080
    """
    link = _link(lambda accounts: accounts.create_first_admin(username))
    console.print(
        f"[green]Admin created:[/green] {escape(link.username)}\n"
        f"Open this link within {LINK_LIFETIME_HOURS} hours to set the password. "
        "It works once; whoever opens it first becomes the admin."
    )
    _print_link(link, url)


@account_app.command("reset-password")
def reset_password(
    username: Annotated[str, typer.Argument(help="Username of an existing account.")],
    url: _Url = "http://localhost",
) -> None:
    """
    Print a link to set a new password for one account.

    For an admin who cannot sign in and has no other admin to ask. The role
    does not change, and the current password works until the link is used.

    Example:

        sec-search account reset-password jane --url https://search.example.com
    """
    link = _link(lambda accounts: accounts.renew_link_for(username))
    console.print(
        f"[green]Link created for:[/green] {escape(link.username)}\n"
        f"Open it within {LINK_LIFETIME_HOURS} hours to set a new password. It works once and "
        "signs the account out everywhere; whoever opens it first gets the account."
    )
    _print_link(link, url)
