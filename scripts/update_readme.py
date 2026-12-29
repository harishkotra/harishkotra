#!/usr/bin/env python3
"""Refresh the dynamic sections of the GitHub profile README.

Design goals (this replaces the third-party blog-post-workflow action):

1. Never fail the workflow because a feed is flaky. YouTube's RSS endpoint
   answers 503 for long stretches; that must not paint the repo red.
   Each source has retries plus a fallback, and a source that still fails
   leaves the previous section untouched and logs a warning.
2. Only write when the rendered content actually changed, so we do not
   create empty commits every day.
3. Standard library only, no network calls to anything but the two sources.

Exit codes: 0 = success (even with a degraded source), 1 = README is broken
(markers missing / not readable), which is a real config problem worth failing on.
"""

from __future__ import annotations

import html
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"

DEVTO_FEED = "https://dev.to/feed/harishkotra"
YT_CHANNEL_ID = "UCYdWkx72oKSkmbrMWQXLnxw"
YT_FEED = f"https://www.youtube.com/feeds/videos.xml?channel_id={YT_CHANNEL_ID}"
YT_PAGE = "https://www.youtube.com/@HarishKotra/videos"

MAX_ITEMS = 5
TIMEOUT = 25

# A real browser UA. YouTube serves 503 to generic/unknown agents on its feed
# endpoint, and the HTML fallback needs a UA that gets the full page back.
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

RSS_ACCEPT = "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"
HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

# Prefer certifi's bundle when it exists (some local Pythons ship no CA store);
# on the GitHub runner the system store is used and this is a no-op.
try:
    import certifi  # type: ignore

    SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
except Exception:  # noqa: BLE001
    SSL_CONTEXT = ssl.create_default_context()


def log(msg: str) -> None:
    print(msg, flush=True)


def fetch(url: str, accept: str = RSS_ACCEPT, tries: int = 3) -> str:
    """GET a URL with exponential backoff. Raises on the final failure."""
    last: Exception | None = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Accept": accept,
                    "Accept-Language": "en-US,en;q=0.9",
                    "Cache-Control": "no-cache",
                },
            )
            with urllib.request.urlopen(req, timeout=TIMEOUT, context=SSL_CONTEXT) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 - any failure is retryable
            last = exc
            if attempt < tries - 1:
                wait = 2 ** attempt
                log(f"  retry {attempt + 1}/{tries - 1} in {wait}s ({exc})")
                time.sleep(wait)
    raise RuntimeError(f"{url} -> {last}")


def clean_title(raw: str) -> str:
    """Unescape entities and neutralise characters that break markdown links."""
    text = html.unescape(raw or "").strip()
    text = re.sub(r"\s+", " ", text)
    text = text.replace("[", "\\[").replace("]", "\\]")
    return text


def render(items: list[tuple[str, str]]) -> str:
    return "\n" + "\n".join(f"- [{t}]({u})" for t, u in items) + "\n"


# --------------------------------------------------------------------------- #
# Dev.to
# --------------------------------------------------------------------------- #
def devto_items(limit: int = MAX_ITEMS) -> list[tuple[str, str]]:
    xml = fetch(DEVTO_FEED)
    root = ET.fromstring(xml)
    items: list[tuple[str, str]] = []
    for item in root.iter("item"):
        title = item.findtext("title") or ""
        link = (item.findtext("link") or "").strip()
        if title and link:
            items.append((clean_title(title), link))
        if len(items) >= limit:
            break
    if not items:
        raise RuntimeError("dev.to feed parsed but contained no items")
    return items


# --------------------------------------------------------------------------- #
# YouTube
# --------------------------------------------------------------------------- #
def youtube_from_feed(limit: int) -> list[tuple[str, str]]:
    xml = fetch(YT_FEED)
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    root = ET.fromstring(xml)
    items: list[tuple[str, str]] = []
    for entry in root.findall("a:entry", ns):
        title = entry.findtext("a:title", default="", namespaces=ns)
        vid = entry.findtext("yt:videoId", default="", namespaces=ns)
        if title and vid:
            items.append((clean_title(title), f"https://www.youtube.com/watch?v={vid}"))
        if len(items) >= limit:
            break
    if not items:
        raise RuntimeError("YouTube feed parsed but contained no entries")
    return items


def youtube_from_page(limit: int) -> list[tuple[str, str]]:
    """Fallback: read the video list out of the public channel page."""
    page = fetch(YT_PAGE, accept=HTML_ACCEPT)
    match = re.search(r"var ytInitialData = (\{.*?\});</script>", page, re.S)
    if not match:
        raise RuntimeError("channel page did not expose ytInitialData")

    import json

    data = json.loads(match.group(1))
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            lockup = node.get("lockupViewModel")
            if isinstance(lockup, dict):
                vid = lockup.get("contentId")
                title = (
                    lockup.get("metadata", {})
                    .get("lockupMetadataViewModel", {})
                    .get("title", {})
                    .get("content")
                )
                if vid and title and vid not in seen:
                    seen.add(vid)
                    found.append((clean_title(title), f"https://www.youtube.com/watch?v={vid}"))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    if not found:
        raise RuntimeError("channel page contained no video entries")
    return found[:limit]


def youtube_items(limit: int = MAX_ITEMS) -> list[tuple[str, str]]:
    """Prefer the public channel page, then RSS.

    YouTube's feed endpoint is currently degraded: it answers 503 for long
    stretches and, when it does answer, sometimes serves a stale cache (old
    videos from months back). The channel page reflects the real latest
    uploads, so it is the primary source and RSS is only the fallback.
    """
    try:
        log("YouTube: reading channel page")
        return youtube_from_page(limit)
    except Exception as exc:  # noqa: BLE001
        log(f"YouTube: channel page unavailable ({exc}); falling back to RSS feed")
    return youtube_from_feed(limit)


# --------------------------------------------------------------------------- #
# README surgery
# --------------------------------------------------------------------------- #
def replace_section(readme: str, marker: str, body: str) -> tuple[str, bool]:
    start = f"<!-- {marker}:START -->"
    end = f"<!-- {marker}:END -->"
    pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), re.S)
    if not pattern.search(readme):
        raise KeyError(f"markers for {marker} not found in README")
    new = f"{start}{body}{end}"
    updated = pattern.sub(lambda _m: new, readme, count=1)
    return updated, updated != readme


def main() -> int:
    try:
        original = README.read_text(encoding="utf-8")
    except OSError as exc:
        log(f"FATAL: cannot read {README}: {exc}")
        return 1

    current = original
    degraded: list[str] = []

    sources = (
        ("BLOG-POST-LIST", "Dev.to posts", devto_items),
        ("YOUTUBE", "YouTube videos", youtube_items),
    )

    for marker, label, getter in sources:
        log(f"Updating {label}")
        try:
            items = getter()
        except Exception as exc:  # noqa: BLE001 - degrade, do not fail
            log(f"WARNING: {label} unavailable, keeping existing section. Reason: {exc}")
            degraded.append(label)
            continue
        try:
            current, changed = replace_section(current, marker, render(items))
        except KeyError as exc:
            log(f"FATAL: {exc}")
            return 1
        log(f"  {len(items)} item(s), {'changed' if changed else 'unchanged'}")

    if current == original:
        log("README already up to date, nothing to commit")
        return 0

    README.write_text(current, encoding="utf-8")
    log("README written")
    if degraded:
        log(f"Degraded sources (kept previous content): {', '.join(degraded)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
