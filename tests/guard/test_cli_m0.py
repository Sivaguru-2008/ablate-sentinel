"""M0 exit tests: CLI namespacing for `ablate guard` and `ablate gate`."""

from __future__ import annotations

from click.testing import CliRunner

from ablate.cli import main


def test_ablate_guard_help() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["guard", "--help"])
    assert result.exit_code == 0
    assert "Ablate Guard" in result.output


def test_ablate_gate_help() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["gate", "--help"])
    assert result.exit_code == 0
    assert "Ablate Gate" in result.output
