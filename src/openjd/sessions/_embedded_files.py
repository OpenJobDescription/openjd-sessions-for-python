# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.

import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from shutil import chown
from tempfile import mkstemp
from typing import Any, Generator, Optional, cast

from openjd.model import SymbolTable, FormatStringError
from openjd.model.v2023_09 import EmbeddedFileText as EmbeddedFileText_2023_09
from openjd.model.v2023_09 import (
    ValueReferenceConstants as ValueReferenceConstants_2023_09,
)
from ._logging import LoggerAdapter, LogExtraInfo, LogContent
from ._session_user import PosixSessionUser, SessionUser, WindowsSessionUser
from ._types import EmbeddedFilesListType, EmbeddedFileType

from ._windows_permission_helper import WindowsPermissionHelper
from ._os_checker import is_windows

if is_windows():
    from ._win32._helpers import get_process_user  # type: ignore
else:
    import grp

__all__ = ("EmbeddedFilesScope", "EmbeddedFiles")


@contextmanager
def _open_context(*args: Any, **kwargs: Any) -> Generator[int, None, None]:
    fd = os.open(*args, **kwargs)
    try:
        yield fd
    finally:
        os.close(fd)


# Regex to match LF not preceded by CR (for CRLF conversion)
_LF_NOT_CRLF = re.compile(r"(?<!\r)\n")


def _convert_line_endings(data: str, end_of_line: Optional[str]) -> str:
    """Convert line endings based on the specified mode.

    Args:
        data: The string data to convert
        end_of_line: One of None, "AUTO", "LF", or "CRLF"

    Returns:
        The data with converted line endings
    """
    if end_of_line is None or end_of_line == "AUTO":
        # AUTO: use OS native line endings
        if os.name == "nt":
            # Windows: ensure CRLF
            return _LF_NOT_CRLF.sub("\r\n", data)
        # POSIX: ensure LF
        return data.replace("\r\n", "\n")
    elif end_of_line == "LF":
        return data.replace("\r\n", "\n")
    elif end_of_line == "CRLF":
        return _LF_NOT_CRLF.sub("\r\n", data)
    return data


def chown_group(path: Path, group: str) -> None:
    """Set ``path``'s group ownership, reporting failure as ``OSError``.

    ``shutil.chown`` raises ``LookupError`` when the group name does not resolve,
    and ``LookupError`` is neither ``OSError`` nor ``ValueError``. Every handler
    around a file-materialization or session-directory failure in this package
    catches some combination of ``OSError``/``ValueError``/``RuntimeError``, so an
    unknown group escaped all of them and surfaced as a bare ``LookupError`` out
    of the public Session API. ``PosixSessionUser`` does not validate its
    ``group``, so a caller only has to pass a group that does not exist.

    Translated here, at the two call sites, rather than by widening each handler:
    a group that cannot be resolved *is* a failure to change ownership, the
    callers already treat that as ``OSError``, and this way a handler added later
    is covered without anyone having to remember.
    """
    try:
        chown(path, group=group)
    except LookupError as err:
        raise OSError(f"Could not set the group of {str(path)} to '{group}': {err}") from err


def fchown_group(fd: int, path: Path, group: str) -> None:
    """Set the group ownership of the open file ``fd``, reporting failure as ``OSError``.

    The descriptor counterpart of :func:`chown_group`. Changing ownership through
    the descriptor applies to the inode that was opened and validated, whereas a
    by-path change resolves the name again and follows whatever a symlink placed
    there in the meantime points at. ``path`` is used only in the error message.

    ``grp.getgrnam`` raises ``KeyError`` (a ``LookupError``) for an unknown group;
    it is translated to ``OSError`` for the same reason as in :func:`chown_group`.

    POSIX only.
    """
    try:
        gid = grp.getgrnam(group).gr_gid  # type: ignore
    except KeyError as err:
        raise OSError(f"Could not set the group of {str(path)} to '{group}': {err}") from err
    os.fchown(fd, -1, gid)  # type: ignore


