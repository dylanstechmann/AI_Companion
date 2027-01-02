"""
AI Companion – Tool Functions (LLM Function-Calling)
=====================================================
Each tool is an ``async`` function that can be invoked via OpenAI-compatible
function calling. ``TOOLS_SCHEMA`` exports the JSON schema array expected by
the ``tools`` parameter of a chat completion.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import email.mime.application
import email.mime.multipart
import email.mime.text
from functools import partial
import inspect
from io import BytesIO
import json
import logging
from pathlib import Path
import re
import smtplib
import ssl
import tempfile
import time
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse, urlsplit
import uuid
from xml.sax.saxutils import escape, quoteattr

import httpx

from app import config, ssrf, state
from app.http_utils import sanitize_log_value
from app.schemas import validate_single_email

logger = logging.getLogger(__name__)

# Per-domain rate-limiting tracker (bounded): domain -> next_allowed_monotonic_time
_domain_next_allowed: dict[str, float] = {}
_MAX_DOMAIN_TRACKER_KEYS = 1024
_MAX_EMAIL_ATTACHMENT_BYTES = 10 * 1024 * 1024
DEFAULT_TOOL_TIMEOUT_SECONDS = 60.0
_MAX_TOOL_OUTPUT_CHARS = 16_000
_MAX_CHAT_PDFS = 4
_MAX_CHAT_PDF_CHARS = 32_000
_MAX_CHAT_PDF_BYTES = 2 * 1024 * 1024

# A web page can contain instructions aimed at the model. After the first step of a
# chat reply only these tools may run, because none of them can send private chat
# details to an address that a page chose.
_FOLLOW_UP_TOOLS = frozenset(
    {"web_search", "read_webpage", "browse_webpage", "recall_memory", "generate_pdf"}
)
_WEBPAGE_READ_TOOLS = frozenset({"read_webpage", "browse_webpage"})
_UNTRUSTED_MEMORY_PREFIX = "[Untrusted memory recall"
UNTRUSTED_WEB_CONTEXT_PREFIX = "[Untrusted web-derived task output"
_UNTRUSTED_USER_PREFIXES = (_UNTRUSTED_MEMORY_PREFIX, UNTRUSTED_WEB_CONTEXT_PREFIX)
# Boundary-anchored RFC-1035 domain pattern (max 63 chars/label) prevents O(N^2) backtracking.
_USER_URL_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:https?://)?"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+(?::\d+)?"
    r"(?:/[^\s<>()\"'\[\]]*)?",
    re.IGNORECASE,
)

_fallback_sandbox: Any = None
_fallback_memory: Any = None


async def close_fallback_services() -> None:
    """Close and reset lazily created fallback tool singletons on shutdown."""
    global _fallback_sandbox, _fallback_memory
    if _fallback_memory is not None:
        close_fn = getattr(_fallback_memory, "close", None)
        if callable(close_fn):
            with suppress(Exception):
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
    _fallback_memory = None
    _fallback_sandbox = None


def _ddg_result_url(href: str) -> str:
    """Return the page behind a DuckDuckGo redirect link, or ``""`` for an ad."""
    target = parse_qs(urlsplit(href).query).get("uddg", [href])[0]
    parts = urlsplit(target)
    is_ad = parts.path == "/y.js" and (parts.hostname or "").endswith("duckduckgo.com")
    return target if parts.scheme in ("http", "https") and not is_ad else ""


def _extract_ddg_results(html: str) -> list[dict[str, str]]:
    from bs4 import BeautifulSoup  # noqa: PLC0415

    soup = BeautifulSoup(html, "html.parser")
    results: list[dict[str, str]] = []
    for a_tag in soup.select("a.result-link"):
        url = _ddg_result_url(a_tag.get("href", ""))
        if not url:
            continue
        # A result without a summary is followed directly by the next result.
        following = a_tag.find_next(class_=["result-link", "result-snippet"])
        has_snippet = following is not None and following.name == "td"
        results.append(
            {
                "title": a_tag.get_text(strip=True),
                "url": url,
                "snippet": following.get_text(" ", strip=True) if has_snippet else "",
            }
        )
        if len(results) == 5:
            break
    return results if results else [{"title": "No results", "url": "", "snippet": ""}]


def _extract_webpage_text(html: str) -> str:
    from bs4 import BeautifulSoup  # noqa: PLC0415

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header"]):
        tag.decompose()
    text = soup.get_text(separator="\n", strip=True)
    return text[:8000]


def _reports_dir() -> Path:
    settings = config.get_settings()
    reports = (Path(settings.DATA_DIR) / "reports").resolve()
    reports.mkdir(parents=True, exist_ok=True)
    return reports


def _is_safe_artifact_path(path: str | Path) -> bool:
    """Return True only if *path* resolves inside reports dir or system temp dir."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    allowed_roots = (_reports_dir(), Path(tempfile.gettempdir()).resolve())
    for root in allowed_roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


