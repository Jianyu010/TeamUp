"""Why a direct HTTP or HTTPS origin could not be used (#572).

The Client is the only place that turns a transport exception into one of
these classes. Nothing else from the exception leaves this module.
"""

import ssl
from contextvars import ContextVar

CONNECTION_FAILED = "connection_failed"
CERTIFICATE_UNTRUSTED = "certificate_untrusted"
SERVER_UNAVAILABLE = "server_unavailable"
FAILURES = frozenset({CONNECTION_FAILED, CERTIFICATE_UNTRUSTED, SERVER_UNAVAILABLE})

# How far the last request of the running task got: "waiting" for the Server or
# "answered". A caller whose own time limit ends several steps at once, some of
# them local, reads here which kind of step it ended.
exchange_step: ContextVar[str | None] = ContextVar("exchange_step", default=None)


def transport_failure(error: BaseException) -> str:
    """Class of an exception raised while reaching the origin.

    A certificate that fails verification is looked for first, anywhere in the
    cause and context chain, so it is never reported as a connection failure.
    """
    pending: list[BaseException | None] = [error]
    seen: set[int] = set()
    while pending and len(seen) < 32:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return CERTIFICATE_UNTRUSTED
        pending += [current.__cause__, current.__context__]
    return CONNECTION_FAILED


def direct(destination) -> bool:
    """Whether a display-safe destination is reached without SSH or a private socket."""
    return (
        isinstance(destination, dict)
        and destination.get("transport") in {"https", "http"}
        and destination.get("private_socket") is not True
    )
