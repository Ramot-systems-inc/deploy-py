"""Delta packages: an offline upgrade that ships only what the host lacks.

    python -m sb90_deploy delta --target dist/<dir>-offline-v1.3.0.tar.gz \\
        --base <dir>-offline-v1.2.1.tar.gz --base <dir>-offline-v1.2.0.tar.gz --out dist
    python -m sb90_deploy delta --target ... --previous 3   # bases from GitHub

`<dir>-delta-<tag>.tar.zst` upgrades a host running ANY of the bases, in place,
with one file - like a cumulative Windows update. It holds:

    <dir>/<bundle files>        same as the online bundle (a few KB)
    <dir>/.delta/delta.json     what to rebuild, and from what
    <dir>/.delta/blobs/         image layers no base has
    <dir>/.delta/wheels/        wheels no base has

Image layers are where the size is. Per layer of the target release:

* every base has it (diffID match)        -> not shipped; the host has it loaded
* some base lacks it                      -> the smaller of
    - the layer, zstd --long
    - one zstd --patch-from per distinct base counterpart (the layer of that
      base sharing the most files with it): only the bytes that changed

Archives listed in app.json's `delta.pinned` are never diffed: a base whose
pinned image's diffIDs differ from the target's is dropped (its hosts need the
full package), so every remaining base has those layers and none ship.

The host (`update --package <delta>`) `docker save`s the images it is running,
rebuilds every target image archive from those layers + the patches, checks each
layer against its diffID, and continues as a normal offline upgrade. A host not
on a listed base is told to use the full offline package.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import zstandard as zstd

from .archive import Image, SavedImages, digest, safe_extract, write_image
from .bundle import _modes
from .console import Failure, log, ok, warn
from .deltabase import (
    DOWNLOADS,
    Base,
    Bundle,
    Cache,
    CacheDamaged,
    download,
    file_sizes,
    previous_bundles,
)
from .spec import COMPOSE_FILE, SPEC_FILE, VERSION_FILE, AppSpec

FORMAT = 1
# The first sb90-deploy that applies deltas. A base bundled with an older one
# upgrades with its own (older) tools, which cannot: it needs the full package.
FIRST_TOOL = (0, 6, 0)
DELTA_DIR = ".delta"
DELTA_FILE = "delta.json"
# With the base as a zstd *prefix*, long-distance matching sees all of it and
# finds the unchanged files at any level; a level only squeezes what is left.
# Bluz's 83 MB ui layer, v1.16.5 -> v1.16.6: 0.3 s at 9, 20 s at 19 for 0.1 MB
# less. (python-zstandard's dictionaries are never a prefix, so LDM is blind to
# them: only --ultra -22 found the matches, in over a minute per base.)
LEVEL = 9
# zstd's ceiling: a patch's base + target must fit in one window.
MAX_WINDOW_LOG = 31
# Patches adding up to less than this share of the layer always beat the whole
# layer compressed, so that is not even tried.
CLEAR_WIN = 20
# Layer bytes (base + target) worked on at once: bounds memory, not correctness.
IN_FLIGHT = 3 * 2**30
SCRATCH = "sb90-delta-"
SCRATCH_MAX_AGE = 24 * 3600


def _window_log(size: int) -> int:
    return max(20, min(MAX_WINDOW_LOG, (max(size, 1) - 1).bit_length()))


def compress(data: bytes, base: bytes | None = None) -> bytes:
    """zstd --long, or --patch-from=base when given. One frame that says its
    size, which `expand` in every released sb90-deploy needs."""
    # Crafting only (the `bundle` extra): hosts never compress.
    if sys.version_info >= (3, 14):
        from compression import zstd as libzstd
    else:
        from backports import zstd as libzstd

    parameter = libzstd.CompressionParameter
    options = {
        parameter.compression_level: LEVEL,
        parameter.window_log: _window_log(len(data) + len(base or b"")),
        parameter.enable_long_distance_matching: 1,
        parameter.nb_workers: os.cpu_count() or 1,
    }
    prefix = libzstd.ZstdDict(base, is_raw=True).as_prefix if base is not None else None
    return libzstd.compress(data, options=options, zstd_dict=prefix)


def expand(blob: bytes, base: bytes | None = None) -> bytes:
    dictionary = (
        zstd.ZstdCompressionDict(base, dict_type=zstd.DICT_TYPE_RAWCONTENT)
        if base is not None
        else None
    )
    return zstd.ZstdDecompressor(
        dict_data=dictionary, max_window_size=2**MAX_WINDOW_LOG
    ).decompress(blob)


def _sha256(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def wheel_hashes(directory: str) -> dict[str, str]:
    return {
        os.path.basename(path): _sha256(path)
        for path in sorted(glob.glob(os.path.join(directory, "*.whl")))
    }


@dataclass
class Package:
    """An extracted offline package."""

    root: str
    version: str
    images: dict[str, SavedImages] = field(default_factory=dict)

    @classmethod
    def open(cls, path: str, scratch: str) -> Package:
        if os.path.isfile(path):
            log("delta", f"extracting {os.path.basename(path)}...")
            path = safe_extract(path, tempfile.mkdtemp(dir=scratch))
        root = descend(path)
        version_file = os.path.join(root, VERSION_FILE)
        if not os.path.isfile(version_file):
            raise Failure(f"{path}: no {VERSION_FILE} - not a release bundle")
        with open(version_file, encoding="utf-8") as handle:
            version = handle.read().strip()
        archives = sorted(glob.glob(os.path.join(root, "images", "*.tar")))
        if not archives:
            raise Failure(f"{path}: no images/*.tar - not an OFFLINE bundle")
        images = {os.path.basename(a): SavedImages(a) for a in archives}
        return cls(root, version, images)

    @property
    def tool(self) -> tuple[int, ...]:
        """The sb90-deploy version this bundle's hosts upgrade with."""
        try:
            with open(
                os.path.join(self.root, "requirements.txt"), encoding="utf-8"
            ) as f:
                for line in f:
                    if line.startswith("sb90-deploy=="):
                        return tuple(int(p) for p in line.split("==")[1].split("."))
        except (OSError, ValueError):
            pass
        return ()

    def layer(self, diff_id: str) -> bytes:
        for saved in self.images.values():
            if diff_id in saved.diff_ids:
                return saved.layer(diff_id)
        raise KeyError(diff_id)

    def layer_size(self, diff_id: str) -> int:
        """Bytes in the archive: the layer's own, unless the daemon packed it."""
        for saved in self.images.values():
            if diff_id in saved.diff_ids:
                return saved.layer_size(diff_id)
        raise KeyError(diff_id)

    def as_base(self) -> Base:
        return Base(
            self.version,
            self.tool,
            {
                archive: [image.diff_ids for image in saved.images]
                for archive, saved in self.images.items()
            },
            wheel_hashes(os.path.join(self.root, "wheels")),
            self.layer,
        )

    def close(self) -> None:
        for saved in self.images.values():
            saved.close()


