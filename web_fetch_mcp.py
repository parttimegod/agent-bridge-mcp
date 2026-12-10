"""web-fetch: a small read-only MCP server that opens a public web page or PDF and returns its text.

Antigravity's headless CLI has search_web but no tool that opens a URL; agent-bridge allows this server's
tools (and no other MCP server) in its agy runs. GET only, http/https only, no private or local addresses
(each redirect is checked again), size and time limits, no cookies or credentials.
"""
import html
import io
import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP

MAX_BYTES = 15 * 1024 * 1024
TIMEOUT = 30
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")

mcp = FastMCP("web-fetch")


class _Blocked(Exception):
    pass


def _check_host(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise _Blocked(f"only public http/https URLs are allowed: {url}")
    if parts.username or parts.password:
        raise _Blocked("URLs with credentials are not allowed")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise _Blocked(f"cannot resolve {parts.hostname}: {exc}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global or ip.is_multicast:
            raise _Blocked(f"{parts.hostname} resolves to a non-public address ({ip}); refused")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler())


def _get(url):
    for _ in range(8):
        _check_host(url)
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*",
                                                   "Accept-Language": "tr,en;q=0.8"})
        try:
            resp = _OPENER.open(req, timeout=TIMEOUT)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
                url = urllib.parse.urljoin(url, exc.headers["Location"])
                continue
            body = exc.read(200_000) if exc.fp else b""
            return url, exc.code, exc.headers.get("Content-Type", ""), body
        with resp:
            data = resp.read(MAX_BYTES + 1)
            return url, resp.status, resp.headers.get("Content-Type", ""), data[:MAX_BYTES]
    raise _Blocked("too many redirects")


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "head"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article",
             "header", "footer", "table", "ul", "ol", "pre", "blockquote", "dd", "dt"}

    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base, self.out, self.skip, self.title, self._in_title, self.links = base, [], 0, "", False, []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if tag == "title":
            self._in_title = True
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag in ("td", "th"):
            self.out.append(" | ")
        if tag == "a":
            href = dict(attrs).get("href")
            if href and not href.startswith(("#", "javascript:", "mailto:")):
                self.links.append(urllib.parse.urljoin(self.base, href))

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip:
            self.out.append(data)


def _html_text(raw, charset, base):
    page = raw.decode(charset or "utf-8", errors="replace")
    parser = _Text(base)
    parser.feed(page)
    text = html.unescape("".join(parser.out))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return parser.title.strip(), text, list(dict.fromkeys(parser.links))


def _pdf_text(raw):
    try:
        from pypdf import PdfReader
    except ImportError:
        return None, "PDF text extraction needs pypdf in the bridge venv"
    reader = PdfReader(io.BytesIO(raw))
    pages = []
    for number, page in enumerate(reader.pages, 1):
        try:
            pages.append(f"--- page {number} ---\n{(page.extract_text() or '').strip()}")
        except Exception as exc:  # a broken page should not lose the rest
            pages.append(f"--- page {number} --- (unreadable: {type(exc).__name__})")
    return f"{len(reader.pages)} pages", "\n\n".join(pages)


@mcp.tool(structured_output=False)
def fetch_url(url: str, start: int = 0, max_chars: int = 20000, include_links: bool = False) -> str:
    """Open a public web page or PDF and return its readable text (GET only).

    url: full http(s) URL. start/max_chars: page through long documents (the reply says where the
    next part starts). include_links: append the page's links (HTML only)."""
    max_chars = max(1000, min(int(max_chars or 20000), 60000))
    start = max(0, int(start or 0))
    try:
        final, status, ctype, raw = _get(url.strip())
    except _Blocked as exc:
        return f"ERROR: {exc}"
    except Exception as exc:
        return f"ERROR: {type(exc).__name__}: {exc}"
    ctype_l = ctype.lower()
    links = []
    if "pdf" in ctype_l or raw[:5] == b"%PDF-":
        title, text = _pdf_text(raw)
        if title is None:
            return f"ERROR: {text}"
    elif "html" in ctype_l or "xml" in ctype_l or raw[:200].lstrip().lower().startswith((b"<!doctype", b"<html")):
        charset = re.search(r"charset=([\w-]+)", ctype_l)
        if not charset:
            meta = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", raw[:4000], re.I)
            charset_name = meta.group(1).decode() if meta else "utf-8"
        else:
            charset_name = charset.group(1)
        try:
            title, text, links = _html_text(raw, charset_name, final)
        except LookupError:
            title, text, links = _html_text(raw, "utf-8", final)
    elif ctype_l.startswith("text/") or "json" in ctype_l or not ctype_l:
        title, text = "", raw.decode("utf-8", errors="replace")
    else:
        return f"ERROR: unsupported content type {ctype!r} ({len(raw)} bytes) at {final}"
    part = text[start:start + max_chars]
    head = [f"URL: {final}", f"HTTP {status}, {ctype or 'unknown type'}"]
    if title:
        head.append(f"Title: {title}")
    end = start + len(part)
    head.append(f"Chars {start}-{end} of {len(text)}"
                + (f"; call again with start={end} for more" if end < len(text) else ""))
    body = "\n".join(head) + "\n\n" + part
    if include_links and links:
        body += "\n\nLinks:\n" + "\n".join(links[:300])
    return body


def main():
    mcp.run()


if __name__ == "__main__":
    main()
