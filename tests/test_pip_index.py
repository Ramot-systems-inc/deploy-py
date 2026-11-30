"""The org pip index lives on Ramot-systems-inc's GitHub Pages.

The old System-B90 index is gone (404). A bundle crafted with an sb90-deploy
that still points there can't vendor its wheels, and an online bundle's
bootstrap can't install sb90-deploy on the host.
"""

from __future__ import annotations

import re
from importlib import resources

from conftest import APP

from sb90_deploy import bundle, hive
from sb90_deploy.spec import AppSpec

INDEX = "https://ramot-systems-inc.github.io/.github/pypi/"


def _bootstrap_index() -> str:
    text = resources.files("sb90_deploy").joinpath("templates/bootstrap.py").read_text()
    match = re.search(r'^INDEX = "([^"]+)"$', text, re.MULTILINE)
    assert match, "bootstrap.py no longer defines INDEX"
    return match.group(1)


def test_every_default_index_is_the_org_index():
    assert bundle.DEFAULT_PIP_INDEX == INDEX
    assert hive.INDEX == INDEX
    assert AppSpec(APP).pip_index == INDEX
    assert _bootstrap_index() == INDEX


def test_app_json_can_still_override_the_index():
    assert AppSpec({**APP, "pip_index": "https://pip.test/simple/"}).pip_index == (
        "https://pip.test/simple/"
    )


def test_no_source_points_at_the_old_index():
    package = resources.files("sb90_deploy")
    stale = [
        str(path)
        for path in _walk(package)
        if path.name.endswith((".py", ".sh", ".json", ".txt"))
        and "system-b90.github.io" in path.read_text(encoding="utf-8").lower()
    ]
    assert stale == []


def _walk(node):
    for child in node.iterdir():
        if child.is_dir():
            yield from _walk(child)
        else:
            yield child
