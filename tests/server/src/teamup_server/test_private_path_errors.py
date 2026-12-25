"""How the storage check reads a Windows error: unanswered, unsafe or absent (#809, #819).

The tests without a marker run everywhere, with errors made up here. The Windows
tests make one real API call fail, or produce the failure for real.
"""

import ctypes
import os
import subprocess
import sys
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest
from teamup_server import private_paths
from teamup_server.private_paths import PrivatePathError, create_private_directory

from tests._env import minimal_env

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")

# Memory, system resources and quota, from winerror.h.
UNANSWERED = [8, 14, 1450, 1451, 1452, 1453, 1454, 1455, 1816]
# No number, no error, not found, too many open files, access denied, bad handle,
# sharing, a bad parameter, disk full, delete pending, device failure, a server's
# memory, disk quota, the neighbours of the range above, and ones nobody knows.
UNSAFE = [
    None, 0, 1, 2, 3, 4, 5, 6, 32, 33, 87, 112, 122, 303, 1117, 1130, 1295, 1449,
    1456, 1815, 1817, 99999, -1,
]
KINDS = [*((error, True) for error in UNANSWERED), *((error, False) for error in UNSAFE)]
INVALID = -1
FULL_RETRY = 16


@pytest.mark.parametrize("error,unanswered", KINDS)
def test_only_a_listed_resource_error_is_unanswered(error, unanswered):
    refusal = PrivatePathError("private_path_type", windows_error=error)
    assert refusal.unanswered is unanswered


def test_a_refusal_is_unsafe_unless_an_error_says_otherwise():
    assert PrivatePathError("private_path_acl_unavailable").unanswered is False


def test_the_kind_adds_nothing_to_what_a_refusal_says():
    plain = PrivatePathError("private_path_type")
    unanswered = PrivatePathError("private_path_type", windows_error=1450)
    assert str(unanswered) == repr(unanswered.args[0])[1:-1] == "private_path_type"
    assert unanswered.describe() == plain.describe()
    assert repr(unanswered) == repr(plain)
    assert vars(unanswered) == {**vars(plain), "unanswered": True}


@pytest.mark.parametrize("error,unanswered", [
    (error, kind) for error, kind in KINDS if error not in (None, 87)
])
def test_a_volume_question_that_fails_keeps_its_kind_through_the_walk(error, unanswered):
    with pytest.raises(PrivatePathError) as failure:
        private_paths._check_ancestry(
            PureWindowsPath("D:\\TeamUp"),
            lambda folder: pytest.fail("the root was read"),
            b"",
            lambda root: private_paths._volume_answer(False, error),
        )
    assert failure.value.category == "private_path_acl_unavailable"
    assert failure.value.unanswered is unanswered


def _os_error(winerror):
    """What ``os`` raises for a Windows error; ``None`` is one without a number."""
    if sys.platform == "win32" and winerror is not None:
        return OSError(0, "injected", None, winerror)
    # Windows raises FileNotFoundError for 15, 53, 67 and 161 as well as 2 and 3.
    missing = winerror in (None, 2, 3, 15, 53, 67, 161)
    failure = OSError(2 if missing else 22, "injected")
    if sys.platform != "win32":
        failure.winerror = winerror
    return failure


@pytest.fixture
def clock(monkeypatch):
    """The time as ``private_paths`` sees it: only its own pauses pass it.

    So the number of tries does not depend on the machine. A retry that lasts
    for the whole bound pauses ``FULL_RETRY`` times. One that never ends fails.
    """
    clock = SimpleNamespace(now=0.0, pauses=0, calls=0)

    def monotonic():
        clock.calls += 1
        if clock.calls > 1000:
            pytest.fail("the retry does not end")
        return clock.now

    def sleep(seconds):
        clock.pauses += 1
        clock.now += seconds
        monotonic()

    monkeypatch.setattr(
        private_paths, "time", SimpleNamespace(monotonic=monotonic, sleep=sleep)
    )
    # Powers of two, so that the pauses add up to the bound exactly.
    monkeypatch.setattr(private_paths, "_SIDECAR_RETRY_PAUSE", 1 / 1024)
    monkeypatch.setattr(private_paths, "SIDECAR_RETRY_SECONDS", FULL_RETRY / 1024)
    return clock


