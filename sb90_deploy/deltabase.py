"""What a delta is diffed against: earlier releases, read from their offline
bundle or from a cache that saves downloading and unpacking it again.

A release costs hundreds of MB to fetch and gunzip, and every release is a base
of the next few. `Cache` keeps the parts a delta reads, on CI hosts that keep a
disk between jobs (`$SB90_DELTA_CACHE`, else `$XDG_CACHE_HOME/sb90-deploy/delta`):

    releases/<sha256 of the bundle>.json   version, tool, layer ids, wheel hashes
    layers/<diffID>.zst                    a layer, shared by every release with it
    layers/<diffID>.json                   its files (see `file_sizes`)

A release is keyed by its bundle's digest, which GitHub lists per asset, so a
re-uploaded bundle is never mistaken for the old one. Layers are checked against
their diffID on every read. Anything missing or damaged is a miss (`CacheDamaged`
when found out late): the bundle is downloaded as if there were no cache.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import zstandard as zstd

from .archive import digest
from .console import Failure, log, warn
from .release import Version
from .spec import AppSpec

CACHE_FORMAT = 1
DEFAULT_CACHE_GB = 10
DOWNLOADS = 4


class CacheDamaged(Exception):
    """A cached layer went missing or bad after its release was a hit."""


def file_sizes(layer: bytes) -> dict[str, int]:
    """{hash of (path, size): size} for the files of a layer tar: enough to tell
    how much two layers share without comparing contents. Walks the raw headers -
    tarfile takes seconds on a node_modules layer."""
    sizes: dict[str, int] = {}
    offset = 0
    while offset + 512 <= len(layer):
        header = layer[offset : offset + 512]
        raw = header[124:136]
        if raw[0] & 0x80:  # GNU base-256, for sizes past 8 GiB
            size = int.from_bytes(raw[1:], "big")
        else:
            try:
                size = int(raw.rstrip(b"\0 ") or b"0", 8)
            except ValueError:
                break  # not a tar: no files to match on
        if size and header[156:157] in (b"0", b"\0"):
            name = header[:100] + header[345:500] + raw
            sizes[hashlib.blake2b(name, digest_size=8).hexdigest()] = size
        offset += 512 + (size + 511) // 512 * 512
    return sizes


@dataclass
class Base:
    """An earlier release, as far as a delta needs it."""

    version: str
    tool: tuple[int, ...]
    # archive name -> the diffIDs of each image in it
    images: dict[str, list[list[str]]]
    wheels: dict[str, str]
    read: Callable[[str], bytes]
    files: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def diff_ids(self) -> set[str]:
        return {
            layer for images in self.images.values() for ids in images for layer in ids
        }

    def layer_files(self, diff_id: str) -> dict[str, int]:
        if diff_id not in self.files:
            self.files[diff_id] = file_sizes(self.read(diff_id))
        return self.files[diff_id]


def _write(path: str, data: bytes) -> None:
    """Atomic: jobs of several runners share the cache."""
    fd, partial = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.replace(partial, path)


class Cache:
    def __init__(self, root: str, limit_gb: float):
        self.root = root
        self.limit = int(limit_gb * 2**30)
        self.releases = os.path.join(root, "releases")
        self.layers = os.path.join(root, "layers")
        self.kept: set[str] = set()  # written or found by this run
        os.makedirs(self.releases, exist_ok=True)
        os.makedirs(self.layers, exist_ok=True)

    @classmethod
    def default(cls) -> Cache | None:
        """None when there is nowhere to keep it (or SB90_DELTA_CACHE is "off")."""
        root = os.environ.get("SB90_DELTA_CACHE") or os.path.join(
            os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
            "sb90-deploy",
            "delta",
        )
        if root == "off":
            return None
        try:
            return cls(
                root, float(os.environ.get("SB90_DELTA_CACHE_GB") or DEFAULT_CACHE_GB)
            )
        except OSError as error:
            warn(f"no delta cache: {error}")
            return None

    def _layer_paths(self, diff_id: str) -> tuple[str, str]:
        stem = os.path.join(self.layers, diff_id.split(":", 1)[1])
        return stem + ".zst", stem + ".json"

    def read_layer(self, diff_id: str) -> bytes:
        path = self._layer_paths(diff_id)[0]
        try:
            with open(path, "rb") as handle:
                data = zstd.ZstdDecompressor().decompress(handle.read())
            if digest(data) == diff_id:
                return data
        except (OSError, zstd.ZstdError):
            pass
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise CacheDamaged(f"cached layer {diff_id[:19]} is missing or damaged")

    def load(self, key: str, pinned: set[str]) -> Base | None:
        """The release whose bundle hashes to `key`, when all of it is here."""
        path = os.path.join(self.releases, key + ".json")
        try:
            with open(path, encoding="utf-8") as handle:
                entry = json.load(handle)
            if entry["format"] != CACHE_FORMAT:
                return None
            base = Base(
                entry["version"],
                tuple(entry["tool"]),
                entry["images"],
                entry["wheels"],
                self.read_layer,
            )
            for archive, images in base.images.items():
                if archive in pinned:
                    continue
                for diff_id in {layer for ids in images for layer in ids}:
                    blob, files = self._layer_paths(diff_id)
                    os.utime(blob)
                    with open(files, encoding="utf-8") as handle:
                        base.files[diff_id] = json.load(handle)
            os.utime(path)
        except (OSError, KeyError, TypeError, ValueError):
            return None
        return base

    def _has(self, diff_id: str) -> bool:
        blob, files = self._layer_paths(diff_id)
        if not (os.path.exists(blob) and os.path.exists(files)):
            return False
        os.utime(blob)
        return True

    def keep(
        self, diff_id: str, data: bytes, sizes: dict[str, int], rewrite: bool = True
    ) -> None:
        """Write one layer; `rewrite=False` leaves one already here alone."""
        try:
            if rewrite or not self._has(diff_id):
                blob, files = self._layer_paths(diff_id)
                _write(files, json.dumps(sizes).encode())
                _write(blob, zstd.ZstdCompressor(level=1).compress(data))
            self.kept.add(diff_id)
        except OSError as error:
            warn(f"could not cache layer {diff_id[:19]}: {error}")

    def store(
        self, key: str, base: Base, pinned: set[str], rewrite: bool = False
    ) -> None:
        """Keep `base` for later deltas. Pinned images are never diffed, so only
        their layer ids are kept. `rewrite` replaces layers already here (they may
        be damaged). Failing to write only costs a later download."""
        wanted = {
            layer
            for archive, images in base.images.items()
            if archive not in pinned
            for ids in images
            for layer in ids
        }

        def keep(diff_id: str) -> None:
            if (rewrite and diff_id not in self.kept) or not self._has(diff_id):
                data = base.read(diff_id)
                self.keep(diff_id, data, base.files.get(diff_id) or file_sizes(data))

        entry = {
            "format": CACHE_FORMAT,
            "version": base.version,
            "tool": base.tool,
            "images": base.images,
            "wheels": base.wheels,
        }
        try:
            with ThreadPoolExecutor(os.cpu_count()) as pool:
                list(pool.map(keep, sorted(wanted)))
            _write(
                os.path.join(self.releases, key + ".json"), json.dumps(entry).encode()
            )
            self.prune()
        except OSError as error:
            warn(f"could not cache {base.version} for later deltas: {error}")

    def prune(self) -> None:
        """Drop the longest unused files past the size limit. A release that
        loses a layer is a miss from then on."""
        files = []
        for directory in (self.releases, self.layers):
            for entry in os.scandir(directory):
                with contextlib.suppress(FileNotFoundError):  # another job's prune
                    stat = entry.stat()
                    files.append((stat.st_mtime, stat.st_size, entry.path))
        total = sum(size for _, size, _ in files)
        for _, size, path in sorted(files):
            if total <= self.limit:
                break
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            total -= size


def _gh_api(path: str, *args: str, stdout=subprocess.PIPE) -> bytes:
    result = subprocess.run(
        ["gh", "api", path, *args], stdout=stdout, stderr=subprocess.PIPE, check=False
    )
    if result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        raise Failure(f"gh api {path} failed: {error}")
    return result.stdout


@dataclass
class Bundle:
    """An earlier release's offline bundle on GitHub."""

    tag: str
    name: str
    asset: int
    size: int
    key: str


