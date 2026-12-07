"""Fetch text and metadata from the web. Blocking calls; run them in a thread.

Each returns None or {} on failure instead of raising: a capture is saved even
when its source can't be read.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

import trafilatura
import yt_dlp
from youtube_transcript_api import YouTubeTranscriptApi

from .markdown import single_line

logger = logging.getLogger("footnotes")

# Titles a tab reports before the page sets its real one.
PLACEHOLDER_TITLES = {"", "youtube", "youtube.com", "watch", "x", "twitter", "untitled"}


def is_placeholder_title(title: str) -> bool:
    """Browser chrome rather than the content's name, e.g. "YouTube" or "<search> - YouTube"."""
    clean = single_line(title).lower()
    return clean in PLACEHOLDER_TITLES or clean.endswith("- youtube")


def article_text(url: str) -> Optional[str]:
    """Readable article text, or None if the page can't be fetched or is too short."""
    try:
        downloaded = trafilatura.fetch_url(url)
        if downloaded is None:
            logger.warning(f"[Extractor] Failed to fetch URL: {url}")
            return None
        extracted = trafilatura.extract(downloaded, include_comments=False,
                                        include_tables=True, output_format="txt")
        if extracted and len(extracted.strip()) > 50:
            logger.info(f"[Extractor] Extracted {len(extracted)} chars from {url}")
            return extracted.strip()
        logger.warning(f"[Extractor] Extraction returned empty/short text for {url}")
        return None
    except Exception as e:
        logger.error(f"[Extractor] Error extracting {url}: {e}")
        return None


def youtube_metadata(url: str) -> dict:
    try:
        options = {"quiet": True, "no_warnings": True, "extract_flat": False, "skip_download": True}
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
            return {
                "title": info.get("title", ""),
                "channel": info.get("channel", info.get("uploader", "")),
                "channel_id": info.get("uploader_id", ""),
                "upload_date": info.get("upload_date", ""),
                "duration": info.get("duration", 0),
                "description": info.get("description", ""),
                "view_count": info.get("view_count", 0),
            }
    except Exception as e:
        logger.error(f"[YouTube] yt-dlp metadata extraction failed for {url}: {e}")
        return {}


def normalize_upload_date(raw: str) -> Optional[str]:
    """yt-dlp's YYYYMMDD as ISO 8601."""
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y%m%d").date().isoformat()
    except (ValueError, TypeError):
        return raw or None


def youtube_transcript(video_id: str) -> Optional[str]:
    """Manual English captions, else generated English, else any language."""
    try:
        transcripts = YouTubeTranscriptApi().list(video_id)
        transcript = None
        for finder in (transcripts.find_manually_created_transcript,
                       transcripts.find_generated_transcript):
            try:
                transcript = finder(["en", "en-US", "en-GB"])
                break
            except Exception:
                continue
        if transcript is None:
            available = list(transcripts)
            if not available:
                logger.warning(f"[YouTube] No transcripts listed for {video_id}")
                return None
            transcript = available[0]
            logger.info(f"[YouTube] Falling back to '{transcript.language_code}' transcript")

        text = "\n".join(snippet.text for snippet in transcript.fetch())
        if text.strip():
            logger.info(f"[YouTube] Transcript fetched for {video_id} ({len(text)} chars)")
            return text
        return None
    except Exception as e:
        logger.warning(f"[YouTube] No transcript available for {video_id}: {type(e).__name__}: {e}")
        return None


def download_video(url: str, video_id: str, folder: Path) -> Optional[str]:
    """Best MP4 into folder; the path, or None."""
    options = {
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "outtmpl": str(Path(folder) / "%(id)s_%(title).100s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
        "noplaylist": True,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            filepath = ydl.prepare_filename(ydl.extract_info(url, download=True))
            # prepare_filename reports the pre-merge extension.
            if filepath and not Path(filepath).exists():
                merged = Path(filepath).with_suffix(".mp4")
                filepath = str(merged) if merged.exists() else None
            if filepath:
                logger.info(f"[YouTube] Video saved to {filepath}")
            return filepath or None
    except Exception as e:
        logger.error(f"[YouTube] Video download failed for {video_id}: {e}")
        return None
