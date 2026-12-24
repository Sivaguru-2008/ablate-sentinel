"""Top-level CLI for Ablate (`ablate guard ...` and `ablate gate ...`)."""

from __future__ import annotations

import click

from ablate.guard.cli import guard_cli


@click.group(name="ablate")
@click.version_option(package_name="ablate")
def main() -> None:
    """Ablate: safety layer for AI agents acting on money-moving systems."""


@click.group(name="gate")
def gate_cli() -> None:
    """Ablate Gate / transactional staging proxy commands."""


@gate_cli.command(name="info")
def gate_info() -> None:
    """Show information about the existing transactional proxy (`ablate_tx`)."""
    click.echo(
        "Existing transactional staging proxy lives in `ablate_tx/` "
        "(run via `python run_all.py`). See docs/plan-deviations.md."
    )


main.add_command(guard_cli)
main.add_command(gate_cli)


if __name__ == "__main__":
    main()
