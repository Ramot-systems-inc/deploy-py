"""
Name: test_release.py
Purpose: Unit tests for sb90_deploy.release (the publish command): version math and manifest rewrites,
    plus one end-to-end dry run against a throwaway git repo.
Created: 2026-09-26
Author: Michael K. Steinberg
"""

import json
import subprocess
from pathlib import Path

import pytest

from sb90_deploy import cli, release
from sb90_deploy.release import PY_VERSION, TOML_VERSION, Manifest, Version


def v(text: str) -> Version:
    parsed = Version.parse(text)
    assert parsed is not None
    return parsed


def test_parse_accepts_both_rc_spellings() -> None:
    assert v("v1.2.3-rc.4") == Version(1, 2, 3, 4)
    assert v("1.2.3-rc4") == Version(1, 2, 3, 4)
    assert Version.parse("v1.2") is None


def test_latest_sorts_rc_below_its_release() -> None:
    assert str(release.latest(["v1.0.0-rc.12", "v1.0.0", "v0.9.9", "junk"])) == "1.0.0"


def test_latest_without_tags_is_zero() -> None:
    assert release.latest([]) == Version(0, 0, 0)


@pytest.mark.parametrize(
    ("current", "bump", "rc", "expected"),
    [
        ("1.4.2", "patch", False, "1.4.3"),
        ("1.4.2", "minor", False, "1.5.0"),
        ("1.4.2", "major", False, "2.0.0"),
        ("1.4.2", "patch", True, "1.4.3-rc.1"),
        ("1.4.3-rc.1", "patch", True, "1.4.3-rc.2"),
        # Finishing an rc releases that version, not the next patch.
        ("1.4.3-rc.2", "patch", False, "1.4.3"),
        ("1.4.3-rc.2", "minor", False, "1.5.0"),
    ],
)
def test_next_version(current: str, bump: str, rc: bool, expected: str) -> None:
    assert str(release.next_version(v(current), bump, rc)) == expected


LOCK = {
    "name": "app",
    "version": "1.0.0",
    "packages": {"": {"version": "1.0.0"}, "node_modules/x": {"version": "9.9.9"}},
}


