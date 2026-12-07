"""Audit identities. Decided by the server, never taken from a request or a command-line option (D-012)."""

# Whoever holds OPERATOR_TOKEN, or runs a maintenance command on this machine. Replaced by real accounts in M9.
LOCAL_OPERATOR = "local-operator"
UNAUTHENTICATED = "unauthenticated"