def previous_bundles(spec: AppSpec, target: str, count: int) -> list[Bundle]:
    """The offline bundles of the `count` newest stable releases below `target`
    (a hotfix on an old line never "upgrades" a newer host), newest first."""
    current = Version.parse(target)
    if current is None:
        raise Failure(f"{target} is not a release version")
    earlier = []
    for release in json.loads(
        _gh_api(f"repos/{spec.release_repo}/releases?per_page=100")
    ):
        version = Version.parse(release["tag_name"])
        if release["draft"] or release["prerelease"] or version is None:
            continue
        if version.sort_key() < current.sort_key():
            earlier.append((version.sort_key(), release))
    earlier.sort(key=lambda item: item[0], reverse=True)
    bundles = []
    for _, release in earlier[:count]:
        tag = release["tag_name"]
        name = spec.offline_archive(tag)
        asset = next((a for a in release["assets"] if a["name"] == name), None)
        if asset is None:
            warn(f"{tag} has no {name} - not a delta base")
            continue
        # Releases from before GitHub listed digests: the id changes on re-upload.
        key = (asset.get("digest") or f"id:{asset['id']}").split(":", 1)[1]
        bundles.append(Bundle(tag, name, asset["id"], asset["size"], key))
    return bundles


def download(spec: AppSpec, bundle: Bundle, directory: str) -> str | None:
    """The bundle's path in `directory`, or None (with a warning) when it fails."""
    started = time.monotonic()
    path = os.path.join(directory, bundle.name)
    try:
        with open(path, "wb") as handle:
            _gh_api(
                f"repos/{spec.release_repo}/releases/assets/{bundle.asset}",
                *("-H", "Accept: application/octet-stream"),
                stdout=handle,
            )
        if os.path.getsize(path) != bundle.size:
            raise Failure(f"{bundle.name} was cut short")
    except Failure as error:
        warn(f"{bundle.tag} is not a delta base: {error}")
        return None
    log("delta", f"downloaded {bundle.name} in {time.monotonic() - started:.0f}s")
    return path
