"""Fetch the LDBC SNB Interactive v1 Turtle data sets on demand.

Nothing here is vendored (AGENTS.md *Off-limits*; plan decision D6): each
archive is downloaded once, checked against a pinned SHA-256, unpacked
into a cache directory and reused. ``scripts/fetch_ldbc.sh`` is the
command-line entry point; CI caches the downloaded archives with
``actions/cache``, keyed by this file (which holds the pins).

``$LDBC_DATASET_MIRROR`` names a base URL tried before LDBC's own server, with
each archive at the same path below it as below :data:`BASE_URL`. A mirror's
file must hash to the same pin, so a mirror can make a fetch possible but can
never change the data. None is needed: LDBC's server refuses ``urllib``'s
default ``User-Agent`` with HTTP 403 wherever it comes from, so the fetch
sends :data:`USER_AGENT`.

Usage::

    python -m tests.ldbc.datasets --sf 0.1           # data set
    python -m tests.ldbc.datasets --sf 0.1 --params  # + substitution parameters
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

BASE_URL = "https://datasets.ldbcouncil.org"

#: Read timeout for one network read, in seconds. Large archives stream in
#: chunks, so this bounds a stall, not the whole download.
DOWNLOAD_TIMEOUT_S = 120.0

#: What the fetch calls itself. LDBC's server answers ``Python-urllib/3.x``
#: with HTTP 403 and every other name tried with the file (2026-12-28).
USER_AGENT = "ldbc-dataset-fetch/1.0"

#: Environment variable naming a mirror base URL (see the module docstring).
MIRROR_ENV = "LDBC_DATASET_MIRROR"


@dataclass(frozen=True)
class Archive:
    """One pinned download: where it comes from and what it must hash to."""

    url: str
    sha256: str
    size_bytes: int
    #: Directory name the archive unpacks to, relative to the cache root.
    unpacks_to: str


#: Turtle data sets, keyed by scale factor. Only pinned scale factors can
#: be fetched; add a row (with its digest, measured by downloading it) to
#: support another.
TURTLE: dict[str, Archive] = {
    "0.1": Archive(
        url=f"{BASE_URL}/snb-interactive-v1/social_network-sf0.1-Turtle.tar.zst",
        sha256="7bc10912d0844be4240de3ca648cc4282b4a29a0be6dc3872f3ce52cdf05485e",
        size_bytes=27_275_571,
        unpacks_to="social_network-sf0.1-Turtle",
    ),
}

#: Official substitution parameters (query bindings), keyed by scale factor.
#: They cover the complex reads only; the LDBC driver derives the short
#: reads' bindings at run time (see :mod:`tests.ldbc.params`).
SUBSTITUTION_PARAMETERS: dict[str, Archive] = {
    "0.1": Archive(
        url=f"{BASE_URL}/snb-interactive-v1-parameters/substitution_parameters-sf0.1.tar.zst",
        sha256="c1ac2db1c1b8166dd2d466341e9682fb92e12d856f0b40e1be65da9cb9d008ff",
        size_bytes=203_161,
        unpacks_to="substitution_parameters-sf0.1",
    ),
}


class DatasetError(RuntimeError):
    """A data set could not be fetched, verified or unpacked."""


class TruncatedDownloadError(OSError):
    """A source ended before the pinned size: a failed transfer, not other data.

    ``http.client`` does not raise for a body shorter than its
    ``Content-Length`` when it is read in chunks (it returns short), so the
    size is checked against the pin before the digest.
    """


def cache_root() -> Path:
    """The cache directory: ``$LDBC_CACHE_DIR``, else ``~/.cache/arango-sparql/ldbc``."""
    configured = os.getenv("LDBC_CACHE_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".cache" / "arango-sparql" / "ldbc"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_urls(archive: Archive) -> list[str]:
    """Where to fetch *archive* from, in order: the mirror (when
    ``$LDBC_DATASET_MIRROR`` is set), then LDBC's own URL."""
    mirror = os.getenv(MIRROR_ENV, "").strip().rstrip("/")
    if not mirror:
        return [archive.url]
    return [f"{mirror}{urlsplit(archive.url).path}", archive.url]


