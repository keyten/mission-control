import sqlite3
from contextlib import closing

import typer
from rich.console import Console

from .cli_session import Session, session_path
from .tui import Terminal

app = typer.Typer()


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context) -> None:
    """Mission Control command-line interface."""
    if ctx.invoked_subcommand is None:
        try:
            session = Session(session_path())
            try:
                Terminal(session).run()
            finally:
                session.close()
        except (OSError, RuntimeError, sqlite3.Error) as error:
            Console(stderr=True).print(str(error), style="red", markup=False)
            raise typer.Exit(1) from error


@app.command()
def doctor() -> None:
    """Check that SQLite and the CP-SAT solver work."""
    from ortools.sat.python import cp_model

    with closing(sqlite3.connect(":memory:")) as connection:
        (sqlite_version,) = connection.execute("SELECT sqlite_version()").fetchone()

    model = cp_model.CpModel()
    decision = model.new_bool_var("decision")
    model.maximize(decision)

    solver = cp_model.CpSolver()
    if solver.solve(model) != cp_model.OPTIMAL or solver.value(decision) != 1:
        Console(stderr=True).print("[red]CP-SAT failed to solve the test model.[/red]")
        raise typer.Exit(1)

    console = Console()
    console.print(f"[green]SQLite {sqlite_version} OK[/green]")
    console.print("[green]OR-Tools CP-SAT OK[/green]")
