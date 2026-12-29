"""Stdlib-only web search and webpage text extraction tools (Tavily / Brave / DuckDuckGo + SSRF guard)."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 15
MAX_FETCH_BYTES = 1_500_000
BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain"}
BLOCKED_SUFFIXES = (".local", ".internal", ".localhost")
SKIP_HTML_TAGS = {"script", "style", "noscript", "svg", "iframe", "canvas"}
BLOCK_HTML_TAGS = {"p", "div", "section", "article", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "pre"}


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_url(url: str) -> str:
    """Validate that `url` is a public http(s) address and not a local/private SSRF target."""
    clean = (url or "").strip()
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"仅允许 http/https 链接，已拦截: {parsed.scheme or 'unknown'}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL 缺少有效主机名。")
    if host in BLOCKED_HOSTNAMES or any(host.endswith(suf) for suf in BLOCKED_SUFFIXES):
        raise PermissionError(f"安全拦截：禁止访问本地或内网地址 `{host}`")
    if _is_forbidden_ip(host):
        raise PermissionError(f"安全拦截：禁止访问私有或回环 IP `{host}`")

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        for info in infos:
            addr = info[4][0]
            if _is_forbidden_ip(addr):
                raise PermissionError(f"安全拦截：目标域名 `{host}` 解析到私有/回环 IP `{addr}`")
    except socket.gaierror:
        # Let the HTTP request report DNS resolution errors naturally
        pass
    return clean


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate redirect targets against the SSRF guard before following."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _DDGResultParser(HTMLParser):
    """Lightweight parser for DuckDuckGo HTML search results."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self._in_title = False
        self._in_snippet = False
        self._cur_title: list[str] = []
        self._cur_url: str = ""
        self._cur_snippet: list[str] = []

    @staticmethod
    def _unwrap_ddg_url(href: str) -> str:
        if "duckduckgo.com/l/?" in href or href.startswith("/l/?"):
            parsed = urllib.parse.urlparse(href)
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("uddg"):
                return urllib.parse.unquote(qs["uddg"][0])
        if href.startswith("//"):
            return "https:" + href
        return href

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""
        if tag == "a" and "result__a" in cls:
            self._in_title = True
            self._cur_title = []
            self._cur_url = self._unwrap_ddg_url(attr_map.get("href") or "")
        elif "result__snippet" in cls:
            self._in_snippet = True
            self._cur_snippet = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_title:
            self._in_title = False
            title = " ".join("".join(self._cur_title).split())
            if title and self._cur_url:
                self.results.append({"title": title, "url": self._cur_url, "snippet": ""})
        elif self._in_snippet and tag in ("a", "div", "span", "td"):
            self._in_snippet = False
            snippet = " ".join("".join(self._cur_snippet).split())
            if snippet and self.results and not self.results[-1]["snippet"]:
                self.results[-1]["snippet"] = snippet

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._cur_title.append(data)
        elif self._in_snippet:
            self._cur_snippet.append(data)


