"""Keep settings and diagnostics away from existing SQLite artefacts."""

import os
import stat

from qplot.datahandling.sqlite_format import SIGNATURE_BYTES, destination_conflict


def _signature(file_stat: os.stat_result) -> tuple[int, ...]:
    values = [int(getattr(file_stat, field)) for field in (
        "st_dev", "st_ino", "st_mode", "st_nlink", "st_size",
        "st_mtime_ns", "st_ctime_ns",
    )]
    if os.name == "nt":
        # Windows lstat infers execute bits from .exe/.bat filenames; fstat
        # cannot. These are not permissions. Retain type and read/write bits.
        values[2] &= ~(stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return tuple(values)


def _read_header(filename: str) -> bytes:
    """Inspect a bounded regular file without SQLite or writable handles."""
    try:
        before = os.lstat(filename)
    except FileNotFoundError:
        return b""
    if not stat.S_ISREG(before.st_mode):
        raise OSError("The auxiliary destination is not a regular file.")
    # SHM has no distinctive header. An innocently named log or settings file
    # can alias it, so no multiply-linked destination is safe to modify.
    if before.st_nlink != 1:
        raise OSError("The auxiliary destination has multiple hard links.")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(filename, flags)
    try:
        opened = os.fstat(descriptor)
        # Windows lstat and fstat expose different ctime definitions.
        common_fields = 6 if os.name == "nt" else 7
        if _signature(before)[:common_fields] != _signature(opened)[:common_fields]:
            raise OSError("The auxiliary destination changed during inspection.")
        header = os.read(descriptor, SIGNATURE_BYTES)
        if _signature(os.fstat(descriptor)) != _signature(opened):
            raise OSError("The auxiliary destination changed during inspection.")
    finally:
        os.close(descriptor)
    if _signature(os.lstat(filename)) != _signature(before):
        raise OSError("The auxiliary destination changed during inspection.")
    return header


def ensure_safe_auxiliary_path(filename: str | os.PathLike[str]) -> None:
    """Reject database files and reserved sidecars before any auxiliary write.

    These fixed application paths can contain measurement data even when the
    database has never been selected in qPlot. Unreadable files fail closed.
    """
    filename = os.path.abspath(os.fspath(filename))
    conflict = destination_conflict(filename, _read_header)
    if conflict == "signature":
        raise OSError("The auxiliary destination contains a SQLite database or journal.")
    if conflict == "sidecar":
        raise OSError("The auxiliary destination is reserved for a SQLite sidecar.")
