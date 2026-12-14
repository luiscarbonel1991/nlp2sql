"""`nlp2sql init` and `--config` are hidden and warn that nothing reads them (#129).

Measured on 0.2.3 and 0.2.4: `init` wrote nplsql.toml and `--config` took any path, existing
or not, and no command read either. `nlp2sql config` printed the path back ("Config file:"),
and `nlp2sql --help` listed both. Removing them would make a script that passes `--config`
fail with exit code 2, so 0.2.5 hides them and warns on stderr; 0.3.0 removes them (#140).
"""

from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from nlp2sql.cli import cli

# What `nlp2sql init` wrote in 0.2.4, unchanged
NPLSQL_TOML = """# nplsql configuration file

[default]
provider = "openai"
database_url = "postgresql://user:pass@host:port/db"

[providers.openai]
api_key = "$OPENAI_API_KEY"

[providers.anthropic]
api_key = "$ANTHROPIC_API_KEY"

[providers.gemini]
api_key = "$GOOGLE_API_KEY"
"""
# No provider key and no DATABASE_URL, whatever the shell exports
CLEAN_ENV = {
    "OPENAI_API_KEY": None,
    "ANTHROPIC_API_KEY": None,
    "GOOGLE_API_KEY": None,
    "GEMINI_API_KEY": None,
    "DATABASE_URL": None,
}


def _invoke(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args), env=CLEAN_ENV)


def _warnings(stderr: str) -> list[str]:
    return [line for line in stderr.splitlines() if line.startswith("[WARNING]")]


def _assert_one_deprecation_warning(stderr: str, subject: str) -> None:
    warnings = _warnings(stderr)
    assert len(warnings) == 1, stderr
    warning = warnings[0]
    assert warning.startswith(f"[WARNING] {subject} is deprecated and has no effect: no command reads the file")
    assert "removed in 0.3.0" in warning
    assert "docs/CONFIGURATION.md" in warning


def test_help_lists_neither_init_nor_config_option() -> None:
    result = _invoke("--help")

    assert result.exit_code == 0, result.output
    commands = result.output.split("Commands:", 1)[1].split()
    # The section is still there, with the other commands
    assert {"config", "query", "inspect", "validate"} <= set(commands)
    assert "init" not in commands
    assert "--config" not in result.output


def test_config_with_a_missing_file_warns_and_prints_no_config_file_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert not (tmp_path / "missing.toml").exists()
    result = _invoke("--config", "missing.toml", "config")

    assert result.exit_code == 0, result.output
    _assert_one_deprecation_warning(result.stderr, "--config")
    assert "Config file:" not in result.stdout
    assert "[CONFIG] Current Configuration" in result.stdout


def test_config_option_changes_nothing_but_the_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "nplsql.toml").write_text(NPLSQL_TOML)
    with_option = _invoke("--config", "nplsql.toml", "config")
    without_option = _invoke("config")

    assert with_option.exit_code == without_option.exit_code == 0
    assert with_option.stdout == without_option.stdout
    _assert_one_deprecation_warning(with_option.stderr, "--config")


@pytest.mark.parametrize("command", [["version"], ["providers", "list"], ["config"]])
def test_config_option_warns_whatever_the_command(command: list[str]) -> None:
    result = _invoke("--config", "missing.toml", *command)

    assert result.exit_code == 0, result.output
    _assert_one_deprecation_warning(result.stderr, "--config")


def test_init_writes_the_same_file_and_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = _invoke("init")
    written = (tmp_path / "nplsql.toml").read_text()

    assert result.exit_code == 0, result.output
    assert written == NPLSQL_TOML
    assert result.stdout == "[OK] Created configuration file: nplsql.toml\n"
    _assert_one_deprecation_warning(result.stderr, "nlp2sql init")


def test_init_over_an_existing_file_warns_and_leaves_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "nplsql.toml").write_text("# mine\n")
    result = _invoke("init")
    kept = (tmp_path / "nplsql.toml").read_text()

    # Exit code 0 and the message on stdout, as in 0.2.4
    assert result.exit_code == 0, result.output
    assert kept == "# mine\n"
    assert result.stdout == "[ERROR] Configuration file already exists.\n"
    _assert_one_deprecation_warning(result.stderr, "nlp2sql init")


def test_init_help_still_works() -> None:
    result = _invoke("init", "--help")

    assert result.exit_code == 0, result.output
    assert "Deprecated" in result.output


@pytest.mark.parametrize("command", [["config"], ["version"], ["--verbose", "config"]])
def test_a_command_without_config_option_prints_no_warning(command: list[str]) -> None:
    result = _invoke(*command)

    assert result.exit_code == 0, result.output
    assert result.stderr == ""
