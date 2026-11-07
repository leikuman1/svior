"""Reviewer verdict parsing — fail-closed by design.

The reviewer must return an *explicit* JSON object:
``{"verdict": "accept" | "fail", "reason": "..."}``.

Anything else — prose, no JSON, malformed JSON, a dict without a valid
``verdict`` key — is treated as FAIL. The orchestrator never accepts a task
on the strength of the model's claims alone.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

VALID_VERDICTS = {"accept", "fail"}

_FAIL_CLOSED = {
    "verdict": "fail",
    "reason": "no explicit JSON verdict found (fail-closed)",
    "explicit": False,
}


def first_json_dict(text: str) -> Optional[dict]:
    """Return the first parseable top-level JSON object in ``text``, if any."""
    for candidate in _json_candidates(text):
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def parse_verdict(output: str) -> dict:
    """Parse a reviewer output into ``{"verdict", "reason", "explicit"}``.
    Fail-closed: unverifiable output always yields verdict "fail"."""
    if not output or not output.strip():
        return dict(_FAIL_CLOSED)
    for candidate in _json_candidates(output):
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        verdict = data.get("verdict")
        if isinstance(verdict, str) and verdict.strip().lower() in VALID_VERDICTS:
            return {
                "verdict": verdict.strip().lower(),
                "reason": str(data.get("reason", ""))[:500],
                "explicit": True,
            }
        # A JSON object was produced but the verdict is missing/invalid:
        # explicit non-compliance still fails closed.
        return {
            "verdict": "fail",
            "reason": f"reviewer verdict missing or invalid: {verdict!r}",
            "explicit": False,
        }
    return dict(_FAIL_CLOSED)


def _json_candidates(text: str) -> list[str]:
    """Whole text, fenced ```json blocks, then balanced-brace object scans."""
    out: list[str] = [text.strip()]
    for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL):
        out.append(m.group(1))
    depth = 0
    start: Optional[int] = None
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                out.append(text[start : i + 1])
    seen: set[str] = set()
    uniq: list[str] = []
    for c in out:
        if c and c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def parse_plan(output: str) -> dict[str, Any]:
    """Tolerantly parse a planner output. Unlike verdicts, plans may be free
    text: an unparseable plan is passed through to the executor verbatim."""
    data = first_json_dict(output or "")
    if data is not None:
        plan = data.get("plan") or data.get("steps") or []
        arts = data.get("artifacts") or []
        if isinstance(plan, list) and isinstance(arts, list):
            return {
                "plan": [str(s) for s in plan],
                "artifacts": [str(a) for a in arts if isinstance(a, str)],
                "raw": data,
            }
    return {"plan": output or "", "artifacts": [], "raw": None}
