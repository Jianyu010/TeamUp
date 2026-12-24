"""Limits the Server applies to its HTTP connections."""

# How long the Server keeps a connection open after it finishes a response on it.
# Client-Server v1 ("Idle connections") sets this. Clients released before that rule
# reuse a connection for 5 s, so this stays well above 5, and it never drops below 5.
# Uvicorn's own default is 5.
IDLE_CONNECTION_SECONDS = 15
