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
import struct
import sys
import time
from contextlib import contextmanager, suppress
from ctypes import wintypes
from functools import cache
from pathlib import Path, PurePath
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


# How long a Windows sidecar that refuses access may take to finish being
# deleted before the storage check refuses it (#630).
SIDECAR_RETRY_SECONDS = 1.0
_SIDECAR_RETRY_PAUSE = 0.02


# The Windows errors that say it lacked the memory, system resources or quota to
# answer (#809). Any other error, and a failure without one, counts as unsafe.
_UNANSWERED_ERRORS = frozenset({
    8,  # ERROR_NOT_ENOUGH_MEMORY
    14,  # ERROR_OUTOFMEMORY
    1450,  # ERROR_NO_SYSTEM_RESOURCES
    1451,  # ERROR_NONPAGED_SYSTEM_RESOURCES
    1452,  # ERROR_PAGED_SYSTEM_RESOURCES
    1453,  # ERROR_WORKING_SET_QUOTA
    1454,  # ERROR_PAGEFILE_QUOTA
    1455,  # ERROR_COMMITMENT_LIMIT
    1816,  # ERROR_NOT_ENOUGH_QUOTA
})


class PrivatePathError(Exception):
    """A stable private-path refusal. The message is a category, not a path.

    ``unanswered`` is true when Windows lacked the resources to answer, and
    false when the path is unsafe or may be. ``windows_error`` is the error of
    the call that failed and only decides that. Both kinds are refusals.

    A refused Windows parent folder also records its cause: ``folder``, and for
    an owner or an entry the binary SID in ``account``. ``strict_root`` marks a
    root that is not known to be a volume, and ``volume_error`` is the Windows
    error of an unanswered volume query. Only ``describe`` puts them into text,
    and only ``provision`` and ``verify`` print that.
    """

    def __init__(
        self,
        category: str,
        *,
        account: bytes = b"",
        owner: bool = False,
        windows_error: int | None = None,
    ):
        if category not in CATEGORIES:
            category = "private_path_unsupported"
        self.category = category
        self.unanswered = windows_error in _UNANSWERED_ERRORS
        self.folder = ""
        self.account = account
        self.owner = owner
        self.strict_root = False
        self.volume_error: int | None = None
        super().__init__(category)

    def describe(self) -> str:
        """The category, then the folder and account that caused it when known."""
        if not self.folder:
            return self.category
        text = f"{self.category}: folder {self.folder}"
        if self.account:
            who = _sid_text(self.account)
            name = _account_name(self.account)
            if name:
                who = f"{who} ({name})"
            text += f" is owned by {who}" if self.owner else f" can be changed by {who}"
        if self.volume_error is not None:
            return (
                f"{text}. Windows did not say whether this root is a local volume "
                f"(error {self.volume_error})."
            )
        if self.category != "private_path_acl_unsafe":
            return text
        if self.strict_root:
            return f"{text}. {_STRICT_ROOT_REMEDY}"
        if self.account:
            return f"{text}. {_OWNER_REMEDY if self.owner else _ENTRY_REMEDY}"
        return text


# What an operator can do about a refused parent folder. TeamUp changes neither.
_OWNER_REMEDY = (
    "Move the storage to a folder whose parents all pass, or give this folder a "
    "trusted owner from an elevated prompt: icacls <folder> /setowner *S-1-5-32-544"
)
_ENTRY_REMEDY = (
    "Move the storage to a folder whose parents all pass. Removing that account's "
    "right instead can lock others out of the folder; read "
    "docs/modules/server-backup.md first."
)
# The entry named here may be one that Windows puts on every system drive.
_STRICT_ROOT_REMEDY = (
    "This root was not recognised as a local volume, so a stricter rule applies. "
    "Write the path in full with the drive letter of a local volume, or move the "
    "storage to one. Do not change the permissions of this root."
)

# The storage check runs several times for each write. It compares binary SIDs and
# reads each ACL in one piece, because a Windows call per entry is slow under load.
_ACCESS_ALLOWED_ACE_TYPE = 0
_ACCESS_DENIED_ACE_TYPE = 1
# Object entries keep a flags field and up to two GUIDs before the SID.
_OBJECT_ALLOW_ACE_TYPES = frozenset({5, 11})
# Plain, object, conditional and conditional object entries all grant access.
_ALLOW_ACE_TYPES = frozenset({_ACCESS_ALLOWED_ACE_TYPE, 9}) | _OBJECT_ALLOW_ACE_TYPES
# Deny entries (1, 6, 10, 12) and audit or alarm entries grant nothing.
_NOT_GRANTING_ACE_TYPES = frozenset({1, 6, 10, 12, 2, 3, 7, 8, 13, 14, 15, 16})
_SID_MAX_PARTS = 15


def _sid_bytes(text: str) -> bytes:
    """The binary form of a SID such as ``S-1-5-32-545``."""
    _, revision, authority, *rest = text.split("-")
    return (
        bytes([int(revision), len(rest)])
        + int(authority).to_bytes(6, "big")
        + struct.pack(f"<{len(rest)}I", *map(int, rest))
    )


