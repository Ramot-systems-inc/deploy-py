"""Crafting an app's online + offline release bundles (was each repo's craft-release job).

    python -m sb90_deploy bundle --app deploy/app.json --tag v1.2.3 --out dist

Both bundles extract into a versionless `<bundle.dir>/` — upgrades are in place,
so a version in the directory name would be a lie after the first upgrade — and
carry the same files, so an online upgrade can refresh a deployment's scripts
from `<dir>-online-<tag>.tar.gz` exactly as an offline one does from its package:

    app.json, VERSION, requirements.txt, bootstrap.py
    install.sh/.ps1, update.sh/.ps1 (+ link-hive.sh/.ps1 with a Hive overlay)
    every entry of app.json `bundle.files` (compose files, setup.py, backups...)

The offline bundle adds images/*.tar (every image the release compose file
names, resolved for the tag — read from the file so the tars and an online pull
cannot disagree) and wheels/ (sb90-deploy, pip, and `venv_packages`, for every
target platform and Python the bootstrap may find).

`app.json` bundle keys:
    dir           archive/directory name (default: name)
    files         {"bundle/path": "repo/path", ...}
    local_wheels  globs of wheels built earlier in the job (e.g. cli/dist/*.whl);
                  a venv package among them is installed from that very file
    platforms     wheel platforms (default manylinux2014_x86_64, win_amd64)
    pythons       Python versions to vendor for (default 3.10 3.11 3.12 3.13)
    build_compose compose file with build: contexts, for `--images build`
                  (default deploy/docker-compose.yml)

`--images build` makes a fully offline bundle from the checkout alone: the app's
own images are built from source (tagged as the release compose file names
them), third-party ones are pulled, then everything is saved as usual.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from importlib import resources
from pathlib import Path

from . import __version__
from .archive import ParallelGzip
from .console import Failure, log, ok, warn
from .spec import (
    COMPOSE_FILE,
    OVERLAY_FILE,
    SETUP_SCRIPT,
    SPEC_FILE,
    VERSION_FILE,
    AppSpec,
    compose_images,
    image_archive_name,
    write_manifest,
)

DEFAULT_PLATFORMS = ["manylinux2014_x86_64", "win_amd64"]
# 3.10 is Ubuntu 22.04's stock python3 - the most common target.
DEFAULT_PYTHONS = ["3.10", "3.11", "3.12", "3.13"]

# Written last into a stage that `craft` keeps.
KEPT = "kept.json"


def _template(name: str) -> str:
    text = (
        resources.files("sb90_deploy")
        .joinpath("templates", name)
        .read_text(encoding="utf-8")
    )
    # A wheel built on Windows may carry CRLF; a shebang script must not.
    return text.replace("\r\n", "\n")


def _write(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    if executable:
        path.chmod(0o755)


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def local_wheels(spec: AppSpec, repo: Path, required: bool = True) -> dict[str, Path]:
    """The wheels built earlier in the job, by package name."""
    wheels: dict[str, Path] = {}
    for pattern in spec.bundle.get("local_wheels", []):
        matches = sorted(glob.glob(str(repo / pattern)))
        if not matches and required:
            raise Failure(f"local wheel not built: {pattern}")
        for match in matches:
            path = Path(match).resolve()
            name = _normalized(path.name.split("-")[0])
            if wheels.setdefault(name, path) != path:
                raise Failure(
                    f"two local wheels of {name}: {wheels[name].name}, {path.name}"
                )
    return wheels


def requirements(
    spec: AppSpec, local: dict[str, Path], reference: Callable[[str, Path], str]
) -> str:
    """`reference` writes the requirement for a package built with this release.

    Such a package is never looked up by name alone: pypi.org has an unrelated
    dapi with higher versions, which the bundles installed instead of ours. A
    version isn't enough online either, as both have a 0.5.5.
    """
    lines = [
        "# Installed into the bundle's .venv by bootstrap.py.",
        f"sb90-deploy=={__version__}",
    ]
    for package in spec.venv_packages:
        name = _normalized(re.split(r"[^\w.-]", package)[0])
        wheel = local.get(name)
        lines.append(reference(name, wheel) if wheel else package)
    return "\n".join(lines) + "\n"


def by_version(name: str, wheel: Path) -> str:
    """For offline bundles: wheels/ is the only source, and holds only ours."""
    return f"{name}=={wheel.name.split('-')[1]}"


def by_file(name: str, wheel: Path) -> str:
    return f"{name} @ {wheel.as_uri()}"


def populate(
    stage: Path,
    spec: AppSpec,
    spec_path: Path,
    repo: Path,
    tag: str,
    requirements_text: str,
) -> None:
    for target, source in spec.bundle.get("files", {}).items():
        origin = repo / source
        if not origin.exists():
            raise Failure(f"bundle input missing: {source}")
        destination = stage / target
        destination.parent.mkdir(parents=True, exist_ok=True)
        if origin.is_dir():
            shutil.copytree(origin, destination)
        else:
            shutil.copy2(origin, destination)
    shutil.copy2(spec_path, stage / SPEC_FILE)
    _write(stage / VERSION_FILE, tag + "\n")
    _write(stage / "requirements.txt", requirements_text)
    _write(stage / "bootstrap.py", _template("bootstrap.py"), executable=True)
    commands = ["install", "update"] + (
        ["link-hive"] if (stage / OVERLAY_FILE).exists() else []
    )
    for command in commands:
        _write(stage / f"{command}.sh", _template("shim.sh"), executable=True)
        _write(stage / f"{command}.ps1", _template("shim.ps1"))
    for script in stage.rglob("*.sh"):
        script.chmod(0o755)
    # Last, so it covers every file above and none of images/ or wheels/.
    write_manifest(stage)


def guard(stage: Path) -> None:
    """Fail loudly on the mistakes that shipped broken bundles before (Bluz#451, #452)."""
    compose = stage / COMPOSE_FILE
    if not compose.exists():
        raise Failure(
            f"{stage.name}: no {COMPOSE_FILE} (map deploy/docker-compose.release.yml to it)"
        )
    if "../" in compose.read_text(encoding="utf-8"):
        raise Failure(
            f"{stage.name}: {COMPOSE_FILE} references ../ - that is the dev compose file"
        )
    if not (stage / SETUP_SCRIPT).exists():
        raise Failure(f"{stage.name}: no {SETUP_SCRIPT} in the bundle")


DEFAULT_BUILD_COMPOSE = "deploy/docker-compose.yml"
# Images pulled and saved at once: enough to hide one slow pull behind the others.
IMAGE_WORKERS = 4


def build_images(
    spec: AppSpec,
    tag: str,
    repo: Path,
    images: list[tuple[str, bool]],
    build_compose: str | None = None,
) -> None:
    """Build the app's own images from source, tagged as the release names them."""
    compose = repo / (
        build_compose or spec.bundle.get("build_compose", DEFAULT_BUILD_COMPOSE)
    )
    if not compose.is_file():
        raise Failure(
            f"No compose file to build from: {compose}",
            "Pass --build-compose, or set bundle.build_compose in app.json.",
        )
    log("bundle", f"building {spec.display_name} {tag} from {compose.name}...")
    env = dict(os.environ, **{spec.version_var: tag})
    subprocess.run(
        ["docker", "compose", "-f", str(compose), "build"], check=True, env=env
    )
    missing = [
        reference
        for reference, own in images
        if own
        and subprocess.run(
            ["docker", "image", "inspect", reference], capture_output=True, check=False
        ).returncode
    ]
    if missing:
        raise Failure(
            f"{compose.name} did not build: {', '.join(missing)}",
            f"Its image: tags must match the release compose file's, with"
            f" ${{{spec.version_var}}} for the version.",
        )
    ok(f"built {sum(own for _, own in images)} images from source")


def save_images(
    stage: Path,
    spec: AppSpec,
    tag: str,
    mode: str,
    repo: Path | None = None,
    build_compose: str | None = None,
) -> list[str]:
    text = (stage / COMPOSE_FILE).read_text(encoding="utf-8")
    images = compose_images(text, spec.version_var, tag)
    if mode == "skip":
        warn("images skipped - the offline bundle is not installable as-is")
        return []
    if mode == "build":
        build_images(spec, tag, repo or Path.cwd(), images, build_compose)
    target = stage / "images"
    target.mkdir(exist_ok=True)

    def save(image: tuple[str, bool]) -> str:
        reference, own = image
        if mode == "pull" or (mode == "build" and not own):
            log("bundle", f"pulling {reference}")
            # --quiet: several progress reports at once are unreadable.
            subprocess.run(["docker", "pull", "--quiet", reference], check=True)
        archive = target / image_archive_name(reference, own, spec.name)
        log("bundle", f"saving {reference} -> images/{archive.name}")
        subprocess.run(["docker", "save", reference, "-o", str(archive)], check=True)
        return reference

    with ThreadPoolExecutor(IMAGE_WORKERS) as pool:
        return list(pool.map(save, images))


# pip platform tag -> uv's --python-platform
UV_PLATFORMS = {
    "manylinux2014_x86_64": "x86_64-manylinux2014",
    "win_amd64": "x86_64-pc-windows-msvc",
}


def _extra_links() -> list[str]:
    """SB90_BUNDLE_FIND_LINKS: extra wheel dirs (os.pathsep-separated), e.g. a
    local mirror, or fresh wheels the Pages CDN is not serving yet."""
    extra = os.environ.get("SB90_BUNDLE_FIND_LINKS", "")
    links: list[str] = []
    for path in filter(None, extra.split(os.pathsep)):
        links += ["--find-links", path]
    return links


def _uv() -> str:
    from uv import find_uv_bin

    return find_uv_bin()


def lock_for(
    requirements_file: Path,
    platform: str,
    python: str,
    wheels: Path,
    index: str,
    out: Path,
) -> Path:
    """Resolve the full dependency set *as the target host sees it*.

    `pip download --platform/--python-version` still evaluates environment
    markers against the machine running it, so bundling on 3.13 dropped
    `exceptiongroup; python_version < "3.11"` and bundling on Windows dropped
    `SecretStorage; sys_platform == "linux"` — both only visible when the
    air-gapped install failed. uv resolves for a named target environment.
    """
    subprocess.run(
        [
            _uv(),
            "pip",
            "compile",
            "--quiet",
            "--no-header",
            "--no-annotate",
            str(requirements_file),
            "--python-version",
            python,
            "--python-platform",
            UV_PLATFORMS.get(platform, platform),
            "--only-binary",
            ":all:",
            "--find-links",
            str(wheels),
            *_extra_links(),
            "--extra-index-url",
            index,
            "--index-strategy",
            "unsafe-best-match",
            "-o",
            str(out),
        ],
        check=True,
    )
    return out


def vendor_wheels(stage: Path, spec: AppSpec, local: dict[str, Path]) -> int:
    wheels = stage / "wheels"
    wheels.mkdir(exist_ok=True)
    for wheel in local.values():
        shutil.copy2(wheel, wheels)
    # Outside the stage, so it can't end up in the bundle.
    resolve = stage.parent / "resolve-requirements.txt"
    _write(resolve, requirements(spec, local, by_file))
    download_wheels(
        resolve,
        wheels,
        spec.bundle.get("platforms", DEFAULT_PLATFORMS),
        spec.bundle.get("pythons", DEFAULT_PYTHONS),
        spec.pip_index,
    )
    count = len(list(wheels.glob("*.whl")))
    if count <= len(local) + 1:
        raise Failure("offline bundle has no vendored wheels")
    return count


def download_wheels(
    requirements_file: Path,
    wheels: Path,
    platforms: Sequence[str],
    pythons: Sequence[str],
    index: str,
) -> None:
    """Every wheel `requirements_file` needs (plus pip) into `wheels`, for each
    target platform/Python, resolved as that target sees it (see lock_for)."""
    # Strict on purpose: a dependency that stops publishing a wheel must fail
    # the release here, not on a customer's air-gapped machine.
    targets = [(platform, python) for platform in platforms for python in pythons]

    def download(target: tuple[str, str], scratch: Path) -> Path:
        platform, python = target
        log("bundle", f"vendoring wheels for {platform} / Python {python}...")
        # Its own directory: another target must not read a half-written wheel.
        out = scratch / f"{platform}-{python}"
        out.mkdir()
        lock = lock_for(
            requirements_file,
            platform,
            python,
            wheels,
            index,
            scratch / f"{platform}-{python}.txt",
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "download",
                "--quiet",
                "--no-deps",
                "-r",
                str(lock),
                "pip",
                "--only-binary=:all:",
                "--platform",
                platform,
                "--python-version",
                python,
                "--find-links",
                str(wheels),
                *_extra_links(),
                "--extra-index-url",
                index,
                "-d",
                str(out),
            ],
            check=True,
        )
        return out

    with (
        tempfile.TemporaryDirectory(dir=wheels.parent, prefix=".wheels-") as scratch,
        ThreadPoolExecutor(max(1, len(targets))) as pool,
    ):
        for out in list(pool.map(lambda t: download(t, Path(scratch)), targets)):
            for wheel in out.glob("*.whl"):
                wheel.replace(wheels / wheel.name)