def _unsupported_embedded_file_model(file: EmbeddedFileType) -> RuntimeError:
    """The error for an embedded file from a schema this class does not implement.

    Returned rather than raised so that call sites can keep the
    ``if not isinstance(...): raise`` shape, which narrows the type for mypy
    exactly as an ``assert isinstance`` did while still being enforced under
    ``python -O`` (R5-6). These three checks are genuine runtime invariants, not
    type-checker narrowing: with them stripped, the call sites would read
    ``.filename``/``.data``/``.runnable`` off an object of an unknown shape and
    materialize a file from whatever they happened to find, instead of stopping.

    When a new schema version is added, this is the seam that grows the
    per-version dispatch.
    """
    return RuntimeError(
        f"Unsupported embedded file model '{type(file).__name__}'. This runtime implements the "
        "2023-09 schema only."
    )


def _validate_embedded_filename(filename: str) -> None:
    """Validate that an embedded file's ``filename`` is a single path component
    (a basename) with no directory pathing, as required by the OpenJD
    specification (the ``<Filename>`` type).

    This rejects path-traversal vectors -- parent references (``..``), path
    separators, absolute paths, and (on Windows) drive-letter or UNC prefixes --
    so that the file is always materialized inside the session directory. The
    check uses the host operating system's path rules: ``Path(...).name`` is
    host-flavored, and this runtime always runs on the host that materializes
    the file. The OS-agnostic, fail-closed check (which cannot know the target
    fleet's OS) is performed earlier, at job-submission time, by openjd-model;
    this is the last line of defense before the write.

    Note: pathlib treats ``..`` as a valid single path component (its ``.name``
    is ``".."``), so it must be rejected explicitly.

    Raises:
        ValueError: if ``filename`` is not a valid basename.
    """
    if not filename or filename in (os.curdir, os.pardir) or Path(filename).name != filename:
        raise ValueError(
            f"Embedded file filename {filename!r} must be a basename with no "
            "directory path components (for example 'script.sh', not "
            "'dir/script.sh', '../script.sh', or '/abs/script.sh')"
        )


def _open_parent_directory_posix(directory: Path) -> int:
    """Open ``directory`` for use as ``dir_fd`` after confirming it is a real
    directory owned by this process.

    The destination's directory can sit inside the session directory, which the
    job user can write to, so the directory entry itself could be replaced with a
    symlink to a directory elsewhere. ``O_NOFOLLOW`` refuses that at the open, and
    the owner check refuses a directory someone else created. Opening the file
    relative to this descriptor then pins the directory for the rest of the write.

    Raises:
        OSError: if the directory cannot be opened, is not a directory, or is
            owned by another user.
    """
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)  # type: ignore
    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"Refusing to write into {str(directory)}: it is not a directory")
        this_uid = os.geteuid()  # type: ignore
        if st.st_uid != this_uid:
            raise OSError(
                f"Refusing to write into {str(directory)}: it is owned by uid {st.st_uid}, "
                f"not by this process' uid ({this_uid})"
            )
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd


def _validate_opened_file_posix(fd: int, filename: Path) -> None:
    """Confirm that the opened destination is a file this process may rewrite.

    Runs before any byte is written or truncated. Opening without ``O_TRUNC`` and
    checking here first is what keeps a rejected file intact: ``O_TRUNC`` would
    empty whatever the name resolved to before there was a descriptor to inspect.

    - Not a regular file: a FIFO or device node planted at the path.
    - More than one link: a hard link to a file elsewhere. ``O_NOFOLLOW`` does not
      apply to hard links, and the other name may be a file this process owns, so
      the owner check below would not catch it.
    - Owned by another uid: a file someone else created at the path.

    Raises:
        OSError: if any of the above holds.
    """
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"Refusing to write {str(filename)}: it is not a regular file")
    if st.st_nlink != 1:
        raise OSError(
            f"Refusing to write {str(filename)}: it has {st.st_nlink} hard links, expected 1"
        )
    this_uid = os.geteuid()  # type: ignore
    if st.st_uid != this_uid:
        raise OSError(
            f"Refusing to write {str(filename)}: it is owned by uid {st.st_uid}, "
            f"not by this process' uid ({this_uid})"
        )


