"""Owner-only private paths for the Server and its ops tools (#492).

POSIX keeps the existing owner/mode checks. Windows uses the equivalent
owner-only DACL described in docs/architecture/windows-server-storage-proposal.md.
Every refusal raises ``PrivatePathError`` with a stable category; callers must
not print the raw path.
"""

from __future__ import annotations

import ctypes
import os
import stat
import sys
from contextlib import contextmanager, suppress
from ctypes import wintypes
from pathlib import Path
from uuid import uuid4

FIRST_SETUP_MARKER = ".teamup-first-setup"

CATEGORIES = frozenset(
    {
        "private_path_owner_mismatch",
        "private_path_acl_unsafe",
        "private_path_acl_unavailable",
        "private_path_reparse",
        "private_path_type",
        "private_path_unsupported",
        "private_path_identity_changed",
        "private_path_marker",
        "private_path_staging_retained",
    }
)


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
    _INHERITED_ACE = 0x10
    _OBJECT_INHERIT_ACE = 0x1
    _CONTAINER_INHERIT_ACE = 0x2
    _SE_DACL_PROTECTED = 0x1000
    _FILE_ALL_ACCESS = 0x1F01FF
    _GENERIC_READ = 0x80000000
    _FILE_SHARE_ALL = 0x7
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _DANGEROUS_ACCESS = 0x2 | 0x4 | 0x40 | 0x10000 | 0x40000 | 0x80000
    _UNTRUSTED_SIDS = {"S-1-1-0", "S-1-5-11", "S-1-5-32-545"}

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
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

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

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    _advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)
    ]
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    _advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int,
    ]
    _advapi32.GetAce.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.LocalFree.argtypes = [wintypes.HANDLE]
    _kernel32.GetFileAttributesW.argtypes = [wintypes.LPWSTR]
    _kernel32.CreateDirectoryW.argtypes = [wintypes.LPWSTR, ctypes.c_void_p]
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]

    _advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)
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

    class _ACL_SIZE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    def _windows_ancestry(path: Path) -> None:
        parent = Path(path).parent
        while parent != parent.parent:
            attributes = _kernel32.GetFileAttributesW(str(parent))
            if attributes == 0xFFFFFFFF:
                raise PrivatePathError("private_path_acl_unavailable")
            if attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise PrivatePathError("private_path_reparse")
            descriptor = ctypes.c_void_p()
            dacl = ctypes.c_void_p()
            status = _advapi32.GetNamedSecurityInfoW(
                str(parent), _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
                None, None, ctypes.byref(dacl), None, ctypes.byref(descriptor),
            )
            if status != 0 or not dacl or not descriptor:
                if descriptor:
                    _kernel32.LocalFree(descriptor)
                raise PrivatePathError("private_path_acl_unavailable")
            try:
                present = wintypes.BOOL()
                defaulted = wintypes.BOOL()
                acl = ctypes.c_void_p()
                if not _advapi32.GetSecurityDescriptorDacl(
                    descriptor, ctypes.byref(present), ctypes.byref(acl),
                    ctypes.byref(defaulted),
                ) or not present.value or not acl:
                    raise PrivatePathError("private_path_acl_unsafe")
                info = _ACL_SIZE_INFORMATION()
                if not _advapi32.GetAclInformation(
                    acl, ctypes.byref(info), ctypes.sizeof(info), 2
                ):
                    raise PrivatePathError("private_path_acl_unavailable")
                for index in range(info.AceCount):
                    ace = ctypes.c_void_p()
                    if not _advapi32.GetAce(acl, index, ctypes.byref(ace)):
                        raise PrivatePathError("private_path_acl_unavailable")
                    header = ctypes.cast(ace, ctypes.POINTER(_ACE_HEADER)).contents
                    if header.AceType != _ACCESS_ALLOWED_ACE_TYPE:
                        continue
                    allowed = ctypes.cast(ace, ctypes.POINTER(_ACCESS_ALLOWED_ACE)).contents
                    sid = ctypes.c_void_p(
                        ctypes.addressof(allowed) + _ACCESS_ALLOWED_ACE.SidStart.offset
                    )
                    if _sid_string(sid) in _UNTRUSTED_SIDS and (
                        allowed.Mask & _DANGEROUS_ACCESS
                    ):
                        raise PrivatePathError("private_path_acl_unsafe")
            finally:
                _kernel32.LocalFree(descriptor)
            parent = parent.parent

    def _windows_private(path: Path, *, directory: bool) -> None:
        flags = _FILE_FLAG_OPEN_REPARSE_POINT
        if directory:
            flags |= _FILE_FLAG_BACKUP_SEMANTICS
        handle = _kernel32.CreateFileW(
            str(path), _GENERIC_READ, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
            flags, None,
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
                raise PrivatePathError("private_path_acl_unsafe")
            owner = ctypes.c_void_p()
            dacl = ctypes.c_void_p()
            descriptor = ctypes.c_void_p()
            status = _advapi32.GetSecurityInfo(
                handle, _SE_FILE_OBJECT,
                _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
                ctypes.byref(owner), None, ctypes.byref(dacl), None,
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
                if directory and not control.value & _SE_DACL_PROTECTED:
                    raise PrivatePathError("private_path_acl_unsafe")
                present = wintypes.BOOL()
                defaulted = wintypes.BOOL()
                acl = ctypes.c_void_p()
                if not _advapi32.GetSecurityDescriptorDacl(
                    descriptor, ctypes.byref(present), ctypes.byref(acl),
                    ctypes.byref(defaulted),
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
                    if _sid_string(sid) != owner_string:
                        raise PrivatePathError("private_path_acl_unsafe")
                    if allowed.Mask != _FILE_ALL_ACCESS:
                        raise PrivatePathError("private_path_acl_unsafe")
                    if directory and (
                        header.AceFlags
                        & (_OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE)
                    ) != (_OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE):
                        raise PrivatePathError("private_path_acl_unsafe")
            finally:
                _kernel32.LocalFree(descriptor)
        finally:
            _kernel32.CloseHandle(handle)

    class WindowsGuardedStorage:
        def __init__(self, path: Path, handle, identity):
            self._path = path
            self._handle = handle
            self._identity = identity

        @property
        def path(self) -> Path:
            return self._path

        def verify(self) -> None:
            _windows_ancestry(self._path)
            _windows_private(self._path, directory=False)
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = self._path.with_name(self._path.name + suffix)
                if not sidecar.exists():
                    continue
                try:
                    _windows_private(sidecar, directory=False)
                except PrivatePathError as exc:
                    if exc.category == "private_path_type" and not sidecar.exists():
                        continue
                    raise
            if private_identity(self._path) != self._identity:
                raise PrivatePathError("private_path_identity_changed")

        def close(self) -> None:
            handle, self._handle = self._handle, None
            if handle is not None:
                _kernel32.CloseHandle(handle)

    class WindowsStorageGuard:
        def acquire(self, path: Path, *, create: bool):
            _windows_ancestry(path)
            if create:
                sddl = f"D:P(A;OICI;FA;;;{_current_sid_string()})"
                descriptor = ctypes.c_void_p()
                if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    sddl, 1, ctypes.byref(descriptor), None
                ):
                    raise PrivatePathError("private_path_acl_unavailable")
                try:
                    attributes = _SECURITY_ATTRIBUTES(
                        ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False
                    )
                    handle = _kernel32.CreateFileW(
                        str(path), _GENERIC_READ | 0x40000000, _FILE_SHARE_ALL & ~0x4,
                        ctypes.byref(attributes), 1, _FILE_FLAG_OPEN_REPARSE_POINT, None,
                    )
                finally:
                    _kernel32.LocalFree(descriptor)
            else:
                handle = _kernel32.CreateFileW(
                    str(path), _GENERIC_READ | 0x40000000, _FILE_SHARE_ALL & ~0x4,
                    None, _OPEN_EXISTING, _FILE_FLAG_OPEN_REPARSE_POINT, None,
                )
            if handle == _INVALID_HANDLE_VALUE:
                raise PrivatePathError("private_path_type")
            try:
                _windows_private(path, directory=False)
                identity = private_identity(path)
            except BaseException:
                _kernel32.CloseHandle(handle)
                raise
            return WindowsGuardedStorage(path, handle, identity)

    def private_identity(path: str | Path) -> tuple[int, int]:
        target = Path(path)
        flags = _FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS
        handle = _kernel32.CreateFileW(
            str(target), _GENERIC_READ, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
            flags, None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise PrivatePathError("private_path_type")
        try:
            info = _BY_HANDLE_FILE_INFORMATION()
            if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise PrivatePathError("private_path_acl_unavailable")
            return (info.dwVolumeSerialNumber, (info.nFileIndexHigh << 32) | info.nFileIndexLow)
        finally:
            _kernel32.CloseHandle(handle)

    def _create_private_directory(path: Path) -> None:
        _windows_ancestry(path)
        sddl = f"D:P(A;OICI;FA;;;{_current_sid_string()})"
        descriptor = ctypes.c_void_p()
        if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None
        ):
            raise PrivatePathError("private_path_acl_unavailable")
        try:
            attributes = _SECURITY_ATTRIBUTES(
                ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False
            )
            if not _kernel32.CreateDirectoryW(str(path), ctypes.byref(attributes)):
                raise PrivatePathError("private_path_type")
        finally:
            _kernel32.LocalFree(descriptor)
        _windows_private(path, directory=True)

    def require_private(path: str | Path, *, directory: bool = True) -> Path:
        target = Path(path)
        _windows_ancestry(target)
        _windows_private(target, directory=directory)
        return target

    def create_private_directory(path: str | Path) -> Path:
        target = Path(path)
        _create_private_directory(target)
        return target

    @contextmanager
    def private_tempdir(parent: str | Path):
        base = Path(parent)
        require_private(base, directory=True)
        target = base / f".teamup-private-{uuid4().hex}"
        _create_private_directory(target)
        try:
            yield target
        except BaseException:
            with suppress(OSError):
                for child in target.iterdir():
                    if child.is_file() and not child.is_symlink():
                        child.unlink()
                target.rmdir()
            raise
        else:
            try:
                for child in target.iterdir():
                    if child.is_file() and not child.is_symlink():
                        child.unlink()
                target.rmdir()
            except OSError:
                raise PrivatePathError("private_path_staging_retained") from None

else:
    class WindowsStorageGuard:
        def acquire(self, path: Path, *, create: bool):
            raise PrivatePathError("private_path_unsupported")

    def private_identity(path: str | Path) -> tuple[int, int]:
        info = os.lstat(path)
        return (info.st_dev, info.st_ino)

    def require_private(path: str | Path, *, directory: bool = True) -> Path:
        target = Path(path)
        _posix_private(target, directory=directory)
        return target

    def create_private_directory(path: str | Path) -> Path:
        target = Path(path)
        os.mkdir(target, 0o700)
        _posix_private(target, directory=True)
        return target

    @contextmanager
    def private_tempdir(parent: str | Path):
        base = Path(parent)
        require_private(base, directory=True)
        target = base / f".teamup-private-{uuid4().hex}"
        os.mkdir(target, 0o700)
        _posix_private(target, directory=True)
        try:
            yield target
        except BaseException:
            with suppress(OSError):
                for child in target.iterdir():
                    if child.is_file() and not child.is_symlink():
                        child.unlink()
                target.rmdir()
            raise
        else:
            try:
                for child in target.iterdir():
                    if child.is_file() and not child.is_symlink():
                        child.unlink()
                target.rmdir()
            except OSError:
                raise PrivatePathError("private_path_staging_retained") from None


def verify_private_tree(path: str | Path) -> Path:
    """Verify a private root and every descendant, failing closed."""
    root = require_private(path)
    try:
        children = list(root.iterdir())
    except OSError:
        raise PrivatePathError("private_path_acl_unavailable") from None
    for child in children:
        if child.is_symlink():
            raise PrivatePathError("private_path_reparse")
        if child.is_dir():
            verify_private_tree(child)
        else:
            require_private(child, directory=False)
    return root


def consume_first_setup_marker(root: str | Path) -> bool:
    """Claim and remove the one-use first-setup marker; False if absent."""
    base = Path(root)
    marker = base / FIRST_SETUP_MARKER
    claim = base / f"{FIRST_SETUP_MARKER}.claim-{uuid4().hex}"
    try:
        marker.rename(claim)
    except FileNotFoundError:
        return False
    except OSError:
        raise PrivatePathError("private_path_marker") from None
    try:
        claim.unlink()
    except OSError:
        raise PrivatePathError("private_path_marker") from None
    return True


def require_windows_private(path: str | Path, *, directory: bool = True) -> None:
    """Enforce the Windows owner-only rule; POSIX callers keep their own checks."""
    if sys.platform == "win32":
        require_private(path, directory=directory)
