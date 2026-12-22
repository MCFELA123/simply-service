"""Aggregated home-page feed.

The SPA's home screen needs four slices of the news feed (breaking ticker, live
updates, latest stories, trending). This endpoint assembles them from the
``news`` collection in one round-trip.

Every slice comes from the United-first ranking in
:mod:`app.services.feed_rank` rather than a plain date sort, so the front page is
driven by relevance to the club, freshness and engagement — and by nothing that
is actually about another team.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from pymongo.database import Database

from .. import db as db_module
from ..db import get_db
from ..services import news_service
from ..utils import serialize_many, strip_html, utcnow

router = APIRouter(prefix="/api/home", tags=["home"])


@router.get("")
def home(database: Database = Depends(get_db)) -> dict:
    now = utcnow()
    # Pick the most important United story from 25min-3h for the big-screen lead,
    # and fill "More Stories" with all newest published United stories strictly
    # sorted by date added (newest to oldest).
    pool = news_service.ranked(database, limit=24)
    lead_doc = news_service.pick_home_lead(database, fallback_pool=pool, now=now)

    max_home_stories = 25
    ordered_stories: list[dict] = []
    seen_ids: set[str] = set()
    if lead_doc and lead_doc.get("id"):
        ordered_stories.append(lead_doc)
        seen_ids.add(lead_doc["id"])

    recent_stories = news_service.latest_united(
        database,
        limit=max_home_stories,
        exclude_ids=seen_ids,
        now=now,
    )
    for item in recent_stories:
        item_id = item.get("id")
        if not item_id or item_id in seen_ids:
            continue
        ordered_stories.append(item)
        seen_ids.add(item_id)
        if len(ordered_stories) >= max_home_stories:
            break

    if len(ordered_stories) < max_home_stories:
        for item in pool:
            item_id = item.get("id")
            if not item_id or item_id in seen_ids:
                continue
            ordered_stories.append(item)
            seen_ids.add(item_id)
            if len(ordered_stories) >= max_home_stories:
                break

    lead = news_service.home_story_item(lead_doc, now=now) if lead_doc else None
    stories = [news_service.home_story_item(n, now=now) for n in ordered_stories[:max_home_stories]]
    ticker = [{"id": n["id"], "title": strip_html(n.get("title"))} for n in ordered_stories[:6]]
    live = [news_service.live_item(n, now=now) for n in ordered_stories[:5]]

    # "Trending" stays engagement-ordered — that is the point of the section —
    # but the club gate is still applied so it can never be led by another team.
    by_views = serialize_many(
        list(
            database[db_module.NEWS]
            .find(db_module.PUBLISHED_NEWS, {"_id": 0})
            .sort("views", -1)
            .limit(40)
        )
    )
    trending = [
        {
            "id": n["id"],
            "title": strip_html(n.get("title")),
            "sponsor": n.get("source") or "SimplyUtd",
            "views": n.get("views", 0),
        }
        for n in news_service.united_only(by_views, min_items=5)[:5]
    ]

    return {
        "lead": lead,
        "ticker": ticker,
        "live": live,
        "stories": stories,
        "trending": trending,
    }

