"""Limits the Server applies to its HTTP connections."""

# How long the Server keeps a connection open after it finishes a response on it.
# Client-Server v1 ("Idle connections") sets this: never below 5, because deployed
# Clients stop reusing a connection a fixed margin before it. It equals Uvicorn's
# default today, and is set here so that a change in Uvicorn cannot move it.
IDLE_CONNECTION_SECONDS = 5
