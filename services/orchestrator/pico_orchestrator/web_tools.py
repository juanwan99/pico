"""Allowlisted web_search (one provider or honest miss) + web_fetch (public http(s)).

Thin adapters only:
  web_search → ``PICO_SEARCH_PROVIDER`` picks ONE upstream (#973):
               tavily (default) needs ``TAVILY_API_KEY``;
               zhipu needs ``ZHIPU_API_KEY``. Missing key = honest_miss.
               No cross-provider fallback, no routing by question type.
  web_fetch  → SSRF-guarded GET, truncated text

DeepSeek official ``tools: [{type: web_search}]`` is not a product path.
Never invent sources.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import os
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

import httpx

from pico_orchestrator.brain_ha import one_shot_model
from pico_orchestrator.gateway import Principal, ToolError
from pico_orchestrator.provider import resolve_provider
from pico_orchestrator.usage_hook import emit_search_usage, is_search_tool
from pico_orchestrator.web_guard import (
    assert_public_http_url,
    parse_public_http_url,
    public_dns_only,
)
from pico_orchestrator.web_provenance import address_key, page_link, require_url_source

logger = logging.getLogger(__name__)

_MAX_QUERY = 500
_MAX_FETCH_BYTES = 512_000
_MAX_TEXT = 24_000
_FETCH_TIMEOUT = 12.0
# DeepSeek multi-hop web_search (search + open_page) often exceeds 35s; ECS ~51s.
_SEARCH_TIMEOUT = 90.0
_MAX_REDIRECTS = 3
_MAX_SOURCES = 8
_USER_AGENT = "PicoBot/1.0 (+https://github.com/juanwan99/pico; allowlisted-fetch)"

_MD_LINK = re.compile(r"\[([^\]]{1,200})\]\((https?://[^)\s]{1,500})\)")
_BARE_URL = re.compile(r"https?://[^\s)\]>'\"<>`]{8,500}")
_TRAILING_URL_JUNK = "`.,;:!?'\""
_WS_CALL_FRAG = re.compile(r"#ws_call_id=[^#\s]*", re.IGNORECASE)
_TITLE_RE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")

# Ask DS to cite; parser must still work if the model writes prose only.
_DS_CITE_INSTRUCTIONS = (
    "Cite every used web source as markdown [title](https://...) with the real URL "
    "from search/open_page results. Never invent URLs."
)

_SCRIPT_RE = re.compile(r"(?is)<(script|style|noscript|iframe)[^>]*>.*?</\1>")
_TAG_RE = re.compile(r"(?is)<[^>]+>")
_WS_RE = re.compile(r"[ \t]+\n")
_MULTI_NL = re.compile(r"\n{3,}")


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip = 0
        self._base: str | None = None
        self._anchors: list[tuple[str, list[str]]] = []
        self._label: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript", "iframe"}:
            self._skip += 1
        elif not self._skip and tag in {"a", "base"}:
            href = dict(attrs).get("href")
            if tag == "base" and self._base is None:
                self._base = href
            elif tag == "a" and href is not None:
                self._label = []
                self._anchors.append((href, self._label))
        elif tag in {
            "p",
            "div",
            "br",
            "li",
            "h1",
            "h2",
            "h3",
            "h4",
            "tr",
            "section",
            "article",
            "main",
        }:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "iframe"} and self._skip:
            self._skip -= 1
        elif tag == "a":
            self._label = None
        elif tag in {
            "p",
            "div",
            "li",
            "h1",
            "h2",
            "h3",
            "h4",
            "tr",
            "section",
            "article",
            "main",
        }:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        text = data.strip()
        if text:
            self._chunks.append(text)
            if self._label is not None:
                self._label.append(text)

    def links(self, url: str) -> list[dict[str, str]]:
        base = page_link(url, self._base) if self._base is not None else url
        links = {}
        for href, label in self._anchors:
            address = page_link(base, href)
            if not address:
                continue
            key = address_key(address)
            if key not in links:
                links[key] = {"title": " ".join(label) or address, "url": address}
                if len(links) == 60:
                    break
        return list(links.values())

    def text(self) -> str:
        joined = " ".join(self._chunks)
        joined = _WS_RE.sub("\n", joined)
        joined = _MULTI_NL.sub("\n\n", joined)
        return joined.strip()


def _required_query(args: dict[str, Any]) -> str:
    value = args.get("query")
    if not isinstance(value, str) or not value.strip():
        raise ToolError("tool.invalid_arguments", "query 必须是非空字符串")
    text = value.strip()
    if len(text) > _MAX_QUERY:
        raise ToolError("tool.invalid_arguments", f"query 超过 {_MAX_QUERY} 字符")
    return text


def _sanitize_extracted_url(url: str) -> str:
    """Strip wrapping/trailing backticks, DS ``#ws_call_id`` junk, punctuation.

    Do not invent URLs.
    """
    u = (url or "").strip()
    if len(u) >= 2 and u[0] == u[-1] and u[0] in {"`", "'", '"'}:
        u = u[1:-1].strip()
    u = u.strip("`")
    u = _WS_CALL_FRAG.sub("", u)
    if "#" in u:
        base, frag = u.split("#", 1)
        if frag.lower().startswith("ws_call_id"):
            u = base
    u = u.rstrip(_TRAILING_URL_JUNK)
    return u.strip()


def _source_item(*, title: str, url: str, snippet: str = "") -> dict[str, str] | None:
    raw = (url or "").strip()
    u = _sanitize_extracted_url(raw)
    if not u:
        return None
    try:
        parse_public_http_url(u)
    except ToolError:
        return None
    t = (title or "").strip()
    if not t or t == raw or t == url or _WS_CALL_FRAG.search(t):
        t = u
    s = (snippet or "").strip().replace("\n", " ")
    return {"title": t[:200], "url": u[:500], "snippet": s[:400]}


def _dedupe_sources(items: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for item in items:
        url = item.get("url") or ""
        if url in seen:
            continue
        seen.add(url)
        out.append(item)
        if len(out) >= _MAX_SOURCES:
            break
    return out


def _extract_markdown_sources(text: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for title, url in _MD_LINK.findall(text or ""):
        item = _source_item(title=title, url=url)
        if item:
            found.append(item)
    if not found:
        for url in _BARE_URL.findall(text or ""):
            item = _source_item(title=url, url=url)
            if item:
                found.append(item)
    return found


def _str_field(obj: dict[str, Any], *keys: str) -> str:
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _source_from_mapping(obj: dict[str, Any]) -> dict[str, str] | None:
    """Lift a public http(s) URL from any mapping that carries url/href.

    Covers url_citation annotations, web_search_result rows, and DeepSeek
    Responses ``web_search_call.action`` (``open_page`` / ``find_in_page`` /
    any action with ``url``). Intranet/admin hosts are dropped by
    ``_source_item`` → ``parse_public_http_url``. Never invents URLs.
    """
    url = _str_field(obj, "url", "href")
    if not url:
        return None
    title = _str_field(obj, "title", "name")
    snippet = _str_field(obj, "snippet", "description", "summary")
    otype = str(obj.get("type") or "")
    # Do not treat the model message body as a citation snippet.
    if not snippet and otype not in {"output_text", "text", "message"}:
        text = obj.get("text")
        content = obj.get("content")
        if isinstance(text, str) and text.strip():
            snippet = text.strip()
        elif isinstance(content, str) and content.strip():
            snippet = content.strip()
    return _source_item(title=title, url=url, snippet=snippet)


def _parse_ds_response(body: dict[str, Any], *, query: str) -> dict[str, Any]:
    sources: list[dict[str, str]] = []
    texts: list[str] = []

    def walk(obj: Any, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(obj, dict):
            item = _source_from_mapping(obj)
            if item:
                sources.append(item)
            otype = str(obj.get("type") or "")
            if isinstance(obj.get("text"), str) and otype in {"", "output_text", "text"}:
                texts.append(str(obj.get("text")))
            for val in obj.values():
                if isinstance(val, (dict, list)):
                    walk(val, depth + 1)
        elif isinstance(obj, list):
            for el in obj:
                walk(el, depth + 1)

    walk(body.get("output") or body)
    output_text = str(body.get("output_text") or "").strip()
    if output_text:
        texts.append(output_text)
    excerpt = "\n".join(t.strip() for t in texts if t and t.strip()).strip()
    sources.extend(_extract_markdown_sources(excerpt))
    sources = _dedupe_sources(sources)
    honest_miss = not sources
    retrieved = not honest_miss
    message = (
        "未检索到可用来源"
        if honest_miss
        else f"已检索 {len(sources)} 条来源"
    )
    return {
        "query": query,
        "retrieved": retrieved,
        "honest_miss": honest_miss,
        "message": message,
        "sources": sources,
        "excerpt": excerpt[:_MAX_TEXT],
        "provider": "deepseek",
        "teacher_sources_md": _teacher_sources_md(sources, honest_miss=honest_miss),
    }


def _teacher_sources_md(sources: list[dict[str, str]], *, honest_miss: bool) -> str:
    if honest_miss or not sources:
        return "未检索到可用来源"
    lines = ["来源："]
    for item in sources:
        title = item.get("title") or item.get("url") or "来源"
        url = item.get("url") or ""
        lines.append(f"- [{title}]({url})")
    return "\n".join(lines)


def _responses_url(base_url: str) -> str:
    root = (base_url or "https://api.deepseek.com").rstrip("/")
    if root.endswith("/v1"):
        return f"{root}/responses"
    return f"{root}/responses"


async def _deepseek_web_search(query: str) -> dict[str, Any]:
    provider = resolve_provider()
    if provider is None or not (provider.api_key or "").strip():
        return {
            "query": query,
            "retrieved": False,
            "honest_miss": True,
            "message": "未检索：未配置模型密钥，无法调用 DeepSeek 官方 web_search。",
            "sources": [],
            "excerpt": "",
            "provider": "deepseek",
            "teacher_sources_md": "未检索到可用来源",
        }
    if provider.name != "deepseek":
        # Product brain is DeepSeek; do not send DS web_search to Kimi.
        tavily = await _tavily_web_search(query)
        if tavily is not None:
            return tavily
        return {
            "query": query,
            "retrieved": False,
            "honest_miss": True,
            "message": "未检索：当前提供方不是 DeepSeek，官方 web_search 不可用。",
            "sources": [],
            "excerpt": "",
            "provider": provider.name,
            "teacher_sources_md": "未检索到可用来源",
        }
    model = one_shot_model(provider.model or "deepseek-v4-flash")
    if model is None:  # AIProxy is for long sessions only (pico#1344)
        return {
            "query": query,
            "retrieved": False,
            "honest_miss": True,
            "message": "未检索：只剩多轮会话专用的模型，搜索这种一问的调用不用它。",
            "sources": [],
            "excerpt": "",
            "provider": provider.name,
            "teacher_sources_md": "未检索到可用来源",
        }
    url = _responses_url(provider.base_url)
    payload = {
        "model": model,
        "input": query,
        "instructions": _DS_CITE_INSTRUCTIONS,
        "tools": [{"type": "web_search"}],
        "tool_choice": {"type": "web_search"},
    }
    headers = {
        "Authorization": f"Bearer {provider.api_key}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=_SEARCH_TIMEOUT) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code == 404 and url.endswith("/v1/responses"):
                alt = url[: -len("/v1/responses")] + "/responses"
                resp = await client.post(alt, json=payload, headers=headers)
    except httpx.TimeoutException as exc:
        raise ToolError("tool.upstream_error", "联网检索超时，请稍后重试。") from exc
    except httpx.HTTPError as exc:
        raise ToolError("tool.upstream_error", "联网检索失败，请稍后重试。") from exc
    if resp.status_code >= 400:
        logger.info("deepseek web_search http %s", resp.status_code)
        raise ToolError(
            "tool.upstream_error",
            f"DeepSeek 官方检索返回 HTTP {resp.status_code}，未检索到可用来源。",
        )
    try:
        body = resp.json()
    except json.JSONDecodeError as exc:
        raise ToolError("tool.upstream_error", "检索响应无法解析。") from exc
    if not isinstance(body, dict):
        raise ToolError("tool.upstream_error", "检索响应格式异常。")
    parsed = _parse_ds_response(body, query=query)
    parsed["http_status"] = resp.status_code
    return parsed


async def _tavily_web_search(query: str) -> dict[str, Any] | None:
    key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not key:
        return None
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://api.tavily.com/search",
                json={"api_key": key, "query": query, "max_results": 5},
            )
    except httpx.HTTPError:
        logger.info("tavily search transport failed")
        return None
    if resp.status_code >= 400:
        return None
    try:
        body = resp.json()
    except json.JSONDecodeError:
        return None
    if not isinstance(body, dict):
        return None
    sources: list[dict[str, str]] = []
    for row in body.get("results") or []:
        if not isinstance(row, dict):
            continue
        item = _source_item(
            title=str(row.get("title") or ""),
            url=str(row.get("url") or ""),
            snippet=str(row.get("content") or row.get("snippet") or ""),
        )
        if item:
            sources.append(item)
    sources = _dedupe_sources(sources)
    honest_miss = not sources
    return {
        "query": query,
        "retrieved": not honest_miss,
        "honest_miss": honest_miss,
        "message": "未检索到可用来源" if honest_miss else f"已检索 {len(sources)} 条来源",
        "sources": sources,
        "excerpt": str(body.get("answer") or "")[:_MAX_TEXT],
        "provider": "tavily",
        "teacher_sources_md": _teacher_sources_md(sources, honest_miss=honest_miss),
    }


_ZHIPU_SEARCH_URL = "https://open.bigmodel.cn/api/paas/v4/web_search"
_ZHIPU_ENGINES = {"search_std", "search_pro", "search_pro_sogou", "search_pro_quark"}


def _zhipu_engine() -> str:
    raw = (os.environ.get("PICO_ZHIPU_SEARCH_ENGINE") or "search_std").strip().lower()
    return raw if raw in _ZHIPU_ENGINES else "search_std"


async def _zhipu_web_search(query: str) -> dict[str, Any] | None:
    """智谱 Web Search API (domestic, per-call priced). None = not configured / failed."""
    key = os.environ.get("ZHIPU_API_KEY", "").strip()
    if not key:
        return None
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                _ZHIPU_SEARCH_URL,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={
                    "search_engine": _zhipu_engine(),
                    "search_query": query,
                    "count": 5,
                    "content_size": "medium",
                },
            )
    except httpx.HTTPError:
        logger.info("zhipu search transport failed")
        return None
    if resp.status_code >= 400:
        logger.info("zhipu search http %s", resp.status_code)
        return None
    try:
        body = resp.json()
    except json.JSONDecodeError:
        return None
    if not isinstance(body, dict):
        return None
    sources: list[dict[str, str]] = []
    for row in body.get("search_result") or []:
        if not isinstance(row, dict):
            continue
        snippet = str(row.get("content") or "")
        date = str(row.get("publish_date") or "").strip()
        media = str(row.get("media") or "").strip()
        prefix = " ".join(p for p in (media, date) if p)
        item = _source_item(
            title=str(row.get("title") or ""),
            url=str(row.get("link") or row.get("url") or ""),
            snippet=f"{prefix}：{snippet}" if prefix and snippet else snippet,
        )
        if item:
            sources.append(item)
    sources = _dedupe_sources(sources)
    honest_miss = not sources
    return {
        "query": query,
        "retrieved": not honest_miss,
        "honest_miss": honest_miss,
        "message": "未检索到可用来源" if honest_miss else f"已检索 {len(sources)} 条来源",
        "sources": sources,
        "excerpt": "",
        "provider": "zhipu",
        "teacher_sources_md": _teacher_sources_md(sources, honest_miss=honest_miss),
    }


_SEARCH_PROVIDERS = {
    "tavily": (_tavily_web_search, "TAVILY_API_KEY", "web_search"),
    "zhipu": (_zhipu_web_search, "ZHIPU_API_KEY", "web_search/zhipu"),
}


def _search_provider_pref() -> str:
    """One primary upstream. Unknown values (deepseek/auto/…) fall back to tavily."""
    raw = (os.environ.get("PICO_SEARCH_PROVIDER") or "tavily").strip().lower()
    return raw if raw in _SEARCH_PROVIDERS else "tavily"


def search_rate_model(provider: str | None = None) -> str:
    """Rate-card model name for the active provider (config/channel-rates.json)."""
    return _SEARCH_PROVIDERS[provider or _search_provider_pref()][2]


def _honest_miss_no_search(query: str, *, env_name: str) -> dict[str, Any]:
    return {
        "query": query,
        "retrieved": False,
        "honest_miss": True,
        "message": f"未检索：未配置联网检索密钥（{env_name}）。",
        "sources": [],
        "excerpt": "",
        "provider": "none",
        "teacher_sources_md": "未检索到可用来源",
    }


async def web_search_handler(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
    provider_name = _search_provider_pref()
    search_fn, env_name, rate_model = _SEARCH_PROVIDERS[provider_name]
    channel_id: str | None = None
    try:
        from app.channel_rates import require_rate

        channel_id = require_rate(kind="search", model=rate_model).id
    except ImportError:
        pass
    query = _required_query(args)
    result: dict[str, Any] | None = None
    err: ToolError | None = None
    try:
        # Exactly one upstream per deployment. DeepSeek official web_search is never called.
        result = await search_fn(query)
        if result is None:
            result = _honest_miss_no_search(query, env_name=env_name)
    except ToolError as exc:
        err = exc
        result = {
            "query": query,
            "retrieved": False,
            "honest_miss": True,
            "message": exc.message,
            "sources": [],
            "excerpt": "",
            "provider": provider_name,
            "teacher_sources_md": "未检索到可用来源",
        }
    assert result is not None
    extra: dict[str, Any] = {
        "provider": result.get("provider") or "none",
        "tool": "web_search",
        "query_count": 1,
        "source_count": len(result.get("sources") or []),
        "honest_miss": bool(result.get("honest_miss")),
    }
    if channel_id:
        # Record the actual provider on the usage row.
        extra["channel_id"] = channel_id
    await emit_search_usage(
        principal,
        tool="web_search",
        extra=extra,
        ok=err is None and not result.get("honest_miss"),
    )
    if err is not None and not result.get("sources"):
        # Still return structured miss so the model can say 未检索 honestly.
        return result
    return result


def _html_title(raw: str) -> str:
    match = _TITLE_RE.search(raw or "")
    if not match:
        return ""
    title = html_lib.unescape(_TAG_RE.sub(" ", match.group(1)))
    title = _MULTI_NL.sub(" ", title)
    title = re.sub(r"\s+", " ", title).strip()
    return title[:200]


def _html_page(raw: str, url: str) -> tuple[str, list[dict[str, str]]]:
    parser = _HTMLText()
    try:
        parser.feed(_SCRIPT_RE.sub(" ", raw))
        parser.close()
        text = parser.text()
    except Exception:  # noqa: BLE001
        text = _TAG_RE.sub(" ", html_lib.unescape(raw))
        text = _MULTI_NL.sub("\n\n", text)
    return text.strip(), parser.links(url)


def _content_type_ok(value: str | None) -> bool:
    ct = (value or "").split(";")[0].strip().lower()
    if not ct:
        return True
    return ct.startswith(
        (
            "text/",
            "application/json",
            "application/xml",
            "application/xhtml",
            "application/javascript",
            "application/ld+json",
        )
    )


async def _fetch_once(client: httpx.AsyncClient, url: str) -> httpx.Response:
    return await client.get(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": "text/html, text/plain, application/json"},
        follow_redirects=False,
    )


async def web_fetch_handler(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
    try:
        from app.channel_rates import require_rate

        require_rate(kind="search", model="web_fetch")
    except ImportError:
        pass
    raw_url = args.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ToolError("tool.invalid_arguments", "url 必须是非空字符串")
    current = raw_url.strip()
    last_error: ToolError | None = None
    try:
        await require_url_source(current)
        async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT, trust_env=False) as client:
            for _hop in range(_MAX_REDIRECTS + 1):
                target = await assert_public_http_url(current)
                try:
                    with public_dns_only():
                        resp = await _fetch_once(client, target.url)
                except httpx.TimeoutException as exc:
                    raise ToolError("web.fetch_failed", "页面读取超时") from exc
                except httpx.HTTPError as exc:
                    raise ToolError("web.fetch_failed", "无法读取该页面") from exc
                if resp.status_code in {301, 302, 303, 307, 308}:
                    loc = resp.headers.get("location") or ""
                    if not loc:
                        raise ToolError("web.fetch_failed", "重定向缺少目标地址")
                    if loc.startswith("/"):
                        parsed = urlparse(target.url)
                        loc = f"{parsed.scheme}://{parsed.netloc}{loc}"
                    current = loc
                    continue
                if resp.status_code >= 400:
                    raise ToolError(
                        "web.fetch_failed",
                        f"页面返回 HTTP {resp.status_code}，无法读取正文。",
                    )
                if not _content_type_ok(resp.headers.get("content-type")):
                    raise ToolError("web.denied", "拒绝读取非文本页面")
                raw = resp.content[: _MAX_FETCH_BYTES + 1]
                truncated_raw = len(raw) > _MAX_FETCH_BYTES
                raw = raw[:_MAX_FETCH_BYTES]
                charset = "utf-8"
                ct = resp.headers.get("content-type") or ""
                if "charset=" in ct.lower():
                    charset = ct.split("charset=", 1)[-1].split(";")[0].strip() or "utf-8"
                try:
                    decoded = raw.decode(charset, errors="replace")
                except LookupError:
                    decoded = raw.decode("utf-8", errors="replace")
                ctype = (resp.headers.get("content-type") or "").lower()
                page_title = ""
                if "html" in ctype or decoded.lstrip()[:15].lower().startswith(
                    ("<!doctype", "<html")
                ):
                    page_title = _html_title(decoded)
                    text, links = _html_page(decoded, target.url)
                else:
                    text, links = decoded, []
                truncated = truncated_raw or len(text) > _MAX_TEXT
                text = text[:_MAX_TEXT]
                host = target.host
                cite_title = page_title or host
                result = {
                    "url": target.url,
                    "links": links,
                    "host": host,
                    "status": resp.status_code,
                    "retrieved": bool(text.strip()),
                    "honest_miss": not bool(text.strip()),
                    "truncated": truncated,
                    "message": (
                        "未读取到正文"
                        if not text.strip()
                        else ("已读取页面（已截断）" if truncated else "已读取页面")
                    ),
                    "title": cite_title,
                    "text": text,
                    "sources": (
                        [{"title": cite_title, "url": target.url, "snippet": text[:180]}]
                        if text.strip()
                        else []
                    ),
                    "teacher_sources_md": (
                        f"来源：\n- [{cite_title}]({target.url})"
                        if text.strip()
                        else "未检索到可用来源"
                    ),
                }
                await emit_search_usage(
                    principal,
                    tool="web_fetch",
                    extra={
                        "provider": "pico_fetch",
                        "tool": "web_fetch",
                        "host": host,
                        "status": resp.status_code,
                        "truncated": truncated,
                    },
                    ok=bool(text.strip()),
                )
                return result
            raise ToolError("web.denied", "重定向次数过多")
    except ToolError as exc:
        last_error = exc
        host = ""
        try:
            host = parse_public_http_url(current).host
        except ToolError:
            host = urlparse(current).hostname or ""
        await emit_search_usage(
            principal,
            tool="web_fetch",
            extra={
                "provider": "pico_fetch",
                "tool": "web_fetch",
                "host": host,
                "error_code": exc.code,
            },
            ok=False,
        )
        raise last_error from None


def _clean_web_sources(hits: list[dict[str, Any]]) -> list[dict[str, str]]:
    sources: list[dict[str, str]] = []
    for payload in hits:
        for item in payload.get("sources") or []:
            if not isinstance(item, dict):
                continue
            cleaned = _source_item(
                title=str(item.get("title") or item.get("url") or ""),
                url=str(item.get("url") or ""),
                snippet=str(item.get("snippet") or ""),
            )
            if cleaned:
                sources.append(cleaned)
    return _dedupe_sources(sources)


def collect_web_hits(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Aggregate this run's ordered search.sources events, excluding knowledge-base hits."""
    hits = [row for row in events if is_search_tool(row["tool"])]
    if not hits:
        return None
    sources = _clean_web_sources([row for row in hits if row["retrieved"]])
    if sources:
        return {"retrieved": True, "sources": sources}
    message = next((row["message"] for row in reversed(hits) if row.get("message")), "")
    return {"retrieved": False, "sources": [], "message": message}


def teacher_sources_footer(tool_results: list[tuple[str, dict[str, Any]]] | None) -> str:
    """Append visible sources (or honest 未检索) when search/fetch ran."""
    hits = [
        payload
        for name, payload in (tool_results or [])
        if is_search_tool(name) and isinstance(payload, dict)
    ]
    if not hits:
        return ""
    return _teacher_sources_md(_clean_web_sources(hits), honest_miss=False)


def attach_teacher_sources(
    final_text: str,
    tool_results: list[tuple[str, dict[str, Any]]] | None,
) -> str:
    footer = teacher_sources_footer(tool_results)
    if not footer:
        return final_text
    text = (final_text or "").rstrip()
    if footer.startswith("来源"):
        urls = [u for u in _BARE_URL.findall(footer)]
        if urls and any(u in text for u in urls) and "来源" in text:
            return text
        if text:
            return f"{text}\n\n{footer}"
        return footer
    # honest miss
    if "未检索" in text:
        return text
    if text:
        return f"{text}\n\n{footer}"
    return footer