def _download_from(url: str, archive: Archive, dest: Path) -> None:
    """Download *url* to *dest* atomically, verifying *archive*'s digest.

    Raises :class:`OSError` (including :class:`TruncatedDownloadError`) or
    :class:`http.client.HTTPException` when the source cannot be read in full
    (the caller tries the next one), and :class:`DatasetError` when it serves
    different bytes.
    """
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".part", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            logger.info("downloading %s (%d bytes)", url, archive.size_bytes)
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310 — pinned URL, digest-checked
            with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_S) as response:  # noqa: S310
                shutil.copyfileobj(response, tmp, length=1 << 20)
        except (OSError, http.client.HTTPException):
            # HTTPException covers a chunked body cut short (IncompleteRead),
            # which is not an OSError.
            tmp_path.unlink(missing_ok=True)
            raise
    received = tmp_path.stat().st_size
    if received < archive.size_bytes:
        tmp_path.unlink(missing_ok=True)
        raise TruncatedDownloadError(f"{url} ended after {received} of {archive.size_bytes} bytes")
    actual = sha256_of(tmp_path)
    if actual != archive.sha256:
        tmp_path.unlink(missing_ok=True)
        # A source serving other bytes is a fault to fix, not a reason to
        # quietly try the next source.
        raise DatasetError(
            f"SHA-256 mismatch for {url}: expected {archive.sha256}, got {actual}. "
            "The file at that source changed; re-pin it only after checking why."
        )
    tmp_path.replace(dest)


def _download(archive: Archive, dest: Path) -> None:
    """Download *archive* to *dest* from the first source that serves it."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    for url in source_urls(archive):
        try:
            _download_from(url, archive, dest)
            return
        except (OSError, http.client.HTTPException) as exc:
            logger.warning("download of %s failed: %s", url, exc)
            failures.append(f"{url}: {exc}")
    hint = (
        ""
        if os.getenv(MIRROR_ENV, "").strip()
        else f" Set {MIRROR_ENV} to a mirror that serves the pinned archives at the same paths."
    )
    raise DatasetError(f"download of {archive.url} failed from every source ({'; '.join(failures)}).{hint}")


def _unpack(archive_path: Path, into: Path) -> None:
    """Unpack a ``.tar.zst`` with the system ``tar`` and ``zstd``."""
    if shutil.which("zstd") is None:
        raise DatasetError("the zstd binary is required to unpack LDBC archives (brew/apt install zstd)")
    into.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["tar", "--use-compress-program=zstd -d", "-xf", str(archive_path), "-C", str(into)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise DatasetError(f"unpacking {archive_path} failed: {result.stderr.strip()}")


def fetch(archive: Archive, *, root: Path | None = None) -> Path:
    """Return the unpacked directory for *archive*, fetching it if needed."""
    root = root or cache_root()
    target = root / archive.unpacks_to
    if target.is_dir() and any(target.iterdir()):
        return target
    archive_path = root / "archives" / Path(archive.url).name
    if not archive_path.is_file() or sha256_of(archive_path) != archive.sha256:
        _download(archive, archive_path)
    _unpack(archive_path, root)
    if not target.is_dir():
        raise DatasetError(f"{archive_path} did not unpack to {target}")
    return target


def turtle_files(sf: str, *, root: Path | None = None) -> list[Path]:
    """The Turtle files of scale factor *sf*, fetching the data set if needed."""
    if sf not in TURTLE:
        raise DatasetError(f"scale factor {sf!r} is not pinned; known: {sorted(TURTLE)}")
    directory = fetch(TURTLE[sf], root=root)
    files = sorted(directory.glob("*.ttl"))
    if not files:
        raise DatasetError(f"no .ttl files in {directory}")
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--sf", default="0.1", help="scale factor (default: 0.1)")
    parser.add_argument("--params", action="store_true", help="also fetch the substitution parameters")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        for path in turtle_files(args.sf):
            print(path)
        if args.params:
            if args.sf not in SUBSTITUTION_PARAMETERS:
                raise DatasetError(f"no pinned substitution parameters for scale factor {args.sf!r}")
            print(fetch(SUBSTITUTION_PARAMETERS[args.sf]))
    except DatasetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