def _open(tmp_path, monkeypatch, open_errors, lookup=0):
    """Open a sidecar that stays; each open fails in turn and the last error repeats.

    ``lookup`` is what looking up the name raises, or 0 when it finds the name.
    """
    sidecar = tmp_path / "teamup.sqlite3-wal"
    sidecar.write_bytes(b"wal")
    real = os.lstat
    errors = list(open_errors)

    def open_sidecar(path):
        return INVALID, errors.pop(0) if len(errors) > 1 else errors[0]

    def lstat(path, *arguments, **options):
        if lookup and str(path) == str(sidecar):
            raise lookup
        return real(path, *arguments, **options)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", lstat)
        try:
            return private_paths._open_sidecar(sidecar, open_sidecar, INVALID)
        except PrivatePathError as failure:
            return failure


@pytest.mark.parametrize("lookup", [None, 5, 8, 15, 32, 53, 67, 161, 303, 1450, "value"])
@pytest.mark.parametrize("open_error", [1450, 8, 1816, 5, 32, 303, 0])
def test_a_sidecar_is_not_absent_because_its_name_could_not_be_looked_up(
    tmp_path, monkeypatch, clock, open_error, lookup
):
    raised = ValueError("injected") if lookup == "value" else _os_error(lookup)
    outcome = _open(tmp_path, monkeypatch, [open_error], raised)
    assert isinstance(outcome, PrivatePathError), "the sidecar was taken for absent"
    assert outcome.category == "private_path_type"
    # Unanswered only when both failures were resource errors.
    assert outcome.unanswered is (open_error in UNANSWERED and lookup in UNANSWERED)
    assert outcome.__notes__ == [f"winerror={open_error}"]


@pytest.mark.parametrize("open_errors,unanswered,pauses", [
    ([1450], True, 0), ([5, 1450], False, 1), ([5, 5, 8], False, 2),
    ([5], False, FULL_RETRY), ([32], False, 0), ([303], False, 0),
])
def test_an_unsafe_answer_on_any_try_makes_the_refusal_unsafe(
    tmp_path, monkeypatch, clock, open_errors, unanswered, pauses
):
    # The name is there each time, so only the opens fail.
    outcome = _open(tmp_path, monkeypatch, open_errors)
    assert isinstance(outcome, PrivatePathError), "the sidecar was taken for absent"
    assert outcome.category == "private_path_type"
    assert outcome.unanswered is unanswered
    assert outcome.__notes__ == [f"winerror={open_errors[-1]}"]
    assert clock.pauses == pauses


def test_an_unsafe_lookup_on_an_earlier_try_is_not_forgotten(tmp_path, monkeypatch, clock):
    # Only the lookups differ: access denied is retried, so make it a resource error.
    monkeypatch.setattr(private_paths, "_ERROR_ACCESS_DENIED", 1450)
    lookups = [5, 1450]

    def lstat(path):
        raise _os_error(lookups.pop(0) if len(lookups) > 1 else lookups[0])

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", lstat)
        with pytest.raises(PrivatePathError) as failure:
            private_paths._open_sidecar(tmp_path / "wal", lambda path: (INVALID, 1450), INVALID)
    assert lookups == [1450]
    assert clock.pauses == FULL_RETRY
    assert failure.value.unanswered is False


@pytest.mark.parametrize("lookup", [2, 3])
@pytest.mark.parametrize("open_error", [5, 32, 1450])
def test_a_sidecar_whose_name_is_not_found_is_absent(
    tmp_path, monkeypatch, clock, open_error, lookup
):
    outcome = _open(tmp_path, monkeypatch, [open_error], _os_error(lookup))
    assert outcome is private_paths._SIDECAR_ABSENT


def test_a_name_is_absent_only_when_nothing_has_it(tmp_path):
    present = tmp_path / "file"
    present.write_bytes(b"")
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "missing")
    assert not private_paths.name_is_absent(present)
    assert not private_paths.name_is_absent(str(link))
    assert not private_paths.name_is_absent(tmp_path)
    assert private_paths.name_is_absent(tmp_path / "missing")
    assert private_paths.name_is_absent(str(tmp_path / "no-folder" / "missing"))


