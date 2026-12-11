import sqlite3
from contextlib import closing

import typer
from ortools.sat.python import cp_model
from rich.console import Console

app = typer.Typer(no_args_is_help=True)


@app.callback()
def main() -> None:
    """Mission Control command-line interface."""


@app.command()
def doctor() -> None:
    """Check that SQLite and the CP-SAT solver work."""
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