def descend(root: str) -> str:
    """The tarball wraps the bundle in one directory; step into it."""
    if os.path.isfile(os.path.join(root, COMPOSE_FILE)):
        return root
    nested = [p for p in glob.glob(os.path.join(root, "*")) if os.path.isdir(p)]
    if len(nested) == 1 and os.path.isfile(os.path.join(nested[0], COMPOSE_FILE)):
        return nested[0]
    return root


def changed_pinned(target: Base, base: Base, pinned: set[str]) -> list[str]:
    """The pinned archives whose layers differ between `base` and `target`.
    Only diffIDs are compared, so a pinned image is never diffed; when all
    match, every base has its layers and `_stage` ships none of them."""
    return [
        archive
        for archive in sorted(pinned)
        if target.images.get(archive, []) != base.images.get(archive, [])
    ]


def _hex(diff_id: str) -> str:
    return diff_id.split(":", 1)[1]


def counterpart(
    base: Base, files: dict[str, int], position: tuple[str, int, int], pinned: set[str]
) -> str | None:
    """The layer of `base` to patch a layer holding `files` from: the one sharing
    the most file bytes with it, wherever it is. The one at the same `position`
    (archive, image, index) wins ties, and serves a layer sharing no file.
    Matching on position alone shipped whole layers when a Dockerfile gained a
    step: every later layer was diffed against its neighbour's."""
    archive, image, index = position
    images = base.images.get(archive, [])
    ids = images[image] if image < len(images) else []
    same_place = ids[index] if index < len(ids) else None

    def shared(diff_id: str) -> int:
        theirs = base.layer_files(diff_id)
        return sum(size for key, size in files.items() if key in theirs)

    best, most = same_place, shared(same_place) if same_place and files else 0
    if files:
        candidates = {
            layer
            for name, entries in base.images.items()
            if name not in pinned
            for entry in entries
            for layer in entry
        }
        for diff_id in sorted(candidates - {same_place}):
            overlap = shared(diff_id)
            if overlap > most:
                best, most = diff_id, overlap
    return best


