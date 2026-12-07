"""URL identity: normalization (the basis of deduplication), platform and type."""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Tracking junk that changes the URL string without changing the content behind it.
TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "igshid", "mc_cid", "mc_eid", "ref", "ref_src",
    "ref_url", "s", "t", "pp", "si", "feature",
}

_VIDEO_ID = re.compile(r"(?:v=|/v/|youtu\.be/|/embed/|/shorts/|/live/)([a-zA-Z0-9_-]{11})")


def extract_video_id(url: str) -> Optional[str]:
    """The YouTube video ID from any of its URL forms."""
    match = _VIDEO_ID.search(url)
    return match.group(1) if match else None


def normalize_url(url: str) -> str:
    """
    Reduce a URL to a stable identity so the same content captured twice
    (once from the timeline, once from the permalink) dedupes to one entry.

    Strips tracking params, the fragment, a trailing slash, and 'www.'.
    YouTube keys on the video id; X keys on the status id (the handle is cosmetic).
    """
    if not url:
        return ""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip().lower()

    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]

    video_id = extract_video_id(url)
    if video_id and ("youtube" in host or "youtu.be" in host):
        return f"youtube.com/watch?v={video_id}"

    if host in ("x.com", "twitter.com", "mobile.x.com", "mobile.twitter.com"):
        match = re.search(r"/status/(\d+)", parts.path)
        if match:
            return f"x.com/status/{match.group(1)}"
        host = "x.com"

    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if k.lower() not in TRACKING_PARAMS]
    )
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(("", host, path, query, "")).lstrip("/") or host


def detect_platform(url: str) -> str:
    """Classify a URL's origin. Mirrors extractPlatform() in extension/background.js."""
    if not url:
        return "other"
    try:
        host = urlsplit(url).netloc.lower()
    except ValueError:
        return "other"
    if "youtube" in host or "youtu.be" in host:
        return "youtube"
    if "x.com" in host or "twitter" in host:
        return "x"
    if "medium" in host:
        return "medium"
    if "substack" in host:
        return "substack"
    return "other"


def detect_type(url: str, declared: str) -> str:
    """
    Decide the content type from the URL. The context menu sends "article" for
    everything, so the URL wins where the platform is certain.
    """
    platform = detect_platform(url)
    if platform == "youtube":
        return "youtube"
    if platform == "x" and "/status/" in url:
        return declared if declared in ("tweet", "thread") else "tweet"
    return declared or "article"