_WEB_URL = r"https?://(?:[^\s()<>\[\]]|\([^\s()<>]*\))+"
_PDF_INLINE_RE = re.compile(
    r"\*\*(?P<bold>.+?)\*\*"
    r"|\*(?P<italic>[^\s*](?:[^*]*[^\s*])?)\*"
    rf"|!?\[(?P<label>[^\[\]]+)\]\((?P<href>{_WEB_URL})\)"
    rf"|(?P<url>{_WEB_URL})"
)
_PDF_HEADING_RE = re.compile(r"(#{1,6})\s+(.+)$")
_PDF_ITEM_RE = re.compile(r"(\s*)(?:[-*•+]|(\d+)[.)])\s+(.+)$")
_PDF_RULE_RE = re.compile(r"([-*_])(?:\s*\1){2,}$")


def _pdf_markup(text: str) -> str:
    """Escape *text*, keeping only bold, italics, and web links as PDF markup."""
    parts: list[str] = []
    position = 0
    for match in _PDF_INLINE_RE.finditer(text):
        parts.append(escape(text[position:match.start()]))
        position = match.end()
        if match["bold"]:
            parts.append(f"<b>{_pdf_markup(match['bold'])}</b>")
        elif match["italic"]:
            parts.append(f"<i>{escape(match['italic'])}</i>")
        else:
            href = match["href"] or match["url"].rstrip(".,;:!?'\"*")
            label = (match["label"] or href).replace("**", "")
            parts.append(f"<a href={quoteattr(href)} color=\"#1d4ed8\">{escape(label)}</a>")
            if match["url"]:
                position = match.start() + len(href)  # Punctuation after a bare URL is text.
    parts.append(escape(text[position:]))
    return "".join(parts)


def _pdf_blocks(text: str) -> list[tuple[str, Any]]:
    """Split Markdown *text* into headings, list items, tables, code, and paragraphs."""
    blocks: list[tuple[str, Any]] = []
    previous = ""
    in_code = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            if in_code:
                blocks.append(("code", []))
            previous = "code"
            continue
        if in_code:
            blocks[-1][1].append(line)
            continue
        kind = "blank"
        if heading := _PDF_HEADING_RE.match(stripped):
            kind = "heading"
            raw_title = heading[2]
            title = raw_title.rstrip("#").rstrip() or raw_title
            blocks.append((kind, (len(heading[1]), title)))
        elif not stripped or _PDF_RULE_RE.match(stripped):
            pass
        elif item := _PDF_ITEM_RE.match(line):
            kind = "item"
            depth = min(len(item[1].expandtabs(4)) // 2, 4)
            blocks.append((kind, (depth, f"{item[2]}." if item[2] else "•", item[3])))
        elif stripped.startswith("|") and stripped.endswith("|") and len(stripped) > 1:
            kind = "table"
            cells = [cell.strip() for cell in stripped[1:-1].split("|")]
            if previous != "table":
                blocks.append((kind, [cells]))
            elif not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
                blocks[-1][1].append(cells)
        else:
            kind = "paragraph"
            if previous != "paragraph":
                blocks.append((kind, []))
            blocks[-1][1].append(stripped)
        previous = kind
    return blocks


# =========================================================================
# Tool implementations
# =========================================================================

async def web_search(query: str) -> list[dict[str, str]]:
    """Search the web for *query* via Tavily or DuckDuckGo lite fallback."""
    settings = config.get_settings()

    if settings.TAVILY_API_KEY:
        try:
            from tavily import AsyncTavilyClient  # noqa: PLC0415

            client = AsyncTavilyClient(api_key=settings.TAVILY_API_KEY)
            response = await client.search(query=query, max_results=5)
            return [
                {
                    "title": r.get("title", ""),
                    "url": r.get("url", ""),
                    "snippet": r.get("content", ""),
                }
                for r in response.get("results", [])
            ]
        except Exception:
            logger.exception("Tavily search failed – falling through to httpx.")

    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=15
        ) as client:
            resp = await client.get(
                "https://lite.duckduckgo.com/lite",
                params={"q": query},
                headers={"User-Agent": "AI-Companion/1.0"},
            )
            resp.raise_for_status()
            return await asyncio.to_thread(_extract_ddg_results, resp.text)
    except Exception as exc:
        logger.warning(
            "DuckDuckGo fallback search failed | error_type=%s status=%s",
            type(exc).__name__,
            getattr(getattr(exc, "response", None), "status_code", None),
        )
        return [{"title": "Search error", "url": "", "snippet": "Search unavailable."}]


