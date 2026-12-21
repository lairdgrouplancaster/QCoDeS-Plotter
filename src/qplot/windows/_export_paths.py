"""Safe filename approval and publication for user-requested exports."""

from __future__ import annotations

import ntpath
import os
import re
import stat
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from PyQt6 import QtWidgets as qtw

from qplot.datahandling.file_identity import (
    SQLITE_SIDECAR_SUFFIXES,
    DatabaseFileIdentity,
    canonical_database_path,
    database_file_identity,
    logical_database_path,
)

from ._export_names import ExportSuffixPolicy
from ._export_names import normalize_export_path as normalize_export_path
from ._small_dialogs import confirm_action

_DATABASE_ARTIFACT_SUFFIXES = ("", *SQLITE_SIDECAR_SUFFIXES)
_SQLITE_HEADER = b"SQLite format 3\x00"
_SQLITE_ARTIFACT_HEADERS = (
    _SQLITE_HEADER,
    b"\x37\x7f\x06\x82",  # WAL, little-endian checksums
    b"\x37\x7f\x06\x83",  # WAL, big-endian checksums
    b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7",  # rollback journal
)


class UnsafeExportDestinationError(RuntimeError):
    """Raised when an export cannot safely use its selected destination."""


@dataclass(frozen=True, slots=True)
class ProtectedDatabaseFiles:
    """Filesystem names and instances owned by current or retained DB views."""

    logical_paths: frozenset[str] = frozenset()
    resolved_paths: frozenset[str] = frozenset()
    identities: frozenset[DatabaseFileIdentity] = frozenset()

    def merged(self, other: ProtectedDatabaseFiles) -> ProtectedDatabaseFiles:
        """Return the union of two protection observations."""
        return ProtectedDatabaseFiles(
            logical_paths=self.logical_paths | other.logical_paths,
            resolved_paths=self.resolved_paths | other.resolved_paths,
            identities=self.identities | other.identities,
        )


@dataclass(frozen=True, slots=True)
class ExportDestinationTransaction:
    """One exact export target approved against a stable filesystem view."""

    filename: str
    parent_path: str
    parent_identity: tuple[int, ...]
    target_signature: tuple[object, ...] | None
    replacement_confirmed: bool
    protected_database_files: ProtectedDatabaseFiles
    owner: object | None = field(default=None, compare=False, repr=False)
    existing_target_validator: Callable[[str], Any] | None = field(
        default=None,
        compare=False,
        repr=False,
    )
    standalone_database: bool = False

    @property
    def target_existed(self) -> bool:
        """Return whether approval captured an existing target."""
        return self.target_signature is not None

    @property
    def protected_database_identities(self) -> frozenset[DatabaseFileIdentity]:
        """Compatibility view of approval-time protected file identities."""
        return self.protected_database_files.identities

    def __fspath__(self) -> str:
        return self.filename

    def __str__(self) -> str:
        return self.filename

    def check_database_destination(self, *, parent_fd: int | None = None) -> None:
        """A database copy needs a new main and all its sidecar names free."""
        if self.standalone_database:
            if self.target_existed:
                raise UnsafeExportDestinationError("Choose a new database filename.")
            _require_no_sqlite_sidecars(self.filename, parent_fd=parent_fd)

    def validate(self, *, parent_fd: int | None = None) -> None:
        """Revalidate the exact approval without changing filesystem state."""
        _ensure_parent_is_unchanged(self, parent_fd=parent_fd)

        protected_files = self.protected_database_files.merged(
            collect_protected_database_files(self.owner)
        )
        _ensure_target_is_not_protected(
            self.filename, protected_files, parent_fd=parent_fd,
        )
        current_signature = _target_signature(
            self.filename,
            parent_fd=parent_fd,
        )
        if current_signature != self.target_signature:
            raise UnsafeExportDestinationError(
                "The selected file changed while printing or exporting; "
                "it was not replaced."
            )
        if self.target_existed and not self.replacement_confirmed:
            raise UnsafeExportDestinationError(
                "Replacement of the existing export file was not confirmed."
            )
        _run_existing_target_validator(self, current_signature)
        self.check_database_destination(parent_fd=parent_fd)


def choose_export_path(
    parent: qtw.QWidget,
    *,
    caption: str,
    suggested_path: str,
    name_filter: str,
    required_suffix: str,
    replace_title: str,
    file_description: str,
    existing_target_validator: Callable[[str], Any] | None = None,
) -> ExportDestinationTransaction | None:
    """Choose, normalize, and approve the exact path that may be replaced."""
    dialog_options = qtw.QFileDialog.Option.DontConfirmOverwrite
    filename = qtw.QFileDialog.getSaveFileName(
        parent,
        caption,
        suggested_path,
        name_filter,
        options=dialog_options,
    )[0]
    if not filename:
        return None

    filename = normalize_export_path(filename, required_suffix)
    return approve_export_path(
        parent,
        filename,
        replace_title=replace_title,
        file_description=file_description,
        existing_target_validator=existing_target_validator,
    )