def write_file_for_user(
    filename: Path,
    data: str,
    user: Optional[SessionUser],
    additional_permissions: int = 0,
    end_of_line: Optional[str] = None,
) -> None:
    # File should only be r/w by the owner, by default

    # flags:
    #  O_WRONLY - open for writing
    #  O_CREAT - create if it does not exist
    #  O_TRUNC - (Windows only) truncate the file. If we overwrite an existing
    #            file, then we need to clear its contents. On POSIX the file is
    #            instead truncated with ftruncate() after the opened file has been
    #            validated, so that a rejected file is never emptied.
    #  O_BINARY - (Windows only) prevent automatic \n to \r\n conversion
    #  O_NOFOLLOW - (POSIX only) refuse to open the final path component if it
    #            is a symbolic link. This prevents a symlink planted at the
    #            destination (e.g. by the queue-configured job user, which
    #            shares the session directory) from redirecting this write to a
    #            file outside the session directory. O_NOFOLLOW only guards the
    #            final component, so it is paired with the basename validation
    #            and containment check performed before the write.
    #  O_NONBLOCK - (POSIX only) do not wait for a reader if the path is a FIFO.
    #            Without it, a FIFO planted at the destination blocks the open
    #            forever. A FIFO that does have a reader opens, and is then
    #            rejected because it is not a regular file. O_NONBLOCK has no
    #            effect on writes to a regular file.
    #  O_EXCL (intentionally not present) - fail if file exists
    #    - We exclude this 'cause we expect to be writing the same embedded file
    #      into the same location repeatedly with different contents as we run
    #      multiple Tasks in the same Session.
    #    - O_NOFOLLOW is used instead of O_EXCL to block symlink redirection
    #      while still allowing the file to be rewritten across Tasks.
    flags = os.O_WRONLY | os.O_CREAT
    if os.name != "posix":
        flags |= os.O_TRUNC
    # On Windows, use O_BINARY to prevent automatic line ending conversion
    # since we handle line endings explicitly via _convert_line_endings
    flags |= getattr(os, "O_BINARY", 0)
    # O_NOFOLLOW is not defined on Windows; getattr(..., 0) makes this a no-op there.
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    # mode:
    #  S_IRUSR - Read by owner
    #  S_IWUSR - Write by owner
    mode = stat.S_IRUSR | stat.S_IWUSR | (additional_permissions & stat.S_IRWXU)
    converted_data = _convert_line_endings(data, end_of_line)

    if os.name == "posix":
        # Every check and every ownership or mode change below goes through a
        # descriptor. The session directory is writable by the job user, so a
        # by-path call made after the open would resolve the name again and
        # follow whatever had been put there in the meantime.
        dir_fd = _open_parent_directory_posix(filename.parent)
        try:
            with _open_context(filename.name, flags, mode=mode, dir_fd=dir_fd) as fd:
                # Validate before truncating, so a rejected file keeps its contents.
                _validate_opened_file_posix(fd, filename)
                os.ftruncate(fd, 0)
                os.write(fd, converted_data.encode("utf-8"))

                if user is not None:
                    user = cast(PosixSessionUser, user)
                    # Set the group of the file
                    fchown_group(fd, filename, user.group)
                    # Update the permissions to include the group after the group is changed
                    # Note: Only after changing group for security in case the group-ownership
                    # change fails. fchown_group raises on failure, so the group bits are never
                    # added to a file still owned by the original group.
                    mode |= stat.S_IRGRP | stat.S_IWGRP | (additional_permissions & stat.S_IRWXG)

                # The file may have already existed before calling this function (e.g. created
                # by mkstemp) so unconditionally set the file permissions to ensure that
                # additional_permissions are set.
                os.fchmod(fd, mode)  # type: ignore
        finally:
            os.close(dir_fd)
        return

    with _open_context(filename, flags, mode=mode) as fd:
        os.write(fd, converted_data.encode("utf-8"))

    if os.name == "nt":
        if user is not None:
            user = cast(WindowsSessionUser, user)
            process_user = get_process_user()
            WindowsPermissionHelper.set_permissions(
                str(filename),
                principals_full_control=[process_user],
                principals_modify_access=[user.user],
            )


class EmbeddedFilesScope(Enum):
    """What scope of Script a given set of files is for.
    This dictates what prefix is used in format string variables
    """

    STEP = "step"
    ENV = "environment"


@dataclass(frozen=True)
class _FileRecord:
    symbol: str
    filename: Path
    file: EmbeddedFileType


