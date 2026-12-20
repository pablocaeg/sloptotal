"""Link previews for reports: the 1200x630 card and the Open Graph tags.

When someone pastes a report link (https://sloptotal.com/report/?id=...) into
WhatsApp, X, Telegram, Slack and the like, the app's crawler fetches the page
and reads its og:/twitter: tags. The site is static, so the site's nginx sends
those crawlers to /api/report/{id}/preview instead, and the tags point at
/api/report/{id}/og.png: the result drawn the way the report page's "Share as
image" draws it (dial, score, verdict, words, language, engines), never the
analysed text.

The words come from the site's locale files (copy.json, made by
scripts/og_copy.mjs) and the fonts are the site's, cut down to those words
(fonts/, made by scripts/og_fonts.py).
"""

from __future__ import annotations

import html
import io
import json
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, features

from app.config import SCORE_CLEAN, SCORE_LIKELY_AI, SCORE_LOW_RISK, SCORE_SUSPICIOUS

HERE = Path(__file__).resolve().parent
FONTS = HERE / "fonts"
SITE_URL = "https://sloptotal.com"
API_URL = "https://api.sloptotal.com"
GENERIC_IMAGE = f"{SITE_URL}/og-image.png?v=3"
WIDTH, HEIGHT = 1200, 630

COPY: dict[str, dict] = json.loads((HERE / "copy.json").read_text(encoding="utf-8"))

# Band edges from config.py, the only place they live.
EDGES = (0, SCORE_CLEAN, SCORE_LOW_RISK, SCORE_SUSPICIOUS, SCORE_LIKELY_AI, 100)

# The night palette of the site's share image (frontend/src/lib/share-image.ts).
BG = (15, 42, 51)
GLOW = (23, 65, 78)
TEXT = (244, 245, 243)
MUTED = (244, 245, 243, 184)
SUBTLE = (244, 245, 243, 128)
LOGO = ((79, 179, 156), (242, 184, 75), (232, 85, 58))
BAND_FILL = (
    (36, 173, 136),
    (132, 184, 68),
    (224, 167, 38),
    (240, 109, 43),
    (229, 72, 82),
)
BAND_ON = ((11, 31, 38), (11, 31, 38), (11, 31, 38), (255, 255, 255), (255, 255, 255))

# Locales whose script needs its own font; the others use IBM Plex Sans.
SCRIPT_FONT = {
    "ja": "jp",
    "ko": "kr",
    "ar": "ar",
    "hi": "hi",
    "zh": "sc",
    "zh-hant": "tc",
}

# Drawn at twice the size and scaled down: Pillow does not antialias shapes.
K = 2


def band_index(score: float) -> int:
    for i, edge in enumerate(EDGES[1:-1]):
        if score <= edge:
            return i
    return len(EDGES) - 2


def locale_for(lang: str | None) -> str:
    """The site locale for ?lang=, always one of COPY's own keys (never the input)."""
    wanted = (lang or "en").strip().lower()
    return next((code for code in COPY if code == wanted), "en")


def _plural(count: int, label: str, locale: str) -> str:
    """Labels may carry three CLDR forms, "one|few|many" (Polish, Russian, Ukrainian)."""
    forms = label.split("|")
    if len(forms) != 3:
        return label
    one, few, many = forms
    if locale == "pl":
        if count == 1:
            return one
    elif count % 10 == 1 and count % 100 != 11:
        return one
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return few
    return many


def _number(n: int, c: dict) -> str:
    text = f"{n:,}".replace(",", c["group"])
    return "".join(c["digits"][int(ch)] if ch.isdigit() else ch for ch in text)


