"""What the documentation tells a reader to type has to exist.

Five things drifted before: install lines named extras that install nothing, commands
pointed at example files that were not in the repository, the configuration reference
listed environment variables that no code reads, the architecture document described
a port that nothing implemented or received, and the uvx command of the MCP server
failed on a Python older than the one the package requires.
"""

import json
import re
import tomllib
from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from nlp2sql.config.settings import Settings
from nlp2sql.utils.artifact_loader import load_examples_payload, load_semantic_context

ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = [
    ROOT / "README.md",
    ROOT / "CONTRIBUTING.md",
    ROOT / "SECURITY.md",
    ROOT / "mcp_server" / "README.md",
    ROOT / "examples" / "README.md",
    ROOT / "docker" / "README.md",
    *sorted((ROOT / "docs").glob("*.md")),
]
# MCP client configurations that a reader copies as they are
CONFIGURATIONS = [ROOT / "mcp_server" / "example_config.json"]
SOURCES = sorted((ROOT / "src" / "nlp2sql").rglob("*.py"))
SETTINGS = ROOT / "src" / "nlp2sql" / "config" / "settings.py"

EXTRAS_IN_TEXT = re.compile(r"nlp2sql\[([a-z0-9_,-]+)\]")
INSTALL_LINE = re.compile(r"^\s*(?:pip install|uv add|uv pip install)\b.*nlp2sql\[")
FILE_OPTION = re.compile(r"--(?:examples-file|semantic-context-file|questions)\s+(examples/\S+)")
VARIABLE = re.compile(r"`(NLP2SQL_[A-Z0-9_]+)`")
PORT_NAME = re.compile(r"\b[A-Z][A-Za-z]+Port\b")
PORT_CLASS = re.compile(r"^class ([A-Za-z]+Port)\b", re.MULTILINE)
UVX_FROM_NLP2SQL = re.compile(r"uvx.*--from|--from.*nlp2sql\[")
PYTHON_REQUEST = re.compile(r"""--python[=\s"',]+([^\s"'`,]+)""")


def lines_of(document: Path) -> list[tuple[int, str]]:
    return list(enumerate(document.read_text(encoding="utf-8").splitlines(), start=1))


def test_the_documents_exist() -> None:
    """Fails if a document moves, which would make the checks below pass on nothing."""
    assert ROOT / "docs" / "CONFIGURATION.md" in DOCUMENTS
    assert all(document.is_file() for document in DOCUMENTS)


def test_extras_named_in_the_docs_are_declared() -> None:
    with (ROOT / "pyproject.toml").open("rb") as file:
        declared = set(tomllib.load(file)["project"]["optional-dependencies"])

    named = {
        (document.name, extra)
        for document in DOCUMENTS
        for match in EXTRAS_IN_TEXT.finditer(document.read_text(encoding="utf-8"))
        for extra in match.group(1).split(",")
    }

    assert named, "no document names an extra: the pattern stopped matching"
    assert not {(name, extra) for name, extra in named if extra not in declared}


def test_install_lines_with_extras_are_quoted() -> None:
    """zsh, the default shell on macOS, reads unquoted brackets as a file pattern and fails."""
    unquoted = [
        f"{document.name}:{number}: {line.strip()}"
        for document in DOCUMENTS
        for number, line in lines_of(document)
        if INSTALL_LINE.match(line) and not re.search(r"""['"][^'"]*nlp2sql\[[^\]]+\][^'"]*['"]""", line)
    ]

    assert not unquoted


def test_example_files_named_in_commands_exist() -> None:
    named = {
        (document.name, path)
        for document in DOCUMENTS
        for path in FILE_OPTION.findall(document.read_text(encoding="utf-8"))
    }

    assert named, "no command names a file under examples/: the pattern stopped matching"
    assert not {(name, path) for name, path in named if not (ROOT / path).is_file()}


def test_the_example_files_load() -> None:
    examples = load_examples_payload(file_path=str(ROOT / "examples" / "ecommerce_examples.json"))
    context = load_semantic_context(file_path=str(ROOT / "examples" / "ecommerce_semantic_context.json"))
    questions = (ROOT / "examples" / "benchmark_questions.txt").read_text(encoding="utf-8").split("\n")

    assert examples
    assert all(example["sql"].startswith("SELECT ") for example in examples)
    assert context is not None
    assert context.canonical_tables == ["daily_channel_metrics"]
    assert [question for question in questions if question.strip()]