def plan_layer(
    diff_id: str,
    data: bytes,
    counterparts: dict[str, str | None],
    read: Callable[[str], bytes],
) -> tuple[dict, dict[str, bytes]]:
    """(delta.json entry, {blob name: bytes}) for one layer: one full blob, or
    one patch per distinct base counterpart - whichever is smaller.
    `counterparts` maps each base lacking the layer to the layer to patch it
    from there (None: it has none, so only a full blob serves it)."""
    full_name = _hex(diff_id) + ".zst"
    if None in counterparts.values():
        return {"full": full_name}, {full_name: compress(data)}
    entry: dict[str, str] = {}
    blobs: dict[str, bytes] = {}
    for base_id in dict.fromkeys(counterparts.values()):
        name = f"{_hex(diff_id)}.{_hex(base_id)[:16]}.zst"
        blobs[name] = compress(data, read(base_id))
        entry[base_id] = name
    patches = sum(map(len, blobs.values()))
    if patches * CLEAR_WIN > len(data):
        full = compress(data)
        if len(full) <= patches:
            return {"full": full_name}, {full_name: full}
    return {"patch": entry}, blobs


def craft(
    target_path: str, base_paths: list[str], out: str, previous: int = 0
) -> str | None:
    """Write `<dir>-delta-<tag>.tar.zst` for `target_path` against every base
    whose hosts can apply it; None (and no file) when none can. Bases are
    `base_paths`, plus the `previous` newest earlier stable releases on GitHub."""
    if not base_paths and not previous:
        raise Failure("A delta needs at least one --base package, or --previous.")
    cache = Cache.default() if previous else None
    try:
        return _craft(target_path, base_paths, out, previous, cache, reuse=True)
    except CacheDamaged as error:
        warn(f"{error} - starting over with downloaded bases")
        return _craft(target_path, base_paths, out, previous, cache, reuse=False)


def _scratch_disk(
    target_path: str, previous: int, cache: Cache | None, out_dir: str
) -> str:
    """Where to unpack: the cache's disk when it has room, else `out_dir`. On the
    org's runners `out_dir` shares a disk with Docker and every other job: with
    those busy, unpacking dapi's bundle there took 37 s instead of 3."""
    if cache is None or not os.path.isfile(target_path):
        return out_dir
    # A killed job leaves its scratch, and nothing else cleans this disk.
    for left in glob.glob(os.path.join(cache.root, SCRATCH + "*")):
        with contextlib.suppress(FileNotFoundError):  # another job's cleanup
            if time.time() - os.path.getmtime(left) > SCRATCH_MAX_AGE:
                shutil.rmtree(left, ignore_errors=True)
    # Per release: its bundle, about as much unpacked, and a margin.
    needed = 3 * os.path.getsize(target_path) * (1 + previous)
    return cache.root if shutil.disk_usage(cache.root).free > needed else out_dir


def _craft(
    target_path: str,
    base_paths: list[str],
    out: str,
    previous: int,
    cache: Cache | None,
    reuse: bool,
) -> str | None:
    out_dir = os.path.abspath(out)
    os.makedirs(out_dir, exist_ok=True)
    scratch = tempfile.mkdtemp(
        prefix=SCRATCH, dir=_scratch_disk(target_path, previous, cache, out_dir)
    )
    packages: list[Package] = []

    def opened(path: str) -> Base:
        package = Package.open(path, scratch)
        packages.append(package)
        return package.as_base()

    try:
        with ThreadPoolExecutor() as pool:
            key = (
                pool.submit(_sha256, target_path)
                if cache and os.path.isfile(target_path)
                else None
            )
            package = Package.open(target_path, scratch)
            packages.append(package)
            target = package.as_base()
            spec = AppSpec.load(os.path.join(package.root, SPEC_FILE))
            pinned = spec.delta_pinned
            found = list(pool.map(opened, base_paths))
            if previous:
                found += _from_github(
                    spec, target.version, previous, cache, reuse, opened, scratch
                )
        bases: dict[str, Base] = {}
        for base in found:
            if base.version == target.version:
                raise Failure(f"a base is the target release itself, {target.version}")
            if base.tool < FIRST_TOOL:
                warn(
                    f"skipping base {base.version}: bundled with an sb90-deploy"
                    " that cannot apply deltas - its hosts need the full package"
                )
                continue
            changed = changed_pinned(target, base, pinned)
            if changed:
                warn(
                    f"skipping base {base.version}: pinned {', '.join(changed)}"
                    " changed since - its hosts need the full package"
                )
                continue
            bases[base.version] = base
        archive = None
        if bases:
            stage = os.path.join(scratch, "stage", spec.bundle_dir)
            meta = _stage(package, target, bases, stage, pinned)
            archive = os.path.join(out_dir, spec.delta_archive(target.version))
            _pack(os.path.dirname(stage), spec.bundle_dir, archive)
            ok(
                f"packed {archive} ({os.path.getsize(archive) / 2**20:.1f} MiB,"
                f" bases: {', '.join(meta['bases'])})"
            )
            github_output = os.environ.get("GITHUB_OUTPUT")
            if github_output:
                with open(github_output, "a", encoding="utf-8") as handle:
                    handle.write(f"delta={archive}\n")
        else:
            warn("no base can apply a delta - none written")
        if key:  # the next releases' base
            cache.store(key.result(), target, pinned, rewrite=not reuse)
        return archive
    finally:
        for package in packages:
            package.close()
        shutil.rmtree(scratch, ignore_errors=True)