async def read_webpage(url: str) -> str:
    """Fetch *url* safely via SSRF guard (2 MB cap, redirect checks) and extract text."""
    try:
        cleaned_url, host, _port = ssrf.validate_url_lexical(url)
    except ValueError as exc:
        logger.warning("Blocked read_webpage SSRF target (%s).", sanitize_log_value(exc, 200))
        return f"[Error fetching URL: {exc}]"

    settings = config.get_settings()
    domain = urlparse(cleaned_url).netloc or host

    if len(_domain_next_allowed) >= _MAX_DOMAIN_TRACKER_KEYS and domain not in _domain_next_allowed:
        oldest_key = next(iter(_domain_next_allowed))
        _domain_next_allowed.pop(oldest_key, None)

    now = time.monotonic()
    slot = max(now, _domain_next_allowed.get(domain, 0.0))
    _domain_next_allowed[domain] = slot + max(0.0, float(settings.CRAWL_DELAY_SECONDS))
    if slot > now:
        await asyncio.sleep(slot - now)

    headers = {"User-Agent": "AI-Companion/1.0 (research)"}

    async def _fetch(use_proxy: bool = False) -> str:
        if use_proxy and settings.PROXY_URL:
            transport = httpx.AsyncHTTPTransport(proxy=settings.PROXY_URL)
            async with httpx.AsyncClient(
                follow_redirects=False, timeout=20.0, transport=transport
            ) as client:
                _final_url, html = await ssrf.safe_fetch_text(
                    cleaned_url,
                    max_bytes=2_000_000,
                    max_redirects=5,
                    timeout=20.0,
                    headers=headers,
                    client=client,
                    truncate=True,
                )
        else:
            _final_url, html = await ssrf.safe_fetch_text(
                cleaned_url,
                max_bytes=2_000_000,
                max_redirects=5,
                timeout=20.0,
                headers=headers,
                truncate=True,
            )

        return await asyncio.to_thread(_extract_webpage_text, html)

    try:
        return await _fetch()
    except ValueError as exc:
        logger.warning(
            "Blocked unsafe redirect/payload during read_webpage (%s).",
            sanitize_log_value(exc, 200),
        )
        return f"[Error fetching URL: {exc}]"
    except (httpx.HTTPStatusError, httpx.TimeoutException, TimeoutError) as exc:
        if settings.PROXY_URL:
            logger.warning(
                "Direct fetch failed (host=%s, error=%s) – trying proxy (%s).",
                sanitize_log_value(domain, 128),
                type(exc).__name__,
                ssrf.redact_proxy_url(settings.PROXY_URL),
            )
            try:
                return await _fetch(use_proxy=True)
            except Exception as proxy_exc:
                logger.warning(
                    "Proxy fetch also failed (host=%s, error=%s).",
                    sanitize_log_value(domain, 128),
                    type(proxy_exc).__name__,
                )
        else:
            logger.warning(
                "Direct webpage fetch failed (host=%s, error=%s).",
                sanitize_log_value(domain, 128),
                type(exc).__name__,
            )
        return "[Error fetching URL]"
    except Exception as exc:
        logger.warning(
            "Direct webpage fetch failed without proxy fallback (host=%s, error=%s).",
            sanitize_log_value(domain, 128),
            type(exc).__name__,
        )
        return "[Error fetching URL]"


async def execute_code(language: str, code: str) -> dict:
    """Execute code via the shared sandbox service."""
    global _fallback_sandbox
    sandbox = state.get_code_sandbox()
    if sandbox is None:
        if _fallback_sandbox is None:
            from app.sandbox import CodeSandbox  # noqa: PLC0415

            _fallback_sandbox = CodeSandbox()
        sandbox = _fallback_sandbox
    return await sandbox.execute(language, code)


async def render_pdf_bytes(html_content: str) -> bytes:
    """Render *html_content* (Markdown or plain text) into in-memory PDF bytes."""
    def _render() -> bytes:
        with BytesIO() as output:
            _build_pdf(html_content, output)
            return output.getvalue()

    return await asyncio.to_thread(_render)


async def generate_pdf(html_content: str, output_path: Optional[str] = None) -> str:
    """Render *html_content* (Markdown or plain text) into a PDF inside a safe directory."""
    if output_path is not None:
        if not _is_safe_artifact_path(output_path):
            raise ValueError("PDF output_path must reside inside the reports or temp directory.")
        resolved_path = str(Path(output_path).resolve())
    else:
        resolved_path = str(_reports_dir() / f"report_{uuid.uuid4().hex[:12]}.pdf")

    await asyncio.to_thread(_build_pdf, html_content, resolved_path)
    logger.info("Generated PDF at %s", resolved_path)
    return resolved_path


