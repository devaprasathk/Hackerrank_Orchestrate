"""Build and cache a structured creative index for all 221 ads and 88 media files."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.ingest import DataStore


def _ms_to_mmss(ms: int) -> str:
    sec = ms / 1000.0
    m = int(sec // 60)
    s = sec % 60
    if s.is_integer():
        return f"{m:02d}:{int(s):02d}"
    return f"{m:02d}:{s:04.1f}"


def build_creative_index(
    store: DataStore,
    cache_path: str | Path = "code/cache/creative_index.json",
) -> dict[str, Any]:
    """Index all ads, resolved media paths, and video segment metrics."""
    cache_file = Path(cache_path)
    cache_file.parent.mkdir(parents=True, exist_ok=True)

    index: dict[str, Any] = {}
    for ad_id, ad in sorted(store.ads_by_id.items()):
        media_files = [str(p.as_posix()) for p in store.resolve_media_paths(ad_id)]
        # Aggregate video segment metrics across deliveries of this ad
        seg_summaries: list[dict[str, Any]] = []
        for d in store.deliveries_by_ad.get(ad_id, []):
            did = d["delivery_id"]
            for seg in store.video_segments_by_delivery.get(did, []):
                starts = int(seg["playbacks_at_start"] or 0)
                ends = int(seg["playbacks_at_end"] or 0)
                clicks = int(seg["cta_clicks"] or 0)
                ctr_per_100 = round((clicks / starts) * 100.0, 2) if starts > 0 else 0.0
                retention = round((ends / starts) * 100.0, 2) if starts > 0 else 0.0
                seg_summaries.append(
                    {
                        "segment_report_id": seg["segment_report_id"],
                        "delivery_id": did,
                        "reported_on": seg["reported_on"],
                        "window": f"{_ms_to_mmss(seg['segment_start_ms'])}–{_ms_to_mmss(seg['segment_end_ms'])}",
                        "segment_start_ms": seg["segment_start_ms"],
                        "segment_end_ms": seg["segment_end_ms"],
                        "playbacks_at_start": starts,
                        "playbacks_at_end": ends,
                        "cta_clicks": clicks,
                        "cta_per_100_starts": ctr_per_100,
                        "retention_pct": retention,
                    }
                )

        index[ad_id] = {
            "ad_id": ad_id,
            "campaign_id": ad["campaign_id"],
            "ad_source": ad["ad_source"],
            "brand": ad["brand"],
            "ad_copy": ad["ad_copy"],
            "cta": ad["cta"],
            "media_files": media_files,
            "media_type": (
                "video"
                if any(f.endswith(".mp4") for f in media_files)
                else ("carousel" if len(media_files) > 1 else ("image" if media_files else "text"))
            ),
            "video_segments": seg_summaries,
        }

    cache_file.write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")
    return index
