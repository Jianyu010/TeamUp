"""Private-path checks for the Client (#672).

POSIX requires the owner and mode ``0700``. Windows has no mode bits, so the
check is the equivalent owner-only DACL: the owner must be the current user and
no access-allowed entry may name any other account than the owner or one of
``trusted_sids``. ``SYSTEM`` and the local ``Administrators`` group are trusted
because they can read any local file anyway; every other account, including
``Everyone``, ``Users`` and ``Authenticated Users``, is refused.

The module never changes permissions. A path that fails is refused with a stable
category, and the caller turns that into its own message.
"""

from __future__ import annotations

import ctypes
import os
import stat
import sys
from ctypes import wintypes
from pathlib import Path

CATEGORIES = frozenset(
    {
        "private_path_owner_mismatch",
        "private_path_acl_unsafe",
        "private_path_acl_unavailable",
        "private_path_reparse",
        "private_path_type",
        "private_path_unsupported",
    }
)

# S-1-5-18 is SYSTEM and S-1-5-32-544 is the local Administrators group.
TRUSTED_SIDS = frozenset({"S-1-5-18", "S-1-5-32-544"})


class PrivatePathError(Exception):
    """A stable private-path refusal. The message is a category, not a path."""

    def __init__(self, category: str):
        if category not in CATEGORIES:
            category = "private_path_unsupported"
        self.category = category
        super().__init__(category)


def _posix_private(path: Path, *, directory: bool) -> None:
    try:
        info = os.lstat(path)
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
    _SE_DACL_PROTECTED = 0x1000
    _GENERIC_READ = 0x80000000
    _FILE_SHARE_ALL = 0x7
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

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
    _advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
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
            sid = ctypes.cast(
                ctypes.cast(buffer, ctypes.POINTER(_TOKEN_USER_STRUCT)).contents.User.Sid,
                ctypes.c_void_p,
            )
            return _sid_string(sid)
        finally:
            _kernel32.CloseHandle(token)

    def _windows_private(
        path: Path,
        *,
        directory: bool,
        protected_dacl: bool,
        trusted_sids: frozenset[str],
    ) -> None:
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
            raise PrivatePathError("private_path_type")
        try:
            info = _BY_HANDLE_FILE_INFORMATION()
            if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise PrivatePathError("private_path_acl_unavailable")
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
                if owner_string != _current_sid_string():
                    raise PrivatePathError("private_path_owner_mismatch")
                control = wintypes.WORD()
                revision = wintypes.DWORD()
                if not _advapi32.GetSecurityDescriptorControl(
                    descriptor, ctypes.byref(control), ctypes.byref(revision)
                ):
                    raise PrivatePathError("private_path_acl_unavailable")
                if protected_dacl and directory and not control.value & _SE_DACL_PROTECTED:
                    raise PrivatePathError("private_path_acl_unsafe")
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
                if acl_info.AceCount == 0:
                    raise PrivatePathError("private_path_acl_unsafe")
                for index in range(acl_info.AceCount):
                    ace = ctypes.c_void_p()
                    if not _advapi32.GetAce(acl, index, ctypes.byref(ace)):
                        raise PrivatePathError("private_path_acl_unavailable")
                    header = ctypes.cast(ace, ctypes.POINTER(_ACE_HEADER)).contents
                    if header.AceType != _ACCESS_ALLOWED_ACE_TYPE:
                        raise PrivatePathError("private_path_acl_unsafe")
                    allowed = ctypes.cast(
                        ace, ctypes.POINTER(_ACCESS_ALLOWED_ACE)
                    ).contents
                    sid = ctypes.c_void_p(
                        ctypes.addressof(allowed) + _ACCESS_ALLOWED_ACE.SidStart.offset
                    )
                    if _sid_string(sid) not in {owner_string, *trusted_sids}:
                        raise PrivatePathError("private_path_acl_unsafe")
            finally:
                _kernel32.LocalFree(descriptor)
        finally:
            _kernel32.CloseHandle(handle)


def require_private_path(
    path: str | os.PathLike[str],
    *,
    directory: bool,
    protected_dacl: bool = False,
    trusted_sids: frozenset[str] = TRUSTED_SIDS,
) -> Path:
    """Return ``path`` when only the current user can read it, else raise.

    ``protected_dacl`` additionally requires a Windows directory to carry a
    DACL that does not inherit from its parent, which is what a path the Server
    created for itself has.
    """
    target = Path(path)
    if sys.platform == "win32":
        _windows_private(
            target,
            directory=directory,
            protected_dacl=protected_dacl,
            trusted_sids=trusted_sids,
        )
    else:
        _posix_private(target, directory=directory)
    return target