def test_update_manifests(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        '{\n    "version": "1.0.0"\n}\n', encoding="utf-8"
    )
    (tmp_path / "package-lock.json").write_text(
        json.dumps(LOCK, indent=4), encoding="utf-8"
    )
    (tmp_path / "cli.py").write_text("__version__ = '1.0.0'\n", encoding="utf-8")

    updated = release.update_manifests(
        tmp_path,
        [
            Manifest("package.json"),
            Manifest("package-lock.json", count=2),
            Manifest("cli.py", PY_VERSION),
            Manifest("missing.json"),
        ],
        "1.1.0",
    )

    assert updated == ["package.json", "package-lock.json", "cli.py"]
    # Formatting is kept: only the value changes.
    assert (tmp_path / "package.json").read_text(
        encoding="utf-8"
    ) == '{\n    "version": "1.1.0"\n}\n'
    lock = json.loads((tmp_path / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["version"] == lock["packages"][""]["version"] == "1.1.0"
    assert lock["packages"]["node_modules/x"]["version"] == "9.9.9"
    assert (tmp_path / "cli.py").read_text(
        encoding="utf-8"
    ) == '__version__ = "1.1.0"\n'


PYPROJECT = """[build-system]
requires = ["hatchling >= 1.26"]

[project]
name = "lib"
version = "1.0.0"
dependencies = [
    "foo>=2",
]

[tool.poetry.dependencies]
bar = { version = "3.0" }

[tool.other]
version = "9.9.9"
"""


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_update_manifests_keeps_line_endings(tmp_path: Path, eol: str) -> None:
    original = eol.join(["{", '    "version": "1.0.0"', "}", ""])
    (tmp_path / "package.json").write_bytes(original.encode())

    release.update_manifests(tmp_path, [Manifest("package.json")], "1.1.0")

    assert (tmp_path / "package.json").read_bytes() == original.replace(
        "1.0.0", "1.1.0"
    ).encode()


def test_update_manifests_toml_rewrites_only_the_project_version(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")

    updated = release.update_manifests(
        tmp_path, [Manifest("pyproject.toml", TOML_VERSION)], "1.1.0"
    )

    assert updated == ["pyproject.toml"]
    assert (tmp_path / "pyproject.toml").read_text(
        encoding="utf-8"
    ) == PYPROJECT.replace('version = "1.0.0"', 'version = "1.1.0"')


def test_manifest_from_spec_toml_format() -> None:
    manifest = Manifest.from_spec({"path": "pyproject.toml", "format": "toml"})
    assert manifest == Manifest("pyproject.toml", TOML_VERSION)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


APP = {
    "name": "app",
    "env_prefix": "APP",
    "release_repo": "x/app",
    "release": {"manifests": ["package.json", {"path": "v.py", "format": "python"}]},
}


def _repo(
    tmp_path: Path, branch: str = "master", app: dict | None = None
) -> tuple[Path, Path]:
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(tmp_path, "init", "-q", "-b", branch, str(repo))
    for key, value in (
        ("user.name", "t"),
        ("user.email", "t@t"),
        ("commit.gpgsign", "false"),
    ):
        _git(repo, "config", key, value)
    _git(repo, "remote", "add", "origin", str(origin))
    (repo / "deploy").mkdir()
    (repo / "deploy" / "app.json").write_text(json.dumps(app or APP), encoding="utf-8")
    (repo / "package.json").write_text('{"version": "0.0.0"}\n', encoding="utf-8")
    (repo / "v.py").write_text('__version__ = "0.0.0"\n', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "tag", "-a", "v1.4.2", "-m", "v1.4.2")
    _git(repo, "push", "-q", "origin", branch, "v1.4.2")
    return origin, repo


def test_publish_dry_run_commits_bump_and_drops_tag(tmp_path: Path) -> None:
    origin, repo = _repo(tmp_path)

    code = cli.main(
        ["publish", "--repo", str(repo), "--bump", "patch", "--no-rc", "-y", "--dry"]
    )

    assert code == 0
    assert (repo / "package.json").read_text(
        encoding="utf-8"
    ) == '{"version": "1.4.3"}\n'
    assert (repo / "v.py").read_text(encoding="utf-8") == '__version__ = "1.4.3"\n'
    assert _git(repo, "log", "-1", "--format=%s") == "chore: bump version to 1.4.3"
    assert _git(repo, "tag", "-l", "v1.4.3") == ""
    assert _git(origin, "tag", "-l") == "v1.4.2"


def test_publish_tags_a_version_a_merged_pr_already_bumped(tmp_path: Path) -> None:
    origin, repo = _repo(tmp_path)
    (repo / "package.json").write_text('{"version": "1.4.3"}\n', encoding="utf-8")
    (repo / "v.py").write_text('__version__ = "1.4.3"\n', encoding="utf-8")
    _git(repo, "commit", "-qam", "bumped in a PR")
    head = _git(repo, "rev-parse", "HEAD")

    code = cli.main(
        ["publish", "--repo", str(repo), "--bump", "patch", "--no-rc", "-y"]
    )

    assert code == 0
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(origin, "rev-parse", "v1.4.3^{commit}") == head


def test_publish_refuses_other_branches(tmp_path: Path) -> None:
    _, repo = _repo(tmp_path, branch="feature")
    with pytest.raises(SystemExit, match="Must be on master"):
        cli.main(["publish", "--repo", str(repo), "-y"])


def _answer(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """Feeds the non-terminal prompt fallback; records each question asked."""
    asked: list[str] = []
    replies = iter(answers)

    def fake_input(question: str = "") -> str:
        asked.append(question)
        return next(replies)

    monkeypatch.setattr("builtins.input", fake_input)
    return asked


def test_publish_prompts_offer_each_bump_and_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo = _repo(tmp_path)
    asked = _answer(monkeypatch, "minor", "n", "y")

    assert cli.main(["publish", "--repo", str(repo), "--dry"]) == 0

    assert "(patch/minor/major) [patch]" in asked[0]
    assert "Release candidate?" in asked[1]
    assert "Publish v1.5.0 (v1.4.2 -> v1.5.0)?" in asked[2]
    assert _git(repo, "log", "-1", "--format=%s") == "chore: bump version to 1.5.0"


def test_publish_declined_confirmation_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repo = _repo(tmp_path)
    _answer(monkeypatch, "", "", "n")  # defaults: patch, no rc; then decline

    with pytest.raises(SystemExit, match="Aborted"):
        cli.main(["publish", "--repo", str(repo), "--dry"])

    assert _git(repo, "log", "-1", "--format=%s") == "init"


def test_publish_uses_the_configured_commit_message(tmp_path: Path) -> None:
    app = {
        **APP,
        "release": {
            "manifests": [{"path": "v.py", "format": "python"}],
            "commit_message": "Vibe-Bumped version to {version}",
        },
    }
    _, repo = _repo(tmp_path, app=app)

    code = cli.main(
        ["publish", "--repo", str(repo), "--bump", "minor", "--no-rc", "-y", "--dry"]
    )

    assert code == 0
    assert _git(repo, "log", "-1", "--format=%s") == "Vibe-Bumped version to 1.5.0"
