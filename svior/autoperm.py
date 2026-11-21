"""Exact read-only intents that Auto can serve without invoking a shell."""
from __future__ import annotations


SAFE_QUERIES = {"pwd": "workspace_path", "ls": "workspace_entries", "dir": "workspace_entries"}


def safe_query(name: str, args: dict) -> str | None:
    if name != "bash" or set(args) != {"command"} or type(args["command"]) is not str:
        return None
    return SAFE_QUERIES.get(args["command"])
