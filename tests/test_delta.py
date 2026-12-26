"""Delta packages: craft against several bases, rebuild on a host, upgrade with it."""

from __future__ import annotations

import io
import json
import os
import random
import shutil
import tarfile
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import APP, make_bundle, run_cli

from sb90_deploy import bundle, delta, deltabase
from sb90_deploy.archive import Image, SavedImages, digest, safe_extract, write_image
from sb90_deploy.console import Failure

OS_LAYER = random.Random(0).randbytes(150_000)
NGINX = [random.Random(1).randbytes(60_000)]


def _app_layer(version: str) -> bytes:
    """Mostly the same bytes in every release, like a real app layer."""
    data = bytearray(random.Random(2).randbytes(200_000))
    data[1000:1010] = version.encode().ljust(10, b"_")
    return bytes(data)


def _image(tag: str, layers: list[bytes]) -> tuple[Image, dict[str, bytes]]:
    by_id = {digest(layer): layer for layer in layers}
    config = json.dumps(
        {"rootfs": {"type": "layers", "diff_ids": list(by_id)}, "tag": tag}
    ).encode()
    return Image([tag], config, list(by_id)), by_id


def _save(path: Path, images: list[tuple[Image, dict[str, bytes]]]) -> Path:
    layers = {k: v for _, by_id in images for k, v in by_id.items()}
    write_image(str(path), [image for image, _ in images], layers.__getitem__)
    return path


def _ui(version: str, extra: bytes = b""):
    layers = [OS_LAYER, _app_layer(version)] + ([extra] if extra else [])
    return _image(f"ghcr.io/ramot-systems-inc/demo/ui:{version}", layers)


def _nginx(layers: list[bytes] = NGINX):
    return _image("nginx:1.27-alpine", layers)


def _offline(
    root: Path,
    version: str,
    wheels: dict[str, bytes],
    ui=None,
    tool="0.6.0",
    nginx=None,
    app: dict | None = None,
) -> Path:
    extra = {"requirements.txt": f"sb90-deploy=={tool}\n"}
    if app is not None:
        extra["app.json"] = json.dumps(app)
    make_bundle(root, version, extra=extra)
    (root / "images").mkdir()
    _save(root / "images" / "demo-ui.tar", [ui or _ui(version)])
    _save(root / "images" / "nginx.tar", [nginx or _nginx()])
    (root / "wheels").mkdir()
    for name, data in wheels.items():
        (root / "wheels" / name).write_bytes(data)
    return root


WHEELS_1 = {"sb90_deploy-1.whl": b"deploy-1", "dep-1.whl": b"dep"}
WHEELS_2 = {"sb90_deploy-2.whl": b"deploy-2", "dep-1.whl": b"dep"}


@pytest.fixture
def packages(tmp_path):
    """v1.0.0 and v1.1.0 bases (v1.1.0 adds a layer), v2.0.0 target."""
    return {
        "v1.0.0": _offline(tmp_path / "v100" / "demo", "v1.0.0", WHEELS_1),
        "v1.1.0": _offline(
            tmp_path / "v110" / "demo",
            "v1.1.0",
            WHEELS_1,
            _ui("v1.1.0", b"extra layer"),
        ),
        "v2.0.0": _offline(tmp_path / "v200" / "demo", "v2.0.0", WHEELS_2),
    }


def _craft(packages, tmp_path, *bases):
    return delta.craft(
        str(packages["v2.0.0"]),
        [str(packages[b]) for b in bases],
        str(tmp_path / "out"),
    )


def _extract(archive: str, tmp_path: Path) -> Path:
    return Path(safe_extract(archive, str(tmp_path / "x"))) / "demo"