DEFAULT_PIP_INDEX = "https://ramot-systems-inc.github.io/.github/pypi/"


def wheels_for_tool(
    requirements: Sequence[str],
    out: str,
    platforms: Sequence[str],
    pythons: Sequence[str],
    project: str | None = None,
    index: str = DEFAULT_PIP_INDEX,
) -> int:
    """`sb90_deploy wheels`: air-gapped wheels for a pip-installable tool (no
    app.json, compose file or images), e.g. a Windows CLI. `project` also
    builds that project's own wheel into the same directory."""
    wheels = Path(out)
    wheels.mkdir(parents=True, exist_ok=True)
    combined = wheels / ".requirements.txt"
    lines: list[str] = []
    for requirements_file in requirements:
        path = Path(requirements_file)
        if not path.is_file():
            raise Failure(f"requirements file not found: {requirements_file}")
        lines.append(path.read_text(encoding="utf-8"))
    combined.write_text("\n".join(lines), encoding="utf-8")
    try:
        download_wheels(combined, wheels, platforms, pythons, index)
    finally:
        combined.unlink()
    if project:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "-w",
                str(wheels),
                project,
            ],
            check=True,
        )
    count = len(list(wheels.glob("*.whl")))
    ok(f"{count} wheels in {wheels}")
    return count