def _build_pdf(html_content: str, destination: str | BytesIO) -> None:
    """Render to a caller-controlled path or an in-memory buffer."""
    from reportlab.lib import colors  # noqa: PLC0415
    from reportlab.lib.pagesizes import letter  # noqa: PLC0415
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet  # noqa: PLC0415
    from reportlab.lib.units import inch  # noqa: PLC0415
    from reportlab.platypus import Paragraph, Preformatted, SimpleDocTemplate, Spacer, Table  # noqa: PLC0415

    styles = getSampleStyleSheet()
    body_style = ParagraphStyle(
        "Body",
        parent=styles["BodyText"],
        fontSize=11,
        leading=15,
        spaceAfter=8,
    )

    doc = SimpleDocTemplate(
        destination,
        pagesize=letter,
        leftMargin=inch,
        rightMargin=inch,
        topMargin=inch,
        bottomMargin=inch,
    )

    story: list[Any] = []
    for kind, block in _pdf_blocks(html_content):
        if kind == "heading":
            level, title = block
            story.append(Paragraph(_pdf_markup(title), styles[f"Heading{min(level, 4)}"]))
        elif kind == "item":
            depth, marker, item = block
            item_style = ParagraphStyle(
                f"Item{depth}",
                parent=body_style,
                leftIndent=20 + 18 * depth,
                bulletIndent=4 + 18 * depth,
                spaceAfter=3,
            )
            story.append(Paragraph(_pdf_markup(item), item_style, bulletText=marker))
        elif kind == "code":
            story.append(Preformatted("\n".join(block), styles["Code"], maxLineLength=80))
            story.append(Spacer(1, 10))
        elif kind == "table" and len(block[0]) <= 12:
            columns = len(block[0])
            story.append(
                Table(
                    [
                        [Paragraph(_pdf_markup(cell), styles["BodyText"]) for cell in (row + [""] * columns)[:columns]]
                        for row in block
                    ],
                    colWidths=[doc.width / columns] * columns,
                    repeatRows=1,
                    splitInRow=1,
                    style=[
                        ("GRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
                        ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ],
                )
            )
            story.append(Spacer(1, 10))
        else:
            # Tables too wide for the page are printed as lines of text.
            lines = [" | ".join(row) for row in block] if kind == "table" else block
            story.append(Paragraph("<br/>".join(map(_pdf_markup, lines)), body_style))

    doc.build(story)


async def _attach_chat_pdf(html_content: str, *, pdfs: list[bytes]) -> dict[str, Any]:
    """Stage a bounded PDF for this chat turn without writing a server file."""
    if len(pdfs) >= _MAX_CHAT_PDFS:
        logger.warning("Rejected chat PDF attachment | reason=max_pdfs count=%d", len(pdfs))
        return {"error": "A reply can attach at most four PDFs."}
    if not isinstance(html_content, str) or not html_content.strip():
        logger.warning("Rejected chat PDF attachment | reason=empty_content")
        return {"error": "PDF content must be non-empty text."}
    if len(html_content) > _MAX_CHAT_PDF_CHARS:
        logger.warning(
            "Rejected chat PDF attachment | reason=content_too_long chars=%d limit=%d",
            len(html_content),
            _MAX_CHAT_PDF_CHARS,
        )
        return {"error": "PDF text is too long. Split it into shorter documents."}

    body = await render_pdf_bytes(html_content)
    if len(body) > _MAX_CHAT_PDF_BYTES:
        logger.warning(
            "Rejected chat PDF attachment | reason=pdf_too_large bytes=%d limit=%d",
            len(body),
            _MAX_CHAT_PDF_BYTES,
        )
        return {"error": "The PDF is too large to attach."}
    pdfs.append(body)
    return {"success": True, "detail": "The app attaches the PDF to this reply. No link is needed in your text."}


def _validate_recipient_email(to: Any) -> str:
    """Validate a single recipient address, blocking header-injection and multi-recipient strings."""
    try:
        return validate_single_email(to)
    except ValueError as exc:
        raise ValueError("Invalid recipient email address.") from exc


async def send_email(
    to: str,
    subject: str,
    body: str,
    attachments: Optional[list[str]] = None,
) -> dict:
    """Send an email via SMTP with verified TLS and safe attachment bounds."""
    settings = config.get_settings()
    if not settings.SMTP_HOST:
        return {"success": False, "error": "SMTP not configured."}

    try:
        cleaned_to = _validate_recipient_email(to)
        msg = email.mime.multipart.MIMEMultipart()
        msg["From"] = settings.EMAIL_FROM or settings.SMTP_USER
        msg["To"] = cleaned_to
        msg["Subject"] = " ".join(subject.split())  # A line break makes the header invalid.
        msg.attach(email.mime.text.MIMEText(body, "plain"))

        for path in attachments or []:
            if not _is_safe_artifact_path(path):
                raise ValueError(f"Blocked disallowed email attachment path: {path}")
            resolved = Path(path).resolve()
            if not resolved.is_file():
                raise FileNotFoundError(f"Attachment not found: {resolved.name}")
            size = resolved.stat().st_size
            if size > _MAX_EMAIL_ATTACHMENT_BYTES:
                raise ValueError(
                    f"Attachment {resolved.name} exceeds maximum size of {_MAX_EMAIL_ATTACHMENT_BYTES} bytes."
                )
            data = await asyncio.to_thread(resolved.read_bytes)
            part = email.mime.application.MIMEApplication(data)
            part.add_header(
                "Content-Disposition",
                "attachment",
                filename=resolved.name,
            )
            msg.attach(part)

        await asyncio.to_thread(_smtp_send, settings, msg)
        return {"success": True}
    except (ValueError, FileNotFoundError) as exc:
        logger.warning("Email send rejected | error_type=%s", type(exc).__name__)
        return {"success": False, "error": str(exc)}
    except Exception as exc:
        smtp_code = getattr(exc, "smtp_code", None)
        logger.warning(
            "Email send failed | error_type=%s smtp_code=%s",
            type(exc).__name__,
            smtp_code,
        )
        return {"success": False, "error": f"SMTP delivery failed ({type(exc).__name__})."}


def _smtp_send(settings, msg) -> None:
    """Blocking SMTP send helper with default certificate verification and timeout."""
    ssl_context = ssl.create_default_context()
    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15) as server:
        server.starttls(context=ssl_context)
        if settings.SMTP_USER:
            server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
        server.send_message(msg)


