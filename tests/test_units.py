from __future__ import annotations

import json
import subprocess
import sys
import tarfile

import pytest
from conftest import APP, COMPOSE

from sb90_deploy import envfile
from sb90_deploy.spec import compose_images, image_archive_name


def test_envfile_round_trip_quotes_only_when_needed(tmp_path):
    path = str(tmp_path / ".env")
    envfile.write(
        path,
        {"A": "plain", "B": "has space", "C": "d$ollar", "D": "it's", "E": "x==/+"},
    )
    text = (tmp_path / ".env").read_text()
    assert "A=plain\n" in text and "B='has space'" in text and "C='d$ollar'" in text
    assert "E=x==/+" in text
    assert envfile.read(path) == {
        "A": "plain",
        "B": "has space",
        "C": "d$ollar",
        "D": "it's",
        "E": "x==/+",
    }


def test_set_value_edits_in_place_and_keeps_comments(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# keep\nA=1\nB='two'\n")
    envfile.set_value(str(path), "A", "9")
    envfile.set_value(str(path), "NEW", "x")
    assert path.read_text() == "# keep\nA=9\nB='two'\nNEW=x\n"


def test_compose_images_resolves_own_tag_and_defaults():
    text = COMPOSE + "  db:\n    image: postgres:${PG:-15-alpine}\n"
    assert compose_images(text, "DEMO_VERSION", "v9") == [
        ("ghcr.io/ramot-systems-inc/demo/ui:v9", True),
        ("nginx:1.27-alpine", False),
        ("postgres:15-alpine", False),
    ]


def test_archive_names():
    assert (
        image_archive_name("ghcr.io/ramot-systems-inc/bluz/ui:v1", True, "bluz")
        == "bluz-ui.tar"
    )
    assert image_archive_name(
        "mongodb/mongodb-community-server:8.0", False, "bluz"
    ) == ("mongodb-community-server.tar")


def test_bundle_crafts_both_flavours_with_bootstrap_and_shims(tmp_path):
    from sb90_deploy.bundle import craft

    repo = tmp_path / "repo"
    (repo / "deploy").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "deploy" / "docker-compose.release.yml").write_text(COMPOSE)
    (repo / "deploy" / "docker-compose.hive-local.yml").write_text("services: {}\n")
    (repo / "scripts" / "setup.py").write_text("# wizard\n")
    app = dict(
        APP,
        bundle={
            "dir": "demo",
            "files": {
                "docker-compose.yml": "deploy/docker-compose.release.yml",
                "docker-compose.hive-local.yml": "deploy/docker-compose.hive-local.yml",
                "setup.py": "scripts/setup.py",
            },
        },
    )
    (repo / "deploy" / "app.json").write_text(json.dumps(app))

    online, offline = craft(
        str(repo / "deploy" / "app.json"),
        "v1.2.3",
        str(tmp_path / "out"),
        repo=str(repo),
        images="skip",
        wheels=False,
    )

    assert online.name == "demo-online-v1.2.3.tar.gz"
    assert offline.name == "demo-offline-v1.2.3.tar.gz"
    with tarfile.open(online) as tar:
        names = set(tar.getnames())
    for expected in (
        "app.json",
        "VERSION",
        "bootstrap.py",
        "requirements.txt",
        "setup.py",
        "install.sh",
        "install.ps1",
        "update.sh",
        "update.ps1",
        "link-hive.sh",
        "docker-compose.yml",
        "docker-compose.hive-local.yml",
    ):
        assert "demo/" + expected in names, expected
    with tarfile.open(online) as tar:
        assert tar.getmember("demo/install.sh").mode & 0o111
        assert tar.extractfile("demo/VERSION").read() == b"v1.2.3\n"