def _sid_text(sid: bytes) -> str:
    """The text form of a binary SID that ``_read_sid`` accepted."""
    parts = struct.unpack_from(f"<{sid[1]}I", sid, 8)
    return "-".join(map(str, ("S", sid[0], int.from_bytes(sid[2:8], "big"), *parts)))


def _account_name(sid: bytes) -> str:
    """The name Windows has for ``sid``, or nothing. Never raises."""
    if sys.platform == "win32":
        return _windows_account_name(sid)
    return ""


def _read_sid(raw: bytes) -> bytes:
    """The SID that ``raw`` starts with. ``raw`` may be longer."""
    if len(raw) < 8 or raw[0] != 1 or raw[1] > _SID_MAX_PARTS or len(raw) < 8 + 4 * raw[1]:
        raise PrivatePathError("private_path_acl_unavailable")
    return raw[: 8 + 4 * raw[1]]


def _acl_entries(raw: bytes) -> list[tuple[int, int, int, bytes]]:
    """The type, flags, mask and SID of each entry in a binary ACL.

    Only entries that grant access have a mask and SID here, whatever their
    type; any other entry has neither. An ACL that cannot be read in full is
    refused.
    """
    if len(raw) < 8:
        raise PrivatePathError("private_path_acl_unavailable")
    count = int.from_bytes(raw[4:6], "little")
    entries = []
    offset = 8
    for _ in range(count):
        if offset + 4 > len(raw):
            raise PrivatePathError("private_path_acl_unavailable")
        kind, flags, size = struct.unpack_from("<BBH", raw, offset)
        entry = raw[offset : offset + size]
        if size < 4 or len(entry) != size:
            raise PrivatePathError("private_path_acl_unavailable")
        if kind in _ALLOW_ACE_TYPES:
            start = 8
            if kind in _OBJECT_ALLOW_ACE_TYPES:
                if size < 12:
                    raise PrivatePathError("private_path_acl_unavailable")
                present = int.from_bytes(entry[8:12], "little")
                start = 12 + 16 * bool(present & 1) + 16 * bool(present & 2)
            # A conditional entry keeps its condition after the SID.
            sid = _read_sid(entry[start:])
            entries.append((kind, flags, int.from_bytes(entry[4:8], "little"), sid))
        else:
            if kind == _ACCESS_DENIED_ACE_TYPE:
                _read_sid(entry[8:])
            entries.append((kind, flags, 0, b""))
        offset += size
    return entries


# Rights that let their holder replace a folder or what it holds: add a file,
# add a subfolder, delete a child, delete, change the entries, take ownership.
_DANGEROUS_ACCESS = 0x2 | 0x4 | 0x40 | 0x10000 | 0x40000 | 0x80000
# The root directory of a local volume is held to fewer of them (#767): delete
# a child, change the entries, take ownership. Windows gives ordinary users
# the right to add to a default root, which cannot replace a folder that is
# already there, and the root directory of a volume cannot itself be deleted
# or renamed. Any other root a path starts from, such as a subst of a folder or
# a share, is an ordinary folder and gets the full list.
_ROOT_DANGEROUS_ACCESS = 0x40 | 0x40000 | 0x80000
# What Windows turns each generic right into when it checks access to a file
# or folder: read, write, execute, all.
_GENERIC_FILE_RIGHTS = (
    (0x80000000, 0x120089),
    (0x40000000, 0x120116),
    (0x20000000, 0x1200A0),
    (0x10000000, 0x1F01FF),
)
# SYSTEM and Administrators can take any folder whatever its entries say, and
# TrustedInstaller owns the operating system's folders. CREATOR OWNER names
# whoever creates a child, which only a trusted account may do; OWNER RIGHTS
# names the owner, who may rewrite the entries with or without it.
_TRUSTED_OWNERS = frozenset(map(_sid_bytes, (
    "S-1-5-18",
    "S-1-5-32-544",
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",
)))
_TRUSTED_SIDS = _TRUSTED_OWNERS | frozenset(map(_sid_bytes, (
    "S-1-3-0",
    "S-1-3-4",
)))


def _file_rights(mask: int) -> int:
    """``mask`` with the file rights that its generic rights stand for.

    An entry written without mapping, and an inherit-only entry, keep generic
    rights as stored (#752).
    """
    for generic, rights in _GENERIC_FILE_RIGHTS:
        if mask & generic:
            mask |= rights
    return mask


def _require_parent_acl(
    entries: list[tuple[int, int, int, bytes]],
    account: bytes = b"",
    refused: int = _DANGEROUS_ACCESS,
) -> None:
    """Refuse a parent folder that an account outside the trusted ones may change.

    ``account`` is the SID the process runs as, and ``refused`` the rights that
    count as changing the folder. Each entry is judged alone. A
    condition is not evaluated, so a conditional grant counts as a grant, and a
    deny entry never excuses one. An inherit-only entry counts too: it applies
    to folders created here later. An entry of a type this module does not know
    is refused, because it may grant access.
    """
    for kind, _, mask, sid in entries:
        if kind in _ALLOW_ACE_TYPES:
            if (
                sid != account
                and sid not in _TRUSTED_SIDS
                and _file_rights(mask) & refused
            ):
                raise PrivatePathError("private_path_acl_unsafe", account=sid)
        elif kind not in _NOT_GRANTING_ACE_TYPES:
            raise PrivatePathError("private_path_acl_unsafe")


