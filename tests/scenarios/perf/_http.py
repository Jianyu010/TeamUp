"""Connection settings shared by every benchmark HTTP client."""

import httpx

# The Server closes a connection five seconds after it finishes a response
# (Uvicorn's default). HTTPX also keeps connections for five seconds, but counts
# from when it read the response, which is later on a busy machine. It can then
# send on a connection the Server is closing, and the request fails with
# ReadError or RemoteProtocolError. Stop reusing connections well before that.
# Requests are never retried, because a retry could hide a lost write.
IDLE_REUSE_SECONDS = 2.0


def limits(*, max_connections=100, max_keepalive_connections=20):
    return httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        keepalive_expiry=IDLE_REUSE_SECONDS,
    )