@dataclass
class Preview:
    """What a report's preview shows. Never the analysed text."""

    report_id: str
    score: float
    words: int
    language: str
    flagged: int
    total: int
    single_model: bool
    # False for a fast report whose score is in the range where the fast model
    # is not relied on (app/fast_first.py): the report page gives the score
    # without a verdict there, and so does the preview.
    verdict: bool = True

    @property
    def band(self) -> int:
        return band_index(self.score)

    def facts(self, locale: str) -> list[str]:
        c = COPY[locale]
        out = [f"{_number(self.words, c)} {_plural(self.words, c['words'], locale)}"]
        name = c["languages"].get(self.language)
        if name:
            out.append(name[:1].upper() + name[1:])
        if not self.single_model:
            out.append(
                c["flagged"]
                .replace("{flagged}", str(self.flagged))
                .replace("{total}", str(self.total))
            )
        return out

    def report_url(self, locale: str) -> str:
        path = COPY[locale]["path"]
        return f"{SITE_URL}/{path + '/' if path else ''}report/?id={self.report_id}"

    def image_url(self, locale: str) -> str:
        return f"{API_URL}/api/report/{self.report_id}/og.png?lang={locale}"


@lru_cache(maxsize=64)
def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / f"{name}.ttf"), size)


def _ui_font(locale: str, weight: int, size: int) -> ImageFont.FreeTypeFont:
    return _font(f"{SCRIPT_FONT.get(locale, 'plex')}-{weight}", size * K)


def _fit(
    text: str,
    locale: str,
    weight: int,
    size: int,
    min_size: int,
    width: int,
    direction: str,
):
    while (
        size > min_size
        and _ui_font(locale, weight, size).getlength(text, direction=direction)
        > width * K
    ):
        size -= 1
    return _ui_font(locale, weight, size), size


def _logo(draw: ImageDraw.ImageDraw, x: float, y: float, size: float) -> float:
    """The dial logo on a light tile, then the "slop"+"total" wordmark. Returns its width."""
    k = size / 32 * K
    X, Y = x * K, y * K
    draw.rounded_rectangle((X, Y, X + 32 * k, Y + 32 * k), radius=8 * k, fill=TEXT)
    cx, cy, r, w = X + 16 * k, Y + 21.5 * k, 9 * k, 4 * k
    box = (cx - r - w / 2, cy - r - w / 2, cx + r + w / 2, cy + r + w / 2)
    for (start, end), colour in zip(
        ((180, 237), (243, 297), (303, 360)), LOGO, strict=True
    ):
        draw.arc(box, start, end, fill=colour, width=round(w))
    tip = (X + 20.68 * k, Y + 16.3 * k)
    draw.line((cx, cy, *tip), fill=BG, width=round(2.4 * k))
    draw.ellipse(
        (tip[0] - 1.2 * k, tip[1] - 1.2 * k, tip[0] + 1.2 * k, tip[1] + 1.2 * k),
        fill=BG,
    )
    draw.ellipse((cx - 2.6 * k, cy - 2.6 * k, cx + 2.6 * k, cy + 2.6 * k), fill=BG)

    font_size = round(size * 0.8)
    bold, light = (
        _font("bricolage-800", font_size * K),
        _font("bricolage-400", font_size * K),
    )
    tx, ty = X + size * 1.32 * K, Y + size / 2 * K
    draw.text((tx, ty), "slop", font=bold, fill=TEXT, anchor="lm")
    w1 = bold.getlength("slop")
    draw.text((tx + w1, ty), "total", font=light, fill=TEXT, anchor="lm")
    return size * 1.32 + (w1 + light.getlength("total")) / K