def _require_parent_owner(owner: bytes, account: bytes = b"") -> None:
    """Refuse a parent folder whose owner is not trusted.

    An owner may rewrite the entries whatever they say. CREATOR OWNER and
    OWNER RIGHTS stand for an owner in an entry and are never one themselves.
    """
    if owner != account and owner not in _TRUSTED_OWNERS:
        raise PrivatePathError("private_path_acl_unsafe", account=owner, owner=True)


def _names_a_drive_letter(root: PurePath) -> bool:
    """Whether a root is written as a plain drive letter, such as ``D:\\``."""
    drive = root.drive
    return len(drive) == 2 and drive[0].isascii() and drive[0].isalpha() and drive[1] == ":"


# What Windows answers for a root that is not a mount point: a subst of a folder,
# a mapped letter and a share, as seen on Windows Server 2025.
_ERROR_INVALID_PARAMETER = 87


def _volume_answer(found: bool, error: int) -> bool:
    """Whether a root is a volume, from the result of asking Windows and its error.

    An error that does not say "not a mount point" leaves the question open. It
    refuses the path as an unreadable DACL does.
    """
    if found:
        return True
    if error == _ERROR_INVALID_PARAMETER:
        return False
    refusal = PrivatePathError("private_path_acl_unavailable", windows_error=error)
    refusal.volume_error = error
    refusal.add_note(f"winerror={error}")
    raise refusal


def _is_root_of_a_volume(root: PurePath, is_volume) -> bool:
    """Whether ``root`` is the root directory of a local volume.

    ``is_volume`` asks Windows and answers yes or no. A failure to ask, or any
    other answer, refuses the path.
    """
    if not _names_a_drive_letter(root):
        return False
    try:
        answer = is_volume(root)
    except (OSError, ValueError, TypeError, ctypes.ArgumentError) as exc:
        raise PrivatePathError("private_path_acl_unavailable") from exc
    if answer is not True and answer is not False:
        raise PrivatePathError("private_path_acl_unavailable")
    return answer


def _check_ancestry(path: PurePath, security, account: bytes, is_volume) -> None:
    """Refuse ``path`` when a folder above it fails the parent rules.

    ``security`` gives the owner and the entries of a folder, and ``account``
    is the SID the process runs as. A refusal records the folder it is about.

    The walk ends with the root, which is inspected too (#767). A root gets
    the rule for the root of a volume only when it is written as a drive
    letter and ``is_volume`` says that Windows has a volume mounted there;
    every other root is judged like any folder, and a refusal says that it was. A path that is not absolute
    ends at a folder that is not a root, and that folder is not inspected.
    """
    parent = path.parent
    while True:
        is_root = parent == parent.parent
        if is_root and not parent.root:
            return
        strict_root = False
        try:
            strict_root = is_root and not _is_root_of_a_volume(parent, is_volume)
            refused = (
                _ROOT_DANGEROUS_ACCESS if is_root and not strict_root else _DANGEROUS_ACCESS
            )
            owner, entries = security(parent)
            _require_parent_acl(entries, account, refused)
            _require_parent_owner(owner, account)
        except PrivatePathError as failure:
            failure.folder = str(parent)
            failure.strict_root = strict_root
            raise
        if is_root:
            return
        parent = parent.parent


_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_ACCESS_DENIED = 5
_NOT_FOUND_ERRORS = frozenset({_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND})
# What ``_open_sidecar`` returns for a sidecar that is gone; never a handle.
_SIDECAR_ABSENT = object()


def name_is_absent(path: str | Path) -> bool:
    """Whether the system says there is nothing under this name, not even a link.

    Any other failure to look is not that answer and is raised with its error
    (#819), so a caller can decide with this whether there is a file to check
    (#844). Windows raises ``FileNotFoundError`` for further errors too, so
    there the number decides.
    """
    try:
        os.lstat(path)
    except (OSError, ValueError) as failure:
        missing = _ERROR_FILE_NOT_FOUND if isinstance(failure, FileNotFoundError) else None
        error = getattr(failure, "winerror", missing)
        if error in _NOT_FOUND_ERRORS:
            return True
        raise PrivatePathError("private_path_type", windows_error=error) from None
    return False