def choose_export_path_with_suffixes(
    parent: qtw.QWidget,
    *,
    caption: str,
    suggested_path: str,
    name_filter: str,
    allowed_suffixes: Iterable[str],
    default_suffix: str,
    replace_title: str,
    file_description: str,
    use_chosen_format: bool = False,
) -> ExportDestinationTransaction | None:
    """Approve the final pathname, respecting the format selected in qPlot."""
    policy = ExportSuffixPolicy(tuple(allowed_suffixes), default_suffix)

    dialog_options = qtw.QFileDialog.Option.DontConfirmOverwrite
    filename, selected_filter = qtw.QFileDialog.getSaveFileName(
        parent,
        caption,
        suggested_path,
        name_filter,
        options=dialog_options,
    )
    if not filename:
        return None

    return approve_export_path(
        parent,
        policy.resolve(filename, name_filter if use_chosen_format else selected_filter,
                       match_selected_filter=use_chosen_format),
        replace_title=replace_title,
        file_description=file_description,
    )


def approve_export_path(
    parent: qtw.QWidget,
    filename: str,
    *,
    replace_title: str,
    file_description: str,
    existing_target_validator: Callable[[str], Any] | None = None,
) -> ExportDestinationTransaction | None:
    """Capture one selected path and explicitly confirm its exact target."""
    destination = inspect_export_destination(
        parent,
        os.path.abspath(filename),
        existing_target_validator=existing_target_validator,
    )
    if not destination.target_existed:
        return destination

    confirmed = confirm_action(
        parent,
        replace_title,
        f"{destination.filename} already exists.\n\n"
        f"Replace the existing {file_description}?",
        affirmative="Replace file",
    )
    if not confirmed:
        return None
    return replace(destination, replacement_confirmed=True)


def prepare_export_destination(
    owner: object | None,
    filename: str,
    *,
    replacement_confirmed: bool = False,
    required_suffix: str | None = None,
    existing_target_validator: Callable[[str], Any] | None = None,
    standalone_database: bool = False,
) -> ExportDestinationTransaction:
    """Approve a caller-supplied path without supplying implicit consent."""
    if required_suffix is not None:
        filename = normalize_export_path(filename, required_suffix)
    else:
        filename = os.path.abspath(filename)
    destination = inspect_export_destination(
        owner,
        filename,
        existing_target_validator=existing_target_validator,
        standalone_database=standalone_database,
    )
    if destination.target_existed and not replacement_confirmed:
        raise UnsafeExportDestinationError(
            "Replacement of the existing export file was not confirmed."
        )
    return replace(
        destination,
        replacement_confirmed=bool(
            replacement_confirmed and destination.target_existed
        ),
    )