def _dial(
    layer: Image.Image, cx: float, cy: float, r: float, score: float, band: int
) -> None:
    draw = ImageDraw.Draw(layer)
    cx, cy, r = cx * K, cy * K, r * K
    stroke = round(r * 0.15)
    gap = math.degrees(0.022)
    box = (
        cx - r - stroke / 2,
        cy - r - stroke / 2,
        cx + r + stroke / 2,
        cy + r + stroke / 2,
    )

    def angle(v: float) -> float:
        return 180 + min(100.0, max(0.0, v)) / 100 * 180

    for i, colour in enumerate(BAND_FILL):
        a0 = angle(EDGES[i]) + (0 if i == 0 else gap / 2)
        a1 = angle(EDGES[i + 1]) - (0 if i == len(BAND_FILL) - 1 else gap / 2)
        draw.arc(box, a0, a1, fill=(*colour, 255 if i == band else 72), width=stroke)
    for edge in EDGES[1:-1]:
        a = math.radians(angle(edge))
        r0 = r - stroke / 2 - r * 0.05
        r1 = r0 - r * 0.05
        draw.line(
            (
                cx + math.cos(a) * r0,
                cy + math.sin(a) * r0,
                cx + math.cos(a) * r1,
                cy + math.sin(a) * r1,
            ),
            fill=SUBTLE,
            width=max(2 * K, round(r * 0.008)),
        )
    a = math.radians(angle(score))
    length = r - stroke / 2 - r * 0.04
    tip = (cx + math.cos(a) * length, cy + math.sin(a) * length)
    width = max(6 * K, round(r * 0.035))
    draw.line((cx, cy, *tip), fill=TEXT, width=width)
    draw.ellipse(
        (
            tip[0] - width / 2,
            tip[1] - width / 2,
            tip[0] + width / 2,
            tip[1] + width / 2,
        ),
        fill=TEXT,
    )
    p = r * 0.075
    draw.ellipse((cx - p, cy - p, cx + p, cy + p), fill=TEXT)
    p = r * 0.03
    draw.ellipse((cx - p, cy - p, cx + p, cy + p), fill=BG)


@lru_cache(maxsize=2)
def _background(dial_x: int) -> Image.Image:
    """The night colour with a soft glow behind the dial, at drawing size."""
    img = Image.new("RGB", (WIDTH * K, HEIGHT * K), BG)
    glow = Image.radial_gradient("L").resize((1400 * K, 1400 * K))
    mask = glow.point(lambda v: max(0, 255 - v * 2))
    img.paste(
        Image.new("RGB", glow.size, GLOW),
        (dial_x * K - 700 * K, 360 * K - 700 * K),
        mask,
    )
    return img


def render_card(preview: Preview, locale: str) -> bytes:
    """The 1200x630 PNG for one report in one site locale. Takes a few tens of ms."""
    c = COPY[locale]
    rtl = c["dir"] == "rtl"
    direction = "rtl" if rtl and features.check("raqm") else None
    W, H = WIDTH * K, HEIGHT * K

    # Night background with a soft glow behind the dial.
    dial_x = 870 if rtl else 330
    img = _background(dial_x).copy()
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    # Left (right in Arabic): the dial and the score under its pivot.
    r, cy = 210, 360
    _dial(layer, dial_x, cy, r, preview.score, preview.band if preview.verdict else -1)
    value = f"{preview.score:.1f}"
    num = _font("newsreader-400", 124 * K)
    out_of = _font(f"plex-{500}", 32 * K)
    vw, ow = num.getlength(value), out_of.getlength(" / 100")
    baseline = (cy + r * 0.11 + 124 * 0.78 + 14) * K
    sx = dial_x * K - (vw + ow) / 2
    draw.text((sx, baseline), value, font=num, fill=TEXT, anchor="ls")
    draw.text((sx + vw, baseline), " / 100", font=out_of, fill=SUBTLE, anchor="ls")

    # Right (left in Arabic): logo, verdict chip, facts, address.
    col_w = 470
    col_x0 = 80 if rtl else 650
    col_x1 = col_x0 + col_w
    anchor_x = col_x1 if rtl else col_x0
    align = "r" if rtl else "l"

    logo_w = 216
    _logo(draw, (col_x1 - logo_w) if rtl else col_x0, 70, 46)

    chip_y = 190
    if preview.verdict:
        verdict = c["verdicts"][preview.band]
        font, size = _fit(verdict, locale, 600, 38, 24, col_w - 56, direction)
        chip_h = round(size * 1.9)
        chip_w = font.getlength(verdict, direction=direction) / K + chip_h * 0.9
        x0 = col_x1 - chip_w if rtl else col_x0
        draw.rounded_rectangle(
            (x0 * K, chip_y * K, (x0 + chip_w) * K, (chip_y + chip_h) * K),
            radius=chip_h * K / 2,
            fill=BAND_FILL[preview.band],
        )
        draw.text(
            ((x0 + chip_w / 2) * K, (chip_y + chip_h / 2) * K),
            verdict,
            font=font,
            fill=BAND_ON[preview.band],
            anchor="mm",
            direction=direction,
        )
        y = chip_y + chip_h + 62
    else:
        # No verdict to give: the facts take the chip's place.
        y = chip_y + 96
    for fact in preview.facts(locale):
        font, size = _fit(fact, locale, 500, 32, 22, col_w, direction)
        draw.text(
            (anchor_x * K, y * K),
            fact,
            font=font,
            fill=MUTED,
            anchor=f"{align}s",
            direction=direction,
        )
        y += 50

    draw.rectangle((col_x0 * K, 488 * K, col_x1 * K, 490 * K), fill=(255, 255, 255, 28))
    draw.text(
        (anchor_x * K, 538 * K),
        "sloptotal.com",
        font=_font("plex-600", 34 * K),
        fill=TEXT,
        anchor=f"{align}s",
    )
    font, _ = _fit(c["tagline"], locale, 500, 24, 18, col_w, direction)
    draw.text(
        (anchor_x * K, 574 * K),
        c["tagline"],
        font=font,
        fill=SUBTLE,
        anchor=f"{align}s",
        direction=direction,
    )

    img.paste(layer, (0, 0), layer)
    img = img.reduce(K)
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=3)
    return buf.getvalue()


