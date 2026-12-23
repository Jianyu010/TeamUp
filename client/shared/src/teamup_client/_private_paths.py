"""Private-path checks for the Client (#672).

POSIX requires the owner and mode ``0700``. Windows has no mode bits, so the
check is the equivalent owner-only DACL: the owner must be the current user or
one of ``trusted_sids``, and no access-allowed entry may name any account other
than the owner, the current user, one of ``trusted_sids`` or OWNER RIGHTS
(``S-1-3-4``), which applies only to the owner. ``SYSTEM`` and the local
``Administrators`` group are trusted because they can read any local file
anyway, and an elevated session makes the Administrators group the owner of
what it creates while the inherited entry still names the user; every other
account, including ``Everyone``, ``Users`` and ``Authenticated Users``, is
refused.

A path that does not exist is not a privacy problem: it raises
``FileNotFoundError``, exactly as ``Path.lstat`` did before this module, so
callers such as ``_remove_stale_socket`` can still tell "no socket yet" from
"refused".

The module never changes permissions. A path that fails is refused with a stable
category, and the caller turns that into its own message.
"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
from ctypes import wintypes
from pathlib import Path
from typing import NamedTuple

CATEGORIES = frozenset(
    {
        "private_path_owner_mismatch",
        "private_path_acl_unsafe",
        "private_path_acl_unavailable",
        "private_path_reparse",
        "private_path_type",
        "private_path_identity_changed",
        "private_path_unsupported",
    }
)

# S-1-5-18 is SYSTEM and S-1-5-32-544 is the local Administrators group.
TRUSTED_SIDS = frozenset({"S-1-5-18", "S-1-5-32-544"})

# S-1-3-4 is OWNER RIGHTS: an entry that applies only to the object's owner,
# which the owner check already covers. Windows grants it to a folder created
# with mkdir(mode=0o700) on Python 3.12+, and files inside inherit it.
OWNER_RIGHTS_SID = "S-1-3-4"


class PrivatePathError(Exception):
    """A stable private-path refusal. The message is a category, not a path."""

    def __init__(self, category: str):
        if category not in CATEGORIES:
            category = "private_path_unsupported"
        self.category = category
        super().__init__(category)


def _accepted_owner_sids(user_sid, trusted_sids):
    """The SIDs a path may be owned by: the current user and the trusted accounts.

    An elevated session makes the Administrators group the owner of what it
    creates, and a service or installer can leave a file owned by SYSTEM. Both
    can read any local file anyway, so refusing them would only refuse the
    Client's own files.
    """
    return {user_sid, *trusted_sids}


def _accepted_entry_sids(owner_sid, user_sid, trusted_sids):
    """The SIDs an access-allowed entry may name.

    The owner, the current user and the trusted accounts can read the path
    anyway, and OWNER RIGHTS applies only to the owner the check already made.
    In an elevated session the owner is the Administrators group while the
    inherited entry names the user, so both have to be accepted.
    """
    return {owner_sid, user_sid, OWNER_RIGHTS_SID, *trusted_sids}


# An entry with this flag grants nothing on the object itself, only on what is
# created inside it.
INHERIT_ONLY_ACE = 0x08


class Ace(NamedTuple):
    """One access-control entry, as far as the decision needs it."""

    sid: str
    flags: int = 0
    allow: bool = True


def decide_private_path(owner_sid, aces, user_sid, trusted_sids=TRUSTED_SIDS):
    """Accept, or name the refusal, from SIDs and flags alone.

    No Windows call is made here, so the rule is tested on every platform.
    Returns ``None`` when only the current user and the trusted accounts can
    read the path, else a refusal category.

    The owner is decided first: an entry for OWNER RIGHTS grants only the
    object's owner, so it must never stand in for the owner check. The kind of
    path, its link count and reparse points stay with the caller.
    """
    if owner_sid not in _accepted_owner_sids(user_sid, trusted_sids):
        return "private_path_owner_mismatch"
    if not aces:
        # An empty DACL is not a private one.
        return "private_path_acl_unsafe"
    accepted = _accepted_entry_sids(owner_sid, user_sid, trusted_sids)
    for ace in aces:
        if ace.flags & INHERIT_ONLY_ACE:
            # Whatever it passes on to a child is checked when that child is
            # opened.
            continue
        if not ace.allow or ace.sid not in accepted:
            return "private_path_acl_unsafe"
    return None


def _posix_private(path: Path, *, directory: bool) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        # Callers depend on this to tell a missing path from a refused one.
        raise
    except OSError:
        raise PrivatePathError("private_path_type") from None
    if stat.S_ISLNK(info.st_mode):
        raise PrivatePathError("private_path_reparse")
    if directory and not stat.S_ISDIR(info.st_mode):
        raise PrivatePathError("private_path_type")
    if not directory and not stat.S_ISREG(info.st_mode):
        raise PrivatePathError("private_path_type")
    if info.st_uid != os.geteuid():
        raise PrivatePathError("private_path_owner_mismatch")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise PrivatePathError("private_path_acl_unsafe")


if sys.platform == "win32":
    import msvcrt

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _TOKEN_QUERY = 0x0008
    _TOKEN_USER = 1
    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x00000001
    _DACL_SECURITY_INFORMATION = 0x00000004
    _FILE_ATTRIBUTE_DIRECTORY = 0x10
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x400
    _ACCESS_ALLOWED_ACE_TYPE = 0
    _GENERIC_READ = 0x80000000
    _FILE_SHARE_ALL = 0x7
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _ERROR_FILE_NOT_FOUND = 2
    _ERROR_PATH_NOT_FOUND = 3

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TOKEN_USER_STRUCT(ctypes.Structure):
        _fields_ = [("User", _SID_AND_ATTRIBUTES)]

    class _ACE_HEADER(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", wintypes.WORD),
        ]

    class _ACCESS_ALLOWED_ACE(ctypes.Structure):
        _fields_ = [
            ("Header", _ACE_HEADER),
            ("Mask", wintypes.DWORD),
            ("SidStart", wintypes.DWORD),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", _FILETIME),
            ("ftLastAccessTime", _FILETIME),
            ("ftLastWriteTime", _FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class _ACL_SIZE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    _advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    _advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    _advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.LocalFree.argtypes = [wintypes.HANDLE]
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]

    def _sid_string(sid: ctypes.c_void_p) -> str:
        string = wintypes.LPWSTR()
        if not _advapi32.ConvertSidToStringSidW(sid, ctypes.byref(string)):
            raise PrivatePathError("private_path_acl_unavailable")
        try:
            return string.value
        finally:
            _kernel32.LocalFree(string)

    def _current_sid_string() -> str:
        token = wintypes.HANDLE()
        if not _advapi32.OpenProcessToken(
            _kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)
        ):
            raise PrivatePathError("private_path_acl_unavailable")
        try:
            size = wintypes.DWORD()
            _advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
            if size.value == 0:
                raise PrivatePathError("private_path_acl_unavailable")
            buffer = ctypes.create_string_buffer(size.value)
            if not _advapi32.GetTokenInformation(
                token, _TOKEN_USER, buffer, size.value, ctypes.byref(size)
            ):
                raise PrivatePathError("private_path_acl_unavailable")
            user = ctypes.cast(
                buffer, ctypes.POINTER(_TOKEN_USER_STRUCT)
            ).contents.User.Sid
            return _sid_string(user)
        finally:
            _kernel32.CloseHandle(token)

    def _open_path_handle(path: Path, *, directory: bool):
        """Open ``path`` itself, never what a reparse point points at."""
        flags = _FILE_FLAG_OPEN_REPARSE_POINT
        if directory:
            flags |= _FILE_FLAG_BACKUP_SEMANTICS
        handle = _kernel32.CreateFileW(
            str(path),
            _GENERIC_READ,
            _FILE_SHARE_ALL,
            None,
            _OPEN_EXISTING,
            flags,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            error = ctypes.get_last_error()
            if error in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
                # Callers depend on this to tell a missing path from a refused
                # one, exactly as ``Path.lstat`` did before this module.
                raise FileNotFoundError(
                    errno.ENOENT, os.strerror(errno.ENOENT), str(path)
                )
            raise PrivatePathError("private_path_type")
        return handle

    def _file_information(handle):
        info = _BY_HANDLE_FILE_INFORMATION()
        if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise PrivatePathError("private_path_acl_unavailable")
        return info

    def _file_identity(info):
        return (
            info.dwVolumeSerialNumber,
            info.nFileIndexHigh,
            info.nFileIndexLow,
        )

    def _check_handle(handle, *, directory: bool, trusted_sids: frozenset[str]):
        """Refuse ``handle`` unless only the current user and trusted accounts
        can read it. Returns what the handle says about the file."""
        info = _file_information(handle)
        if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise PrivatePathError("private_path_reparse")
        if bool(info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY) != directory:
            raise PrivatePathError("private_path_type")
        if not directory and info.nNumberOfLinks != 1:
            # A file with no links is being deleted, and a file with several
            # is a hard link another path can read.
            raise PrivatePathError("private_path_acl_unsafe")
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        status = _advapi32.GetSecurityInfo(
            handle,
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(owner),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(descriptor),
        )
        if status != 0 or not owner or not dacl or not descriptor:
            if descriptor:
                _kernel32.LocalFree(descriptor)
            raise PrivatePathError("private_path_acl_unavailable")
        try:
            owner_string = _sid_string(owner)
            user_sid = _current_sid_string()
            present = wintypes.BOOL()
            defaulted = wintypes.BOOL()
            acl = ctypes.c_void_p()
            if not _advapi32.GetSecurityDescriptorDacl(
                descriptor, ctypes.byref(present), ctypes.byref(acl), ctypes.byref(defaulted)
            ) or not present.value or not acl:
                raise PrivatePathError("private_path_acl_unsafe")
            acl_info = _ACL_SIZE_INFORMATION()
            if not _advapi32.GetAclInformation(
                acl, ctypes.byref(acl_info), ctypes.sizeof(acl_info), 2
            ):
                raise PrivatePathError("private_path_acl_unavailable")
            aces = []
            for index in range(acl_info.AceCount):
                ace = ctypes.c_void_p()
                if not _advapi32.GetAce(acl, index, ctypes.byref(ace)):
                    raise PrivatePathError("private_path_acl_unavailable")
                header = ctypes.cast(ace, ctypes.POINTER(_ACE_HEADER)).contents
                allow = header.AceType == _ACCESS_ALLOWED_ACE_TYPE
                sid_string = ""
                if allow:
                    # Any other kind of entry is refused without reading its
                    # SID, whose place in the entry is not the same for all of
                    # them.
                    allowed = ctypes.cast(
                        ace, ctypes.POINTER(_ACCESS_ALLOWED_ACE)
                    ).contents
                    sid = ctypes.c_void_p(
                        ctypes.addressof(allowed) + _ACCESS_ALLOWED_ACE.SidStart.offset
                    )
                    sid_string = _sid_string(sid)
                aces.append(Ace(sid_string, header.AceFlags, allow))
            category = decide_private_path(
                owner_string, aces, user_sid, trusted_sids
            )
            if category is not None:
                raise PrivatePathError(category)
        finally:
            _kernel32.LocalFree(descriptor)
        return info

    def _windows_private(
        path: Path, *, directory: bool, trusted_sids: frozenset[str]
    ) -> None:
        handle = _open_path_handle(path, directory=directory)
        try:
            _check_handle(handle, directory=directory, trusted_sids=trusted_sids)
        finally:
            _kernel32.CloseHandle(handle)

    def _windows_private_file_handle(
        fd: int, path: Path, *, trusted_sids: frozenset[str]
    ) -> None:
        """Check the file ``fd`` already has open, and that ``path`` still names it.

        Checking the path a second time would describe whichever file the path
        names by then, which is not the file the caller reads and writes.
        """
        info = _check_handle(
            msvcrt.get_osfhandle(fd), directory=False, trusted_sids=trusted_sids
        )
        path_handle = _open_path_handle(path, directory=False)
        try:
            path_info = _file_information(path_handle)
            if path_info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise PrivatePathError("private_path_reparse")
            if _file_identity(path_info) != _file_identity(info):
                # The path was replaced after ``fd`` was opened, so the file
                # that was checked is not the one the caller will use.
                raise PrivatePathError("private_path_identity_changed")
        finally:
            _kernel32.CloseHandle(path_handle)

    def _windows_unlinked_path(path: Path) -> None:
        """Refuse a path that is a link, before the caller opens or creates it.

        ``os.open`` follows a symbolic link, so ``create=True`` would create
        the link's target before anything is checked.
        """
        try:
            handle = _open_path_handle(path, directory=False)
        except FileNotFoundError:
            # Nothing is there yet, so creating it cannot follow a link.
            return
        try:
            info = _file_information(handle)
            if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise PrivatePathError("private_path_reparse")
            if info.nNumberOfLinks != 1:
                raise PrivatePathError("private_path_acl_unsafe")
        finally:
            _kernel32.CloseHandle(handle)


def require_private_path(
    path: str | os.PathLike[str],
    *,
    directory: bool,
    trusted_sids: frozenset[str] = TRUSTED_SIDS,
) -> Path:
    """Return ``path`` when only the current user can read it, else raise.

    A path that does not exist raises ``FileNotFoundError`` rather than a
    refusal.
    """
    target = Path(path)
    if sys.platform == "win32":
        _windows_private(target, directory=directory, trusted_sids=trusted_sids)
    else:
        _posix_private(target, directory=directory)
    return target


def require_unlinked_path(path: str | os.PathLike[str]) -> None:
    """Refuse ``path`` when it is a reparse point or a hard link.

    Call this before opening or creating the path: ``os.open`` follows a
    symbolic link, so ``create=True`` would otherwise create the link's target.
    Windows only; on POSIX the caller opens with ``O_NOFOLLOW``.
    """
    if sys.platform == "win32":
        _windows_unlinked_path(Path(path))
    else:
        raise PrivatePathError("private_path_unsupported")


def require_private_file_handle(
    fd: int,
    path: str | os.PathLike[str],
    *,
    trusted_sids: frozenset[str] = TRUSTED_SIDS,
) -> None:
    """Check the regular file ``fd`` has open, and that ``path`` still names it.

    Windows only: on POSIX the caller checks ``os.fstat(fd)`` itself.
    """
    if sys.platform == "win32":
        _windows_private_file_handle(fd, Path(path), trusted_sids=trusted_sids)
    else:
        raise PrivatePathError("private_path_unsupported")
