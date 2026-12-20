"""Link previews of reports: Open Graph tags and the 1200x630 card (app/og)."""

import asyncio
import logging
from collections import OrderedDict

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app import fast_first
from app.database import get_report_summary
from app.language import detect_language
from app.og import GENERIC_IMAGE, Preview, locale_for, preview_html, render_card

log = logging.getLogger("sloptotal.routes.og")

router = APIRouter(prefix="/api")

# A shared link is fetched by several apps within minutes, then rarely again:
# keep the last few cards in memory; the CDN and the apps cache them longer.
_CARDS: OrderedDict[tuple[str, str], bytes] = OrderedDict()
_CARDS_MAX = 64
# Drawing takes tens of ms of CPU; never let a burst of crawlers queue up more.
_RENDER = asyncio.Semaphore(2)

_NO_STORE = {"Cache-Control": "no-store"}
_FOR_GOOD = "public, max-age=2592000, immutable"
_FOR_NOW = "public, max-age=300"


def _valid(report_id: str) -> bool:
    return bool(report_id) and len(report_id) <= 12 and report_id.isalnum()


async def _preview(report_id: str) -> Preview | None:
    if not _valid(report_id):
        return None
    row = await get_report_summary(report_id)
    if not row:
        return None
    score = float(row["overall_score"] or 0.0)
    return Preview(
        report_id=row["id"],
        score=score,
        words=int(row["word_count"] or 0),
        language=detect_language(row["text_excerpt"] or ""),
        flagged=int(row["engines_flagged"] or 0),
        total=int(row["engines_total"] or 0),
        single_model=row["single_model"],
        verdict=not (_may_change(row) and fast_first.unsure(score)),
    )


def _may_change(row: dict) -> bool:
    """A fast report where fast-first is on: its score becomes the ensemble
    score when its full analysis runs (app/fast_first.py)."""
    return bool(row["single_model"]) and fast_first.FAST_FIRST_ENABLED


@router.get(
    "/report/{report_id}/og.png",
    tags=["Reports"],
    summary="Link preview image of a report",
    response_class=Response,
)
async def report_card(report_id: str, lang: str = "en"):
    """The report's score, verdict, words and language as a 1200x630 PNG, never
    its text. A report that is unknown or still running gets the site's card."""
    locale = locale_for(lang)
    key = (report_id, locale)
    png = _CARDS.get(key)
    if png is None:
        preview = await _preview(report_id)
        if preview is None:
            return RedirectResponse(GENERIC_IMAGE, status_code=302, headers=_NO_STORE)
        async with _RENDER:
            png = await asyncio.to_thread(render_card, preview, locale)
        if preview.single_model and fast_first.FAST_FIRST_ENABLED:
            # Its score is the fast model's until the full analysis runs: the
            # card is drawn again each time and cached only briefly.
            return Response(
                png, media_type="image/png", headers={"Cache-Control": _FOR_NOW}
            )
        _CARDS[key] = png
        while len(_CARDS) > _CARDS_MAX:
            _CARDS.popitem(last=False)
    else:
        _CARDS.move_to_end(key)
    # A finished report never changes, so the card can be cached for good.
    return Response(png, media_type="image/png", headers={"Cache-Control": _FOR_GOOD})


@router.get(
    "/report/{report_id}/preview",
    tags=["Reports"],
    summary="Open Graph tags of a report, for link-preview crawlers",
    response_class=HTMLResponse,
)
async def report_preview(report_id: str, lang: str = "en"):
    """A small HTML page whose og:/twitter: tags describe the report. The site's
    nginx serves it to link-preview crawlers only; people get the real page.
    404 for unknown or unfinished reports, so the site falls back to its own."""
    preview = await _preview(report_id)
    if preview is None:
        return HTMLResponse("Not found", status_code=404, headers=_NO_STORE)
    return HTMLResponse(
        preview_html(preview, locale_for(lang)),
        headers={"Cache-Control": "no-store", "Vary": "User-Agent"},
    )