def test_bundle_guard_rejects_dev_compose(tmp_path):
    from sb90_deploy.bundle import craft
    from sb90_deploy.console import Failure

    repo = tmp_path / "repo"
    (repo / "deploy").mkdir(parents=True)
    (repo / "deploy" / "dc.yml").write_text("services:\n  ui:\n    env_file: ../.env\n")
    (repo / "setup.py").write_text("")
    app = dict(
        APP,
        bundle={
            "files": {"docker-compose.yml": "deploy/dc.yml", "setup.py": "setup.py"}
        },
    )
    (repo / "deploy" / "app.json").write_text(json.dumps(app))
    try:
        craft(
            str(repo / "deploy" / "app.json"),
            "v1",
            str(tmp_path / "o"),
            repo=str(repo),
            images="skip",
            wheels=False,
        )
    except Failure as failure:
        assert "dev compose file" in failure.message
    else:
        raise AssertionError("expected the guard to fail")


def test_bootstrap_rejects_missing_command():
    from pathlib import Path

    import sb90_deploy

    bootstrap = Path(sb90_deploy.__file__).parent / "templates" / "bootstrap.py"
    result = subprocess.run(
        [sys.executable, str(bootstrap)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 1 and "usage" in result.stderr


def _bootstrap_in(root, app=None):
    """Import a copy of bootstrap.py from `root`, as it runs in a bundle."""
    import importlib.util
    import shutil
    from pathlib import Path

    import sb90_deploy

    template = Path(sb90_deploy.__file__).parent / "templates" / "bootstrap.py"
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy(template, root / "bootstrap.py")
    if app is not None:
        (root / "app.json").write_text(app if isinstance(app, str) else json.dumps(app))
    spec = importlib.util.spec_from_file_location(
        "bootstrap_copy", root / "bootstrap.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bootstrap_floor_follows_bundle_pythons(tmp_path):
    app = dict(APP, bundle={"pythons": ["3.13", "3.11", "3.12"]})
    assert _bootstrap_in(tmp_path / "b", app).VENV_FLOOR == (3, 11)


def test_bootstrap_floor_defaults_without_pythons(tmp_path):
    from sb90_deploy.bundle import DEFAULT_PYTHONS

    default = min(tuple(map(int, v.split("."))) for v in DEFAULT_PYTHONS)
    assert _bootstrap_in(tmp_path / "none").VENV_FLOOR == default
    assert _bootstrap_in(tmp_path / "unset", APP).VENV_FLOOR == default


def test_bootstrap_reports_a_broken_pythons_list(tmp_path):
    # A present but unusable value is a bundle bug: falling back to the old
    # floor silently is the failure the floor exists to prevent.
    cases = {
        "json": "{not json",
        "empty": dict(APP, bundle={"pythons": []}),
        "major-only": dict(APP, bundle={"pythons": ["3"]}),
        "free-threaded": dict(APP, bundle={"pythons": ["3.13t"]}),
        "not-a-list": dict(APP, bundle={"pythons": "3.12"}),
    }
    for name, app in cases.items():
        module = _bootstrap_in(tmp_path / name, app)
        assert module.BUNDLE_PYTHONS_ERROR, name
        with pytest.raises(SystemExit):
            module.main(["install"])


def test_bootstrap_offline_bundle_needs_an_exact_python(tmp_path):
    app = dict(APP, bundle={"pythons": ["3.12", "3.11"]})
    online = _bootstrap_in(tmp_path / "online", app)
    assert online.exact_pythons() is None
    assert online.usable((3, 13)) and not online.usable((3, 10))

    (tmp_path / "offline" / "wheels").mkdir(parents=True)
    offline = _bootstrap_in(tmp_path / "offline", app)
    assert offline.exact_pythons() == [(3, 11), (3, 12)]
    # Above the floor but no cp313 wheels in the bundle.
    assert not offline.usable((3, 13))
    assert offline.usable((3, 11)) and offline.usable((3, 12))
    assert offline.needed_text() == "3.11 or 3.12"


def test_wizard_keeps_secrets_and_foreign_keys(tmp_path, monkeypatch):
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    monkeypatch.setenv("SB90_WIZARD_DEFAULTS", "1")
    env = tmp_path / ".env"
    env.write_text(
        "NEXTAUTH_SECRET=old\nNEXTAUTH_URL=https://d.test\nDEMO_VERSION=v1\nHIVE_NETWORK_NAME=n\n"
    )
    w = Wizard(AppSpec(APP), env_path=str(env))
    assert w.domain() == "d.test"
    w.ports()
    w.generated("NEXTAUTH_SECRET")
    w.generated("NEW_SECRET")
    w.write()
    values = envfile.read(str(env))
    assert values["NEXTAUTH_SECRET"] == "old" and len(values["NEW_SECRET"]) == 64
    assert values["DEMO_VERSION"] == "v1" and values["HIVE_NETWORK_NAME"] == "n"
    assert (
        values["DEMO_HTTP_PORT"] == "80" and values["NEXTAUTH_URL"] == "https://d.test"
    )


def test_wizard_derives_the_vault_handoff_hive_issuer(tmp_path, monkeypatch):
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    monkeypatch.setenv("SB90_WIZARD_DEFAULTS", "1")
    env = tmp_path / ".env"

    def run(hive_url):
        w = Wizard(AppSpec(APP), env_path=str(env))
        url = w.ask("NEXT_PUBLIC_HIVE_URL", "Hive URL", hive_url)
        derived = w.hive_attestation(url)
        w.write()
        return derived, envfile.read(str(env)).get("VAULT_HANDOFF_HIVE_URL")

    # Initial setup: from the Hive URL the operator gave, nothing asked.
    assert run("https://chive.bis.net/") == ("https://chive.bis.net/api/core/sso",) * 2

    # A changed Hive URL carries the derived value along.
    previous = "https://chive.bis.net/api/core/sso"
    env.write_text(
        f"NEXT_PUBLIC_HIVE_URL=https://chive.bis.net\nVAULT_HANDOFF_HIVE_URL={previous}\n"
    )
    w = Wizard(AppSpec(APP), env_path=str(env))
    assert w.hive_attestation("https://hive.test") == "https://hive.test/api/core/sso"

    # A value set by hand (e.g. Hive's internal address) is kept.
    custom = "http://hive-nginx/api/core/sso"
    env.write_text(
        f"NEXT_PUBLIC_HIVE_URL=https://chive.bis.net\nVAULT_HANDOFF_HIVE_URL={custom}\n"
    )
    assert run("https://hive.test") == (custom, custom)

    # No Hive URL, nothing to derive.
    env.write_text("")
    assert Wizard(AppSpec(APP), env_path=str(env)).hive_attestation(" ") == ""


def test_tls_issues_and_then_reuses(tmp_path):
    from sb90_deploy import tls

    tls.ensure_certificate(tmp_path, "demo.test", alt_names=["127.0.0.4"])
    first = (tmp_path / "cert.pem").read_bytes()
    assert tls.covers(tmp_path / "cert.pem", "demo.test")
    tls.ensure_certificate(tmp_path, "demo.test")
    assert (tmp_path / "cert.pem").read_bytes() == first
    tls.ensure_certificate(tmp_path, "other.test")
    assert tls.covers(tmp_path / "cert.pem", "other.test")


def test_wizard_required_domain_fails_cleanly_without_default(tmp_path, monkeypatch):
    import pytest

    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    monkeypatch.setenv("SB90_WIZARD_DEFAULTS", "1")
    w = Wizard(AppSpec(APP), env_path=str(tmp_path / ".env"))
    with pytest.raises(SystemExit, match="required"):
        w.domain()


def test_wizard_own_host_binds_all_interfaces(tmp_path, monkeypatch):
    """Answering "no other web server" must publish on 0.0.0.0:80/443, even
    with a loopback default_bind or a stale loopback bind in .env."""
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    env = tmp_path / ".env"
    env.write_text(
        "DEMO_BIND_IP=127.0.0.4\nDEMO_HTTP_PORT=8080\nDEMO_HTTPS_PORT=8443\n"
    )
    w = Wizard(AppSpec(APP), env_path=str(env))
    monkeypatch.setattr(w, "confirm", lambda *a, **k: False)
    w.ports(default_bind="127.0.0.4")
    w.write()
    values = envfile.read(str(env))
    assert values["DEMO_BIND_IP"] == "0.0.0.0"
    assert values["DEMO_HTTP_PORT"] == "80" and values["DEMO_HTTPS_PORT"] == "443"


def test_wizard_defaults_keep_loopback_bind(tmp_path, monkeypatch):
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    monkeypatch.setenv("SB90_WIZARD_DEFAULTS", "1")
    env = tmp_path / ".env"
    env.write_text("DEMO_BIND_IP=127.0.0.3\n")
    w = Wizard(AppSpec(APP), env_path=str(env))
    w.ports()
    w.write()
    assert envfile.read(str(env))["DEMO_BIND_IP"] == "127.0.0.3"


def test_wizard_missing_only_asks_just_the_new_keys(tmp_path, monkeypatch):
    from sb90_deploy import prompts
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    asked = []
    monkeypatch.setattr(
        prompts, "text", lambda message, default="": asked.append(message) or "typed"
    )
    monkeypatch.setattr(
        prompts, "confirm", lambda message, default=False: asked.append(message) or True
    )
    monkeypatch.setattr(
        prompts, "secret", lambda message: asked.append(message) or "typed"
    )
    monkeypatch.setenv("SB90_WIZARD_MISSING_ONLY", "1")
    monkeypatch.delenv("SB90_WIZARD_DEFAULTS", raising=False)
    env = tmp_path / ".env"
    env.write_text("OLD=kept\nGATE=\nOPTIONAL=\nTOKEN=s3cret\n")
    w = Wizard(AppSpec(APP), env_path=str(env))

    assert w.ask("OLD", "old?") == "kept"
    # A deliberately blank answer is not swapped for the default.
    assert w.ask("OPTIONAL", "optional?", default="fallback") == ""
    assert w.ask_secret("TOKEN", "token?") == "s3cret"
    assert w.confirm("gate?", default=False, key="GATE") is False
    assert w.confirm("unkeyed?", default=False) is False
    assert w.ask(None, "unkeyed text?", "dflt") == "dflt"
    assert asked == []

    assert w.confirm("new gate?", key="NEW_GATE") is True
    assert w.ask("NEW", "new?") == "typed"
    assert asked == ["new gate?", "new?"]


def test_wizard_missing_only_still_asks_a_required_blank(tmp_path, monkeypatch):
    from sb90_deploy import prompts
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    monkeypatch.setattr(prompts, "text", lambda message, default="": "given")
    monkeypatch.setenv("SB90_WIZARD_MISSING_ONLY", "1")
    monkeypatch.delenv("SB90_WIZARD_DEFAULTS", raising=False)
    env = tmp_path / ".env"
    env.write_text("HOST=\n")
    w = Wizard(AppSpec(APP), env_path=str(env))
    assert w.ask("HOST", "host?", required=True) == "given"


def test_wizard_domain_example_is_the_apps_bis_net_host(tmp_path):
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    w = Wizard(AppSpec(APP), env_path=str(tmp_path / ".env"))
    seen = []
    w.ask = lambda key, message, default="", **kw: seen.append(message) or "x.test"
    w.domain()
    assert seen == [f"Domain name for {w.display_name} (e.g. {APP['name']}.bis.net)"]


def test_scrypt_hash_format_and_round_trip():
    import base64
    import hashlib

    from sb90_deploy.wizard import scrypt_hash

    stored = scrypt_hash("s3cret")
    assert "$" not in stored
    tag, n, r, p, salt, key = stored.split(":")
    assert (tag, n, r, p) == ("scrypt", "16384", "8", "1")

    def unb64(text):
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))

    again = hashlib.scrypt(b"s3cret", salt=unb64(salt), n=16384, r=8, p=1, dklen=64)
    assert again == unb64(key)
    assert scrypt_hash("s3cret") != stored  # fresh salt each time


def test_break_glass_generates_once_and_keeps_on_rerun(tmp_path, monkeypatch, capsys):
    from sb90_deploy import prompts
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    monkeypatch.delenv("SB90_WIZARD_DEFAULTS", raising=False)
    monkeypatch.delenv("SB90_WIZARD_MISSING_ONLY", raising=False)
    monkeypatch.setattr(prompts, "text", lambda message, default="": default)
    monkeypatch.setattr(prompts, "secret", lambda message: "")
    answers = iter([False, True])
    monkeypatch.setattr(
        prompts, "confirm", lambda message, default=False: next(answers)
    )
    env = tmp_path / ".env"

    w = Wizard(AppSpec(APP), env_path=str(env))
    secret = w.break_glass()
    w.write()
    first = envfile.read(str(env))
    assert first["BREAK_GLASS_USERNAME"] == "breakglass"
    assert first["BREAK_GLASS_PASSWORD_HASH"].startswith("scrypt:")
    assert secret and secret not in env.read_text()
    assert secret in capsys.readouterr().out

    # Re-run, "Rotate?" → no: the hash survives and nothing is printed.
    w = Wizard(AppSpec(APP), env_path=str(env))
    assert w.break_glass() is None
    w.write()
    assert (
        envfile.read(str(env))["BREAK_GLASS_PASSWORD_HASH"]
        == first["BREAK_GLASS_PASSWORD_HASH"]
    )

    # Re-run, "Rotate?" → yes: a new password and hash.
    w = Wizard(AppSpec(APP), env_path=str(env))
    rotated = w.break_glass()
    w.write()
    assert rotated and rotated != secret
    assert (
        envfile.read(str(env))["BREAK_GLASS_PASSWORD_HASH"]
        != first["BREAK_GLASS_PASSWORD_HASH"]
    )


def test_break_glass_missing_only_adds_it_once_on_upgrade(
    tmp_path, monkeypatch, capsys
):
    from sb90_deploy import prompts
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    asked = []
    monkeypatch.setattr(
        prompts, "text", lambda message, default="": asked.append(message) or default
    )
    monkeypatch.setattr(
        prompts, "confirm", lambda message, default=False: asked.append(message) or True
    )
    monkeypatch.setattr(prompts, "secret", lambda message: "")
    monkeypatch.setenv("SB90_WIZARD_MISSING_ONLY", "1")
    monkeypatch.delenv("SB90_WIZARD_DEFAULTS", raising=False)
    env = tmp_path / ".env"
    env.write_text("NEXTAUTH_SECRET=old\n")

    # An install from before break-glass: asked once, password generated.
    w = Wizard(AppSpec(APP), env_path=str(env))
    assert w.break_glass()
    w.write()
    assert len(asked) == 1  # the username; no "rotate?" with nothing to rotate

    # The next update asks nothing and keeps the hash.
    asked.clear()
    stored = envfile.read(str(env))["BREAK_GLASS_PASSWORD_HASH"]
    w = Wizard(AppSpec(APP), env_path=str(env))
    assert w.break_glass() is None
    w.write()
    assert asked == []
    assert envfile.read(str(env))["BREAK_GLASS_PASSWORD_HASH"] == stored


def test_break_glass_defaults_only_never_prints_the_password(
    tmp_path, monkeypatch, capsys
):
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    monkeypatch.setenv("SB90_WIZARD_DEFAULTS", "1")
    w = Wizard(AppSpec(APP), env_path=str(tmp_path / ".env"))
    secret = w.break_glass()
    assert secret and secret not in capsys.readouterr().out
    assert w.values["BREAK_GLASS_PASSWORD_HASH"].startswith("scrypt:")


def test_break_glass_uses_user_chosen_password_when_given(
    tmp_path, monkeypatch, capsys
):
    import base64
    import hashlib

    from sb90_deploy import prompts
    from sb90_deploy.spec import AppSpec
    from sb90_deploy.wizard import Wizard

    monkeypatch.delenv("SB90_WIZARD_DEFAULTS", raising=False)
    monkeypatch.delenv("SB90_WIZARD_MISSING_ONLY", raising=False)
    monkeypatch.setattr(prompts, "text", lambda message, default="": default)
    monkeypatch.setattr(prompts, "secret", lambda message: "my-chosen-pass")
    env = tmp_path / ".env"

    w = Wizard(AppSpec(APP), env_path=str(env))
    secret = w.break_glass()
    w.write()
    assert secret == "my-chosen-pass"
    out = capsys.readouterr().out
    assert "my-chosen-pass" not in out
    stored = envfile.read(str(env))["BREAK_GLASS_PASSWORD_HASH"]
    _, n, r, p, salt_b64, key_b64 = stored.split(":")
    salt = base64.urlsafe_b64decode(salt_b64 + "==")
    expected = hashlib.scrypt(
        b"my-chosen-pass", salt=salt, n=int(n), r=int(r), p=int(p), dklen=64
    )
    assert base64.urlsafe_b64encode(expected).rstrip(b"=").decode() == key_b64


def _craft_with_cli(tmp_path, monkeypatch, wheels=("demo_cli-1.2.3-py3-none-any.whl",)):
    """Bundles of an app whose CLI was built earlier in the job, and what was resolved."""
    from sb90_deploy import bundle

    repo = tmp_path / "repo"
    (repo / "deploy").mkdir(parents=True)
    (repo / "dist").mkdir()
    for name in wheels:
        (repo / "dist" / name).write_bytes(b"ours")
    (repo / "deploy" / "dc.yml").write_text(COMPOSE)
    (repo / "setup.py").write_text("")
    app = dict(
        APP,
        venv_packages=["Demo.CLI", "other"],
        bundle={
            "dir": "demo",
            "files": {"docker-compose.yml": "deploy/dc.yml", "setup.py": "setup.py"},
            "local_wheels": ["dist/*.whl"],
        },
    )
    (repo / "deploy" / "app.json").write_text(json.dumps(app))
    resolved = []

    def fake_download(requirements_file, wheels, platforms, pythons, index):
        resolved.append(requirements_file.read_text(encoding="utf-8"))
        for name in ("pip-1-py3-none-any.whl", "other-1-py3-none-any.whl"):
            (wheels / name).write_bytes(b"")

    monkeypatch.setattr(bundle, "download_wheels", fake_download)
    archives = bundle.craft(
        str(repo / "deploy" / "app.json"),
        "v1.2.3",
        str(tmp_path / "out"),
        repo=str(repo),
        images="skip",
    )
    return repo, archives, resolved


def test_a_package_built_with_the_release_is_never_looked_up_by_name(
    tmp_path, monkeypatch
):
    # pypi.org has unrelated packages called dapi and peekaboo.
    repo, (online, offline), resolved = _craft_with_cli(tmp_path, monkeypatch)
    wheel = repo / "dist" / "demo_cli-1.2.3-py3-none-any.whl"

    def requirements(archive):
        with tarfile.open(archive) as tar:
            return tar.extractfile("demo/requirements.txt").read().decode().split("\n")

    index = "https://ramot-systems-inc.github.io/.github/pypi"
    assert f"demo-cli @ {index}/demo-cli/{wheel.name}" in requirements(online)
    assert "demo-cli==1.2.3" in requirements(offline)
    assert f"demo-cli @ {wheel.as_uri()}" in resolved[0].split("\n")
    for lines in (requirements(online), requirements(offline)):
        assert "other" in lines and "Demo.CLI" not in lines
    with tarfile.open(offline) as tar:
        assert tar.extractfile(f"demo/wheels/{wheel.name}").read() == b"ours"
        assert not [n for n in tar.getnames() if "resolve-requirements" in n]


def test_two_local_wheels_of_one_package_are_refused(tmp_path, monkeypatch):
    from sb90_deploy.console import Failure

    names = ("demo_cli-1.2.2-py3-none-any.whl", "demo_cli-1.2.3-py3-none-any.whl")
    with pytest.raises(Failure, match="two local wheels of demo-cli"):
        _craft_with_cli(tmp_path, monkeypatch, names)


def test_the_venv_is_updated_when_only_a_version_changes(tmp_path, monkeypatch):
    import importlib.util
    from importlib import resources

    path = str(resources.files("sb90_deploy").joinpath("templates/bootstrap.py"))
    spec = importlib.util.spec_from_file_location("bootstrap_under_test", path)
    bootstrap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bootstrap)
    requirements = tmp_path / "requirements.txt"
    monkeypatch.setattr(bootstrap, "WHEELS", str(tmp_path / "wheels"))
    monkeypatch.setattr(bootstrap, "REQUIREMENTS", str(requirements))
    requirements.write_text("demo==1.2.3\n")
    before = bootstrap.bundle_stamp()
    requirements.write_text("demo==1.2.4\n")
    assert bootstrap.bundle_stamp() != before