# Note: "EmbeddedFiles" is currently "Attachments" in the Open Job Description template, but that
# will be changing to "EmbeddedFiles" to eliminate potential confusion with job bundle's
# "attachments"
class EmbeddedFiles:
    """Functionality for materializing a Script's Embedded Files to disk, and
    adding their values to a SymbolTable for use in the Script's Actions.
    """

    def __init__(
        self,
        *,
        logger: LoggerAdapter,
        scope: EmbeddedFilesScope,
        session_files_directory: Path,
        user: Optional[SessionUser] = None,
    ) -> None:
        """
        Arguments:
            logger (LoggerAdapter): Logger to send any logging messages to (e.g. errors).
            scope (EmbeddedFilesKind): The scope of the embedded files (used to determine
                value reference prefix in Format Strings).
            session_files_directory (Path): Directory within which to materialize the files to disk.
            user (Optional[SessionUser]): A group that will own the created files.
                The group rw bits will be set on the file if this option is supplied.
                Defaults to current user.
        """
        self._logger = logger
        self._scope = scope
        self._target_directory = session_files_directory
        self._user = user

    def materialize(self, files: EmbeddedFilesListType, symtab: SymbolTable) -> None:
        records = self.allocate_file_paths(files, symtab)
        self.write_file_contents(records, symtab)

    def allocate_file_paths(
        self, files: EmbeddedFilesListType, symtab: SymbolTable
    ) -> list[_FileRecord]:
        """Allocate the on-disk paths for the embedded files and define their
        ``Env.File.*``/``Task.File.*`` symbols in ``symtab``, without writing
        the file contents.

        Splitting allocation from :meth:`write_file_contents` lets the runner
        evaluate EXPR ``let`` bindings between the two phases (RFC 0005): a
        file's *path* never depends on ``let`` values (``filename`` is a plain
        string), so the ``Env.File.*``/``Task.File.*`` symbols are available
        to the bindings, while a file's ``data`` is written afterwards so it
        can reference let-bound values. Mirrors the openjd-rs runners.
        """
        self._log_scoped("Allocating embedded file paths for")
        records = self.allocate_records(files)
        self._define_symbols(records, symtab)
        return records

    def allocate_records(self, files: EmbeddedFilesListType) -> list["_FileRecord"]:
        """Allocate the on-disk paths for the embedded files, without logging
        or defining any symbols.

        Used by the Session to pre-allocate a wrap environment's file records
        once (RFC 0008); each wrap-hook invocation then defines the symbols
        and logs through :meth:`register_file_paths` against its own symbol
        table.

        Raises:
            RuntimeError: If a file path could not be allocated.
        """
        try:
            records = list[_FileRecord]()
            # Generate the symbol table values and filenames
            for file in files:
                # Raises: OSError
                symbol, filename = self._get_symtab_entry(file)
                records.append(_FileRecord(symbol=symbol, filename=filename, file=file))
            return records
        except (OSError, ValueError) as err:
            raise RuntimeError(f"Could not write embedded file: {err}")

    def register_file_paths(self, records: list["_FileRecord"], symtab: SymbolTable) -> None:
        """Define the ``Env.File.*``/``Task.File.*`` symbols in ``symtab``
        for already-allocated records, without allocating new paths.

        Used to reuse a wrap environment's embedded-file records across
        wrap-hook invocations (RFC 0008): the on-disk paths are allocated
        once so the symbols stay stable and unnamed files do not accumulate,
        while the contents are re-resolved and rewritten per invocation via
        :meth:`write_file_contents`.
        """
        self._log_scoped("Reusing embedded file paths for")
        self._define_symbols(records, symtab)

    def _log_scoped(self, message: str) -> None:
        """Log ``message`` qualified by this collection's scope.

        The phase messages are kept accurate on purpose: allocation reserves
        paths, registration only defines symbols, and only
        :meth:`write_file_contents` writes content.
        """
        scope = "Environment" if self._scope == EmbeddedFilesScope.ENV else "Task"
        self._logger.info(f"{message} {scope}.")

    def _define_symbols(self, records: list["_FileRecord"], symtab: SymbolTable) -> None:
        # Add symbols to the symbol table. For EXPR evaluation the
        # Env.File.*/Task.File.* symbols are host-format path values
        # (property access like `.parent` works), matching openjd-rs;
        # the legacy (non-EXPR) interpolation path ignores the type and
        # keeps the string form.
        for record in records:
            symtab[record.symbol] = str(record.filename)
            symtab.expr_types[record.symbol] = "PATH"
            self._logger.info(
                f"Mapping: {record.symbol} -> {record.filename}",
                extra=LogExtraInfo(
                    openjd_log_content=LogContent.FILE_PATH | LogContent.PARAMETER_INFO
                ),
            )

    def write_file_contents(self, records: list["_FileRecord"], symtab: SymbolTable) -> None:
        """Resolve each allocated file's ``data`` against ``symtab`` and write
        it to disk. See :meth:`allocate_file_paths`."""
        self._log_scoped("Writing embedded files to disk for")
        try:
            for record in records:
                # Raises: OSError
                self._materialize_file(record.filename, record.file, symtab)
        except FormatStringError as err:
            # This should *never* happen. All format string contents are
            # checked when building the Job Template model. If we get here,
            # then something is broken with our model validation.
            # Note: FormatStringError subclasses ValueError, so it must be
            # caught before the general (OSError, ValueError) clause below.
            raise RuntimeError(f"Error resolving format string: {str(err)}")
        except (OSError, ValueError) as err:
            raise RuntimeError(f"Could not write embedded file: {err}")

    def _find_value_prefix(self, file: EmbeddedFileType) -> str:
        """Figure out what prefix to use when referencing the file in format strings.
        We figure this out based on the model that `file` comes from and
        self._scope.
        """
        # When adding a new schema, start this method with a check for which
        # model 'file' belongs to -- that'll tell us the schema version.
        if not isinstance(file, EmbeddedFileText_2023_09):
            raise _unsupported_embedded_file_model(file)

        if self._scope == EmbeddedFilesScope.ENV:
            return ValueReferenceConstants_2023_09.ENV_FILE_PREFIX.value
        else:
            return ValueReferenceConstants_2023_09.TASK_FILE_PREFIX.value

    def _get_symtab_entry(self, file: EmbeddedFileType) -> tuple[str, Path]:
        """Figure out the entry to add to the symbol table for the given
        file. The value of the symbol table entry is the absolute filename
        of the file that we manifest on disk.

        Note: If a random filename is generated, then this does create
           the file as empty to reserve the filename on the filesystem.

        Returns:
            (symbol, value):
                symbol - The symbol to add to the symbol table.
                value - The absolute filename of the file to manifest.
        """

        if not isinstance(file, EmbeddedFileText_2023_09):
            raise _unsupported_embedded_file_model(file)

        # Figure out what filename to use for the given embedded file.
        # This will either be provided in the given 'file' or we will
        # randomly generate one.
        filename: Path
        if not file.filename:
            # Raises: OSError
            fd, fname = mkstemp(dir=self._target_directory)  # 0o600
            os.close(fd)
            filename = Path(fname)
        else:
            # Validate that the caller-supplied filename is a basename with no
            # directory pathing, as required by the OpenJD specification. This
            # prevents path-traversal writes outside of the session directory
            # via '..' components, path separators, or absolute/rooted paths.
            # Raises: ValueError
            _validate_embedded_filename(file.filename)
            filename = self._target_directory / file.filename
            # Defense in depth: confirm that the fully-resolved path is still
            # contained within the target directory. This also rejects the case
            # where the destination is an existing symlink that resolves to a
            # location outside of the session directory.
            # Raises: ValueError, OSError
            if not filename.resolve().is_relative_to(self._target_directory.resolve()):
                raise ValueError(
                    f"Embedded file filename {file.filename!r} resolves to a "
                    "path outside of the session directory"
                )

        return (f"{self._find_value_prefix(file)}.{file.name}", filename)

    def _materialize_file(
        self, filename: Path, file: EmbeddedFileType, symtab: SymbolTable
    ) -> None:
        """Materialize/write the file data to disk.
        If self._user is set, then make it r/w by the given group.
        Make the file executable if the file settings indicate that we should.
        """

        if not isinstance(file, EmbeddedFileText_2023_09):
            raise _unsupported_embedded_file_model(file)

        execute_permissions = 0
        if file.runnable:
            # Allow the owner to execute the file and the group if self._user is set
            execute_permissions |= stat.S_IXUSR | (stat.S_IXGRP if self._user is not None else 0)

        data = file.data.resolve(symtab=symtab)
        # Get endOfLine setting if present
        end_of_line = file.endOfLine.value if file.endOfLine else None
        # Create the file as r/w owner, and optionally group
        write_file_for_user(
            filename,
            data,
            self._user,
            additional_permissions=execute_permissions,
            end_of_line=end_of_line,
        )

        self._logger.info(
            f"Wrote: {file.name} -> {str(filename)}",
            extra=LogExtraInfo(openjd_log_content=LogContent.FILE_PATH),
        )
        self._logger.debug(
            "Contents:\n%s", data, extra=LogExtraInfo(openjd_log_content=LogContent.FILE_CONTENTS)
        )
