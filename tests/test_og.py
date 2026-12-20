import asyncio
import io
import uuid

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import config
from app.database import (
    create_report,
    init_database,
    insert_engine_result_sync,
    mark_report_complete,
    update_report_score,
)
from app.main import app
from app.og import COPY, GENERIC_IMAGE, Preview, _plural, band_index, render_card

TEXT = "Le texte analysé ne doit jamais apparaître dans un aperçu de lien partagé."


@pytest.fixture(scope="module")
def client():
    asyncio.run(init_database())
    return TestClient(app)


def make_report(complete: bool = True, fast: bool = False) -> str:
    report_id = uuid.uuid4().hex[:12]

    async def build():
        await create_report(report_id, uuid.uuid4().hex, "text", "s", TEXT, 532, 24)
        key = "classifier_sloptotal_fast" if fast else "gltr"
        insert_engine_result_sync(report_id, key, key, 0.1, "clean", "d", "")
        await update_report_score(report_id, 13.3, "Clean", 6, "test")
        if complete:
            await mark_report_complete(report_id)

    asyncio.run(build())
    return report_id


def test_band_edges_come_from_config():
    assert band_index(config.SCORE_CLEAN) == 0
    assert band_index(config.SCORE_CLEAN + 0.1) == 1
    assert band_index(config.SCORE_SUSPICIOUS) == 2
    assert band_index(config.SCORE_LIKELY_AI) == 3
    assert band_index(100) == 4


def test_slavic_plurals():
    assert [_plural(n, "слово|слова|слов", "ru") for n in (1, 3, 5, 11, 21)] == [
        "слово",
        "слова",
        "слов",
        "слов",
        "слово",
    ]
    assert [_plural(n, "słowo|słowa|słów", "pl") for n in (1, 2, 21, 22)] == [
        "słowo",
        "słowa",
        "słów",
        "słowa",
    ]


def test_every_locale_has_its_copy():
    assert "en" in COPY and len(COPY) >= 20
    for code, c in COPY.items():
        assert len(c["verdicts"]) == 5, code
        assert "{flagged}" in c["flagged"] and "{total}" in c["flagged"], code
        assert c["words"] and c["tagline"] and c["languages"]["en"], code


@pytest.mark.parametrize("locale", sorted(COPY))
def test_card_draws_in_every_locale(locale):
    preview = Preview("abc123", 72.5, 1734, "en", 14, 24, False)
    png = render_card(preview, locale)
    img = Image.open(io.BytesIO(png))
    assert img.format == "PNG" and img.size == (1200, 630)


def test_preview_tags_describe_the_report_but_not_its_text(client):
    report_id = make_report()
    r = client.get(f"/api/report/{report_id}/preview?lang=es")
    assert r.status_code == 200
    page = r.text
    assert "13.3/100 – Limpio, probablemente humano | SlopTotal" in page
    assert f'"https://sloptotal.com/es/report/?id={report_id}"' in page
    image = f"https://api.sloptotal.com/api/report/{report_id}/og.png?lang=es"
    assert f'property="og:image" content="{image}"' in page
    assert 'name="twitter:card" content="summary_large_image"' in page
    assert "532 palabras" in page and "6 de 24 motores" in page
    assert "Francés" in page  # the language of the text, named in Spanish
    assert TEXT[:20] not in page
    assert r.headers["cache-control"] == "no-store"


def test_preview_defaults_to_english_and_drops_engine_count_for_fast_reports(client):
    report_id = make_report(fast=True)
    page = client.get(f"/api/report/{report_id}/preview?lang=xx").text
    assert f'"https://sloptotal.com/report/?id={report_id}"' in page
    assert "Clean, likely human-written" in page
    assert "engines flagged" not in page


@pytest.mark.parametrize("report_id", ["nope00000000", "bad-id", "x" * 13])
def test_unknown_reports_have_no_preview(client, report_id):
    assert client.get(f"/api/report/{report_id}/preview").status_code == 404
    r = client.get(f"/api/report/{report_id}/og.png", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == GENERIC_IMAGE


def test_unfinished_report_has_no_preview(client):
    report_id = make_report(complete=False)
    assert client.get(f"/api/report/{report_id}/preview").status_code == 404


def test_card_is_served_as_cacheable_png(client):
    report_id = make_report()
    r = client.get(f"/api/report/{report_id}/og.png?lang=ja")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert "max-age" in r.headers["cache-control"]
    assert Image.open(io.BytesIO(r.content)).size == (1200, 630)
    again = client.get(f"/api/report/{report_id}/og.png?lang=ja")
    assert again.content == r.content


def test_unsure_fast_report_previews_without_a_verdict(client, monkeypatch):
    """Where the report page gives the score and no verdict (a fast report in
    the range the fast model is not relied on, app/fast_first.py), so do the
    tags and the card, and the card is not cached for good: the score changes
    when the full analysis runs."""
    import app.fast_first as ff

    report_id = uuid.uuid4().hex[:12]

    async def build():
        await create_report(report_id, uuid.uuid4().hex, "text", "s", TEXT, 532, 7)
        insert_engine_result_sync(
            report_id, "classifier_sloptotal_fast", "fast", 0.473, "suspicious", "d", ""
        )
        await update_report_score(report_id, 47.3, "Suspicious", 1, "v+fast_onnx")
        await mark_report_complete(report_id)

    asyncio.run(build())

    # Switched off: the preview from before fast-first, verdict and all.
    monkeypatch.setattr(ff, "FAST_FIRST_ENABLED", False)
    page = client.get(f"/api/report/{report_id}/preview").text
    assert "47.3/100 – Suspicious | SlopTotal" in page

    monkeypatch.setattr(ff, "FAST_FIRST_ENABLED", True)
    page = client.get(f"/api/report/{report_id}/preview").text
    assert "<title>47.3/100 | SlopTotal</title>" in page
    assert 'property="og:title" content="47.3/100 | SlopTotal"' in page
    assert "Suspicious" not in page
    r = client.get(f"/api/report/{report_id}/og.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.headers["cache-control"] == "public, max-age=300"
    assert Image.open(io.BytesIO(r.content)).size == (1200, 630)


def test_health_reports_the_fast_first_switch(client):
    body = client.get("/health").json()
    assert set(body["fast_first"]) >= {"active", "switch", "fast_model", "unsure_range"}
    assert body["fast_first"]["active"] is False  # off unless configured