def test_ships_only_patches_and_new_wheels(packages, tmp_path):
    archive = _craft(packages, tmp_path, "v1.0.0", "v1.1.0")
    root = _extract(archive, tmp_path)
    meta = delta.read_meta(str(root))

    assert archive.endswith("demo-delta-v2.0.0.tar.zst")
    assert meta["target"] == "v2.0.0" and meta["bases"] == ["v1.1.0", "v1.0.0"]
    # OS layer and nginx are on every base: not shipped. The app layer is
    # patched once per distinct base counterpart - here two.
    assert list(meta["layers"]) == [digest(_app_layer("v2.0.0"))]
    entry = meta["layers"][digest(_app_layer("v2.0.0"))]
    assert set(entry["patch"]) == {
        digest(_app_layer("v1.0.0")),
        digest(_app_layer("v1.1.0")),
    }
    shipped = sum(p.stat().st_size for p in (root / ".delta" / "blobs").glob("*.zst"))
    assert shipped < 2_000  # vs 200 KB of incompressible layer
    assert sorted(p.name for p in (root / ".delta" / "wheels").iterdir()) == [
        "sb90_deploy-2.whl"
    ]
    assert not (root / "images").exists() and (root / "docker-compose.yml").exists()


@pytest.mark.parametrize("base", ["v1.0.0", "v1.1.0"])
def test_any_base_rebuilds_the_exact_target(packages, tmp_path, base):
    root = _extract(_craft(packages, tmp_path, "v1.0.0", "v1.1.0"), tmp_path)
    # What the host's `docker save` of its running images gives.
    running = tmp_path / "base.tar"
    saved = [SavedImages(str(p)) for p in (packages[base] / "images").glob("*.tar")]
    layers = {d: s.layer(d) for s in saved for d in s.diff_ids}
    _save(running, [(i, layers) for s in saved for i in s.images])
    for s in saved:
        s.close()

    delta.materialize(
        str(root),
        delta.read_meta(str(root)),
        str(running),
        str(packages[base] / "wheels"),
    )

    for archive in ("demo-ui.tar", "nginx.tar"):
        rebuilt = SavedImages(str(root / "images" / archive))
        expected = SavedImages(str(packages["v2.0.0"] / "images" / archive))
        assert [i.config for i in rebuilt.images] == [i.config for i in expected.images]
        assert all(rebuilt.layer(d) == expected.layer(d) for d in expected.diff_ids)
        rebuilt.close()
        expected.close()
    assert {p.name: p.read_bytes() for p in (root / "wheels").iterdir()} == WHEELS_2
    assert not (root / ".delta").exists()


def test_a_full_blob_when_no_base_has_a_counterpart(packages, tmp_path):
    packages["v2.0.0"] = _offline(
        tmp_path / "v201" / "demo", "v2.0.0", WHEELS_2, _ui("v2.0.0", b"brand new")
    )
    root = _extract(_craft(packages, tmp_path, "v1.0.0"), tmp_path)
    assert {"full": digest(b"brand new")[7:] + ".zst"} in delta.read_meta(str(root))[
        "layers"
    ].values()


def test_a_host_without_the_base_images_is_refused(packages, tmp_path):
    root = _extract(_craft(packages, tmp_path, "v1.0.0"), tmp_path)
    wrong = tmp_path / "wrong.tar"
    _save(wrong, [_nginx()])  # pruned: no OS layer, no app layer to patch
    with pytest.raises(Failure, match="neither shipped nor loaded here"):
        delta.materialize(
            str(root), delta.read_meta(str(root)), str(wrong), str(tmp_path)
        )


def test_bases_whose_tools_predate_deltas_are_skipped(packages, tmp_path, capsys):
    _offline(tmp_path / "old" / "demo", "v0.9.0", WHEELS_1, tool="0.1.0")
    packages["v0.9.0"] = tmp_path / "old" / "demo"

    root = _extract(_craft(packages, tmp_path, "v0.9.0", "v1.0.0"), tmp_path)

    assert delta.read_meta(str(root))["bases"] == ["v1.0.0"]
    assert "skipping base v0.9.0" in capsys.readouterr().out
    assert _craft(packages, tmp_path / "none", "v0.9.0") is None