def variables_in_the_configuration_reference() -> list[str]:
    return sorted(set(VARIABLE.findall((ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8"))))


def test_the_configuration_reference_names_variables() -> None:
    assert "NLP2SQL_MAX_SCHEMA_TOKENS" in variables_in_the_configuration_reference()


@pytest.mark.parametrize("variable", variables_in_the_configuration_reference())
def test_documented_variables_are_read_by_the_code(variable: str) -> None:
    """A variable is read if code names it outside Settings, or reads its Settings field."""
    code = "\n".join(source.read_text(encoding="utf-8") for source in SOURCES if source != SETTINGS)
    # From the model, not from the text of settings.py: a Field(...) can span several lines
    fields = {info.validation_alias: field for field, info in Settings.model_fields.items()}

    read_directly = variable in code
    read_through_settings = variable in fields and re.search(rf"\bsettings\.{fields[variable]}\b", code) is not None

    assert read_directly or read_through_settings, (
        f"{variable} is documented in docs/CONFIGURATION.md, but setting it changes nothing: no code reads it"
    )


PORTS = ROOT / "src" / "nlp2sql" / "ports"


def ports_the_package_defines() -> list[str]:
    names: set[str] = set()
    for module in sorted(PORTS.glob("*.py")):
        names.update(PORT_CLASS.findall(module.read_text(encoding="utf-8")))
    return sorted(names)


def test_the_package_defines_ports() -> None:
    assert "SchemaRepositoryPort" in ports_the_package_defines()


def test_ports_named_in_the_docs_exist() -> None:
    defined = set(ports_the_package_defines())
    unknown = [
        f"{document.relative_to(ROOT)}:{number}: {name}"
        for document in DOCUMENTS
        for number, line in lines_of(document)
        for name in PORT_NAME.findall(line)
        if name not in defined
    ]

    assert unknown == [], "the documents name ports that nlp2sql.ports does not define"


@pytest.mark.parametrize("port", ports_the_package_defines())
def test_every_port_has_a_user(port: str) -> None:
    """A port that no module implements or receives is a promise the package does not keep.

    The root __init__.py does not count: exporting a port is not using it.
    """
    package = ROOT / "src" / "nlp2sql"
    users = [
        source
        for source in SOURCES
        if PORTS not in source.parents
        and source != package / "__init__.py"
        and re.search(rf"\b{port}\b", source.read_text(encoding="utf-8"))
    ]

    assert users, f"{port} is defined in nlp2sql.ports, but no adapter implements it and no service receives it"


def allows(floor: str, request: str) -> bool:
    """True if the request is a version, such as "3.14", that the floor allows."""
    try:
        return Version(request) in SpecifierSet(floor)
    except InvalidVersion:
        return False


def asks_for_a_supported_python(command: str, floor: str) -> bool:
    """True if the command passes --python, and every request is the floor or a version it allows."""
    requests = PYTHON_REQUEST.findall(command)
    return bool(requests) and all(request == floor or allows(floor, request) for request in requests)


@pytest.mark.parametrize(
    ("command", "supported"),
    [
        ('uvx --python ">=3.11" --from "nlp2sql[mcp]" nlp2sql-mcp', True),
        ('"args": ["--python", ">=3.11", "--from", "nlp2sql[mcp]", "nlp2sql-mcp"]', True),
        ('"args": ["--python", "3.14", "--from", "nlp2sql[mcp]", "nlp2sql-mcp"]', True),
        ("uvx --python 3.14 --from 'nlp2sql[mcp]' nlp2sql-mcp", True),
        ('uvx --from "nlp2sql[mcp]" nlp2sql-mcp', False),
        ('"args": ["--from", "nlp2sql[mcp]", "nlp2sql-mcp"]', False),
        ("uvx --python 3.10 --from 'nlp2sql[mcp]' nlp2sql-mcp", False),
        ('uvx --python ">=3.10" --from "nlp2sql[mcp]" nlp2sql-mcp', False),
    ],
)
def test_a_python_request_counts_if_the_floor_allows_it(command: str, supported: bool) -> None:
    assert asks_for_a_supported_python(command, ">=3.11") is supported


def uvx_commands_in_the_documents() -> list[tuple[str, str]]:
    return [
        (f"{document.relative_to(ROOT)}:{number}", line.strip())
        for document in DOCUMENTS
        for number, line in lines_of(document)
        if UVX_FROM_NLP2SQL.search(line)
    ]


def uvx_commands_in_the_configurations() -> list[tuple[str, str]]:
    """Each server that a configuration starts with uvx, with its arguments joined into one command."""
    return [
        (f"{configuration.relative_to(ROOT)}:{name}", " ".join(["uvx", *server["args"]]))
        for configuration in CONFIGURATIONS
        for name, server in json.loads(configuration.read_text(encoding="utf-8"))["mcpServers"].items()
        if server["command"] == "uvx"
    ]


def test_uvx_commands_ask_for_a_supported_python() -> None:
    """uvx resolves the package for uv's default Python and fails if it is older than requires-python.

    A command passes if it asks for the floor in pyproject.toml, such as --python ">=3.11", or for
    a version that the floor allows, such as --python 3.14. Raising the floor there fails here
    until the documents and the example configuration follow.
    """
    with (ROOT / "pyproject.toml").open("rb") as file:
        floor = tomllib.load(file)["project"]["requires-python"]

    documented = uvx_commands_in_the_documents()
    configured = uvx_commands_in_the_configurations()

    assert documented, "no document shows a uvx command for nlp2sql: the pattern stopped matching"
    assert configured, "no example configuration starts the server with uvx: none of them is checked"
    unsupported = [
        where for where, command in documented + configured if not asks_for_a_supported_python(command, floor)
    ]
    assert unsupported == [], f'these uvx commands pass neither --python "{floor}" nor a version it allows'
