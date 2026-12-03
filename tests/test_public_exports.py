"""The names the package exports.

docs/API.md says the ports in nlp2sql.ports are public. Seven of them could not be imported
from there, and three others could not be imported from nlp2sql.
"""

import importlib
import pkgutil
from types import ModuleType

import pytest

import nlp2sql
import nlp2sql.ports


def ports_the_package_defines() -> list[str]:
    """Every class named *Port that a module of nlp2sql.ports defines."""
    names: set[str] = set()
    for module_info in pkgutil.iter_modules(nlp2sql.ports.__path__):
        module = importlib.import_module(f"nlp2sql.ports.{module_info.name}")
        names.update(
            name
            for name, value in vars(module).items()
            if name.endswith("Port") and isinstance(value, type) and value.__module__ == module.__name__
        )
    return sorted(names)


def test_the_package_defines_ports() -> None:
    assert "SchemaRepositoryPort" in ports_the_package_defines()


@pytest.mark.parametrize("package", [nlp2sql, nlp2sql.ports], ids=["nlp2sql", "nlp2sql.ports"])
def test_every_exported_name_resolves_and_is_listed_once(package: ModuleType) -> None:
    exported = package.__all__

    assert [name for name in exported if not hasattr(package, name)] == []
    assert sorted(exported) == sorted(set(exported))


@pytest.mark.parametrize("port", ports_the_package_defines())
def test_every_port_imports_from_both_packages(port: str) -> None:
    assert port in nlp2sql.ports.__all__, f"from nlp2sql.ports import {port} is not part of that package's exports"
    assert port in nlp2sql.__all__, f"from nlp2sql import {port} is not part of the package's exports"
    assert getattr(nlp2sql.ports, port) is getattr(nlp2sql, port)
