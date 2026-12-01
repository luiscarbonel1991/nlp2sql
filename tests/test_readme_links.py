"""README.md is also the project page on PyPI, which does not resolve relative links.

A link such as ``docs/API.md`` opens on GitHub and leads nowhere on PyPI, so every
link and image in the README has to be an absolute URL or an anchor of the page.
"""

import re
from pathlib import Path

import pytest

README = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")

MARKDOWN_TARGET = re.compile(r"\]\(([^)\s]+)")
HTML_TARGET = re.compile(r'(?:href|src|srcset)="([^"]+)"')


def link_targets() -> list[str]:
    return sorted(set(MARKDOWN_TARGET.findall(README) + HTML_TARGET.findall(README)))


def test_the_readme_has_links_to_check() -> None:
    """Fails if the patterns stop matching, which would make the next test pass on nothing."""
    targets = link_targets()

    assert any("/blob/main/docs/" in target for target in targets)
    assert any(target.endswith(".svg") for target in targets)


@pytest.mark.parametrize("target", link_targets())
def test_readme_links_work_outside_github(target: str) -> None:
    assert target.startswith(("https://", "#")), (
        f"{target!r} is relative: it does not open on PyPI. "
        "Use https://github.com/luiscarbonel1991/nlp2sql/blob/main/..."
    )