class StagedExport:
    """An approved output whose serialization may run outside the GUI thread.

    Create, prepare, publish and close on the GUI thread. Only ``write`` runs in a
    worker; its protection checks use the immutable approval observation and
    never inspect Qt objects. Publication repeats all current protections.
    Close only after the writer has returned.
    """

    def __init__(self, destination: ExportDestinationTransaction | str | os.PathLike[str],
                 *, defer: bool = False):
        if not isinstance(destination, ExportDestinationTransaction):
            destination = prepare_export_destination(None, os.fspath(destination))
        self.destination = destination
        self.parent_fd: int | None = None
        self.stage_fd: int | None = None
        self.stage_path = ""
        self.stage_name = ""
        self.stage_identity: tuple[int, ...] | None = None
        self.ready = False
        self.published = False
        self.closed = False
        self._prepared = False
        if not defer:
            self.prepare()

    def prepare(self) -> None:
        """Allocate the active export's stage, rechecking its queued approval."""
        if self.closed:
            raise RuntimeError("The export stage is closed.")
        if self._prepared:
            return
        destination = self.destination
        try:
            self.parent_fd = _open_parent_directory(destination)
            destination.validate(parent_fd=self.parent_fd)
            self.stage_fd, self.stage_path = tempfile.mkstemp(
                prefix=f".{os.path.basename(destination.filename)}.",
                suffix=os.path.splitext(destination.filename)[1] or ".tmp",
                dir=destination.parent_path,
            )
            self.stage_name = os.path.basename(self.stage_path)
            self.stage_identity = _stage_identity(os.fstat(self.stage_fd))
            self._verify()
            self._prepared = True
        except BaseException:
            self.close()
            raise

    def _verify(self, *, worker: bool = False) -> None:
        _verify_owned_stage(
            self.destination, self.stage_path, self.stage_name,
            self.stage_identity, parent_fd=self.parent_fd,
            protected_files=(self.destination.protected_database_files if worker else None),
        )

    def write(self, writer: Callable[[str], Any]) -> Any:
        if self.closed or self.ready or self.stage_fd is None:
            raise RuntimeError("The export stage is not writable.")
        self._verify(worker=True)
        result = writer(self.stage_path)
        if result is False:
            return False
        self._verify(worker=True)
        os.fsync(self.stage_fd)
        os.close(self.stage_fd)
        self.stage_fd = None
        self.ready = True
        return result

    def publish(self, before_publish: Callable[[], Any] | None = None) -> bool:
        if self.closed or not self.ready or self.published:
            raise RuntimeError("The export stage is not ready for publication.")
        if before_publish is not None:
            before_publish()
        self._verify()
        self._clear_hidden_flag()
        publish = (_replace_approved_target if self.destination.target_existed
                   else _publish_new_target)
        publish(
            self.destination, self.stage_path, self.stage_name,
            self.stage_identity, parent_fd=self.parent_fd,
        )
        self.stage_path = ""
        _sync_parent_directory(self.parent_fd)
        if self.destination.standalone_database:
            _verify_published_database(self.destination, self.stage_identity, parent_fd=self.parent_fd)
        self.published = True
        return True

    def _clear_hidden_flag(self) -> None:
        """Prevent a macOS staging-file flag from hiding the published output.

        Finder may mark dot-prefixed stages UF_HIDDEN. Renaming or linking
        keeps that inode flag, even when the final filename has no leading dot.
        Only change the verified private stage, never an existing destination.
        """
        if sys.platform != "darwin":
            return
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(
            self.stage_path if self.parent_fd is None else self.stage_name,
            flags,
            **({} if self.parent_fd is None else {"dir_fd": self.parent_fd}),
        )
        try:
            status = os.fstat(fd)
            if (_stage_identity(status) != self.stage_identity
                    or not stat.S_ISREG(status.st_mode) or status.st_nlink != 1):
                raise UnsafeExportDestinationError(
                    "The private export staging file changed unexpectedly."
                )
            if status.st_flags & stat.UF_HIDDEN:
                # Python exposes only pathname-based chflags on macOS. Use
                # the native descriptor API so a substituted pathname cannot
                # redirect this metadata change onto a measurement database.
                import ctypes

                fchflags = ctypes.CDLL(None, use_errno=True).fchflags
                fchflags.argtypes = (ctypes.c_int, ctypes.c_uint)
                fchflags.restype = ctypes.c_int
                if fchflags(fd, status.st_flags & ~stat.UF_HIDDEN) != 0:
                    error = ctypes.get_errno()
                    raise OSError(error, os.strerror(error), self.stage_path)
        finally:
            os.close(fd)

    def close(self) -> None:
        if self.closed:
            return
        try:
            if self.stage_fd is not None:
                os.close(self.stage_fd)
                self.stage_fd = None
            if self.stage_path:
                _unlink_owned_stage(
                    self.destination, self.stage_path, self.stage_name,
                    self.stage_identity, parent_fd=self.parent_fd,
                )
                self.stage_path = ""
        finally:
            if self.parent_fd is not None:
                os.close(self.parent_fd)
                self.parent_fd = None
            self.closed = True


def write_export_atomically(
    destination: ExportDestinationTransaction | str | os.PathLike[str],
    writer: Callable[[str], Any],
    *,
    before_publish: Callable[[], Any] | None = None,
) -> bool:
    """Synchronously stage and publish one exactly approved output."""
    stage = StagedExport(destination)
    try:
        if stage.write(writer) is False:
            return False
        return stage.publish(before_publish)
    finally:
        stage.close()