@pytest.mark.parametrize("error", [None, 5, 8, 15, 21, 53, 67, 123, 161, 1450, 1921])
def test_a_failed_look_does_not_make_a_name_absent(tmp_path, monkeypatch, error):
    def lstat(path):
        raise _os_error(error)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", lstat)
        with pytest.raises(PrivatePathError) as failure:
            private_paths.name_is_absent(tmp_path / "file")
    assert failure.value.category == "private_path_type"
    assert failure.value.unanswered is (error in UNANSWERED)


def _refuse(category, error=None):
    def ask():
        raise PrivatePathError(category, windows_error=error)
    return ask


def _yes():
    return True


def _no():
    return False


UNSAFE_CHECK = _refuse("private_path_owner_mismatch")
UNANSWERED_CHECK = _refuse("private_path_acl_unavailable", 1450)
DENIED = _refuse("private_path_type", 5)
STARVED = _refuse("private_path_type", 8)


def test_a_sidecar_that_passes_is_not_asked_about_again():
    def never():
        pytest.fail("asked")
    assert private_paths._sidecar_passes(lambda: None, never) is True


@pytest.mark.parametrize("check", [UNSAFE_CHECK, UNANSWERED_CHECK])
@pytest.mark.parametrize("gone", [
    (_yes, _no), (_no, _yes), (DENIED, _yes), (STARVED, _yes),
])
def test_a_refused_sidecar_that_is_gone_is_absent(check, gone):
    assert private_paths._sidecar_passes(check, *gone) is False


@pytest.mark.parametrize("check,gone,category,unanswered", [
    # An unsafe verdict stands, whatever the later questions answer.
    (UNSAFE_CHECK, (_no, _no), "private_path_owner_mismatch", False),
    (UNSAFE_CHECK, (STARVED, STARVED), "private_path_owner_mismatch", False),
    (UNSAFE_CHECK, (DENIED, DENIED), "private_path_owner_mismatch", False),
    # An unanswered one stands until a later question fails for another reason.
    (UNANSWERED_CHECK, (_no, _no), "private_path_acl_unavailable", True),
    (UNANSWERED_CHECK, (STARVED, STARVED), "private_path_acl_unavailable", True),
    (UNANSWERED_CHECK, (DENIED, _no), "private_path_type", False),
    (UNANSWERED_CHECK, (_no, DENIED), "private_path_type", False),
    (UNANSWERED_CHECK, (DENIED, STARVED), "private_path_type", False),
])
def test_a_later_question_never_makes_a_refusal_safer(check, gone, category, unanswered):
    with pytest.raises(PrivatePathError) as failure:
        private_paths._sidecar_passes(check, *gone)
    assert (failure.value.category, failure.value.unanswered) == (category, unanswered)


@pytest.mark.parametrize("error,unanswered", [(1450, True), (5, False), (None, False)])
def test_a_folder_that_cannot_be_listed_keeps_its_kind(
    tmp_path, monkeypatch, error, unanswered
):
    private = create_private_directory(tmp_path / "private")

    def iterdir(self):
        raise _os_error(error)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    with pytest.raises(PrivatePathError) as failure:
        private_paths.verify_private_tree(private)
    assert failure.value.category == "private_path_acl_unavailable"
    assert failure.value.unanswered is unanswered


# From here on one Windows call fails and everything else is real.

def _storage(tmp_path):
    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    database.write_bytes(b"database")
    return database


def _verify(tmp_path):
    storage = private_paths.WindowsStorageGuard().acquire(
        _storage(tmp_path), create=False
    )
    return storage.verify, storage.close


def _acquire(*, create=False, known=False):
    def prepare(tmp_path):
        database = _storage(tmp_path)
        identity = private_paths.private_identity(database) if known else None
        path = database.with_name("new.sqlite3") if create else database
        guard = private_paths.WindowsStorageGuard(expected_identity=identity)
        return lambda: guard.acquire(path, create=create), lambda: None
    return prepare


