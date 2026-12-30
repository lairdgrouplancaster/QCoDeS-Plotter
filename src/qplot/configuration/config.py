import json
import math
import os
import stat
import sys
import tempfile
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from importlib.resources import files
from os import makedirs, path
from shutil import copyfileobj

import jsonschema

from qplot._auxiliary_paths import ensure_safe_auxiliary_path
from qplot.diagnostics import log_exception

from .themes import dark, light, pyqt

THEME_KEY = "user_preference.theme"
THEME_CLASSES = {
    "light": light,
    "dark": dark,
    "pyqt": pyqt,
}


def _strict_integer(_checker, instance):
    return isinstance(instance, int) and not isinstance(instance, bool)


def _finite_number(_checker, instance):
    if isinstance(instance, bool) or not isinstance(instance, (int, float)):
        return False
    try:
        return math.isfinite(instance)
    except (OverflowError, TypeError, ValueError):
        return False


_STRICT_TYPE_CHECKER = (
    jsonschema.Draft202012Validator.TYPE_CHECKER
    .redefine("integer", _strict_integer)
    .redefine("number", _finite_number)
    )
StrictConfigValidator = jsonschema.validators.extend(
    jsonschema.Draft202012Validator,
    type_checker=_STRICT_TYPE_CHECKER,
    )


def _reject_json_constant(value):
    raise json.JSONDecodeError(
        f"Non-standard JSON numeric constant {value!r}",
        value,
        0,
        )


def _settings_signature(filename):
    status = os.stat(filename)
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns


_MISSING = object()