def _from_github(
    spec: AppSpec,
    target: str,
    count: int,
    cache: Cache | None,
    reuse: bool,
    opened: Callable[[str], Base],
    scratch: str,
) -> list[Base]:
    """The `count` releases before `target`, downloading only what isn't cached."""
    bundles = previous_bundles(spec, target, count)
    pinned = spec.delta_pinned
    bases: dict[str, Base] = {}
    for bundle in bundles if cache and reuse else []:
        base = cache.load(bundle.key, pinned)
        if base:
            log("delta", f"{bundle.tag} is cached")
            bases[bundle.tag] = base
    missing = [bundle for bundle in bundles if bundle.tag not in bases]

    def fetch(bundle: Bundle) -> Base | None:
        path = download(spec, bundle, scratch)
        return opened(path) if path else None

    with ThreadPoolExecutor(DOWNLOADS) as pool:
        for bundle, base in zip(missing, pool.map(fetch, missing), strict=True):
            if base:
                bases[bundle.tag] = base
    if cache:
        for bundle in missing:
            if bundle.tag in bases:
                cache.store(bundle.key, bases[bundle.tag], pinned, rewrite=not reuse)
                # The copy just written reads faster than the bundle's gzipped layers,
                # and its layers' files are listed already.
                # Not after a CacheDamaged: that run must not depend on the cache.
                kept = cache.load(bundle.key, pinned) if reuse else None
                bases[bundle.tag] = kept or bases[bundle.tag]
    return [bases[bundle.tag] for bundle in bundles if bundle.tag in bases]


class _Budget:
    """Lets threads in while the bytes they hold fit; a lone one always does."""

    def __init__(self, size: int):
        self.size = size
        self.held = 0
        self.changed = threading.Condition()

    @contextlib.contextmanager
    def hold(self, size: int):
        with self.changed:
            self.changed.wait_for(
                lambda: not self.held or self.held + size <= self.size
            )
            self.held += size
        try:
            yield
        finally:
            with self.changed:
                self.held -= size
                self.changed.notify_all()


def _stage(
    package: Package,
    target: Base,
    bases: dict[str, Base],
    stage: str,
    pinned: set[str],
) -> dict:
    shutil.copytree(
        package.root, stage, ignore=shutil.ignore_patterns("images", "wheels")
    )
    blobs = os.path.join(stage, DELTA_DIR, "blobs")
    os.makedirs(blobs)
    base_ids = {version: base.diff_ids for version, base in bases.items()}
    readers = {layer: base.read for base in bases.values() for layer in base.diff_ids}
    images: dict[str, list[dict]] = {}
    wanted: dict[str, tuple[str, int, int]] = {}
    for archive, saved in package.images.items():
        images[archive] = []
        for number, image in enumerate(saved.images):
            config = digest(image.config)
            with open(os.path.join(blobs, _hex(config) + ".json"), "wb") as handle:
                handle.write(image.config)
            images[archive].append(
                {"tags": image.tags, "config": config, "layers": image.diff_ids}
            )
            for index, diff_id in enumerate(image.diff_ids):
                if any(diff_id not in ids for ids in base_ids.values()):
                    wanted.setdefault(diff_id, (archive, number, index))

    budget = _Budget(IN_FLIGHT)

    def plan(diff_id: str) -> dict:
        archive, _, index = position = wanted[diff_id]
        with budget.hold(2 * package.layer_size(diff_id)):
            data = package.layer(diff_id)
            files = target.files[diff_id] = file_sizes(data)
            counterparts = {
                version: counterpart(bases[version], files, position, pinned)
                for version, ids in base_ids.items()
                if diff_id not in ids
            }
            entry, written = plan_layer(
                diff_id, data, counterparts, lambda layer: readers[layer](layer)
            )
        for name, blob in written.items():
            with open(os.path.join(blobs, name), "wb") as handle:
                handle.write(blob)
        shipped = sum(map(len, written.values()))
        log(
            "delta",
            f"{archive} layer {index}: {len(data) / 2**20:.1f} MiB ->"
            f" {shipped / 2**20:.2f} MiB {'whole' if 'full' in entry else 'patched'}",
        )
        return entry

    with ThreadPoolExecutor(os.cpu_count()) as pool:
        layers = dict(zip(wanted, pool.map(plan, wanted), strict=True))
    shipped = os.path.join(stage, DELTA_DIR, "wheels")
    os.makedirs(shipped)
    for name, sha in target.wheels.items():
        if any(base.wheels.get(name) != sha for base in bases.values()):
            shutil.copy2(os.path.join(package.root, "wheels", name), shipped)
    meta = {
        "format": FORMAT,
        "target": target.version,
        "bases": sorted(bases, reverse=True),
        "images": images,
        "layers": layers,
        "wheels": target.wheels,
    }
    with open(os.path.join(stage, DELTA_DIR, DELTA_FILE), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=1, sort_keys=True)
    return meta