async def recall_memory(character_id: int, query: str) -> list[dict]:
    """Recall memories from a character's long-term store via shared MemoryManager."""
    global _fallback_memory
    mm = state.get_memory_manager()
    if mm is None:
        if _fallback_memory is None:
            from app.memory import MemoryManager  # noqa: PLC0415

            _fallback_memory = MemoryManager()
        mm = _fallback_memory
    return await mm.recall(character_id, query)


# =========================================================================
# Browser automation tools (Phase 3) – reuse shared BrowserService
# =========================================================================

async def browse_webpage(url: str) -> dict:
    """Navigate to a URL and return page content + metadata."""
    bs = state.get_browser_service()
    return await bs.navigate(url)


async def take_screenshot(url: Optional[str] = None) -> dict:
    """Take a screenshot of the current page without dumping raw base64 into LLM context."""
    bs = state.get_browser_service()
    png_bytes = await bs.screenshot(url)
    return {
        "status": "ok",
        "size_bytes": len(png_bytes),
        "mime_type": "image/png",
        "note": "Screenshot captured (image bytes omitted from LLM text context).",
    }


async def click_element(selector: str) -> dict:
    """Click an element on the current page by CSS selector."""
    bs = state.get_browser_service()
    return await bs.click(selector)


async def fill_web_form(url: str, form_data: dict) -> dict:
    """Navigate to a URL and fill form fields."""
    bs = state.get_browser_service()
    return await bs.fill_form(url, form_data)


# =========================================================================
# OpenAI-compatible function-calling schema
# =========================================================================

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the internet for current information on a topic.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The search query.",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_webpage",
            "description": "Fetch and extract text content from a URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full URL to fetch.",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_code",
            "description": "Execute Python or JavaScript code in a sandboxed environment.",
            "parameters": {
                "type": "object",
                "properties": {
                    "language": {
                        "type": "string",
                        "enum": ["python", "javascript"],
                        "description": "Programming language.",
                    },
                    "code": {
                        "type": "string",
                        "description": "Source code to execute.",
                    },
                },
                "required": ["language", "code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_pdf",
            "description": "Create a PDF that the user can download.",
            "parameters": {
                "type": "object",
                "properties": {
                    "html_content": {
                        "type": "string",
                        "description": (
                            "The whole document in Markdown. HTML tags are printed as text. "
                            "Keep it under 10,000 characters; split longer work into several PDFs."
                        ),
                    },
                },
                "required": ["html_content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_email",
            "description": "Send an email message.",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {
                        "type": "string",
                        "description": "Recipient email address.",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Email subject line.",
                    },
                    "body": {
                        "type": "string",
                        "description": "Email body text.",
                    },
                },
                "required": ["to", "subject", "body"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_memory",
            "description": "Search the character's long-term memory for relevant past conversations.",
            "parameters": {
                "type": "object",
                "properties": {
                    "character_id": {
                        "type": "integer",
                        "description": "The character whose memory to search.",
                    },
                    "query": {
                        "type": "string",
                        "description": "The search query.",
                    },
                },
                "required": ["character_id", "query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browse_webpage",
            "description": "Navigate to a URL in a headless browser and return the page title, URL, and text content. Useful for JavaScript-rendered pages.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full URL to navigate to.",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "take_screenshot",
            "description": "Take a screenshot of the current browser page (or navigate to a URL first).",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Optional URL to navigate to before taking the screenshot.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "click_element",
            "description": "Click an element on the current browser page by CSS selector.",
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector for the element to click.",
                    },
                },
                "required": ["selector"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fill_web_form",
            "description": "Navigate to a URL and fill form fields with the given data.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "URL of the page containing the form.",
                    },
                    "form_data": {
                        "type": "object",
                        "description": "Map of CSS selectors to values to fill in.",
                    },
                },
                "required": ["url", "form_data"],
            },
        },
    },
]