@contextmanager
def _settings_publication(filename):
    """Keep another qPlot save out of the final check and atomic replacement."""
    # Lock a stable file, since replacing the settings changes its identity.
    # Never write or unlink the lock file. Closing releases the OS lock even
    # if the application exits unexpectedly.
    lock = os.fspath(filename) + ".lock"
    try:
        ensure_safe_auxiliary_path(lock)
    except PermissionError as error:
        # Windows can deny even a header read while the first byte is locked.
        raise OSError("Could not access the settings lock. Please try again.") from error
    flags = os.O_CREAT | os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(lock, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size or info.st_nlink != 1:
            raise OSError("The settings lock must be an empty regular file.")
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise OSError("Could not lock the settings for saving. Please try again.") from error
        yield
    finally:
        os.close(fd)


class config:
    """
    Class for reading and writing to the config.json file.
    
    **NOTE, config search functions are only set up for 1 level of nested
            dictionaries and will require edits or work arounds after that.
    
    see self.default_file for config location
    
    .config_schema.json control defaults and restrictions on what can be changed
    """
    config_file_name = "config.json"
    schema_file_name = "config_schema.json"
    
    default_path = path.expanduser(
        path.join("~", ".qplot")
        )
    default_file = path.join(default_path, config_file_name)
    default__schema_file = str(files("qplot.configuration") / schema_file_name)
    _unreadable_settings = False
    _invalid_settings_signature = None
    _update_signature = None
    
    def __init__(self):
        self.schema = self.load_config(self.default__schema_file)
        self.startup_warning = None
        
        # Recovery may only replace the file we attempted to load. Another
        # viewer can finish recovery and save preferences during validation.
        original_signature = None
        try:
            original_signature = _settings_signature(self.default_file)
            loaded_config = self.load_config(self.default_file)
        except FileNotFoundError as error:
            # A read can fail with ENOENT even when the settings path still
            # exists (for example, a dangling link). Keep that original.
            try:
                os.lstat(self.default_file)
            except FileNotFoundError:
                pass
            except OSError as stat_error:
                self._recover_unreadable_config(stat_error)
                return
            else:
                self._recover_unreadable_config(error)
                return
            self.config = self.build_default_config()
            self._update_signature = _MISSING
            try:
                self.save_config(self.default_file)
            except OSError as error:
                self._record_startup_persistence_failure(
                    "Could not create default configuration at "
                    f"{self.default_file}",
                    error,
                    )
            finally:
                self._update_signature = None
        except (ValueError, UnicodeDecodeError, RecursionError) as error:
            # JSONDecodeError subclasses ValueError. The decoder also raises
            # ValueError for integer conversion limits and RecursionError for
            # excessive nesting; these concern only the user settings read.
            if original_signature is None:
                self._recover_unreadable_config(error)
                return
            self._recover_invalid_config(error, original_signature)
        except OSError as error:
            self._recover_unreadable_config(error)
        else:
            try:
                if not isinstance(loaded_config, dict):
                    raise jsonschema.ValidationError(
                        "config.json root must be a JSON object"
                    )

                self.validate(loaded_config)
                self.config = loaded_config
            except jsonschema.ValidationError as error:
                self._recover_invalid_config(error, original_signature)
        
    
    def __str__(self) -> str:
        """
        Produces a display similar to how the config.json file looks

        Returns
        -------
        str

        """
        return json.dumps(self.config, indent=4)
    
    
    def __repr__(self):
        return str(self)
    
    
    def dump(self):
        """
        Prints out Information about config.json, including location and all data
        contained inside the file

        """
        print(f"config.json at: {self.default_file} \ncontents:")
        print(str(self))
    
    
    def get(self, key):
        """
        Returns data of at specified key.
        Key must be laid out as a dot (.) seperated path, i.e.
            'GUI.main_frame_size'
        
        Parameters
        ----------
        key : str
            Key of value.

        Raises
        ------
        KeyError
            Key passed was invalid, other not in correct for or key not found.

        Returns
        -------
        out : any
            Value at specified key.

        """
        out = None
        # Get number of nests to look though
        keys = key.split(".")
        if len(keys) == 1:
            out = self.config.get(key)
        elif len(keys) == 2:
            section = self.config.get(keys[0])
            if isinstance(section, dict):
                out = section.get(keys[1])
        else:
            raise KeyError(f"Key length too long, {key}. Please ensure you use a dot (.) seperated key")
        
        # Return value if found
        if out is not None:
            return deepcopy(out) if isinstance(out, (dict, list)) else out
        else:
            raise KeyError(f"Key: {key}, not found. Please ensure you use a dot (.) seperated key")
    
    
    def update(self, key, value):
        """
        Updates value at key location

        Parameters
        ----------
        key : str
            Lookup Key of value.
        value : any
            Value to be changed to.

        Raises
        ------
        jsonschema.exceptions.ValidationError
            Value updated is not allowed under conditions set by schema.
            Either due to incorrect typing or trying to add a new value.

        """
        self.update_many({key: value})


    def update_many(self, values):
        """Validate and persist several values as one configuration update."""

        # Use the same owned snapshot for validation and any disk reconciliation.
        values = deepcopy(values)
        updated_config = self._with_updates(self.config, values)
        # A second running viewer may have saved unrelated preferences since
        # this session started. Only publish the keys edited by this action.
        if self._unreadable_settings or self._invalid_settings_signature is not None:
            self._commit_config(updated_config)
            return
        try:
            signature = _settings_signature(self.default_file)
        except FileNotFoundError:
            if os.path.lexists(self.default_file):
                raise
            self._update_signature = _MISSING
            try:
                self._commit_config(updated_config)
            finally:
                self._update_signature = None
            return

        latest = self.load_config(self.default_file)
        if latest == self.config:
            candidate = updated_config
        else:
            self.validate(latest)
            candidate = self._with_updates(latest, values)
        self._update_signature = signature
        try:
            self._commit_config(candidate)
        finally:
            self._update_signature = None
        # Other windows' changes take effect on restart, just as they would
        # have done without this session's incidental settings save.
        self.config = updated_config


    def _with_updates(self, settings, values):
        updated_config = deepcopy(settings)
        for key, value in values.items():
            keys = key.split(".")
            target = updated_config
            for part in keys[:-1]:
                try:
                    target = target[part]
                except KeyError as err:
                    raise KeyError(
                        f"Key: {key}, not found. Please ensure you use a dot (.) seperated key"
                    ) from err

                if not isinstance(target, dict):
                    raise KeyError(
                        f"Key: {key}, cannot be updated because {part} is not a section"
                    )

            if keys[-1] not in target:
                raise KeyError(
                    f"Key: {key}, not found. Please ensure you use a dot (.) seperated key"
                )
            target[keys[-1]] = value

        self.validate(updated_config)
        return updated_config
    
    
    def load_config(self, path: str):
        """
        Load a config JSON file

        Parameters
        ----------
        path: str
            path to the config file
        
        Return
        ------
        config: dict    
            Returns config file in form of a dictionary
        
        Raises
        ------
        FileNotFoundError: 
            if config is missing

        """
        # Settings are files, not streams. In particular, opening a named pipe
        # for reading can block startup forever before JSON parsing begins.
        # Follow ordinary symlinks as before, but reject special targets.
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise OSError("The configuration source is not a regular file.")
        with open(path, encoding="utf-8") as fp:
            config = json.load(fp, parse_constant=_reject_json_constant)
        return config


    def save_config(self, path: str) -> None:
        """
        Save current config to file at given path.

        Parameters
        ----------
        path: str 
            path of file

        """
        self.validate(self.config)
        ensure_safe_auxiliary_path(path)
        saving_defaults_path = (
            os.path.normcase(os.path.realpath(path))
            == os.path.normcase(os.path.realpath(self.default_file))
        )
        if saving_defaults_path:
            if self._unreadable_settings:
                raise PermissionError(
                    "The original settings could not be read. Check file access "
                    "and restart qPlot before saving settings."
                )
            if self._invalid_settings_signature is not None:
                self._ensure_recovery_backup()
        directory = os.path.dirname(os.path.abspath(path))
        makedirs(directory, exist_ok=True)
        file_mode = None
        try:
            file_mode = stat.S_IMODE(os.stat(path).st_mode)
        except FileNotFoundError:
            # A new settings file has no existing permission mode to preserve.
            pass

        file_descriptor, temporary_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            dir=directory,
            text=True,
            )
        try:
            with os.fdopen(file_descriptor, "w", encoding="utf-8") as fp:
                json.dump(self.config, fp, indent=4, allow_nan=False)
                fp.write("\n")
                fp.flush()
                os.fsync(fp.fileno())
            if file_mode is not None:
                # Windows refuses to replace a read-only target. Keep the
                # private staging file removable when that replacement fails.
                if os.name == "nt":
                    file_mode |= stat.S_IWRITE
                os.chmod(temporary_path, file_mode)
            with _settings_publication(path) if saving_defaults_path else nullcontext():
                ensure_safe_auxiliary_path(path)
                if saving_defaults_path and self._invalid_settings_signature is not None:
                    self._check_invalid_settings_unchanged()
                if saving_defaults_path and self._update_signature is not None:
                    if self._update_signature is _MISSING:
                        changed = os.path.lexists(path)
                    else:
                        changed = _settings_signature(path) != self._update_signature
                    if changed:
                        raise OSError("Settings changed while saving. Please try again.")
                os.replace(temporary_path, path)
            if saving_defaults_path:
                self._invalid_settings_signature = None
            self._sync_config_directory(directory)
        except Exception:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                # The unpublished temporary settings file is already absent.
                pass
            raise


    @staticmethod
    def _sync_config_directory(directory: str) -> None:
        """Persist the rename on platforms that support directory fsync."""

        if os.name == "nt":
            return
        try:
            descriptor = os.open(directory, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(descriptor)
        except OSError:
            # Some filesystems reject directory fsync; the settings file has already
            # been atomically published.
            pass
        finally:
            os.close(descriptor)
            
    
    def reset_to_defaults(self):
        """Validate and persist fresh schema defaults as one settings change."""
        self._commit_config(self.build_default_config())


    def _commit_config(self, candidate):
        """Publish validated settings, restoring the prior state on failure.

        This transaction is for user-requested edits and resets. Startup
        recovery deliberately retains usable defaults even if saving fails.
        """
        had_previous_config = hasattr(self, "config")
        previous_config = getattr(self, "config", {})
        self.config = candidate
        try:
            self.save_config(self.default_file)
        except Exception:
            if had_previous_config:
                self.config = previous_config
            else:
                del self.config
            raise


    def build_default_config(self):
        """Construct and validate a fresh default configuration in memory."""

        config = {}
        for key, val in self.schema["properties"].items():
            config[key] = {
                setting: deepcopy(setting_schema["default"])
                for setting, setting_schema in val["properties"].items()
                }
        self.validate(config)
        return config


    def _recover_invalid_config(self, original_error, original_signature):
        """Use defaults after an invalid config without risking the original."""

        diagnostic = original_error
        if isinstance(original_error, jsonschema.ValidationError):
            # ValidationError.__str__ pretty-prints the rejected instance.
            # Deep, invalid settings must not prevent recovery while logging.
            diagnostic = f"ValidationError: {original_error.message}"
        log_exception(
            f"Invalid configuration at {self.default_file}",
            diagnostic,
            __name__,
            )
        self.config = self.build_default_config()
        self.startup_warning = (
            "Invalid configuration was reset to defaults; the original "
            "settings were backed up."
            )
        self._invalid_settings_signature = original_signature
        try:
            self._ensure_recovery_backup()
        except OSError as error:
            self._record_startup_persistence_failure(
                "Could not back up invalid configuration at "
                f"{self.default_file}",
                error,
                )
            return

        try:
            self.save_config(self.default_file)
        except OSError as error:
            self._record_startup_persistence_failure(
                "Could not replace invalid configuration at "
                f"{self.default_file}",
                error,
                )


    def _check_invalid_settings_unchanged(self):
        if _settings_signature(self.default_file) != self._invalid_settings_signature:
            raise OSError("The original settings changed. Restart qPlot before saving settings.")


    def _ensure_recovery_backup(self):
        """A failed backup must be retried before even incidental settings saves."""
        self._check_invalid_settings_unchanged()
        if not hasattr(self, "invalid_config_backup_file"):
            self.invalid_config_backup_file = self.backup_invalid_config()


    def _recover_unreadable_config(self, original_error):
        """Use defaults without changing a settings file that could not be read."""

        log_exception(
            f"Could not read configuration at {self.default_file}",
            original_error,
            __name__,
            )
        self._unreadable_settings = True
        self.config = self.build_default_config()
        self.startup_warning = (
            "Could not read configuration. Using defaults and preserving the "
            "original settings. Check file access and restart qPlot to save changes."
            )


    def _record_startup_persistence_failure(self, context, error):
        """Log a failed startup write and retain a non-blocking UI warning."""

        log_exception(context, error, __name__)
        self.startup_warning = (
            "Configuration recovery could not be saved; using defaults for "
            "this session."
            )


    def validate(self, candidate):
        """Validate a config with strict Python integer and finite-number types."""

        StrictConfigValidator(self.schema).validate(candidate)


    def schema_for(self, key):
        """Return the JSON-schema node for a supported dotted config key."""

        keys = key.split(".")
        if len(keys) != 2:
            raise KeyError(
                f"Key: {key}, not found. Please ensure you use a dot (.) seperated key"
                )
        try:
            return deepcopy(self.schema["properties"][keys[0]]["properties"][keys[1]])
        except KeyError as err:
            raise KeyError(
                f"Key: {key}, not found. Please ensure you use a dot (.) seperated key"
                ) from err


    def backup_invalid_config(self):
        """
        Copies an invalid config file aside before resetting to defaults.

        """
        ensure_safe_auxiliary_path(self.default_file)
        directory = path.dirname(self.default_file)
        makedirs(directory, exist_ok=True)
        source_stat = os.stat(self.default_file)

        while True:
            backup_file = self.next_invalid_config_backup_file()
            try:
                descriptor = os.open(
                    backup_file,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    stat.S_IMODE(source_stat.st_mode),
                    )
            except FileExistsError:
                continue
            break

        try:
            with (
                os.fdopen(descriptor, "wb") as destination,
                open(self.default_file, "rb") as source,
                ):
                copyfileobj(source, destination)
                destination.flush()
                os.fsync(destination.fileno())
            os.chmod(backup_file, stat.S_IMODE(source_stat.st_mode))
            os.utime(
                backup_file,
                ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns),
                )
        except OSError:
            try:
                os.unlink(backup_file)
            except FileNotFoundError:
                # The failed backup file is already absent; preserve the original backup
                # error.
                pass
            raise
        return backup_file


    def next_invalid_config_backup_file(self):
        """
        Returns a non-existing path for an invalid config backup.

        """
        directory = path.dirname(self.default_file)
        stem, suffix = path.splitext(path.basename(self.default_file))
        candidate = path.join(directory, f"{stem}.invalid{suffix}")
        if not path.lexists(candidate):
            return candidate

        index = 1
        while True:
            candidate = path.join(directory, f"{stem}.invalid.{index}{suffix}")
            if not path.lexists(candidate):
                return candidate
            index += 1

###############################################################################    
#handled functions
    
    @property
    def theme(self):
        """
        Fetches theme data from .themes

        Returns
        -------
        callable
            Returns the class in qplt.configuration.themes coresponding to the
            set config value

        """
        config_theme = self.get(THEME_KEY)
        return THEME_CLASSES[config_theme]