def _pack(parent: str, name: str, archive: str) -> None:
    # The blobs and wheels are compressed already: 19 spends half a minute on
    # 200 MB of them for 4%. This squeezes the text files.
    params = zstd.ZstdCompressionParameters.from_level(3, threads=-1)
    with (
        open(archive, "wb") as raw,
        zstd.ZstdCompressor(compression_params=params).stream_writer(raw) as stream,
        tarfile.open(fileobj=stream, mode="w|") as tar,
    ):
        tar.add(os.path.join(parent, name), arcname=name, filter=_modes)


# -- host side ----------------------------------------------------------------


def read_meta(root: str) -> dict | None:
    """delta.json when `root` is an extracted delta package, else None."""
    path = os.path.join(root, DELTA_DIR, DELTA_FILE)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as handle:
        meta = json.load(handle)
    if meta.get("format", 0) > FORMAT:
        raise Failure(
            f"This delta package is format {meta.get('format')}; this tool reads"
            f" up to {FORMAT}.",
            "Upgrade with the full offline package instead.",
        )
    return meta


def materialize(root: str, meta: dict, base_archive: str, live_wheels: str) -> None:
    """Turn an extracted delta package into the full offline package it stands
    for: images/*.tar rebuilt from `base_archive` (a `docker save` of the
    images this host runs) + the shipped blobs, wheels/ from `live_wheels` +
    the shipped ones. Every layer and wheel is checked against its digest."""
    delta = os.path.join(root, DELTA_DIR)
    base = SavedImages(base_archive)
    local = base.diff_ids

    def blob(name: str) -> bytes:
        with open(os.path.join(delta, "blobs", name), "rb") as handle:
            return handle.read()

    def layer(diff_id: str) -> bytes:
        if diff_id in local:
            return base.layer(diff_id)
        entry = meta["layers"].get(diff_id)
        if entry is None:
            raise Failure(f"layer {diff_id[:19]} is neither shipped nor loaded here")
        if "full" in entry:
            data = expand(blob(entry["full"]))
        else:
            base_id = next((b for b in entry["patch"] if b in local), None)
            if base_id is None:
                raise Failure(f"no local layer to patch {diff_id[:19]} from")
            data = expand(blob(entry["patch"][base_id]), base.layer(base_id))
        if digest(data) != diff_id:
            raise Failure(f"rebuilt layer {diff_id[:19]} does not match its digest")
        return data

    try:
        images = os.path.join(root, "images")
        os.makedirs(images, exist_ok=True)
        for archive, entries in meta["images"].items():
            log("delta", f"rebuilding images/{archive}...")
            write_image(
                os.path.join(images, archive),
                [
                    Image(e["tags"], blob(_hex(e["config"]) + ".json"), e["layers"])
                    for e in entries
                ],
                layer,
            )
    finally:
        base.close()
    wheels = os.path.join(root, "wheels")
    os.makedirs(wheels, exist_ok=True)
    for name, sha in meta["wheels"].items():
        source = os.path.join(delta, "wheels", name)
        if not os.path.isfile(source):
            source = os.path.join(live_wheels, name)
        if not os.path.isfile(source) or _sha256(source) != sha:
            raise Failure(f"wheel {name} is neither shipped nor in {live_wheels}")
        shutil.copy2(source, wheels)
    shutil.rmtree(delta)
    ok(f"rebuilt the {meta['target']} offline package from the delta")