class _ReadableHTMLParser(HTMLParser):
    """Extract clean readable text and page title from raw HTML."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in SKIP_HTML_TAGS:
            self._skip_depth += 1
        elif low == "title":
            self._in_title = True
        elif low in BLOCK_HTML_TAGS and self._skip_depth == 0:
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in SKIP_HTML_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif low == "title":
            self._in_title = False
        elif low in BLOCK_HTML_TAGS and self._skip_depth == 0:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.chunks.append(data)

    def get_title(self) -> str:
        return " ".join("".join(self.title_parts).split())

    def get_text(self) -> str:
        raw = "".join(self.chunks)
        lines = [" ".join(ln.split()) for ln in raw.splitlines()]
        compact = "\n".join(ln for ln in lines if ln)
        return re.sub(r"\n{3,}", "\n\n", compact).strip()


def _search_tavily(query: str, max_results: int, api_key: str) -> list[dict[str, str]]:
    payload = json.dumps(
        {
            "api_key": api_key,
            "query": query,
            "max_results": max_results,
            "search_depth": "basic",
            "include_answer": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
        data = json.loads(resp.read(MAX_FETCH_BYTES).decode("utf-8", errors="replace"))
    return [
        {
            "title": str(item.get("title") or "").strip(),
            "url": str(item.get("url") or "").strip(),
            "snippet": str(item.get("content") or "").strip()[:400],
        }
        for item in (data.get("results") or [])[:max_results]
    ]


def _search_brave(query: str, max_results: int, api_key: str) -> list[dict[str, str]]:
    qs = urllib.parse.urlencode({"q": query, "count": max_results})
    req = urllib.request.Request(
        f"https://api.search.brave.com/res/v1/web/search?{qs}",
        headers={
            "Accept": "application/json",
            "X-Subscription-Token": api_key,
            "User-Agent": USER_AGENT,
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
        data = json.loads(resp.read(MAX_FETCH_BYTES).decode("utf-8", errors="replace"))
    web_items = (data.get("web") or {}).get("results") or []
    return [
        {
            "title": str(item.get("title") or "").strip(),
            "url": str(item.get("url") or "").strip(),
            "snippet": str(item.get("description") or "").strip()[:400],
        }
        for item in web_items[:max_results]
    ]


class _BingResultParser(HTMLParser):
    """Lightweight parser for Bing HTML search results (`<li class="b_algo">`)."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self._in_algo = False
        self._algo_depth = 0
        self._in_h2 = False
        self._in_link = False
        self._in_caption_p = False
        self._cur_title: list[str] = []
        self._cur_url: str = ""
        self._cur_snippet: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""
        if low == "li" and "b_algo" in cls.split():
            self._in_algo = True
            self._algo_depth = 1
            self._cur_title = []
            self._cur_url = ""
            self._cur_snippet = []
            return
        if not self._in_algo:
            return
        if low == "li":
            self._algo_depth += 1
        elif low == "h2":
            self._in_h2 = True
        elif low == "a" and self._in_h2 and not self._cur_url:
            href = (attr_map.get("href") or "").strip()
            if href.startswith(("http://", "https://")):
                self._cur_url = href
                self._in_link = True
        elif low == "p" and not self._cur_snippet:
            self._in_caption_p = True

    def handle_endtag(self, tag: str) -> None:
        if not self._in_algo:
            return
        low = tag.lower()
        if low == "a" and self._in_link:
            self._in_link = False
        elif low == "h2" and self._in_h2:
            self._in_h2 = False
        elif low == "p" and self._in_caption_p:
            self._in_caption_p = False
        elif low == "li":
            self._algo_depth -= 1
            if self._algo_depth <= 0:
                self._in_algo = False
                title = " ".join("".join(self._cur_title).split())
                snippet = " ".join("".join(self._cur_snippet).split())
                if title and self._cur_url:
                    self.results.append({"title": title, "url": self._cur_url, "snippet": snippet[:400]})

    def handle_data(self, data: str) -> None:
        if not self._in_algo:
            return
        if self._in_link:
            self._cur_title.append(data)
        elif self._in_caption_p:
            self._cur_snippet.append(data)


def _parse_bing_rss(xml_text: str, max_results: int) -> list[dict[str, str]]:
    """Parse Bing RSS XML (`format=rss`) into clean search result dicts."""
    root = ET.fromstring(xml_text)
    results: list[dict[str, str]] = []
    for item in root.findall(".//item"):
        title = " ".join((item.findtext("title") or "").split())
        url = (item.findtext("link") or "").strip()
        snippet = " ".join((item.findtext("description") or "").split())[:400]
        if title and url:
            results.append({"title": title, "url": url, "snippet": snippet})
            if len(results) >= max_results:
                break
    return results