def collect_protected_database_files(
    owner: object | None,
) -> ProtectedDatabaseFiles:
    """Collect current and retained DB artifacts without opening SQLite."""
    identities: set[DatabaseFileIdentity] = set()
    database_paths: set[str] = set()

    def add_identity(candidate: object) -> None:
        if isinstance(candidate, tuple) and len(candidate) in {2, 3}:
            try:
                hash(candidate)
            except TypeError:
                return
            identities.add(candidate)  # type: ignore[arg-type]

    def add_identities(candidates: object) -> None:
        add_identity(candidates)
        if isinstance(candidates, (frozenset, set, list)):
            for candidate in candidates:
                add_identity(candidate)

    def add_path(candidate: object) -> None:
        if candidate:
            try:
                database_paths.add(os.path.abspath(os.fspath(candidate)))
            except (TypeError, ValueError):
                # Non-path candidates supply no database filename; destination
                # validation is performed separately.
                pass

    def add_source(candidate: object) -> None:
        if candidate is None:
            return
        if isinstance(candidate, (str, os.PathLike)):
            add_path(candidate)
            return
        add_identity(candidate)
        for attribute in ("database_identity", "identity"):
            try:
                add_identity(getattr(candidate, attribute, None))
            except RuntimeError:
                # A deleted source wrapper cannot supply this identity; continue
                # inspecting the other identity sources.
                pass
        for attribute in (
            "sidecar_identities",
            "sqlite_sidecar_identities",
            "protected_database_identities",
        ):
            try:
                add_identities(getattr(candidate, attribute, None))
            except RuntimeError:
                # A deleted source wrapper cannot supply these identities; continue
                # inspecting the other identity sources.
                pass
        for attribute in (
            "database_path",
            "logical_path",
            "path_to_db",
            "resolved_database_path",
            "resolved_path",
        ):
            try:
                add_path(getattr(candidate, attribute, None))
            except RuntimeError:
                # A deleted source wrapper cannot supply this path; continue inspecting
                # its remaining independent sources.
                pass
        try:
            cache = getattr(candidate, "cache", None)
            cached_dataset = getattr(cache, "_dataset", None)
            add_path(getattr(cached_dataset, "path_to_db", None))
        except RuntimeError:
            # A deleted dataset cache cannot supply metadata; continue inspecting the
            # other database sources.
            pass

    application = qtw.QApplication.instance()
    owners: list[object] = []
    if owner is not None:
        owners.append(owner)
    if application is not None:
        # Do not retain protection observations from hidden, deleted-later Qt
        # test or closed-window objects.  Their filesystem identities may be
        # reused for an unrelated export on filesystems such as ext4.  The
        # active export owner is always included above; other active plot/main
        # windows are top-level and visible.
        for widget in qtw.QApplication.topLevelWidgets():
            try:
                if widget.isVisible():
                    owners.append(widget)
            except RuntimeError:
                # An already deleted Qt window cannot contribute another live database
                # owner.
                pass

    seen_owners: set[int] = set()
    for current_owner in owners:
        if id(current_owner) in seen_owners:
            continue
        seen_owners.add(id(current_owner))
        _collect_owner_database_sources(current_owner, add_source, add_identity)

    logical_paths: set[str] = set()
    resolved_paths: set[str] = set()
    for database_path in database_paths:
        logical_base = logical_database_path(database_path)
        resolved_base = canonical_database_path(logical_base)
        for base_path in {logical_base, resolved_base}:
            for suffix in _DATABASE_ARTIFACT_SUFFIXES:
                artifact_path = f"{base_path}{suffix}"
                logical_paths.add(logical_database_path(artifact_path))
                resolved_paths.add(canonical_database_path(artifact_path))
                identity = database_file_identity(artifact_path)
                if identity is not None:
                    identities.add(identity)

    return ProtectedDatabaseFiles(
        logical_paths=frozenset(logical_paths),
        resolved_paths=frozenset(resolved_paths),
        identities=frozenset(identities),
    )


def _collect_owner_database_sources(
    owner: object,
    add_source: Callable[[object], None],
    add_identity: Callable[[object], None],
) -> None:
    """Inspect the bounded set of qPlot state holders used by its windows."""
    add_source(owner)
    # These references are plain Python state and remain available when a Qt
    # wrapper is retiring; avoid invoking its native attribute lookup here.
    owner_state = getattr(owner, "__dict__", {})
    manager = owner_state.get("_export_task_manager")
    tasks = set(owner_state.get("_export_tasks", ()))
    tasks.update(getattr(manager, "tasks", ()))
    for task in tasks:
        for source in task.source_keys:
            add_source(source)
    for attribute in (
        "_dataset_key",
        "_loaded_database_instance",
        "_database_refresh_instance",
        "_database_load_worker",
        "_database_refresh_worker",
        "_test_database_generation_worker",
        "worker",
    ):
        try:
            add_source(getattr(owner, attribute, None))
        except RuntimeError:
            # Deleted Qt owners cannot supply more paths; continue collecting the
            # remaining independent source attributes.
            pass

    try:
        run_selection = getattr(owner, "run_selection", None)
        if run_selection is not None:
            add_source(run_selection.dataset_key)
    except RuntimeError:
        pass

    try:
        detail_loader = getattr(owner, "_database_detail_loader", None)
        if detail_loader is not None:
            channels = detail_loader.channels
            for channel in (channels.basic, channels.expensive):
                add_source(channel.worker)
                add_source(channel.instance)
    except RuntimeError:
        pass

    for holder_name in ("_dataset_holder", "dataset_holder"):
        try:
            holder = getattr(owner, holder_name, None)
            items = getattr(holder, "items", None)
            if callable(items):
                for dataset_key, dataset_handle in items():
                    add_source(dataset_key)
                    add_source(dataset_handle)
        except (RuntimeError, TypeError):
            # An unavailable/deleted holder cannot supply metadata; continue collecting
            # the remaining database sources.
            pass

    try:
        load_state = getattr(owner, "_database_load_state", None)
    except RuntimeError:
        load_state = None
    if load_state is not None:
        add_source(load_state.load_instance)
        add_source(load_state.abspath)

    try:
        replacement_state = getattr(owner, "_test_database_replacement_state", None)
    except RuntimeError:
        replacement_state = None
    add_source(replacement_state)
    add_source(getattr(replacement_state, "original_instance", None))

    for container_name in ("_plot_workers", "_workers"):
        try:
            container = getattr(owner, container_name, None)
            if isinstance(container, Mapping):
                sources: Iterable[object] = container.values()
            elif isinstance(container, (set, frozenset, list, tuple)):
                sources = container
            else:
                continue
            for source in tuple(sources):
                add_source(source)
        except RuntimeError:
            # Deleted Qt owners cannot supply more paths; continue collecting the other
            # live database owners.
            pass

    try:
        file_textbox = getattr(owner, "fileTextbox", None)
        displayed_path = getattr(file_textbox, "text", None)
        if callable(displayed_path):
            add_source(displayed_path())
    except RuntimeError:
        # A deleted path widget cannot supply metadata; the export destination guard
        # still checks database identity/content.
        pass


