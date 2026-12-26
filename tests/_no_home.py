"""Leave this process with no passwd entry, so that POSIX finds no home directory (#813).

A test imports this module first in a child process that has no ``HOME``.
POSIX then asks the password database, and a user without a passwd entry
gets ``KeyError`` from ``pwd.getpwuid``, so ``Path.home()`` raises. The
stand-in takes the place of ``pwd`` in ``sys.modules``, where ``posixpath``
looks it up whenever it expands ``~``. Nothing may import the Client or a
harness adapter before this module: their imports are what look the home up.
Windows has no ``pwd``; a missing ``USERPROFILE`` is enough there.
"""

import os
import sys
from types import ModuleType

if os.name == "posix":
    _pwd = ModuleType("pwd")

    def _getpwuid(uid):
        raise KeyError("getpwuid(): uid not found")

    _pwd.getpwuid = _getpwuid
    sys.modules["pwd"] = _pwd
