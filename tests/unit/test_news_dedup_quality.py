"""cluster_news must survive real wires scoring duplicates on unscored items.

Provider adapters emit CanonicalNewsItem without a quality breakdown; the
first live newswire headlines produced similar-headline duplicates and
_mark_dup crashed building a half-shaped quality dict. Duplicates now carry
an honest capped score whether or not the item was ever scored.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.canonical.models import CanonicalNewsItem, DataQualityBreakdown, Provenance
from app.data_quality.news_dedup import _mark_dup, cluster_news

NOW = datetime(2026, 12, 12, 5, 0, tzinfo=UTC)


def _item(headline: str, *, with_quality: bool = False) -> CanonicalNewsItem:
    quality = None
    if with_quality:
        quality = DataQualityBreakdown(overall=0.9, issues=["existing"])
    return CanonicalNewsItem(
        as_of=NOW - timedelta(minutes=10),
        collected_at=NOW,
        news_id=str(uuid4()),
        headline=headline,
        source_name="Briefing.com General Market Columns",
        published_at=NOW - timedelta(minutes=10),
        symbols=["NVDA"],
        quality=quality,
        provenance=Provenance(
            provider_name="ibkr",
            provider_record_id=str(uuid4()),
            collection_timestamp=NOW,
        ),
    )


def test_mark_dup_synthesizes_breakdown_on_unscored_item() -> None:
    marked = _mark_dup(_item("NVIDIA extends sell-off"), "similar_headline")
    assert marked.quality is not None
    assert marked.quality.overall == 0.2
    assert marked.quality.issues == ["duplicate:similar_headline"]


def test_mark_dup_caps_scored_item_and_keeps_its_issues() -> None:
    marked = _mark_dup(_item("NVIDIA extends sell-off", with_quality=True), "headline_hash")
    assert marked.quality is not None
    assert marked.quality.overall == 0.2
    assert "existing" in marked.quality.issues
    assert "duplicate:headline_hash" in marked.quality.issues


def test_cluster_news_survives_adapter_shaped_duplicates() -> None:
    """The first live news run crashed here; it must dedupe instead."""
    primary = _item("NVIDIA extends sell-off as delayed 10-Q lands")
    near_dup = _item("NVIDIA extends sell-off as delayed filing lands")
    unique, clusters = cluster_news([primary, near_dup])

    assert len(unique) == 1
    assert unique[0].news_id == primary.news_id
    assert unique[0].quality is None  # the survivor keeps its own shape
    merged = next(c for c in clusters if len(c.member_article_ids) == 2)
    assert merged.deduplication_method == "similar_headline"
    assert near_dup.news_id in merged.member_article_ids
