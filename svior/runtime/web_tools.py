"""DeepSeek Search & Fetch API tools (``web_search`` and ``web_fetch``).

Reuses the configured DeepSeek Bearer API key against:
- ``POST https://api.deepseek.com/v1/tools/search``
- ``POST https://api.deepseek.com/v1/tools/fetch``

All external web outputs are bounded in size and sanitized against forged
``<system-reminder>`` tags before returning to the model.
"""
from __future__ import annotations

import ipaddress
import json
from typing import Any
from urllib.parse import urlparse

import httpx

from ..context_guard import sanitize_system_reminders

WEB_TOOLS = frozenset({"web_search", "web_fetch"})
_MAX_QUERY_CHARS = 128
_MAX_URL_CHARS = 8192
_DEFAULT_SEARCH_COUNT = 5
_MAX_SEARCH_RESULTS = 10
_MAX_SNIPPET_CHARS = 280
_MAX_SEARCH_OUTPUT_CHARS = 3_200
_MAX_FETCH_CONTENT_CHARS = 12_000


def deepseek_tools_origin(base_url: str) -> str:
    """Return ``https://api.deepseek.com`` origin when ``base_url`` targets DeepSeek, else ``""``."""
    raw = (base_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme in {"http", "https"} and (host == "api.deepseek.com" or host.endswith(".deepseek.com")):
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def _validate_public_url(raw_url: str) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError("url must be a nonempty HTTP or HTTPS URL.")
    url = raw_url.strip()
    if len(url) > _MAX_URL_CHARS:
        raise ValueError(f"url exceeds {_MAX_URL_CHARS} characters.")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("url must be a valid http:// or https:// URL with a host.")
    if parsed.username or parsed.password:
        raise ValueError("url must not contain embedded credentials.")
    host = parsed.hostname.lower().strip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise ValueError("Private/local URLs are not permitted for web_fetch.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError("Private/internal IP addresses are not permitted for web_fetch.")
    except ValueError as exc:
        if "not permitted" in str(exc):
            raise
    return url


def web_tool_specs(names: set[str]) -> list[dict[str, Any]]:
    specs = {
        "web_search": (
            "Search the public web via DeepSeek Search API and return a compact ranked index "
            "(title, URL, short snippet, site, date). Prefer one focused query first; use web_fetch "
            "only when you need full page content for a specific result. Answer stable conceptual "
            "questions directly.",
            {
                "query": {
                    "type": "string",
                    "description": "Search query (1-128 chars; supports site:, -site:, lang:, after:, before:, and quotes).",
                },
                "count": {
                    "type": "integer",
                    "description": "Number of results to return (1-10, default 5).",
                },
                "ori_question": {
                    "type": "string",
                    "description": "Optional original user question (max 128 chars) to improve search ranking.",
                },
            },
            ["query"],
        ),
        "web_fetch": (
            "Fetch a single public HTTP/HTTPS webpage via DeepSeek Fetch API and return its title "
            "and cleaned Markdown content. Use when the user shares a link or to read a specific "
            "page returned by web_search.",
            {
                "url": {
                    "type": "string",
                    "description": "Public http:// or https:// URL to fetch (no embedded credentials).",
                },
            },
            ["url"],
        ),
    }
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": required,
                    "additionalProperties": False,
                },
            },
        }
        for name, (desc, props, required) in specs.items()
        if name in names
    ]


class WebToolRunner:
    """Executes ``web_search`` and ``web_fetch`` against DeepSeek Tool REST APIs."""

    def __init__(
        self,
        *,
        origin: str,
        api_key: str,
        timeout: float = 20.0,
        http_client: httpx.AsyncClient | None = None,
    ):
        self.origin = origin.rstrip("/")
        self._api_key = api_key
        self.timeout = max(3.0, min(float(timeout), 60.0))
        self._http = http_client

    async def execute(self, name: str, args: dict[str, Any]) -> str:
        if name == "web_search":
            return await self._search(args)
        if name == "web_fetch":
            return await self._fetch(args)
        raise ValueError(f"Unknown web tool: {name}")

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self._api_key:
            raise RuntimeError("DeepSeek API key is not configured.")
        url = f"{self.origin}{path}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        if self._http is not None:
            resp = await self._http.post(url, json=payload, headers=headers, timeout=self.timeout)
        else:
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
                resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"DeepSeek web tool error (HTTP {resp.status_code}).")
        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("DeepSeek web tool returned an unexpected response.")
        return data

    async def _search(self, args: dict[str, Any]) -> str:
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or not raw_query.strip():
            raise ValueError("query must be a nonempty string.")
        query = " ".join(raw_query.split())[:_MAX_QUERY_CHARS]

        raw_count = args.get("count", _DEFAULT_SEARCH_COUNT)
        if isinstance(raw_count, bool) or not isinstance(raw_count, int):
            raise ValueError("count must be an integer.")
        count = max(1, min(raw_count, _MAX_SEARCH_RESULTS))

        body: dict[str, Any] = {
            "query": query,
            "count": count,
            "need_content": False,
        }
        ori_q = args.get("ori_question")
        if isinstance(ori_q, str) and ori_q.strip():
            body["ori_question"] = " ".join(ori_q.split())[:_MAX_QUERY_CHARS]

        data = await self._post("/v1/tools/search", body)
        raw_results = data.get("results") if isinstance(data.get("results"), list) else []
        cleaned: list[dict[str, Any]] = []
        remaining = _MAX_SEARCH_OUTPUT_CHARS
        for item in raw_results[:count]:
            if not isinstance(item, dict) or remaining <= 0:
                continue
            title = sanitize_system_reminders(str(item.get("title") or "").strip())[:160]
            url = str(item.get("url") or "").strip()[:512]
            # Prefer DeepSeek's concise built-in `snippet` (100-200 chars) over verbose
            # 600-800 char `summary` to avoid bloating intra-turn context and diluting KV-Cache.
            snippet_raw = str(item.get("snippet") or item.get("summary") or "").strip()
            snippet = sanitize_system_reminders(snippet_raw)[: min(_MAX_SNIPPET_CHARS, remaining)]
            entry: dict[str, Any] = {
                "title": title,
                "url": url,
                "snippet": snippet,
            }
            if item.get("site_name"):
                entry["site_name"] = sanitize_system_reminders(str(item["site_name"]))[:80]
            if item.get("date"):
                entry["date"] = str(item["date"])[:32]
            if isinstance(item.get("rerank_score"), (int, float)):
                entry["rerank_score"] = round(float(item["rerank_score"]), 3)
            cleaned.append(entry)
            remaining -= len(title) + len(url) + len(snippet)

        return json.dumps(
            {"query": query, "count": len(cleaned), "results": cleaned},
            ensure_ascii=False,
        )

    async def _fetch(self, args: dict[str, Any]) -> str:
        url = _validate_public_url(args.get("url", ""))
        data = await self._post("/v1/tools/fetch", {"url": url})
        title = sanitize_system_reminders(str(data.get("title") or "").strip())[:300]
        raw_content = sanitize_system_reminders(str(data.get("content") or "").strip())
        truncated = len(raw_content) > _MAX_FETCH_CONTENT_CHARS
        content = raw_content[:_MAX_FETCH_CONTENT_CHARS]
        return json.dumps(
            {
                "url": url,
                "title": title,
                "content": content,
                "truncated": truncated,
            },
            ensure_ascii=False,
        )