def _call(function, *arguments, directory=False):
    def prepare(tmp_path):
        database = _storage(tmp_path)
        target = database.parent if directory else database
        return (
            lambda: getattr(private_paths, function)(target, *arguments), lambda: None
        )
    return prepare


def _new_folder(tmp_path):
    return lambda: create_private_directory(tmp_path / "new"), lambda: None


def _own_sid(tmp_path):
    return private_paths._current_sid_string, lambda: None


UNREADABLE = "private_path_acl_unavailable"
STATUS = "returns the error"
# The library, the call, which path it is about if that matters, how it fails and
# with what result, the operation, and the category of the refusal.
CALLS = {
    "attributes": ("_kernel32", "GetFileAttributesW", None, 0xFFFFFFFF, _verify, UNREADABLE),
    "parent-security": ("_advapi32", "GetNamedSecurityInfoW", None, STATUS, _verify, UNREADABLE),
    "volume": (
        "_kernel32", "GetVolumeNameForVolumeMountPointW", None, 0, _verify, UNREADABLE
    ),
    "handle-information": (
        "_kernel32", "GetFileInformationByHandle", None, 0, _verify, UNREADABLE
    ),
    "handle-security": ("_advapi32", "GetSecurityInfo", None, STATUS, _verify, UNREADABLE),
    "descriptor-control": (
        "_advapi32", "GetSecurityDescriptorControl", None, 0, _verify, UNREADABLE
    ),
    "open-database": (
        "_kernel32", "CreateFileW", "teamup.sqlite3", INVALID, _verify, "private_path_type"
    ),
    "open-sidecar": (
        "_kernel32", "CreateFileW", "teamup.sqlite3-wal", INVALID, _verify,
        "private_path_type",
    ),
    "identity": (
        "_kernel32", "CreateFileW", None, INVALID, _call("private_identity"),
        "private_path_type",
    ),
    "acquire": ("_kernel32", "CreateFileW", None, INVALID, _acquire(), "private_path_type"),
    "acquire-known": (
        "_kernel32", "CreateFileW", None, INVALID, _acquire(known=True),
        "private_path_identity_changed",
    ),
    "acquire-new": (
        "_kernel32", "CreateFileW", None, INVALID, _acquire(create=True), "private_path_type"
    ),
    "acquire-descriptor": (
        "_advapi32", "ConvertStringSecurityDescriptorToSecurityDescriptorW", None, 0,
        _acquire(create=True), UNREADABLE,
    ),
    "parent": (
        "_kernel32", "CreateFileW", None, INVALID,
        _call("open_windows_parent", directory=True), "private_path_type",
    ),
    "publish": (
        "_kernel32", "CreateFileW", None, INVALID,
        _call("open_windows_publish_file", (0, 0)), "private_path_identity_changed",
    ),
    "folder-descriptor": (
        "_advapi32", "ConvertStringSecurityDescriptorToSecurityDescriptorW", None, 0,
        _new_folder, UNREADABLE,
    ),
    "folder": ("_kernel32", "CreateDirectoryW", None, 0, _new_folder, "private_path_type"),
    "token": ("_advapi32", "OpenProcessToken", None, 0, _own_sid, UNREADABLE),
    "token-user": ("_advapi32", "GetTokenInformation", None, 0, _own_sid, UNREADABLE),
    "sid-text": ("_advapi32", "ConvertSidToStringSidW", None, 0, _own_sid, UNREADABLE),
}


def _fail(patch, library, call, error, *, name=None, result=0, after=0):
    """Make one Windows call fail with ``error``; ``None`` fails without setting one."""
    dll = getattr(private_paths, library)
    real = getattr(dll, call)
    calls = []

    def fake(*arguments):
        if name is not None and Path(arguments[0]).name != name:
            return real(*arguments)
        calls.append(arguments)
        if len(calls) <= after:
            return real(*arguments)
        if result is STATUS:
            return error or 0
        if error is not None:
            ctypes.set_last_error(error)
        return private_paths._INVALID_HANDLE_VALUE if result == INVALID else result

    patch.setattr(dll, call, fake)
    return calls