def _modes(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """Exec bits set in the archive itself: chmod is a no-op when a bundle is
    crafted on Windows (sb90.py's offline path), and install.sh must still run."""
    if info.isfile():
        executable = info.name.endswith((".sh", "bootstrap.py"))
        info.mode = 0o755 if executable else 0o644
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


class _Hashed:
    """A file that knows the sha256 of what was written to it."""

    def __init__(self, raw):
        self._raw = raw
        self.sha256 = hashlib.sha256()

    def write(self, data: bytes) -> int:
        self.sha256.update(data)
        return self._raw.write(data)


def pack(stage_parent: Path, spec: AppSpec, archive: Path) -> str:
    """Write `archive`; its sha256."""
    with (
        open(archive, "wb") as file,
        ParallelGzip(raw := _Hashed(file)) as stream,
        tarfile.open(fileobj=stream, mode="w|", bufsize=ParallelGzip.BLOCK) as tar,
    ):
        tar.add(stage_parent / spec.bundle_dir, arcname=spec.bundle_dir, filter=_modes)
    ok(f"packed {archive}")
    return raw.sha256.hexdigest()


def _stage_dir(out_dir: Path, name: str) -> Path:
    return out_dir / f".stage-{name}"


def kept_stage(archive: str) -> tuple[Path, Path, str] | None:
    """What `craft(keep_stage=True)` left beside its offline `archive`: (what to
    delete once done with it, the unpacked bundle, the archive's sha256). None
    when it left nothing, or `archive` is no longer the file it packed."""
    path = Path(archive).resolve()
    for record in path.parent.glob(_stage_dir(Path(), "*").name + "/" + KEPT):
        kept = json.loads(record.read_text(encoding="utf-8"))
        if path.is_file() and kept["archive"] == [path.name, *_stamp(path)]:
            return record.parent, record.parent / kept["bundle"], kept["sha256"]
    return None


def _stamp(archive: Path) -> list[int]:
    stat = archive.stat()
    return [stat.st_size, stat.st_mtime_ns]


def craft(
    spec_path: str,
    tag: str,
    out: str,
    repo: str | None = None,
    images: str = "pull",
    wheels: bool = True,
    build_compose: str | None = None,
    keep_stage: bool = False,
) -> list[Path]:
    """The online and offline archives. `keep_stage` leaves the offline one's
    contents beside it, for `delta` to read (and delete) instead of unpacking."""
    spec_file = Path(spec_path).resolve()
    spec = AppSpec.load(str(spec_file))
    repo_root = Path(repo or os.getcwd()).resolve()
    out_dir = Path(out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    work = _stage_dir(out_dir, spec.name)
    shutil.rmtree(work, ignore_errors=True)
    archives = []
    local = local_wheels(spec, repo_root, required=wheels)

    def by_address(name: str, wheel: Path) -> str:
        return f"{name} @ {spec.pip_index.rstrip('/')}/{name}/{wheel.name}"

    try:
        for flavour in ("online", "offline"):
            parent = work / flavour
            stage = parent / spec.bundle_dir
            stage.mkdir(parents=True)
            populate(
                stage,
                spec,
                spec_file,
                repo_root,
                tag,
                requirements(
                    spec, local, by_address if flavour == "online" else by_version
                ),
            )
            guard(stage)
            if flavour == "offline":
                save_images(stage, spec, tag, images, repo_root, build_compose)
                if wheels:
                    count = vendor_wheels(stage, spec, local)
                    ok(f"vendored {count} wheels")
                else:
                    warn("wheels skipped - the air-gapped install path will fail")
            archive = out_dir / (
                spec.online_archive(tag)
                if flavour == "online"
                else spec.offline_archive(tag)
            )
            sha256 = pack(parent, spec, archive)
            archives.append(archive)
        if keep_stage:
            record = {
                "archive": [archive.name, *_stamp(archive)],
                "bundle": f"{flavour}/{spec.bundle_dir}",
                "sha256": sha256,
            }
            (work / KEPT).write_text(json.dumps(record), encoding="utf-8")
    finally:
        if not (work / KEPT).exists():
            shutil.rmtree(work, ignore_errors=True)
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as handle:
            handle.write(f"online={archives[0]}\noffline={archives[1]}\n")
    return archives