def inspect_export_destination(
    owner: object | None,
    filename: str,
    *,
    existing_target_validator: Callable[[str], Any] | None = None,
    standalone_database: bool = False,
) -> ExportDestinationTransaction:
    """Inspect an exact candidate without granting replacement consent."""
    filename = os.path.abspath(filename)
    _ensure_windows_export_path_is_unambiguous(filename)
    parent_path = os.path.dirname(filename)
    try:
        parent_stat = os.stat(parent_path)
    except OSError as err:
        raise UnsafeExportDestinationError(
            "The selected export folder is not available."
        ) from err
    if not stat.S_ISDIR(parent_stat.st_mode):
        raise UnsafeExportDestinationError(
            "The selected export parent is not a folder."
        )
    if not _directory_identity_is_stable(parent_stat):
        raise UnsafeExportDestinationError(
            "The selected export folder has no stable filesystem identity."
        )

    target_signature = _target_signature(filename)
    protected_files = collect_protected_database_files(owner)
    destination = ExportDestinationTransaction(
        filename=filename,
        parent_path=parent_path,
        parent_identity=_directory_identity(parent_stat),
        target_signature=target_signature,
        replacement_confirmed=False,
        protected_database_files=protected_files,
        owner=owner,
        existing_target_validator=existing_target_validator,
        standalone_database=standalone_database,
    )
    destination.check_database_destination()
    _ensure_target_is_not_protected(filename, protected_files)
    if _target_signature(filename) != target_signature:
        raise UnsafeExportDestinationError(
            "The selected export file changed while it was being inspected."
        )
    _run_existing_target_validator(destination, target_signature)
    return destination


def _ensure_target_is_not_protected(
    filename: str,
    protected_files: ProtectedDatabaseFiles,
    *,
    parent_fd: int | None = None,
) -> None:
    logical_path = logical_database_path(filename)
    resolved_path = canonical_database_path(filename)
    protected_paths = (
        protected_files.logical_paths | protected_files.resolved_paths
    )
    protected_aliases = {
        export_path_alias_key(protected_path)
        for protected_path in protected_paths
    }
    if (
        logical_path in protected_paths
        or resolved_path in protected_paths
        or export_path_alias_key(logical_path) in protected_aliases
        or export_path_alias_key(resolved_path) in protected_aliases
    ):
        raise UnsafeExportDestinationError(
            "The selected export path refers to an input database or one of "
            "its SQLite sidecars."
        )

    target_identity = database_file_identity(filename)
    if (
        target_identity is not None
        and target_identity in protected_files.identities
    ):
        raise UnsafeExportDestinationError(
            "The selected export path refers to an input database file."
        )

    # A destination need never have been loaded in qPlot. Conservatively
    # protect every recognizable SQLite file, without opening SQLite or
    # trying to distinguish QCoDeS schemas (which could live only in a WAL).
    header = _read_export_candidate_header(filename, parent_fd=parent_fd)
    if header.startswith(_SQLITE_ARTIFACT_HEADERS):
        raise UnsafeExportDestinationError(
            "The selected export path refers to a SQLite database or journal; "
            "export replacement cannot overwrite database files."
        )
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        if filename.casefold().endswith(suffix):
            database_path = filename[:-len(suffix)]
            if _read_export_candidate_header(
                database_path, parent_fd=parent_fd,
            ).startswith(_SQLITE_HEADER):
                raise UnsafeExportDestinationError(
                    "The selected export path is reserved for a SQLite "
                    "database sidecar."
                )


def _read_export_candidate_header(
    filename: str,
    *,
    parent_fd: int | None,
) -> bytes:
    """Read at most 16 bytes from a stable regular file, physically read-only.

    No SQLite connection, locks, schema traversal, recovery, or sidecar
    creation is involved. Unreadable or changing candidates fail closed.
    NONBLOCK and the regular-file checks avoid waiting on a substituted FIFO.
    The same bounded inspection also handles a sidecar's associated main file.
    """
    signature = _target_signature(filename, parent_fd=parent_fd)
    if signature is None:
        return b""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(
            filename if parent_fd is None else os.path.basename(filename),
            flags,
            **({} if parent_fd is None else {"dir_fd": parent_fd}),
        )
        try:
            opened = os.fstat(fd)
            stat_fields = (
                "st_dev", "st_ino", "st_mode", "st_nlink", "st_size",
                "st_mtime_ns", "st_ctime_ns",
            )
            opened_signature = tuple(int(getattr(opened, field)) for field in stat_fields)
            # On Windows, lstat may report CreationTime as ctime while
            # fstat reports ChangeTime. Compare their common fields, then
            # retain the full timestamps in each API's before/after checks.
            common_fields = 6 if os.name == "nt" else 7
            if opened_signature[:common_fields] != signature[:common_fields]:
                raise UnsafeExportDestinationError(
                    "The selected export file changed while it was being inspected."
                )
            header = os.read(fd, len(_SQLITE_HEADER))
            after_read = os.fstat(fd)
            if tuple(int(getattr(after_read, field)) for field in stat_fields) != opened_signature:
                raise UnsafeExportDestinationError(
                    "The selected export file changed while it was being inspected."
                )
        finally:
            os.close(fd)
    except OSError as err:
        raise UnsafeExportDestinationError(
            "The selected export file could not be inspected safely."
        ) from err
    if _target_signature(filename, parent_fd=parent_fd) != signature:
        raise UnsafeExportDestinationError(
            "The selected export file changed while it was being inspected."
        )
    return header


