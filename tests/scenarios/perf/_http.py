"""Connection settings shared by every benchmark HTTP client."""

import httpx

# The Server closes a connection some seconds after it finishes a response
# (IDLE_CONNECTION_SECONDS in teamup_server.http_limits; 5 s before #724). HTTPX
# keeps connections for five seconds by default, and counts from when it read the
# response, which is later on a busy machine. With equal limits it can send on a
# connection the Server is closing, and the request fails with ReadError or
# RemoteProtocolError. Stop reusing connections well before any Server's limit.
# Requests are never retried, because a retry could hide a lost write.
# tests/scripts/ci/test_benchmark_http.py checks this value against the Server's.
IDLE_REUSE_SECONDS = 2.0


def limits(*, max_connections=100, max_keepalive_connections=20):
    return httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        keepalive_expiry=IDLE_REUSE_SECONDS,
    )