def _search_bing_rss(query: str, max_results: int) -> list[dict[str, str]]:
    qs = urllib.parse.urlencode({"q": query, "format": "rss", "mkt": "zh-CN", "ensearch": "0"})
    req = urllib.request.Request(
        f"https://cn.bing.com/search?{qs}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
        xml_text = resp.read(MAX_FETCH_BYTES).decode("utf-8", errors="replace")
    return _parse_bing_rss(xml_text, max_results)


def _search_bing(query: str, max_results: int) -> list[dict[str, str]]:
    qs = urllib.parse.urlencode({"q": query, "count": max_results, "mkt": "zh-CN", "ensearch": "0"})
    req = urllib.request.Request(
        f"https://cn.bing.com/search?{qs}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
        html_text = resp.read(MAX_FETCH_BYTES).decode("utf-8", errors="replace")
    parser = _BingResultParser()
    parser.feed(html_text)
    return parser.results[:max_results]


def _search_duckduckgo(query: str, max_results: int) -> list[dict[str, str]]:
    qs = urllib.parse.urlencode({"q": query})
    req = urllib.request.Request(
        f"https://html.duckduckgo.com/html/?{qs}",
        headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
        if getattr(resp, "status", 200) == 202:
            raise RuntimeError("DuckDuckGo returned HTTP 202 anti-bot challenge")
        html_text = resp.read(MAX_FETCH_BYTES).decode("utf-8", errors="replace")
    parser = _DDGResultParser()
    parser.feed(html_text)
    return parser.results[:max_results]


def web_search(query: str, max_results: int = 5) -> dict[str, Any]:
    """Search the public web via Tavily, Brave, or keyless Bing -> DuckDuckGo HTML fallback."""
    clean_q = (query or "").strip()
    if not clean_q:
        raise ValueError("搜索关键词 query 不能为空。")
    limit = max(1, min(int(max_results or 5), 10))

    tavily_key = os.getenv("TAVILY_API_KEY", "").strip()
    brave_key = os.getenv("BRAVE_API_KEY", "").strip()

    errors: list[str] = []
    if tavily_key:
        try:
            res = _search_tavily(clean_q, limit, tavily_key)
            return {
                "engine": "tavily",
                "query": clean_q,
                "results": res,
                "count": len(res),
            }
        except Exception as exc:
            errors.append(f"tavily: {exc}")
    if brave_key:
        try:
            res = _search_brave(clean_q, limit, brave_key)
            return {
                "engine": "brave",
                "query": clean_q,
                "results": res,
                "count": len(res),
            }
        except Exception as exc:
            errors.append(f"brave: {exc}")

    for engine_name, fn in (
        ("bing_rss", _search_bing_rss),
        ("bing", _search_bing),
        ("duckduckgo", _search_duckduckgo),
    ):
        try:
            results = fn(clean_q, limit)
            if results:
                return {
                    "engine": engine_name,
                    "query": clean_q,
                    "count": len(results),
                    "results": results,
                }
            errors.append(f"{engine_name}: 0 results")
        except Exception as exc:
            errors.append(f"{engine_name}: {exc}")

    return {
        "engine": "none",
        "query": clean_q,
        "count": 0,
        "results": [],
        "error": "联网搜索未能返回有效结果（" + "; ".join(errors) + "）。请不要继续盲目重试，直接告知用户当前网络或搜索引擎受限。",
    }


def extract_readable_text(html_or_text: str, is_html: bool = True) -> tuple[str, str]:
    """Convert raw HTML (or plain text) into `(title, clean_text)`."""
    if not is_html:
        return "", html_or_text.strip()
    parser = _ReadableHTMLParser()
    parser.feed(html_or_text)
    return parser.get_title(), parser.get_text()


def web_fetch(url: str, max_chars: int = 8000) -> dict[str, Any]:
    """Fetch a public HTTP(S) webpage and return cleaned readable text (with SSRF protection)."""
    safe_url = validate_public_url(url)
    char_limit = max(500, min(int(max_chars or 8000), 20000))

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafeRedirectHandler())
    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,text/plain,application/json;q=0.9,*/*;q=0.5",
        },
        method="GET",
    )
    with opener.open(req, timeout=DEFAULT_TIMEOUT) as resp:
        final_url = resp.geturl()
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if ctype and not any(
            ok in ctype for ok in ("text/", "json", "xml", "javascript", "xhtml")
        ):
            raise ValueError(f"暂不支持抓取非文本响应类型: {ctype}")
        raw = resp.read(MAX_FETCH_BYTES + 1)
        charset = resp.headers.get_content_charset() or "utf-8"

    try:
        decoded = raw[:MAX_FETCH_BYTES].decode(charset, errors="replace")
    except LookupError:
        decoded = raw[:MAX_FETCH_BYTES].decode("utf-8", errors="replace")
    is_html = ("html" in ctype) or ("<html" in decoded[:500].lower())
    title, text = extract_readable_text(decoded, is_html=is_html)

    truncated = len(raw) > MAX_FETCH_BYTES or len(text) > char_limit
    if len(text) > char_limit:
        text = text[:char_limit] + "\n\n... [truncated]"

    return {
        "url": final_url,
        "title": title,
        "chars": len(text),
        "truncated": truncated,
        "content": text,
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "web_search",
        "label": "联网搜索",
        "label_arg": "query",
        "description": "联网搜索公开网页、最新资讯与技术文档，返回标题、链接与摘要。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "简洁明确的搜索关键词（严禁包含本地密码或内部敏感数据）",
                },
                "max_results": {
                    "type": "integer",
                    "description": "返回结果条数（默认 5，最多 10）",
                },
            },
            "required": ["query"],
        },
        "handler": web_search,
    },
    {
        "name": "web_fetch",
        "label": "读取网页",
        "label_arg": "url",
        "description": "抓取指定公开 http/https 网页并提取清洗后的正文文本（禁止访问本地或内网地址）。",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "要读取的公开网页 URL（http:// 或 https://）",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "返回正文的最大字符数（默认 8000，上限 20000）",
                },
            },
            "required": ["url"],
        },
        "handler": web_fetch,
    },
]
