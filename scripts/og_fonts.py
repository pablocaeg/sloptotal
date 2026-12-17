"""Builds the fonts in app/og/fonts/ for report link previews (app/og).

The preview card uses the site's typefaces: IBM Plex Sans (and its Japanese,
Korean, Arabic and Devanagari cuts), Noto Sans SC/TC for Chinese, Newsreader for
the score and Bricolage Grotesque for the wordmark. All are under the SIL Open
Font License (app/og/fonts/OFL.txt). Each font is cut down to the characters
app/og/copy.json and the card actually use, so the whole set stays small.

Needs fonttools (not a runtime dependency). Source fonts come from
https://github.com/google/fonts (ofl/ibmplexsans, ibmplexsansjp, ibmplexsanskr,
ibmplexsansarabic, ibmplexsansdevanagari, notosanssc, notosanstc, newsreader,
bricolagegrotesque):

    python scripts/og_fonts.py <folder with the source .ttf files>
"""

import json
import string
import sys
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "app" / "og" / "fonts"

# Characters every font gets: ASCII, the punctuation the card draws, and the
# typographic quotes and dashes locales use.
BASE = string.printable.strip() + " –—’‘“”«»…·•   "

# Which source font draws each locale; the rest use IBM Plex Sans.
SCRIPT_FONTS = {
    "ja": ("IBMPlexSansJP-{w}.ttf", "jp"),
    "ko": ("IBMPlexSansKR-{w}.ttf", "kr"),
    "ar": ("IBMPlexSansArabic-{w}.ttf", "ar"),
    "hi": ("IBMPlexSansDevanagari-{w}.ttf", "hi"),
    "zh": ("NotoSansSC[wght].ttf", "sc"),
    "zh-hant": ("NotoSansTC[wght].ttf", "tc"),
}
WEIGHTS = {"Medium": 500, "SemiBold": 600}


def locale_text(entry: dict) -> str:
    parts = [
        entry["siteName"],
        entry["words"],
        entry["flagged"],
        entry["tagline"],
        entry["reportTitle"],
        entry["group"],
        entry["digits"],
        *entry["verdicts"],
        *entry["languages"].values(),
    ]
    return "".join(parts)


def build(src: Path, name: str, chars: str, axes: dict | None = None) -> None:
    font = TTFont(src)
    if "fvar" in font:
        font = instancer.instantiateVariableFont(font, axes or {}, inplace=False)
    options = subset.Options()
    options.layout_features = ["*"]  # Arabic joining, Devanagari conjuncts, kerning
    options.name_IDs = ["*"]
    options.name_languages = ["*"]
    options.notdef_outline = True
    options.hinting = False
    sub = subset.Subsetter(options)
    sub.populate(text="".join(sorted(set(chars))))
    sub.subset(font)
    # A cut-down font is a Modified Version under the OFL, which may not carry
    # a Reserved Font Name ("Plex", "Source"): rename it, keep the copyright
    # (name 0) and the licence (13, 14).
    family = f"SlopTotal Card {Path(name).stem}"
    for record in list(font["name"].names):
        if record.nameID not in (0, 13, 14):
            font["name"].removeNames(nameID=record.nameID)
    for name_id, value in (
        (1, family),
        (2, "Regular"),
        (4, family),
        (6, family.replace(" ", "-")),
    ):
        font["name"].setName(value, name_id, 3, 1, 0x409)
    font.save(OUT / name)
    print(f"{name}: {(OUT / name).stat().st_size // 1024} KB")


def main() -> None:
    src = Path(sys.argv[1])
    copy = json.loads((ROOT / "app" / "og" / "copy.json").read_text(encoding="utf-8"))
    OUT.mkdir(parents=True, exist_ok=True)

    latin = BASE + "".join(
        locale_text(e) for code, e in copy.items() if code not in SCRIPT_FONTS
    )
    for label, weight in WEIGHTS.items():
        build(
            src / "IBMPlexSans[wdth,wght].ttf",
            f"plex-{weight}.ttf",
            latin,
            {"wght": weight, "wdth": 100},
        )
        for code, (pattern, short) in SCRIPT_FONTS.items():
            file = pattern.format(w=label)
            build(
                src / file,
                f"{short}-{weight}.ttf",
                BASE + locale_text(copy[code]),
                {"wght": weight},
            )
    build(
        src / "Newsreader[opsz,wght].ttf",
        "newsreader-400.ttf",
        "0123456789.",
        {"wght": 400, "opsz": 72},
    )
    for weight in (400, 800):
        build(
            src / "BricolageGrotesque[opsz,wdth,wght].ttf",
            f"bricolage-{weight}.ttf",
            "sloptal",
            {"wght": weight, "opsz": 96, "wdth": 100},
        )


if __name__ == "__main__":
    main()