def test_a_pinned_image_is_checked_never_diffed(packages, tmp_path, capsys):
    """nginx.tar is pinned and moved in v1.1.0: v1.0.0 still holds the old one,
    so it is dropped rather than patched; v1.1.0 matches and ships nothing."""
    moved = _nginx([random.Random(3).randbytes(60_000)])
    packages["v1.1.0"] = _offline(
        tmp_path / "v110b" / "demo", "v1.1.0", WHEELS_1, nginx=moved
    )
    packages["v2.0.0"] = _offline(
        tmp_path / "v200b" / "demo",
        "v2.0.0",
        WHEELS_2,
        nginx=moved,
        app={**APP, "delta": {"pinned": ["nginx.tar"]}},
    )

    root = _extract(_craft(packages, tmp_path, "v1.0.0", "v1.1.0"), tmp_path)
    meta = delta.read_meta(str(root))

    assert meta["bases"] == ["v1.1.0"]
    assert "skipping base v1.0.0: pinned nginx.tar changed" in capsys.readouterr().out
    assert set(meta["layers"]) == {digest(_app_layer("v2.0.0"))}
    assert _craft(packages, tmp_path / "none", "v1.0.0") is None


def _tar(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_a_layer_is_patched_from_the_one_sharing_its_files(tmp_path):
    """A Dockerfile step added before it moved the modules layer by one."""
    modules = {f"node_modules/{i}": random.Random(i).randbytes(9_000) for i in range(9)}
    old, new = _tar(modules), _tar({**modules, "node_modules/new": b"one more"})
    step = _tar({"step": random.Random(99).randbytes(9_000)})
    base = _offline(
        tmp_path / "a" / "demo", "v1.0.0", WHEELS_1, _image("ui:1", [OS_LAYER, old])
    )
    target = _offline(
        tmp_path / "b" / "demo",
        "v2.0.0",
        WHEELS_2,
        _image("ui:2", [OS_LAYER, step, new]),
    )

    archive = delta.craft(str(target), [str(base)], str(tmp_path / "out"))

    layers = delta.read_meta(str(_extract(archive, tmp_path)))["layers"]
    assert list(layers[digest(new)]["patch"]) == [digest(old)]


def test_file_sizes_reads_a_layer_like_tarfile_does():
    layer = _tar({"a": b"x" * 700, "empty": b"", "dir/b": b"y" * 512})
    assert sorted(deltabase.file_sizes(layer).values()) == [512, 700]
    assert deltabase.file_sizes(b"not a tar" * 100) == {}


# -- bases from GitHub, and their cache ----------------------------------------


def _unpacked(repo: Path, stage: Path) -> None:
    ignored = shutil.ignore_patterns("images", "wheels")
    shutil.copytree(repo, stage, ignore=ignored, dirs_exist_ok=True)


@pytest.fixture
def github(packages, tmp_path, monkeypatch):
    """The packages as GitHub releases; `downloads` lists the bundles fetched."""
    monkeypatch.setenv("SB90_DELTA_CACHE", str(tmp_path / "cache"))
    releases, files, downloads = [], {}, []
    for number, (tag, root) in enumerate(packages.items()):
        path = tmp_path / f"demo-offline-{tag}.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            tar.add(root, arcname="demo")
        files[number] = path
        asset = {
            "id": number,
            "name": path.name,
            "size": path.stat().st_size,
            "digest": "sha256:" + sha256(path.read_bytes()).hexdigest(),
        }
        releases.append(
            {"tag_name": tag, "draft": False, "prerelease": False, "assets": [asset]}
        )

    def gh_api(path, *args, stdout=None):
        if path.endswith("/releases?per_page=100"):
            return json.dumps(releases).encode()
        number = int(path.rsplit("/", 1)[1])
        downloads.append(releases[number]["tag_name"])
        with open(files[number], "rb") as handle:
            shutil.copyfileobj(handle, stdout)
        return b""

    monkeypatch.setattr(deltabase, "_gh_api", gh_api)
    return releases, files, downloads


def _craft_previous(github, tmp_path, tag="v2.0.0", count=2):
    releases, files, downloads = github
    downloads.clear()
    number = next(i for i, r in enumerate(releases) if r["tag_name"] == tag)
    archive = delta.craft(str(files[number]), [], str(tmp_path / "out"), count)
    return archive and Path(archive).read_bytes(), sorted(downloads)


def test_earlier_releases_are_downloaded_once(github, tmp_path):
    _, downloads = _craft_previous(github, tmp_path)
    assert downloads == ["v1.0.0", "v1.1.0"]
    meta = delta.read_meta(
        str(_extract(str(tmp_path / "out" / "demo-delta-v2.0.0.tar.zst"), tmp_path))
    )
    assert meta["bases"] == ["v1.1.0", "v1.0.0"]

    _, downloads = _craft_previous(github, tmp_path)
    assert downloads == []


@pytest.mark.parametrize(("free", "disk"), [(2**50, "cache"), (0, "out")])
def test_unpacks_on_the_caches_disk_when_it_has_room(
    github, tmp_path, monkeypatch, free, disk
):
    used = []
    real = delta.tempfile.mkdtemp

    def mkdtemp(**kwargs):
        if kwargs.get("prefix") == delta.SCRATCH:
            used.append(Path(kwargs["dir"]).name)
        return real(**kwargs)

    monkeypatch.setattr(delta.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(
        delta.shutil, "disk_usage", lambda _path: SimpleNamespace(free=free)
    )
    killed, running = (tmp_path / "cache" / (delta.SCRATCH + n) for n in "ab")
    for left in (killed, running):
        left.mkdir(parents=True)
    os.utime(killed, (0, 0))

    archive, _ = _craft_previous(github, tmp_path)

    assert archive and used == [disk]
    assert list((tmp_path / "cache").glob(delta.SCRATCH + "*")) == [running]
    assert not list((tmp_path / "out").glob(delta.SCRATCH + "*"))


def test_a_crafted_release_is_cached_as_the_next_ones_base(github, tmp_path):
    _craft_previous(github, tmp_path, "v1.1.0", count=1)
    _, downloads = _craft_previous(github, tmp_path)
    assert downloads == []  # v1.0.0 as v1.1.0's base, v1.1.0 as its target


def test_a_reuploaded_bundle_is_not_taken_for_the_cached_one(github, tmp_path):
    _craft_previous(github, tmp_path)
    github[0][0]["assets"][0]["digest"] = "sha256:" + "0" * 64
    _, downloads = _craft_previous(github, tmp_path)
    assert downloads == ["v1.0.0"]


def test_a_bundles_kept_stage_is_read_instead_of_unpacking_it(
    github, packages, tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    shutil.copytree(packages["v2.0.0"], repo)

    def save_images(stage, *_):
        shutil.copytree(packages["v2.0.0"] / "images", stage / "images")

    monkeypatch.setattr(bundle, "save_images", save_images)
    monkeypatch.setattr(bundle, "populate", lambda stage, *_: _unpacked(repo, stage))
    out = tmp_path / "dist"
    _, offline = bundle.craft(
        str(repo / "app.json"), "v2.0.0", str(out), wheels=False, keep_stage=True
    )
    assert (
        bundle.kept_stage(str(offline))[2] == sha256(offline.read_bytes()).hexdigest()
    )
    copy = shutil.copy(offline, tmp_path / offline.name)  # nothing kept beside it

    def contents(target, to):
        archive = delta.craft(str(target), [], str(tmp_path / to), 2)
        root = Path(safe_extract(archive, str(tmp_path / to / "x")))
        return {
            str(p.relative_to(root)): p.read_bytes()
            for p in root.rglob("*")
            if p.is_file()
        }

    unpacked = contents(copy, "a")
    opened = []
    monkeypatch.setattr(delta, "safe_extract", lambda path, _: opened.append(path))
    assert contents(offline, "b") == unpacked
    assert not opened
    assert not list(out.glob(".stage-*"))  # used once


def test_a_kept_stage_of_another_archive_is_ignored(packages, tmp_path):
    archive = tmp_path / "demo-offline-v2.0.0.tar.gz"
    archive.write_bytes(b"packed")
    stage = tmp_path / ".stage-demo"
    stage.mkdir()
    (stage / bundle.KEPT).write_text(
        json.dumps(
            {"archive": [archive.name, 6, 1], "bundle": "offline/demo", "sha256": ""}
        )
    )
    assert bundle.kept_stage(str(archive)) is None


@pytest.mark.parametrize("damage", ["truncate", "delete"])
def test_a_damaged_cache_is_downloaded_again(github, tmp_path, damage):
    _craft_previous(github, tmp_path)
    for blob in (tmp_path / "cache" / "layers").glob("*.zst"):
        blob.write_bytes(b"") if damage == "truncate" else blob.unlink()
    archive, downloads = _craft_previous(github, tmp_path)
    assert archive and downloads == ["v1.0.0", "v1.1.0"]
    assert _craft_previous(github, tmp_path)[1] == []  # and is whole again


def test_the_cache_keeps_to_its_limit(github, tmp_path, monkeypatch):
    monkeypatch.setenv("SB90_DELTA_CACHE_GB", "0.0001")
    _craft_previous(github, tmp_path)
    cached = [p for p in (tmp_path / "cache").rglob("*") if p.is_file()]
    assert sum(p.stat().st_size for p in cached) <= 0.0001 * 2**30


def test_only_stable_releases_below_the_target_are_bases(github, tmp_path):
    releases = github[0]
    for tag, flags in (
        ("v1.2.0", {"draft": True}),
        ("v1.3.0-rc.1", {"prerelease": True}),
        ("v3.0.0", {}),
        ("plugin-x-v1.0.0", {}),
    ):
        releases.append({**releases[0], "tag_name": tag, **flags})
    spec = delta.AppSpec(json.loads(json.dumps(APP)), "app.json")
    found = deltabase.previous_bundles(spec, "v2.0.0", 5)
    assert [b.tag for b in found] == ["v1.1.0", "v1.0.0"]
    assert [b.tag for b in deltabase.previous_bundles(spec, "v1.1.0", 5)] == ["v1.0.0"]


# -- through `update --package` ------------------------------------------------


def _live(packages, tmp_path, version="v1.0.0", monkeypatch=None):
    root = packages[version]
    (root / ".env").write_text(f"DEMO_VERSION={version}\nSECRET=keep-me\n")
    (root / "nginx" / "ssl").mkdir(parents=True)
    (root / "nginx" / "ssl" / "cert.pem").write_text("old-cert\n")
    saved = [SavedImages(str(p)) for p in (root / "images").glob("*.tar")]
    layers = {d: s.layer(d) for s in saved for d in s.diff_ids}
    running = _save(
        tmp_path / "running.tar", [(i, layers) for s in saved for i in s.images]
    )
    for s in saved:
        s.close()
    monkeypatch.setenv("STUB_SAVE_FROM", str(running))
    return root


def test_update_with_a_delta_rebuilds_loads_and_rolls(
    packages, tmp_path, calls, monkeypatch
):
    archive = _craft(packages, tmp_path, "v1.0.0")
    live = _live(packages, tmp_path, monkeypatch=monkeypatch)
    monkeypatch.setenv("STUB_IMAGE", "ghcr.io/ramot-systems-inc/demo/ui:v2.0.0")

    assert run_cli("update", "--root", str(live), "--yes", "--package", archive) == 0

    joined = calls.joined()
    assert any(c.startswith("save -o ") and "demo/ui:v1.0.0" in c for c in joined)
    loads = [c for c in joined if c.startswith("load -i ")]
    assert [Path(c.split()[-1]).name for c in loads] == ["demo-ui.tar", "nginx.tar"]
    assert (live / "VERSION").read_text().strip() == "v2.0.0"
    assert "DEMO_VERSION=v2.0.0" in (live / ".env").read_text()
    assert sorted(p.name for p in (live / "wheels").iterdir()) == sorted(WHEELS_2)
    assert not (live / ".delta").exists()


def test_update_refuses_a_delta_for_another_base(
    packages, tmp_path, calls, monkeypatch, capsys
):
    archive = _craft(packages, tmp_path, "v1.1.0")
    live = _live(packages, tmp_path, monkeypatch=monkeypatch)

    assert run_cli("update", "--root", str(live), "--yes", "--package", archive) == 1

    out = capsys.readouterr().out
    assert "upgrades v1.1.0 to v2.0.0" in out and "demo-offline-v2.0.0.tar.gz" in out
    assert not any(c.startswith("save") for c in calls.joined())
    assert (live / "VERSION").read_text().strip() == "v1.0.0"