def _headline(preview: Preview, locale: str, sep: str) -> str:
    score = f"{preview.score:.1f}/100"
    if not preview.verdict:
        return score
    return f"{score}{sep}{COPY[locale]['verdicts'][preview.band]}"


def title_for(preview: Preview, locale: str) -> str:
    return f"{_headline(preview, locale, ' – ')} | {COPY[locale]['siteName']}"


def description_for(preview: Preview, locale: str) -> str:
    c = COPY[locale]
    sep = "" if locale in ("ja", "zh", "zh-hant") else " "
    end = "。" if sep == "" else "."
    return (
        sep.join(f"{fact}{end}" for fact in preview.facts(locale))
        + sep
        + f"{c['tagline']}{end}"
    )


def preview_html(preview: Preview, locale: str) -> str:
    """A tiny page of Open Graph and Twitter tags for link-preview crawlers."""
    c = COPY[locale]
    e = html.escape
    title, desc = e(title_for(preview, locale)), e(description_for(preview, locale))
    url, image = e(preview.report_url(locale)), e(preview.image_url(locale))
    alt = e(_headline(preview, locale, ": "))
    hreflang = e(
        "zh-Hant" if locale == "zh-hant" else ("pt-BR" if locale == "pt-br" else locale)
    )
    return f"""<!DOCTYPE html>
<html lang="{hreflang}" dir="{c["dir"]}">
<head>
<meta charset="utf-8">
<title>{title}</title>
<meta name="description" content="{desc}">
<meta name="robots" content="noindex, nofollow">
<link rel="canonical" href="{url}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="{e(c["siteName"])}">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta property="og:url" content="{url}">
<meta property="og:image" content="{image}">
<meta property="og:image:secure_url" content="{image}">
<meta property="og:image:type" content="image/png">
<meta property="og:image:width" content="{WIDTH}">
<meta property="og:image:height" content="{HEIGHT}">
<meta property="og:image:alt" content="{alt}">
<meta property="og:locale" content="{e(c["ogLocale"])}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{title}">
<meta name="twitter:description" content="{desc}">
<meta name="twitter:image" content="{image}">
<meta name="twitter:image:alt" content="{alt}">
</head>
<body>
<h1>{title}</h1>
<p>{desc}</p>
<p><a href="{url}">{url}</a></p>
</body>
</html>
"""