def _open_sidecar(path: Path, open_sidecar, invalid):
    """The handle of a sidecar, or ``_SIDECAR_ABSENT`` when it is gone.

    ``open_sidecar`` returns a handle and the Windows error, and ``invalid`` is
    the handle of a failed open. SQLite creates and deletes its sidecars while
    other connections work. A sidecar being deleted refuses to open with
    access denied while its name is still visible, so access denied is
    retried for a short, bounded time (#630). Any other failure, and access
    denied that outlasts the bound, still refuses the storage. The refusal is
    unanswered only when every failure on the way was, the retries included.
    """
    deadline = time.monotonic() + SIDECAR_RETRY_SECONDS
    unanswered = True
    while True:
        handle, error = open_sidecar(path)
        if handle != invalid:
            return handle
        if error in _NOT_FOUND_ERRORS:
            return _SIDECAR_ABSENT
        # A dangling link is still there, so it is refused like any other link.
        unanswered = unanswered and error in _UNANSWERED_ERRORS
        try:
            if name_is_absent(path):
                return _SIDECAR_ABSENT
        except PrivatePathError as failure:
            unanswered = unanswered and failure.unanswered
        if error != _ERROR_ACCESS_DENIED or time.monotonic() >= deadline:
            refusal = PrivatePathError(
                "private_path_type", windows_error=error if unanswered else None
            )
            refusal.add_note(f"winerror={error}")
            raise refusal
        time.sleep(_SIDECAR_RETRY_PAUSE)


def _sidecar_passes(check, *gone) -> bool:
    """Whether an opened sidecar passes ``check``; false when it is gone.

    A refusal is dropped only when one of ``gone`` says that the file is being
    deleted. A question that fails is not a yes, and its error replaces the
    refusal only to turn an unanswered one into an unsafe one (#819).
    """
    try:
        check()
    except PrivatePathError as failure:
        refusal = failure
        for question in gone:
            try:
                if question():
                    return False
            except PrivatePathError as second:
                if refusal.unanswered and not second.unanswered:
                    refusal = second
        raise refusal
    return True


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


def _cleanup_staging(target: Path) -> bool:
    """Try every staging entry, then report whether the directory was removed."""
    retained = False
    try:
        children = list(target.iterdir())
    except OSError:
        children = []
        retained = True
    for child in children:
        if child.is_file() and not child.is_symlink():
            try:
                child.unlink()
            except OSError:
                retained = True
        else:
            retained = True
    try:
        target.rmdir()
    except OSError:
        retained = True
    return not retained