# Lookup map for dispatching tool calls by name.
TOOL_DISPATCH: dict[str, Any] = {
    "web_search": web_search,
    "read_webpage": read_webpage,
    "execute_code": execute_code,
    "generate_pdf": generate_pdf,
    "send_email": send_email,
    "recall_memory": recall_memory,
    "browse_webpage": browse_webpage,
    "take_screenshot": take_screenshot,
    "click_element": click_element,
    "fill_web_form": fill_web_form,
}

_TOOL_ALLOWED_PARAMS: dict[str, set[str]] = {
    entry["function"]["name"]: set(
        entry["function"].get("parameters", {}).get("properties", {}).keys()
    )
    for entry in TOOLS_SCHEMA
    if entry.get("function", {}).get("name")
}


def get_tool_allowed_params(tool_name: str) -> set[str]:
    """Return the declared parameter allowlist for *tool_name*."""
    return set(_TOOL_ALLOWED_PARAMS.get(tool_name, ()))


def is_tool_enabled_for_llm(tool_name: str) -> bool:
    """Central policy gate for autonomous LLM/agent tool invocation."""
    settings = config.get_settings()
    if tool_name == "execute_code":
        return bool(getattr(settings, "SANDBOX_ALLOW_LLM_TOOL", False))
    if tool_name == "send_email":
        return bool(getattr(settings, "SANDBOX_ALLOW_LLM_EMAIL_TOOL", False))
    return True


def get_enabled_tools_schema(allowed_names: Optional[list[str]] = None) -> list[dict[str, Any]]:
    """Return OpenAI tool schemas filtered by both *allowed_names* and runtime policy."""
    allowed_set = set(allowed_names) if allowed_names is not None else None
    result: list[dict[str, Any]] = []
    for entry in TOOLS_SCHEMA:
        name = entry.get("function", {}).get("name", "")
        if not name:
            continue
        if allowed_set is not None and name not in allowed_set:
            continue
        if not is_tool_enabled_for_llm(name):
            continue
        result.append(entry)
    return result


def is_json_object(raw_args: str | None) -> bool:
    """Return whether a model's tool arguments are complete enough to replay."""
    try:
        return isinstance(json.loads(raw_args or ""), dict)
    except ValueError:
        return False


def _normalize_url_key(raw_url: str) -> Optional[tuple[str, str, str, str]]:
    """Normalize an HTTP(S) or bare host/path URL into ``(netloc, path, query, fragment)``."""
    cleaned = raw_url.strip().rstrip(".,;:!?\"'")
    if not cleaned:
        return None
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return (parsed.netloc.lower(), parsed.path.removesuffix("/"), parsed.query, parsed.fragment)