@windows
@pytest.mark.parametrize("error,unanswered", [
    (1450, True), (8, True), (1816, True), (5, False), (2, False), (1117, False),
    (None, False),
])
@pytest.mark.parametrize("name", CALLS)
def test_the_failing_windows_call_decides_the_kind(
    tmp_path, monkeypatch, name, error, unanswered
):
    if name == "open-sidecar" and error == 2:
        unanswered = None  # the one call whose "not found" is an answer
    library, call, path, result, prepare, category = CALLS[name]
    run, close = prepare(tmp_path)
    if name == "open-sidecar":
        (tmp_path / "private" / "teamup.sqlite3-wal").write_bytes(b"wal")
    monkeypatch.setattr(private_paths, "SIDECAR_RETRY_SECONDS", 0.05)
    try:
        with monkeypatch.context() as patch:
            calls = _fail(patch, library, call, error, name=path, result=result)
            # An older error must not pass for the error of this call.
            ctypes.set_last_error(1450)
            if unanswered is None:
                run()
            else:
                with pytest.raises(PrivatePathError) as failure:
                    run()
                assert failure.value.category == category
                assert failure.value.unanswered is unanswered
            assert calls
    finally:
        close()


@windows
@pytest.mark.parametrize("error,unanswered", [(1450, True), (5, False)])
def test_the_second_token_question_decides_the_kind_too(monkeypatch, error, unanswered):
    with monkeypatch.context() as patch:
        calls = _fail(patch, "_advapi32", "GetTokenInformation", error, after=1)
        with pytest.raises(PrivatePathError) as failure:
            private_paths._current_sid_string()
    assert len(calls) == 2
    assert failure.value.unanswered is unanswered


@windows
@pytest.mark.parametrize("prepare,library,call,result", [
    (_acquire(create=True), "_kernel32", "CreateFileW", INVALID),
    (_new_folder, "_kernel32", "CreateDirectoryW", 0),
], ids=["database", "folder"])
@pytest.mark.parametrize("error,later,unanswered", [(5, 1450, False), (1450, 5, True)])
def test_freeing_the_descriptor_does_not_change_the_error_that_is_read(
    tmp_path, monkeypatch, prepare, library, call, result, error, later, unanswered
):
    run, _ = prepare(tmp_path)
    real = private_paths._kernel32.LocalFree
    freed = []

    def local_free(pointer):
        freed.append(real(pointer))
        ctypes.set_last_error(later)
        return freed[-1]

    with monkeypatch.context() as patch:
        _fail(patch, library, call, error, result=result)
        patch.setattr(private_paths._kernel32, "LocalFree", local_free)
        with pytest.raises(PrivatePathError) as failure:
            run()
    assert freed
    assert failure.value.unanswered is unanswered


@windows
@pytest.mark.parametrize("call", [
    "GetFileInformationByHandle", "GetFileInformationByHandleEx",
])
@pytest.mark.parametrize("error", [1450, 5])
def test_a_failed_second_question_keeps_the_unsafe_verdict_of_a_sidecar(
    tmp_path, monkeypatch, call, error
):
    """The sidecar really grants Everyone access; only the later question is faked."""
    database = _storage(tmp_path)
    sidecar = Path(f"{database}-wal")
    sidecar.write_bytes(b"wal")
    subprocess.run(
        ["icacls", str(sidecar), "/grant", "*S-1-1-0:F"],
        check=True, capture_output=True, env=minimal_env(),
    )
    # The first information about the handle belongs to the check itself.
    after = 1 if call == "GetFileInformationByHandle" else 0
    with monkeypatch.context() as patch:
        calls = _fail(patch, "_kernel32", call, error, after=after)
        with pytest.raises(PrivatePathError) as failure:
            private_paths.require_windows_sidecar(sidecar)
    assert len(calls) == after + 1
    assert failure.value.category == "private_path_acl_unsafe"
    assert failure.value.unanswered is False