if sys.platform == "win32":
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

    _TOKEN_QUERY = 0x0008
    _TOKEN_USER = 1
    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x00000001
    _DACL_SECURITY_INFORMATION = 0x00000004
    _FILE_ATTRIBUTE_DIRECTORY = 0x10
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x400
    _INHERITED_ACE = 0x10
    _OBJECT_INHERIT_ACE = 0x1
    _CONTAINER_INHERIT_ACE = 0x2
    _SE_DACL_PROTECTED = 0x1000
    _FILE_ALL_ACCESS = 0x1F01FF
    _GENERIC_READ = 0x80000000
    _FILE_SHARE_ALL = 0x7
    _OPEN_EXISTING = 3
    _ERROR_FILE_EXISTS = 80
    _ERROR_ALREADY_EXISTS = 183
    _FILE_READ_ATTRIBUTES = 0x80
    _DELETE = 0x00010000
    _FILE_RENAME_INFORMATION_CLASS = 10
    _STATUS_OBJECT_NAME_COLLISION = 0xC0000035 - 0x100000000
    _STATUS_SHARING_VIOLATION = 0xC0000043 - 0x100000000
    _STATUS_ACCESS_DENIED = 0xC0000022 - 0x100000000
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TOKEN_USER_STRUCT(ctypes.Structure):
        _fields_ = [("User", _SID_AND_ATTRIBUTES)]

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

    class _IO_STATUS_BLOCK(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]

    class _FILE_RENAME_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("ReplaceIfExists", wintypes.BOOLEAN),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.ULONG),
            ("FileName", wintypes.WCHAR * 1),
        ]

    class _FILE_STANDARD_INFO(ctypes.Structure):
        _fields_ = [
            ("AllocationSize", ctypes.c_longlong),
            ("EndOfFile", ctypes.c_longlong),
            ("NumberOfLinks", wintypes.DWORD),
            ("DeletePending", wintypes.BOOLEAN),
            ("Directory", wintypes.BOOLEAN),
        ]

    _ntdll.NtSetInformationFile.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_IO_STATUS_BLOCK), ctypes.c_void_p,
        wintypes.ULONG, ctypes.c_int,
    ]
    _ntdll.NtSetInformationFile.restype = ctypes.c_long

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
    _advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.LocalFree.argtypes = [wintypes.HANDLE]
    _kernel32.GetVolumeNameForVolumeMountPointW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
    ]
    _kernel32.GetVolumeNameForVolumeMountPointW.restype = wintypes.BOOL
    _kernel32.GetFileAttributesW.argtypes = [wintypes.LPWSTR]
    # Without this the failure value 0xFFFFFFFF comes back as a signed -1 (#739).
    _kernel32.GetFileAttributesW.restype = wintypes.DWORD
    _kernel32.CreateDirectoryW.argtypes = [wintypes.LPWSTR, ctypes.c_void_p]
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    _kernel32.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    _kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL

    _advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)
    ]
    _advapi32.LookupAccountSidW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_int),
    ]
    _advapi32.LookupAccountSidW.restype = wintypes.BOOL

    def _ask(call, *arguments):
        """Call Windows; the result, and the error number for when it failed.

        The number is read before anything else can overwrite it, and is 0 when
        a failed call set none. It means nothing after a call that succeeded.
        """
        ctypes.set_last_error(0)
        result = call(*arguments)
        return result, ctypes.get_last_error()

    def _windows_account_name(sid: bytes) -> str:
        try:
            name = ctypes.create_unicode_buffer(256)
            domain = ctypes.create_unicode_buffer(256)
            name_size, domain_size = wintypes.DWORD(256), wintypes.DWORD(256)
            use = ctypes.c_int()
            if not _advapi32.LookupAccountSidW(
                None, ctypes.create_string_buffer(sid, len(sid)), name,
                ctypes.byref(name_size), domain, ctypes.byref(domain_size),
                ctypes.byref(use),
            ):
                return ""
        except (OSError, ValueError, TypeError, ctypes.ArgumentError):
            return ""
        return f"{domain.value}\\{name.value}" if domain.value else name.value

    def _sid_string(sid: ctypes.c_void_p) -> str:
        string = wintypes.LPWSTR()
        converted, error = _ask(
            _advapi32.ConvertSidToStringSidW, sid, ctypes.byref(string)
        )
        if not converted:
            raise PrivatePathError("private_path_acl_unavailable", windows_error=error)
        try:
            return string.value
        finally:
            _kernel32.LocalFree(string)

    def _current_sid_string() -> str:
        token = wintypes.HANDLE()
        opened, error = _ask(
            _advapi32.OpenProcessToken,
            _kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token),
        )
        if not opened:
            raise PrivatePathError("private_path_acl_unavailable", windows_error=error)
        try:
            size = wintypes.DWORD()
            # This one fails on purpose: it only says how much room is needed.
            answered, error = _ask(
                _advapi32.GetTokenInformation,
                token, _TOKEN_USER, None, 0, ctypes.byref(size),
            )
            if size.value == 0:
                raise PrivatePathError(
                    "private_path_acl_unavailable",
                    windows_error=None if answered else error,
                )
            buffer = ctypes.create_string_buffer(size.value)
            answered, error = _ask(
                _advapi32.GetTokenInformation,
                token, _TOKEN_USER, buffer, size.value, ctypes.byref(size),
            )
            if not answered:
                raise PrivatePathError("private_path_acl_unavailable", windows_error=error)
            sid = ctypes.cast(
                ctypes.cast(buffer, ctypes.POINTER(_TOKEN_USER_STRUCT)).contents.User.Sid,
                ctypes.c_void_p,
            )
            return _sid_string(sid)
        finally:
            _kernel32.CloseHandle(token)

    @cache
    def _current_sid() -> bytes:
        """The user this process runs as, which cannot change while it runs."""
        return _sid_bytes(_current_sid_string())

    def _sid_at(sid: ctypes.c_void_p) -> bytes:
        # The second byte is the number of 4-byte parts after the first 8 bytes.
        parts = ctypes.string_at(sid, 8)[1]
        if parts > _SID_MAX_PARTS:  # never read past a damaged one
            raise PrivatePathError("private_path_acl_unavailable")
        return _read_sid(ctypes.string_at(sid, 8 + 4 * parts))

    def _acl_at(acl: ctypes.c_void_p) -> list[tuple[int, int, int, bytes]]:
        size = int.from_bytes(ctypes.string_at(acl, 8)[2:4], "little")
        return _acl_entries(ctypes.string_at(acl, size))

    def _parent_security(parent: Path) -> tuple[bytes, list[tuple[int, int, int, bytes]]]:
        """The owner and the permission entries of a parent folder."""
        attributes, error = _ask(_kernel32.GetFileAttributesW, str(parent))
        if attributes == 0xFFFFFFFF:
            raise PrivatePathError("private_path_acl_unavailable", windows_error=error)
        if attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise PrivatePathError("private_path_reparse")
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        status = _advapi32.GetNamedSecurityInfoW(
            str(parent), _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(owner), None, ctypes.byref(dacl), None,
            ctypes.byref(descriptor),
        )
        if status != 0 or not owner or not dacl or not descriptor:
            if descriptor:
                _kernel32.LocalFree(descriptor)
            # This call returns its error instead of setting it.
            raise PrivatePathError("private_path_acl_unavailable", windows_error=status)
        try:
            present = wintypes.BOOL()
            defaulted = wintypes.BOOL()
            acl = ctypes.c_void_p()
            # A failure here counts as unsafe whatever its error: it is not passed on.
            if not _advapi32.GetSecurityDescriptorDacl(
                descriptor, ctypes.byref(present), ctypes.byref(acl),
                ctypes.byref(defaulted),
            ) or not present.value or not acl:
                raise PrivatePathError("private_path_acl_unsafe")
            return _sid_at(owner), _acl_at(acl)
        finally:
            _kernel32.LocalFree(descriptor)

    def _volume_query(root: Path) -> tuple[bool, int]:
        """Ask Windows for the volume mounted at ``root``: found, and the error if not."""
        name = ctypes.create_unicode_buffer(64)
        found, error = _ask(
            _kernel32.GetVolumeNameForVolumeMountPointW, str(root), name, 64
        )
        return (True, 0) if found else (False, error)

    def _is_volume_root(root: Path) -> bool:
        """Whether Windows has a volume mounted at ``root``."""
        return _volume_answer(*_volume_query(root))

    def _windows_ancestry(path: Path) -> None:
        _check_ancestry(Path(path), _parent_security, _current_sid(), _is_volume_root)

    def _windows_handle_info(handle) -> _BY_HANDLE_FILE_INFORMATION:
        info = _BY_HANDLE_FILE_INFORMATION()
        answered, error = _ask(
            _kernel32.GetFileInformationByHandle, handle, ctypes.byref(info)
        )
        if not answered:
            raise PrivatePathError("private_path_acl_unavailable", windows_error=error)
        return info

    def _windows_handle_identity(handle) -> tuple[int, int]:
        info = _windows_handle_info(handle)
        return (
            info.dwVolumeSerialNumber,
            (info.nFileIndexHigh << 32) | info.nFileIndexLow,
        )

    def _windows_delete_pending(handle) -> bool:
        standard = _FILE_STANDARD_INFO()
        answered, error = _ask(
            _kernel32.GetFileInformationByHandleEx,
            handle, 1, ctypes.byref(standard), ctypes.sizeof(standard),
        )
        if not answered:
            raise PrivatePathError("private_path_acl_unavailable", windows_error=error)
        return bool(standard.DeletePending)

    def _windows_unlinked(handle) -> bool:
        return _windows_handle_info(handle).nNumberOfLinks == 0

    def _windows_private_handle(handle, *, directory: bool) -> None:
        info = _windows_handle_info(handle)
        if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise PrivatePathError("private_path_reparse")
        if bool(info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY) != directory:
            raise PrivatePathError("private_path_type")
        if not directory and info.nNumberOfLinks == 0:
            # Unsafe either way; the question only picks the category.
            pending = False
            with suppress(PrivatePathError):
                pending = _windows_delete_pending(handle)
            raise PrivatePathError(
                "private_path_type" if pending else "private_path_acl_unsafe"
            )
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
            # This call returns its error instead of setting it.
            raise PrivatePathError("private_path_acl_unavailable", windows_error=status)
        try:
            owner_sid = _sid_at(owner)
            if owner_sid != _current_sid():
                raise PrivatePathError("private_path_owner_mismatch")
            control = wintypes.WORD()
            revision = wintypes.DWORD()
            answered, error = _ask(
                _advapi32.GetSecurityDescriptorControl,
                descriptor, ctypes.byref(control), ctypes.byref(revision),
            )
            if not answered:
                raise PrivatePathError("private_path_acl_unavailable", windows_error=error)
            if directory and not control.value & _SE_DACL_PROTECTED:
                raise PrivatePathError("private_path_acl_unsafe")
            present = wintypes.BOOL()
            defaulted = wintypes.BOOL()
            acl = ctypes.c_void_p()
            # A failure here counts as unsafe whatever its error: it is not passed on.
            if not _advapi32.GetSecurityDescriptorDacl(
                descriptor, ctypes.byref(present), ctypes.byref(acl),
                ctypes.byref(defaulted),
            ) or not present.value or not acl:
                raise PrivatePathError("private_path_acl_unsafe")
            entries = _acl_at(acl)
            if not entries:
                raise PrivatePathError("private_path_acl_unsafe")
            for kind, flags, mask, sid in entries:
                if kind != _ACCESS_ALLOWED_ACE_TYPE:
                    raise PrivatePathError("private_path_acl_unsafe")
                if sid != owner_sid:
                    raise PrivatePathError("private_path_acl_unsafe")
                if mask != _FILE_ALL_ACCESS:
                    raise PrivatePathError("private_path_acl_unsafe")
                if directory and (
                    flags & (_OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE)
                ) != (_OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE):
                    raise PrivatePathError("private_path_acl_unsafe")
        finally:
            _kernel32.LocalFree(descriptor)

    def _windows_private(path: Path, *, directory: bool) -> None:
        flags = _FILE_FLAG_OPEN_REPARSE_POINT
        if directory:
            flags |= _FILE_FLAG_BACKUP_SEMANTICS
        handle, error = _ask(
            _kernel32.CreateFileW,
            str(path), _GENERIC_READ, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
            flags, None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise PrivatePathError("private_path_type", windows_error=error)
        try:
            _windows_private_handle(handle, directory=directory)
        finally:
            _kernel32.CloseHandle(handle)

    def _windows_open_sidecar(path: Path):
        """Open a sidecar for inspection; return the handle and the last error."""
        handle, error = _ask(
            _kernel32.CreateFileW,
            str(path), _GENERIC_READ, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
            _FILE_FLAG_OPEN_REPARSE_POINT, None,
        )
        return handle, error if handle == _INVALID_HANDLE_VALUE else 0

    def _windows_sidecar_private(path: Path) -> bool:
        handle = _open_sidecar(path, _windows_open_sidecar, _INVALID_HANDLE_VALUE)
        if handle is _SIDECAR_ABSENT:
            return False
        try:
            return _sidecar_passes(
                lambda: _windows_private_handle(handle, directory=False),
                lambda: _windows_delete_pending(handle),
                lambda: _windows_unlinked(handle),
            )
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
                # An absent sidecar passes; a dangling link is refused.
                _windows_sidecar_private(self._path.with_name(self._path.name + suffix))
            if private_identity(self._path) != self._identity:
                raise PrivatePathError("private_path_identity_changed")

        def close(self) -> None:
            handle, self._handle = self._handle, None
            if handle is not None:
                _kernel32.CloseHandle(handle)

    class WindowsPrivateParent:
        def __init__(self, path: Path, handle, identity):
            self.path = path
            self._handle = handle
            self._identity = identity

        @property
        def identity(self) -> tuple[int, int]:
            return self._identity

        def verify(self) -> None:
            _windows_ancestry(self.path)
            _windows_private_handle(self._handle, directory=True)
            if private_identity(self.path) != self._identity:
                raise PrivatePathError("private_path_identity_changed")

        def rename_into(self, file_handle, name: str) -> None:
            if not name or name in (".", "..") or "/" in name or "\\" in name:
                raise ValueError("destination must be a single file name")
            encoded = name.encode("utf-16-le")
            offset = _FILE_RENAME_INFORMATION.FileName.offset
            size = offset + len(encoded)
            buffer = ctypes.create_string_buffer(size)
            ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
            info = ctypes.cast(buffer, ctypes.POINTER(_FILE_RENAME_INFORMATION)).contents
            info.ReplaceIfExists = False
            info.RootDirectory = self._handle
            info.FileNameLength = len(encoded)
            iosb = _IO_STATUS_BLOCK()
            status = _ntdll.NtSetInformationFile(
                file_handle, ctypes.byref(iosb), buffer, size,
                _FILE_RENAME_INFORMATION_CLASS,
            )
            if status == 0:
                return
            if status == _STATUS_OBJECT_NAME_COLLISION:
                raise FileExistsError("destination already exists")
            if status == _STATUS_SHARING_VIOLATION:
                raise OSError("could not publish into the private directory")
            if status == _STATUS_ACCESS_DENIED:
                raise PrivatePathError("private_path_acl_unavailable")
            raise OSError("could not publish into the private directory")

        def close(self) -> None:
            handle, self._handle = self._handle, None
            if handle is not None:
                _kernel32.CloseHandle(handle)

    class WindowsPublishFile:
        def __init__(self, path: Path, handle, identity):
            self.path = path
            self._handle = handle
            self._identity = identity

        @property
        def identity(self) -> tuple[int, int]:
            return self._identity

        def verify(self) -> None:
            if self._handle is None:
                raise PrivatePathError("private_path_identity_changed")
            _windows_private_handle(self._handle, directory=False)
            if _windows_handle_identity(self._handle) != self._identity:
                raise PrivatePathError("private_path_identity_changed")

        def rename_into(self, parent: WindowsPrivateParent, name: str) -> None:
            parent.rename_into(self._handle, name)

        def close(self) -> None:
            handle, self._handle = self._handle, None
            if handle is not None:
                _kernel32.CloseHandle(handle)

    def open_windows_parent(path: str | Path) -> WindowsPrivateParent:
        target = Path(path)
        _windows_ancestry(target)
        handle, error = _ask(
            _kernel32.CreateFileW,
            str(target), _GENERIC_READ, _FILE_SHARE_ALL & ~0x4, None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT, None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise PrivatePathError("private_path_type", windows_error=error)
        try:
            _windows_private_handle(handle, directory=True)
            identity = _windows_handle_identity(handle)
            _windows_ancestry(target)
            if private_identity(target) != identity:
                raise PrivatePathError("private_path_identity_changed")
        except BaseException:
            _kernel32.CloseHandle(handle)
            raise
        return WindowsPrivateParent(target, handle, identity)

    def open_windows_publish_file(
        path: str | Path, expected_identity: tuple[int, int]
    ) -> WindowsPublishFile:
        target = Path(path)
        handle, error = _ask(
            _kernel32.CreateFileW,
            str(target), _GENERIC_READ | 0x40000000 | _DELETE,
            _FILE_SHARE_ALL & ~0x4, None, _OPEN_EXISTING,
            _FILE_FLAG_OPEN_REPARSE_POINT, None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise PrivatePathError("private_path_identity_changed", windows_error=error)
        try:
            _windows_private_handle(handle, directory=False)
            identity = _windows_handle_identity(handle)
            if identity != expected_identity:
                raise PrivatePathError("private_path_identity_changed")
        except BaseException:
            _kernel32.CloseHandle(handle)
            raise
        return WindowsPublishFile(target, handle, identity)

    class WindowsStorageGuard:
        def __init__(
            self,
            *,
            expected_identity: tuple[int, int] | None = None,
            expect_absent: bool = False,
        ):
            self._expected_identity = expected_identity
            self._expect_absent = expect_absent

        def acquire(self, path: Path, *, create: bool):
            _windows_ancestry(path)
            if self._expect_absent and not create:
                raise PrivatePathError("private_path_identity_changed")
            if create:
                sddl = f"D:P(A;OICI;FA;;;{_current_sid_string()})"
                descriptor = ctypes.c_void_p()
                converted, error = _ask(
                    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW,
                    sddl, 1, ctypes.byref(descriptor), None,
                )
                if not converted:
                    raise PrivatePathError("private_path_acl_unavailable", windows_error=error)
                try:
                    attributes = _SECURITY_ATTRIBUTES(
                        ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False
                    )
                    handle, error = _ask(
                        _kernel32.CreateFileW,
                        str(path), _GENERIC_READ | 0x40000000, _FILE_SHARE_ALL & ~0x4,
                        ctypes.byref(attributes), 1, _FILE_FLAG_OPEN_REPARSE_POINT, None,
                    )
                finally:
                    _kernel32.LocalFree(descriptor)
                if handle == _INVALID_HANDLE_VALUE:
                    if error in (_ERROR_FILE_EXISTS, _ERROR_ALREADY_EXISTS):
                        raise PrivatePathError("private_path_identity_changed")
                    raise PrivatePathError("private_path_type", windows_error=error)
            else:
                handle, error = _ask(
                    _kernel32.CreateFileW,
                    str(path), _GENERIC_READ | 0x40000000, _FILE_SHARE_ALL & ~0x4,
                    None, _OPEN_EXISTING, _FILE_FLAG_OPEN_REPARSE_POINT, None,
                )
                if handle == _INVALID_HANDLE_VALUE:
                    if self._expected_identity is not None:
                        raise PrivatePathError(
                            "private_path_identity_changed", windows_error=error
                        )
                    raise PrivatePathError("private_path_type", windows_error=error)
            try:
                _windows_private_handle(handle, directory=False)
                identity = _windows_handle_identity(handle)
                if (
                    self._expected_identity is not None
                    and identity != self._expected_identity
                ):
                    raise PrivatePathError("private_path_identity_changed")
            except BaseException:
                _kernel32.CloseHandle(handle)
                raise
            return WindowsGuardedStorage(path, handle, identity)

    def private_identity(path: str | Path) -> tuple[int, int]:
        target = Path(path)
        flags = _FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS
        handle, error = _ask(
            _kernel32.CreateFileW,
            str(target), _GENERIC_READ, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
            flags, None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise PrivatePathError("private_path_type", windows_error=error)
        try:
            return _windows_handle_identity(handle)
        finally:
            _kernel32.CloseHandle(handle)

    def _create_private_directory(path: Path) -> None:
        _windows_ancestry(path)
        sddl = f"D:P(A;OICI;FA;;;{_current_sid_string()})"
        descriptor = ctypes.c_void_p()
        converted, error = _ask(
            _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW,
            sddl, 1, ctypes.byref(descriptor), None,
        )
        if not converted:
            raise PrivatePathError("private_path_acl_unavailable", windows_error=error)
        try:
            attributes = _SECURITY_ATTRIBUTES(
                ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False
            )
            created, error = _ask(
                _kernel32.CreateDirectoryW, str(path), ctypes.byref(attributes)
            )
            if not created:
                raise PrivatePathError("private_path_type", windows_error=error)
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
        except BaseException as exc:
            if not _cleanup_staging(target):
                exc.add_note("private_path_staging_retained")
            raise
        else:
            if not _cleanup_staging(target):
                raise PrivatePathError("private_path_staging_retained")

else:
    class WindowsStorageGuard:
        def __init__(
            self,
            *,
            expected_identity: tuple[int, int] | None = None,
            expect_absent: bool = False,
        ):
            self._expected_identity = expected_identity
            self._expect_absent = expect_absent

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
        except BaseException as exc:
            if not _cleanup_staging(target):
                exc.add_note("private_path_staging_retained")
            raise
        else:
            if not _cleanup_staging(target):
                raise PrivatePathError("private_path_staging_retained")


def verify_private_tree(path: str | Path) -> Path:
    """Verify a private root and every descendant, failing closed."""
    root = require_private(path)
    try:
        children = list(root.iterdir())
    except OSError as failure:
        raise PrivatePathError(
            "private_path_acl_unavailable",
            windows_error=getattr(failure, "winerror", None),
        ) from None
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


def require_windows_sidecar(path: str | Path) -> None:
    """Enforce the Windows owner-only rule on a SQLite sidecar.

    Another process may delete the sidecar at any time, and one that is gone or
    going counts as absent. The caller checks the parent folder.
    """
    if sys.platform == "win32":
        _windows_sidecar_private(Path(path))


def require_windows_private(path: str | Path, *, directory: bool = True) -> None:
    """Enforce the Windows owner-only rule; POSIX callers keep their own checks."""
    if sys.platform == "win32":
        require_private(path, directory=directory)