def export_path_alias_key(filename: str) -> str:
    """Return a conservative key for case/Unicode-equivalent path aliases.

    ``normcase`` alone does not model case-insensitive macOS volumes, and
    APFS/HFS resolve canonically equivalent NFC/NFD names to the same entry.
    Treating those spellings as aliases on every platform may reject a rare
    legitimate export on a case-sensitive filesystem, but it cannot let an
    export create an input database's currently absent SQLite sidecar.
    """
    return unicodedata.normalize("NFC", filename).casefold()


def _directory_identity(file_stat: os.stat_result) -> tuple[int, ...]:
    """Return fields stable while entries inside a directory are modified."""
    birthtime_ns = int(getattr(file_stat, "st_birthtime_ns", 0) or 0)
    if not birthtime_ns:
        birthtime = getattr(file_stat, "st_birthtime", None)
        if birthtime is not None:
            birthtime_ns = round(float(birthtime) * 1_000_000_000)
    return (
        int(file_stat.st_dev),
        int(file_stat.st_ino),
        int(file_stat.st_mode),
        birthtime_ns,
    )


def _directory_identity_is_stable(file_stat: os.stat_result) -> bool:
    """Return whether a directory observation can detect replacement."""
    return bool(
        int(getattr(file_stat, "st_ino", 0) or 0)
        or int(getattr(file_stat, "st_birthtime_ns", 0) or 0)
        or getattr(file_stat, "st_birthtime", None)
    )


