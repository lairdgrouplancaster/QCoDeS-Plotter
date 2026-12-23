"""SQLite file names and on-disk signatures. No SQLite or filesystem access."""

from collections.abc import Callable
from typing import Literal

WAL_SUFFIX = "-wal"
SHM_SUFFIX = "-shm"
JOURNAL_SUFFIX = "-journal"
SQLITE_SIDECAR_SUFFIXES = (WAL_SUFFIX, SHM_SUFFIX, JOURNAL_SUFFIX)
SQLITE_FAMILY_SUFFIXES = ("", *SQLITE_SIDECAR_SUFFIXES)

MAIN_MAGIC = b"SQLite format 3\x00"
MAIN_HEADER_BYTES = 100
JOURNAL_VERSIONS = slice(18, 20)
WAL_VERSIONS = b"\x02\x02"
ROLLBACK_VERSIONS = b"\x01\x01"

WAL_MAGIC_LITTLE_ENDIAN_CHECKSUMS = b"\x37\x7f\x06\x82"
WAL_MAGIC_BIG_ENDIAN_CHECKSUMS = b"\x37\x7f\x06\x83"
ROLLBACK_JOURNAL_MAGIC = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"
_SIGNATURES = (
    MAIN_MAGIC,
    WAL_MAGIC_LITTLE_ENDIAN_CHECKSUMS,
    WAL_MAGIC_BIG_ENDIAN_CHECKSUMS,
    ROLLBACK_JOURNAL_MAGIC,
)
SIGNATURE_BYTES = max(map(len, _SIGNATURES))


def sidecar_main_path(filename: str) -> str | None:
    """Identify a potential sidecar without changing the main path's spelling."""
    folded = filename.casefold()
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        if folded.endswith(suffix):
            return filename[:-len(suffix)]
    return None


def destination_conflict(
    filename: str, read_header: Callable[[str], bytes],
) -> Literal["signature", "sidecar"] | None:
    """Protect unselected files too. Callers supply their own stable, bounded read.

    SHM has no identifying signature. An absent or empty sidecar is still
    reserved when the associated main file has a SQLite header.
    """
    if read_header(filename).startswith(_SIGNATURES):
        return "signature"
    main = sidecar_main_path(filename)
    if main is not None and read_header(main).startswith(MAIN_MAGIC):
        return "sidecar"
    return None