@windows
@pytest.mark.parametrize("second,unanswered", [(1450, True), (5, False)])
def test_two_failed_questions_about_a_sidecar_are_unanswered_only_together(
    tmp_path, monkeypatch, second, unanswered
):
    sidecar = Path(f"{_storage(tmp_path)}-wal")
    sidecar.write_bytes(b"wal")
    with monkeypatch.context() as patch:
        _fail(patch, "_advapi32", "GetSecurityInfo", 1450, result=STATUS)
        calls = _fail(patch, "_kernel32", "GetFileInformationByHandleEx", second)
        with pytest.raises(PrivatePathError) as failure:
            private_paths.require_windows_sidecar(sidecar)
    assert calls
    assert failure.value.category == "private_path_acl_unavailable"
    assert failure.value.unanswered is unanswered


@windows
def test_a_file_without_a_name_stays_unsafe_when_the_next_question_fails(
    tmp_path, monkeypatch
):
    database = _storage(tmp_path)
    sidecar = Path(f"{database}-wal")
    sidecar.write_bytes(b"wal")
    real = private_paths._kernel32.GetFileInformationByHandle

    def without_links(handle, information):
        result = real(handle, information)
        information._obj.nNumberOfLinks = 0
        return result

    with monkeypatch.context() as patch:
        patch.setattr(
            private_paths._kernel32, "GetFileInformationByHandle", without_links
        )
        calls = _fail(patch, "_kernel32", "GetFileInformationByHandleEx", 1450)
        with pytest.raises(PrivatePathError) as failure:
            private_paths._windows_private(database, directory=False)
        # A sidecar with no link left is gone, whatever the other question says.
        private_paths.require_windows_sidecar(sidecar)
    assert len(calls) == 3
    assert failure.value.category == "private_path_acl_unsafe"
    assert failure.value.unanswered is False


@windows
def test_an_open_storage_refuses_a_sidecar_it_can_neither_open_nor_look_up(
    tmp_path, monkeypatch
):
    verify, close = _verify(tmp_path)
    sidecar = tmp_path / "private" / "teamup.sqlite3-wal"
    sidecar.write_bytes(b"wal")
    real = os.lstat

    def lstat(path, *arguments, **options):
        if str(path) == str(sidecar):
            raise _os_error(1450)
        return real(path, *arguments, **options)

    try:
        with monkeypatch.context() as patch:
            _fail(patch, "_kernel32", "CreateFileW", 1450, name=sidecar.name, result=INVALID)
            patch.setattr(os, "lstat", lstat)
            with pytest.raises(PrivatePathError) as failure:
                verify()
        assert failure.value.category == "private_path_type"
        assert failure.value.unanswered is True
        # The guard keeps no memory of it: the same storage passes again.
        verify()
    finally:
        close()


@windows
def test_the_errors_windows_really_gives_for_a_missing_sidecar(tmp_path):
    invalid = private_paths._INVALID_HANDLE_VALUE
    for path, error in ((tmp_path / "gone", 2), (tmp_path / "no-folder" / "gone", 3)):
        assert private_paths._windows_open_sidecar(path) == (invalid, error)
        assert private_paths.name_is_absent(path)
        private_paths.require_windows_sidecar(path)


@windows
def test_a_sidecar_that_another_handle_really_locks_is_unsafe(tmp_path):
    sidecar = Path(f"{_storage(tmp_path)}-wal")
    sidecar.write_bytes(b"wal")
    # No sharing at all, so that opening it again is a sharing violation (32).
    handle = private_paths._kernel32.CreateFileW(
        str(sidecar), private_paths._GENERIC_READ, 0, None,
        private_paths._OPEN_EXISTING, 0, None,
    )
    assert handle != private_paths._INVALID_HANDLE_VALUE
    try:
        with pytest.raises(PrivatePathError) as failure:
            private_paths.require_windows_sidecar(sidecar)
    finally:
        private_paths._kernel32.CloseHandle(handle)
    assert failure.value.category == "private_path_type"
    assert failure.value.__notes__ == ["winerror=32"]
    assert failure.value.unanswered is False
    private_paths.require_windows_sidecar(sidecar)


@windows
def test_a_parent_that_is_really_missing_is_unsafe(tmp_path):
    with pytest.raises(PrivatePathError) as failure:
        private_paths.require_private(tmp_path / "missing" / "private")
    assert failure.value.category == "private_path_acl_unavailable"
    assert failure.value.unanswered is False