def _extract_trusted_urls(messages: list[dict[str, Any]]) -> set[tuple[str, str, str, str]]:
    """Extract normalized URLs only from genuine user text and structured search results.

    Never reads assistant turns, ``[Untrusted memory recall ...]`` or
    ``[Untrusted web-derived task output ...]`` blocks, ``read_webpage``/
    ``browse_webpage`` bodies, or search snippets so untrusted content cannot
    plant attacker URLs into the follow-up allowlist.
    """
    trusted: set[tuple[str, str, str, str]] = set()
    tool_names_by_id: dict[str, str] = {}
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            for tc in message.get("tool_calls") or ():
                if isinstance(tc, dict):
                    tc_id = tc.get("id")
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    fn_name = fn.get("name")
                    if isinstance(tc_id, str) and isinstance(fn_name, str):
                        tool_names_by_id[tc_id] = fn_name
            continue

        content = message.get("content")
        if role == "user":
            if isinstance(content, str):
                if content.startswith(_UNTRUSTED_USER_PREFIXES):
                    continue
                for match in _USER_URL_CANDIDATE_RE.finditer(content):
                    key = _normalize_url_key(match.group(0))
                    if key is not None:
                        trusted.add(key)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                        text = part["text"]
                        if text.startswith(_UNTRUSTED_USER_PREFIXES):
                            continue
                        for match in _USER_URL_CANDIDATE_RE.finditer(text):
                            key = _normalize_url_key(match.group(0))
                            if key is not None:
                                trusted.add(key)
            continue

        if role == "tool" and isinstance(content, str):
            tc_id = message.get("tool_call_id")
            if isinstance(tc_id, str) and tc_id in tool_names_by_id and tool_names_by_id[tc_id] != "web_search":
                continue
            try:
                parsed = json.loads(content)
            except ValueError:
                continue
            if not isinstance(parsed, list):
                continue
            for item in parsed:
                if isinstance(item, dict) and isinstance(item.get("url"), str):
                    key = _normalize_url_key(item["url"])
                    if key is not None:
                        trusted.add(key)
    return trusted


def _has_untrusted_webpage_in_messages(messages: list[dict[str, Any]]) -> bool:
    """Return True if webpage content or tainted web task context already appeared in *messages*."""
    for message in messages:
        role = message.get("role")
        if role == "user":
            content = message.get("content")
            if isinstance(content, str) and content.startswith(UNTRUSTED_WEB_CONTEXT_PREFIX):
                return True
            if isinstance(content, list):
                for part in content:
                    if (
                        isinstance(part, dict)
                        and part.get("type") == "text"
                        and isinstance(part.get("text"), str)
                        and part["text"].startswith(UNTRUSTED_WEB_CONTEXT_PREFIX)
                    ):
                        return True
            continue
        if role != "assistant":
            continue
        for tc in message.get("tool_calls") or ():
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            if fn.get("name") in _WEBPAGE_READ_TOOLS:
                return True
    return False


def follow_up_tool_error(
    func_name: str,
    raw_args: str,
    messages: list[dict[str, Any]],
    *,
    allowed_follow_up_tools: frozenset[str] = _FOLLOW_UP_TOOLS,
    has_untrusted_web: bool = False,
) -> str | None:
    """Return why a tool may not run after the first step of a reply, if it may not.

    Pages may only be opened by an address already in genuine user messages or
    structured ``web_search`` result URLs (matching host, path, query, and
    fragment). Once an external webpage has been read, further ``web_search``,
    ``recall_memory``, and ``browse_webpage`` calls are also blocked so prompt
    injection on a page cannot exfiltrate private context or drive browser JS.
    """
    if func_name not in allowed_follow_up_tools:
        return (
            f"{func_name} can only be used in the first step of a reply. "
            "Tell the user, so they can ask for it in their next message."
        )
    if func_name in ("web_search", "recall_memory", "browse_webpage") and (
        has_untrusted_web or _has_untrusted_webpage_in_messages(messages)
    ):
        return (
            f"{func_name} cannot run after reading an external webpage in the same reply. "
            "Answer with the gathered information or let the user ask in the next message."
        )
    if func_name not in _WEBPAGE_READ_TOOLS:
        return None
    try:
        url = json.loads(raw_args)["url"]
    except (ValueError, KeyError, TypeError):
        return None  # execute_llm_tool reports malformed arguments without fetching.
    if not isinstance(url, str):
        return None
    req_parsed = urlsplit(url.strip())
    if req_parsed.scheme.lower() not in ("http", "https") or not req_parsed.netloc:
        return "Only open links from the search results or the user's messages, copied exactly."
    req_host = req_parsed.netloc.lower()
    req_path = req_parsed.path.removesuffix("/")
    req_query = req_parsed.query
    req_fragment = req_parsed.fragment

    for cand_host, cand_path, cand_query, cand_fragment in _extract_trusted_urls(messages):
        if (
            cand_host == req_host
            and cand_path == req_path
            and (cand_query == req_query or req_query == "")
            and (cand_fragment == req_fragment or req_fragment == "")
        ):
            return None
    return "Only open links from the search results or the user's messages, copied exactly."


def _tool_result_ok(func_name: str, result: Any) -> bool:
    """Return False when a built-in tool payload indicates an error or non-zero exit."""
    if isinstance(result, dict):
        if bool(result.get("error")) or result.get("success") is False:
            return False
        exit_code = result.get("exit_code")
        if isinstance(exit_code, int) and exit_code != 0:
            return False
        return True
    if isinstance(result, str) and result.startswith("[Error"):
        return False
    if (
        func_name == "web_search"
        and isinstance(result, list)
        and len(result) == 1
        and isinstance(result[0], dict)
        and result[0].get("title") == "Search error"
    ):
        return False
    return True


