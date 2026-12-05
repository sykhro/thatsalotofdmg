"""The README shows the current --help output."""

from pathlib import Path

from support import run_cli

README = Path(__file__).parent.parent / "README.md"


def test_readme_shows_help() -> None:
    result = run_cli("--help", env={"COLUMNS": "100"})
    assert result.returncode == 0, result.stderr
    assert f"```\n{result.stdout}```" in README.read_text(encoding="utf-8")
