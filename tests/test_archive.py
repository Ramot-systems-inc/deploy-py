import gzip
import io
import random
import tarfile

import pytest

from sb90_deploy.archive import ParallelGzip, safe_extract
from sb90_deploy.console import Failure


def _member(name: str, link: str | None = None) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    if link:
        info.type, info.linkname = tarfile.SYMTYPE, link
    else:
        info.size = 2
    return info


@pytest.mark.parametrize(
    "members",
    [
        [_member("fine"), _member("../escaped")],
        [_member("fine"), _member("up", link=".."), _member("up/escaped")],
    ],
    ids=["dot-dot", "through a symlink"],
)
def test_nothing_is_written_outside_the_target(tmp_path, members):
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for info in members:
            tar.addfile(info, io.BytesIO(b"hi"))
    target = tmp_path / "target"
    target.mkdir()
    # Ours, or tarfile's own filter where Python has one.
    with pytest.raises((Failure, tarfile.TarError)):
        safe_extract(str(archive), str(target))
    assert not (tmp_path / "escaped").exists()


def test_parallel_gzip_is_one_ordinary_gzip_file(tmp_path):
    data = random.Random(4).randbytes(ParallelGzip.BLOCK * 3 + 17)
    path = tmp_path / "x.gz"
    with open(path, "wb") as raw, ParallelGzip(raw) as stream:
        for start in range(0, len(data), 1_000_003):
            stream.write(data[start : start + 1_000_003])
    assert gzip.decompress(path.read_bytes()) == data