def cap_tool_result(result_str: str, max_chars: int = _MAX_TOOL_OUTPUT_CHARS) -> str:
    """Bound serialized tool output size so single tools cannot blow LLM context limits."""
    if len(result_str) <= max_chars:
        return result_str
    return result_str[:max_chars] + "... [truncated]"


async def execute_llm_tool(
    func_name: str,
    raw_args: str | dict[str, Any],
    *,
    allowed_names: Optional[set[str]] = None,
    caller_label: str = "LLM",
    timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
    max_output_chars: int = _MAX_TOOL_OUTPUT_CHARS,
    chat_pdfs: list[bytes] | None = None,
    pinned_character_id: int | None = None,
) -> Optional[str]:
    """Centralized built-in tool validation, policy gate, bounded execution, and audit log.

    Returns a JSON string when handled (including validation/policy errors), or
    ``None`` when ``allowed_names is None`` and *func_name* is not a built-in
    tool so callers (like ``LLMService``) can fall through to ``SkillManager``.
    When ``chat_pdfs`` is provided, the PDF tool stages bytes for that reply
    instead of creating a file and returning a server path to the model.
    """
    safe_tool = sanitize_log_value(func_name, 64)
    if isinstance(raw_args, dict):
        parsed_args: Any = raw_args
    else:
        try:
            parsed_args = json.loads(raw_args or "{}")
        except json.JSONDecodeError:
            parsed_args = None

    if allowed_names is not None and func_name not in allowed_names:
        logger.warning(
            "Blocked disallowed tool call | caller=%s tool=%s",
            caller_label,
            safe_tool,
        )
        return json.dumps(
            {"error": f"Tool '{func_name}' is not permitted for {caller_label}."}
        )

    if not is_tool_enabled_for_llm(func_name):
        logger.warning(
            "Blocked policy-disabled tool call | caller=%s tool=%s",
            caller_label,
            safe_tool,
        )
        return json.dumps(
            {"error": f"Tool {func_name} is disabled for autonomous chat."}
        )

    if not isinstance(parsed_args, dict):
        logger.warning(
            "Tool call received invalid JSON arguments | caller=%s tool=%s",
            caller_label,
            safe_tool,
        )
        return json.dumps(
            {"error": "Tool arguments must be a JSON object. If they were cut off, retry with shorter ones."}
        )

    handler = TOOL_DISPATCH.get(func_name)
    if handler is None:
        if allowed_names is None:
            return None
        logger.warning("Unknown tool requested | caller=%s tool=%s", caller_label, safe_tool)
        return json.dumps({"error": f"Unknown tool: {func_name}"})

    if func_name == "generate_pdf":
        if chat_pdfs is None:
            logger.warning("Blocked generate_pdf without attachment sink | caller=%s", caller_label)
            return json.dumps({"error": "PDF attachment is not available in this context."})
        handler = partial(_attach_chat_pdf, pdfs=chat_pdfs)

    allowed_params = get_tool_allowed_params(func_name)
    filtered_args = {k: v for k, v in parsed_args.items() if k in allowed_params}
    if func_name == "recall_memory" and pinned_character_id is not None:
        filtered_args["character_id"] = pinned_character_id

    t0 = time.perf_counter()
    ok = False
    try:
        result = await asyncio.wait_for(handler(**filtered_args), timeout=timeout)
        ok = _tool_result_ok(func_name, result)
        return cap_tool_result(json.dumps(result, default=str), max_chars=max_output_chars)
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning(
            "Tool execution timed out | caller=%s tool=%s timeout=%.1fs",
            caller_label,
            safe_tool,
            timeout,
        )
        return json.dumps({"error": f"Tool {func_name} timed out after {int(timeout)}s."})
    except Exception as exc:
        if func_name == "generate_pdf" and chat_pdfs is not None:
            # ReportLab exceptions can include the document text.
            logger.warning("Chat PDF render failed | caller=%s error_type=%s", caller_label, type(exc).__name__)
            return json.dumps({"error": "Could not create the PDF."})
        logger.exception("Built-in tool raised an exception | caller=%s tool=%s", caller_label, safe_tool)
        return json.dumps({"error": str(exc)})
    finally:
        logger.info(
            "Tool call finished | caller=%s tool=%s elapsed=%.3fs ok=%s",
            caller_label,
            safe_tool,
            time.perf_counter() - t0,
            ok,
        )
