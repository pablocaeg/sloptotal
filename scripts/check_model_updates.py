#!/usr/bin/env python3
"""Report HuggingFace models whose upstream has moved past the pinned revision.

Why this exists
---------------
Every engine loads its model at the exact commit pinned in
`app.config.MODEL_REVISIONS`, the one the calibration in app/calibration.json
was fitted on, so an upstream re-train can no longer change scores silently.
The flip side is that an upstream fix is never picked up on its own. This
script makes both visible: for each pinned model it says whether upstream
`main` still matches the pin and whether the pinned snapshot is in the local
cache. It does not mutate anything.

To move a pin, change the SHA in app/config.py and re-run the SlopBench corpora
(tests/eval/slopbench/README.md) before merging.

Usage
-----
    python scripts/check_model_updates.py               # human-readable
    python scripts/check_model_updates.py --json        # machine-readable
    python scripts/check_model_updates.py --quiet       # only print drift

Exit status is 1 when drift is found, so cron/CI can alert on it.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import MODEL_REVISIONS  # noqa: E402

# Every model any engine loads, with the commit it is pinned to. The three bare
# ids are legacy aliases that HF redirects to a canonical org.
MODELS = list(MODEL_REVISIONS)

HF_API = "https://huggingface.co/api/models/{}"


def cache_root() -> Path:
    """Resolve the HF hub cache, honouring HF_HOME as the app sets it."""
    hf_home = os.getenv("HF_HOME")
    if hf_home:
        return Path(hf_home) / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def local_revisions(model: str, root: Path) -> list[str]:
    """Snapshot dirs present locally for a model, newest mtime first."""
    d = root / f"models--{model.replace('/', '--')}" / "snapshots"
    if not d.is_dir():
        return []
    snaps = [p for p in d.iterdir() if p.is_dir()]
    snaps.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [p.name for p in snaps]


def remote_revision(model: str, timeout: float = 30.0) -> tuple[str | None, str | None]:
    """Return (sha, lastModified) for the model's main branch, or (None, err)."""
    req = urllib.request.Request(
        HF_API.format(model),
        headers={"User-Agent": "sloptotal-model-check/1.0"},
    )
    token = os.getenv("HF_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.load(r)
        return d.get("sha"), d.get("lastModified")
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except Exception as e:  # network, DNS, JSON
        return None, str(e)[:80]


def issue_markdown(drift: list[dict]) -> str:
    """The body of the «model-update» issue: one row per model whose upstream
    main has moved past its pin."""
    lines = [
        "These models have a newer commit on Hugging Face than the revision "
        "pinned in `app/config.py` (`MODEL_REVISIONS`). SlopTotal keeps loading "
        "the pinned commit until the pin is bumped.",
        "",
        "| Model | Pinned | Upstream main | Upstream updated | Changes |",
        "|---|---|---|---|---|",
    ]
    for r in drift:
        model, old, new = r["model"], r["pinned_sha"], r["remote_sha"]
        lines.append(
            f"| [`{model}`](https://huggingface.co/{model}) | `{old[:12]}` | `{new[:12]}` "
            f"| {str(r['remote_modified'] or '')[:10]} "
            f"| [commits](https://huggingface.co/{model}/commits/main) |"
        )
    lines += [
        "",
        "To adopt a new revision, follow «Updating a model» in "
        "[docs/CALIBRATION.md](../blob/master/docs/CALIBRATION.md): change the pin, "
        "re-run the SlopBench corpora, refit if the scores moved, and open a PR "
        "with the before/after numbers.",
        "",
        "Opened by `.github/workflows/model-updates.yml` "
        "(`scripts/check_model_updates.py`).",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="emit JSON")
    ap.add_argument("--quiet", action="store_true", help="only report drift")
    ap.add_argument(
        "--issue-body",
        metavar="FILE",
        help="write a Markdown issue body listing the models with a newer upstream "
        "commit to FILE (nothing is written when every pin is current)",
    )
    args = ap.parse_args()

    root = cache_root()
    rows = []
    for model in MODELS:
        pinned = MODEL_REVISIONS[model]
        local = local_revisions(model, root)
        sha, meta = remote_revision(model)

        if sha is None:
            state = "unreachable"
        elif sha != pinned:
            state = "UPSTREAM-NEWER"
        elif pinned not in local:
            state = "not-cached"
        else:
            state = "current"

        rows.append(
            {
                "model": model,
                "state": state,
                "pinned": pinned[:12],
                "pinned_sha": pinned,
                "remote_sha": sha,
                "cached": pinned in local,
                "remote": sha[:12] if sha else None,
                "remote_modified": meta if sha else None,
                "error": None if sha else meta,
            }
        )

    drift = [r for r in rows if r["state"] == "UPSTREAM-NEWER"]
    if args.issue_body and drift:
        Path(args.issue_body).write_text(issue_markdown(drift), encoding="utf-8")

    if args.json:
        print(
            json.dumps(
                {"cache": str(root), "rows": rows, "drift": len(drift)}, indent=2
            )
        )
    else:
        if not args.quiet:
            print(f"HF cache: {root}\n")
            print(f"{'model':50} {'state':15} {'pinned':14} {'upstream':14} modified")
            print("-" * 108)
            for r in rows:
                print(
                    f"{r['model'][:50]:50} {r['state']:15} "
                    f"{r['pinned']:14} {str(r['remote'] or '-'):14} "
                    f"{str(r['remote_modified'] or r['error'] or '')[:10]}"
                )
        if drift:
            print(f"\n{len(drift)} model(s) need attention:")
            for r in drift:
                print(f"  {r['state']:11} {r['model']}")
            print(
                "\nThe app keeps loading the pinned revision. To adopt the new one,\n"
                "change its SHA in app/config.py MODEL_REVISIONS and re-run the\n"
                "SlopBench corpora before merging."
            )
        elif args.quiet:
            # Always emit one line in quiet mode. If "no drift" printed nothing,
            # a silent log would be indistinguishable from the cron job not
            # having run at all, which is the failure we most want to notice.
            unreachable = sum(1 for r in rows if r["state"] == "unreachable")
            note = f", {unreachable} unreachable" if unreachable else ""
            print(
                f"OK: {len(rows) - unreachable}/{len(rows)} pins match upstream{note}"
            )
        else:
            print("\nEvery pin matches its upstream main branch.")

    return 1 if drift else 0


if __name__ == "__main__":
    sys.exit(main())