def _entry_stat(
    filename: str,
    *,
    parent_fd: int | None,
) -> os.stat_result | None:
    """Inspect a name without following its final link. Only absence is safe."""
    try:
        if parent_fd is None:
            return os.lstat(filename)
        return os.stat(os.path.basename(filename), dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as err:
        raise UnsafeExportDestinationError(
            "The selected export file could not be inspected safely."
        ) from err


def _require_no_sqlite_sidecars(filename: str, *, parent_fd: int | None) -> None:
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        if _entry_stat(filename + suffix, parent_fd=parent_fd) is not None:
            raise UnsafeExportDestinationError("Choose a new filename without existing SQLite sidecars.")


def _target_signature(
    filename: str,
    *,
    parent_fd: int | None = None,
) -> tuple[object, ...] | None:
    """Capture an existing ordinary target without following its final link."""
    file_stat = _entry_stat(filename, parent_fd=parent_fd)
    if file_stat is None:
        return None
    if stat.S_ISLNK(file_stat.st_mode):
        raise UnsafeExportDestinationError(
            "Symbolic-link export destinations are not supported."
        )
    if not stat.S_ISREG(file_stat.st_mode):
        raise UnsafeExportDestinationError(
            "The selected export destination is not a regular file."
        )
    if int(file_stat.st_nlink) != 1:
        raise UnsafeExportDestinationError(
            "Hard-linked export destinations are not supported."
        )

    inode = int(getattr(file_stat, "st_ino", 0) or 0)
    stable_identity: DatabaseFileIdentity | None
    if inode:
        stable_identity = (int(file_stat.st_dev), inode)
    else:
        stable_identity = database_file_identity(filename)
    if stable_identity is None:
        raise UnsafeExportDestinationError(
            "The selected export file has no stable filesystem identity."
        )

    return (
        int(file_stat.st_dev),
        inode,
        int(file_stat.st_mode),
        int(file_stat.st_nlink),
        int(file_stat.st_size),
        int(file_stat.st_mtime_ns),
        int(file_stat.st_ctime_ns),
        stable_identity,
    )


def _run_existing_target_validator(
    destination: ExportDestinationTransaction,
    current_signature: tuple[object, ...] | None,
) -> None:
    validator = destination.existing_target_validator
    if current_signature is None or validator is None:
        return
    try:
        result = validator(destination.filename)
    except UnsafeExportDestinationError:
        raise
    except Exception as err:
        raise UnsafeExportDestinationError(
            "The existing export file could not be validated safely."
        ) from err
    if result is False:
        raise UnsafeExportDestinationError(
            "The existing export file did not match the selected format."
        )
    if _target_signature(destination.filename) != current_signature:
        raise UnsafeExportDestinationError(
            "The selected export file changed while it was being inspected."
        )


def _ensure_parent_is_unchanged(
    destination: ExportDestinationTransaction,
    *,
    parent_fd: int | None,
) -> None:
    try:
        current_parent = os.stat(destination.parent_path)
    except OSError as err:
        raise UnsafeExportDestinationError(
            "The selected folder changed while printing or exporting."
        ) from err
    if (
        not stat.S_ISDIR(current_parent.st_mode)
        or not _directory_identity_is_stable(current_parent)
        or _directory_identity(current_parent) != destination.parent_identity
    ):
        raise UnsafeExportDestinationError(
            "The selected folder changed while printing or exporting."
        )
    if parent_fd is not None:
        try:
            opened_parent = os.fstat(parent_fd)
        except OSError as err:
            raise UnsafeExportDestinationError(
                "The selected export folder is no longer available."
            ) from err
        if _directory_identity(opened_parent) != destination.parent_identity:
            raise UnsafeExportDestinationError(
                "The selected folder changed while printing or exporting."
            )


def _ensure_windows_export_path_is_unambiguous(filename: str) -> None:
    """Reject Win32 spellings that alias or attach streams to another file."""
    if os.name != "nt":
        return

    _drive, tail = ntpath.splitdrive(filename)
    components = tuple(
        component
        for component in re.split(r"[\\/]", tail)
        if component
    )
    reserved_names = {"con", "prn", "aux", "nul", "conin$", "conout$"}
    reserved_names.update(f"com{number}" for number in range(1, 10))
    reserved_names.update(f"lpt{number}" for number in range(1, 10))

    for component in components:
        if component.endswith((" ", ".")) or ":" in component:
            raise UnsafeExportDestinationError(
                "Ambiguous Windows export paths and alternate data streams "
                "are not supported."
            )
        device_name = component.split(".", 1)[0].casefold()
        if device_name in reserved_names:
            raise UnsafeExportDestinationError(
                "Windows device-name export destinations are not supported."
            )


def _open_parent_directory(
    destination: ExportDestinationTransaction,
) -> int | None:
    flags = os.O_RDONLY
    flags |= getattr(os, "O_DIRECTORY", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        parent_fd = os.open(destination.parent_path, flags)
    except OSError as err:
        if os.name == "nt":
            return None
        raise UnsafeExportDestinationError(
            "The selected export folder could not be anchored safely."
        ) from err
    try:
        _ensure_parent_is_unchanged(destination, parent_fd=parent_fd)
    except Exception:
        os.close(parent_fd)
        raise
    return parent_fd


def _stage_identity(file_stat: os.stat_result) -> tuple[int, ...] | None:
    inode = int(getattr(file_stat, "st_ino", 0) or 0)
    birthtime_ns = int(getattr(file_stat, "st_birthtime_ns", 0) or 0)
    if not birthtime_ns:
        birthtime = getattr(file_stat, "st_birthtime", None)
        if birthtime is not None:
            birthtime_ns = round(float(birthtime) * 1_000_000_000)
    if not inode and not birthtime_ns:
        return None
    return (
        int(file_stat.st_dev),
        inode,
        stat.S_IFMT(int(file_stat.st_mode)),
        birthtime_ns,
    )


def _stage_path_stat(
    stage_path: str,
    stage_name: str,
    *,
    parent_fd: int | None,
) -> os.stat_result | None:
    try:
        if parent_fd is None:
            return os.lstat(stage_path)
        return os.stat(
            stage_name,
            dir_fd=parent_fd,
            follow_symlinks=False,
        )
    except OSError:
        return None


def _stage_database_identity(
    stage_path: str,
    stage_stat: os.stat_result,
) -> DatabaseFileIdentity | None:
    inode = int(getattr(stage_stat, "st_ino", 0) or 0)
    if inode:
        return (int(stage_stat.st_dev), inode)
    return database_file_identity(stage_path)


def _stage_refers_to_protected_database(
    destination: ExportDestinationTransaction,
    stage_path: str,
    stage_stat: os.stat_result,
    *,
    protected_files: ProtectedDatabaseFiles | None = None,
) -> bool:
    if protected_files is None:
        protected_files = destination.protected_database_files.merged(
            collect_protected_database_files(destination.owner)
        )
    stage_database_identity = _stage_database_identity(stage_path, stage_stat)
    return (
        stage_database_identity is None
        or stage_database_identity in protected_files.identities
    )


def _verify_owned_stage(
    destination: ExportDestinationTransaction,
    stage_path: str,
    stage_name: str,
    stage_identity: tuple[int, ...] | None,
    *,
    parent_fd: int | None,
    protected_files: ProtectedDatabaseFiles | None = None,
) -> None:
    if stage_identity is None:
        raise UnsafeExportDestinationError(
            "The private export staging file has no stable identity."
        )
    _ensure_parent_is_unchanged(destination, parent_fd=parent_fd)
    stage_stat = _stage_path_stat(
        stage_path,
        stage_name,
        parent_fd=parent_fd,
    )
    if stage_stat is None or _stage_identity(stage_stat) != stage_identity:
        raise UnsafeExportDestinationError(
            "The private export staging file changed unexpectedly."
        )
    if not stat.S_ISREG(stage_stat.st_mode) or int(stage_stat.st_nlink) != 1:
        raise UnsafeExportDestinationError(
            "The private export staging target is not an unlinked regular file."
        )
    if _stage_refers_to_protected_database(
        destination,
        stage_path,
        stage_stat,
        protected_files=protected_files,
    ):
        raise UnsafeExportDestinationError(
            "The private export staging file refers to an input database."
        )


def _replace_approved_target(
    destination: ExportDestinationTransaction,
    stage_path: str,
    stage_name: str,
    stage_identity: tuple[int, ...] | None,
    *,
    parent_fd: int | None,
) -> None:
    # Keep the target/protection check in the publication helper so no qPlot
    # callback or format-specific code can sit between it and the rename.
    destination.validate(parent_fd=parent_fd)
    _verify_owned_stage(
        destination,
        stage_path,
        stage_name,
        stage_identity,
        parent_fd=parent_fd,
    )
    if not destination.replacement_confirmed:
        raise UnsafeExportDestinationError(
            "Replacement of the existing export file was not confirmed."
        )
    if parent_fd is None:
        os.replace(stage_path, destination.filename)
    else:
        os.replace(
            stage_name,
            os.path.basename(destination.filename),
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
        )


def _publish_new_target(
    destination: ExportDestinationTransaction,
    stage_path: str,
    stage_name: str,
    stage_identity: tuple[int, ...] | None,
    *,
    parent_fd: int | None,
) -> None:
    """Publish with atomic no-clobber semantics for an absent approval."""
    destination.validate(parent_fd=parent_fd)
    _verify_owned_stage(
        destination,
        stage_path,
        stage_name,
        stage_identity,
        parent_fd=parent_fd,
    )
    # Stage verification consults active owners. Recheck siblings after
    # those callbacks, immediately before the no-clobber operation.
    destination.check_database_destination(parent_fd=parent_fd)
    try:
        if os.name == "nt":
            # Win32 rename is atomic and refuses an existing destination. It
            # also supports FAT/exFAT volumes where hard links are unavailable.
            os.rename(stage_path, destination.filename)
        elif parent_fd is None:
            os.link(stage_path, destination.filename, follow_symlinks=False)
        else:
            os.link(
                stage_name,
                os.path.basename(destination.filename),
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
                follow_symlinks=False,
            )
    except FileExistsError as err:
        raise UnsafeExportDestinationError(
            "The selected export file appeared before publication; it was "
            "not replaced."
        ) from err
    except OSError as err:
        raise UnsafeExportDestinationError(
            "The new export could not be published with no-clobber semantics."
        ) from err

    _unlink_owned_stage(
        destination,
        stage_path,
        stage_name,
        stage_identity,
        parent_fd=parent_fd,
    )


def _verify_published_database(
    destination: ExportDestinationTransaction,
    stage_identity: tuple[int, ...] | None,
    *,
    parent_fd: int | None,
) -> None:
    """Fail closed if the new main or its siblings changed during publication."""
    try:
        _ensure_parent_is_unchanged(destination, parent_fd=parent_fd)
        main = _entry_stat(destination.filename, parent_fd=parent_fd)
        if (main is None or stage_identity is None or _stage_identity(main) != stage_identity
                or not stat.S_ISREG(main.st_mode) or main.st_nlink != 1):
            raise UnsafeExportDestinationError("The new database file changed during publication.")
        _require_no_sqlite_sidecars(destination.filename, parent_fd=parent_fd)
    except UnsafeExportDestinationError as error:
        # A public main may already be in use or have changed again.
        # A pathname unlink cannot be conditional on the identity we saw.
        raise UnsafeExportDestinationError(
            "Could not verify the standalone database after publication. "
            "Do not open or share this copy. Leave the files in place and "
            "export again under a different name."
        ) from error


def _unlink_owned_stage(
    destination: ExportDestinationTransaction,
    stage_path: str,
    stage_name: str,
    stage_identity: tuple[int, ...] | None,
    *,
    parent_fd: int | None,
) -> None:
    """Unlink only the exact private entry created by this transaction."""
    if stage_identity is None:
        return
    current_stat = _stage_path_stat(
        stage_path,
        stage_name,
        parent_fd=parent_fd,
    )
    if current_stat is None or _stage_identity(current_stat) != stage_identity:
        return
    if _stage_refers_to_protected_database(
        destination,
        stage_path,
        current_stat,
    ):
        return
    try:
        if parent_fd is None:
            current_parent = os.stat(destination.parent_path)
            if _directory_identity(current_parent) != destination.parent_identity:
                return
            os.unlink(stage_path)
        else:
            os.unlink(stage_name, dir_fd=parent_fd)
    except FileNotFoundError:
        # The owned export stage is already absent; no further unlink is needed.
        pass
    except OSError:
        # Leaving an untrusted or unverifiable private entry is safer than
        # unlinking a pathname that may now refer to another file instance.
        pass


def _sync_parent_directory(parent_fd: int | None) -> None:
    if parent_fd is None:
        return
    try:
        os.fsync(parent_fd)
    except OSError:
        # Some filesystems reject directory fsync; the guarded atomic export publication
        # has already completed.
        pass
