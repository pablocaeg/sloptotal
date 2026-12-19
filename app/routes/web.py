import json
import logging

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.responses import StreamingResponse

from app.analyzer import (
    FAST_ONNX_TAG,
    get_engine_list,
    get_engine_list_rich,
    get_report,
    lane_for,
    run_fast_onnx_report,
    start_analysis,
    stream_results,
    wait_until_done,
)
from app.config import (
    FAST_ONNX_ENABLED,
    SCORE_CLEAN,
    SCORE_LIKELY_AI,
    SCORE_LOW_RISK,
    SCORE_SUSPICIOUS,
)
from app.engines.classifier_sloptotal_fast import (
    FAST_MAX_TOKENS,
    is_fast_onnx_available,
)
from app.schemas import WebAnalyzeRequest
from app.scraper import extract_text_from_url

log = logging.getLogger("sloptotal.routes.web")

router = APIRouter()

BANDS = [SCORE_CLEAN, SCORE_LOW_RISK, SCORE_SUSPICIOUS, SCORE_LIKELY_AI]

# The five verdicts in band order, with the reading shown on the home page.
BAND_INFO = [
    {
        "key": "clean",
        "label": "Clean, likely human-written",
        "desc": "Few AI signals across the engines. The text reads like human writing.",
    },
    {
        "key": "low",
        "label": "Low risk",
        "desc": "Some engines see minor signals. Formal or heavily polished human writing often lands here.",
    },
    {
        "key": "suspicious",
        "label": "Suspicious",
        "desc": "The engines disagree. It could be AI-assisted, edited AI output or formal human writing. A reason to look closer, not a conclusion.",
    },
    {
        "key": "likely",
        "label": "Likely AI-generated",
        "desc": "Strong signals from several engine families. Substantial AI generation with limited editing is likely.",
    },
    {
        "key": "slop",
        "label": "Slop detected",
        "desc": "Broad agreement across the engines: clear statistical and linguistic markers of unedited AI output.",
    },
]

SHORT_TEXT_WORDS = 80


def _index(request: Request, error: str = ""):
    engines = get_engine_list_rich()
    return request.app.state.templates.TemplateResponse(
        request,
        "index.html",
        {
            "engines": engines,
            "engine_count": len(engines),
            "bands": BANDS,
            "band_info": BAND_INFO,
            "error": error,
        },
    )


def _report_notes(report) -> list[str]:
    """Caveats shown above the breakdown: how far to trust this score."""
    notes = []
    if report.language_support == "unsupported":
        notes.append(
            "Detection does not work reliably in this text's language yet, so do not rely on this score."
        )
    elif report.language_support == "experimental":
        notes.append(
            "Detection in this language is experimental: it has been measured on far fewer texts than English, so read the score as a rough signal."
        )
    if report.word_count < SHORT_TEXT_WORDS:
        notes.append(
            "Under 80 words, this score is a weak signal: a short text swings on a few word choices."
        )
    if report.input_chars and report.input_chars > len(report.text_excerpt) + 1:
        notes.append(
            "Your text was longer than the analysis limit, so the analysis covers the part shown here."
        )
    fast_entry = next(
        (
            r
            for r in (report.engine_results or [])
            if r.engine_name == "SlopTotal Multilingual Fast"
        ),
        None,
    )
    if fast_entry is not None or getattr(report, "calibration", None) == FAST_ONNX_TAG:
        notes.append(
            "Fast mode: the headline score comes solely from the fast multilingual model (0.985 EN / 0.944 14-language AUC); the 6 linguistic checks below are informational only and do not count toward the score."
        )
        details_lower = (fast_entry.details or "").lower() if fast_entry else ""
        if "trimmed" in details_lower:
            notes.append(
                f"Fast mode read only the first ~{FAST_MAX_TOKENS} tokens (about 380 words); run all 23 engines to cover the whole text."
            )
    return notes


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return _index(request)


@router.post("/analyze")
async def analyze_form(
    request: Request, url: str = Form(default=""), text: str = Form(default="")
):
    """Handle form submission (no JavaScript): start analysis and redirect to the live report."""
    try:
        if url and url.strip():
            content = await extract_text_from_url(url.strip())
            report_id, is_cached = await start_analysis(
                content, source_type="url", source=url.strip()
            )
        elif text and text.strip():
            content = text.strip()
            if len(content) < 50:
                return _index(request, "Please provide at least 50 characters of text.")
            report_id, is_cached = await start_analysis(
                content, source_type="text", source=content[:100]
            )
        else:
            return _index(
                request, "Please provide a URL or paste some text to analyze."
            )
    except ValueError as e:
        return _index(request, str(e))
    except Exception as e:
        log.error(f"Analysis failed: {e}", exc_info=True)
        return _index(request, f"Analysis failed: {e}")

    return RedirectResponse(url=f"/report/{report_id}", status_code=303)


@router.post(
    "/api/web/analyze",
    tags=["Web UI"],
    summary="Analyze text from web UI form",
)
async def api_web_analyze(request: Request, req: WebAnalyzeRequest):
    """Queue-aware endpoint for the web form.

    Returns JSON:
      200 {"status": "started", "report_id": "..."}  — immediate
      202 {"status": "queued", "ticket_id": ..., "position": ..., "estimated_wait_ms": ...}
      429 {"status": "rejected", ...}                 — queue full
      400 {"error": "..."}                            — validation error
    """
    queue_manager = request.app.state.queue_manager
    try:
        if req.url and req.url.strip():
            content = await extract_text_from_url(req.url.strip())
            source_type, source = "url", req.url.strip()
        elif req.text and req.text.strip():
            content = req.text.strip()
            if len(content) < 50:
                return JSONResponse(
                    {"error": "Please provide at least 50 characters of text."},
                    status_code=400,
                )
            source_type, source = "text", content[:100]
        else:
            return JSONResponse(
                {"error": "Please provide a URL or paste some text to analyze."},
                status_code=400,
            )

        async def _execute_standard(payload):
            rid, cached = await start_analysis(
                payload["text"],
                source_type=payload["source_type"],
                source=payload["source"],
                _queue_managed=True,
                lane=payload["lane"],
                fast=payload["fast"],
            )
            if cached:
                return {"report_id": rid}
            return {"report_id": rid, "_hold": wait_until_done(rid)}

        async def _submit_standard(
            text_val: str, stype: str, src: str, fast_flag: bool
        ):
            from app.cache import compute_text_hash

            # Fast and full requests for the same text must not share a ticket.
            text_hash = compute_text_hash(text_val) + (":fast" if fast_flag else "")
            std_lane = lane_for(text_val)
            return await queue_manager.submit(
                std_lane,
                {
                    "text": text_val,
                    "source_type": stype,
                    "source": src,
                    "lane": std_lane,
                    "fast": fast_flag,
                },
                text_hash,
                _execute_standard,
            )

        # Opt-in fast ONNX path: any text length (the 140M ONNX engine caps at
        # FAST_MAX_TOKENS=512 tokens, so CPU time stays ~0.4s constant even on
        # long essays). Bursts wait in their own bounded "fast" lane (202 +
        # ticket, 429 when full), never in full/short; only a real model failure
        # falls back there. When a queued caller jumps from full/short to fast,
        # cancel their old ticket once fast accepts the job.
        if req.fast and FAST_ONNX_ENABLED and is_fast_onnx_available():
            if not queue_manager:
                fast_out = await run_fast_onnx_report(
                    content, source_type=source_type, source=source
                )
                if fast_out is not None:
                    return {"status": "started", "report_id": fast_out[0]}
            else:
                from app.cache import compute_text_hash

                base_hash = compute_text_hash(content)
                fast_hash = base_hash + ":fast_onnx"
                did_cancel_in_exec = False

                async def _execute_fast(payload):
                    nonlocal did_cancel_in_exec
                    out = await run_fast_onnx_report(
                        payload["text"],
                        source_type=payload["source_type"],
                        source=payload["source"],
                    )
                    if out is not None:
                        if payload.get("cancel_ticket_id") and payload.get(
                            "cancel_token"
                        ):
                            did_cancel_in_exec = True
                            queue_manager.cancel(
                                payload["cancel_ticket_id"],
                                expected_text_hash=payload["expected_text_hash"],
                                cancel_token=payload["cancel_token"],
                                endpoints=("full", "short"),
                            )
                        return {"report_id": out[0]}
                    # Fast model failed: never run full/short inside the fast lane.
                    # If the caller still holds a matching full/short ticket, keep
                    # their original place instead of pushing them to the back.
                    old_tid = payload.get("cancel_ticket_id")
                    if old_tid and queue_manager.is_waiting_for(
                        old_tid,
                        endpoints=("full", "short"),
                        expected_text_hash=payload.get("expected_text_hash"),
                    ):
                        return {"redirect_ticket_id": old_tid}
                    fb = await _submit_standard(
                        payload["text"],
                        payload["source_type"],
                        payload["source"],
                        True,
                    )
                    if fb["status"] == "completed" and fb["result"].get("report_id"):
                        return {"report_id": fb["result"]["report_id"]}
                    if fb["status"] == "queued":
                        return {"redirect_ticket_id": fb["ticket_id"]}
                    return {
                        "error": fb.get("error", "Analysis failed"),
                        "retry_after": fb.get("retry_after", 5),
                    }

                fast_resp = await queue_manager.submit(
                    "fast",
                    {
                        "text": content,
                        "source_type": source_type,
                        "source": source,
                        "cancel_ticket_id": req.cancel_ticket_id,
                        "cancel_token": req.cancel_token,
                        "expected_text_hash": base_hash,
                    },
                    fast_hash,
                    _execute_fast,
                )
                if fast_resp["status"] == "completed":
                    fres = fast_resp["result"]
                    if fres.get("report_id"):
                        # Only cancel here if _execute_fast did not run (e.g.
                        # dedup hit on an already-completed fast result). Even if
                        # called again, single-use cancel_token guarantees a
                        # caller can never consume another subscriber's token.
                        if (
                            req.cancel_ticket_id
                            and req.cancel_token
                            and not did_cancel_in_exec
                        ):
                            queue_manager.cancel(
                                req.cancel_ticket_id,
                                expected_text_hash=base_hash,
                                cancel_token=req.cancel_token,
                                endpoints=("full", "short"),
                            )
                        return {
                            "status": "started",
                            "report_id": fres["report_id"],
                        }
                    if fres.get("redirect_ticket_id"):
                        redir = queue_manager.get_ticket_status(
                            fres["redirect_ticket_id"]
                        )
                        if (
                            redir
                            and redir["status"] == "completed"
                            and redir["result"].get("report_id")
                        ):
                            return {
                                "status": "started",
                                "report_id": redir["result"]["report_id"],
                            }
                        payload_202 = {
                            "ticket_id": fres["redirect_ticket_id"],
                            **(redir or {"status": "queued"}),
                        }
                        return JSONResponse(payload_202, status_code=202)
                    if fres.get("error"):
                        return JSONResponse(
                            {
                                "error": fres["error"],
                                "retry_after": fres.get("retry_after", 5),
                            },
                            status_code=429,
                        )
                elif fast_resp["status"] == "queued":
                    return JSONResponse(fast_resp, status_code=202)
                elif fast_resp["status"] == "rejected":
                    return JSONResponse(
                        {
                            "error": fast_resp["error"],
                            "retry_after": fast_resp.get("retry_after", 5),
                        },
                        status_code=429,
                    )

        if not queue_manager:
            report_id, is_cached = await start_analysis(
                content, source_type=source_type, source=source, fast=req.fast
            )
            return {"status": "started", "report_id": report_id}

        resp = await _submit_standard(content, source_type, source, req.fast)

        if resp["status"] == "completed":
            return {"status": "started", "report_id": resp["result"]["report_id"]}
        elif resp["status"] == "queued":
            return JSONResponse(resp, status_code=202)
        elif resp["status"] == "rejected":
            return JSONResponse(
                {"error": resp["error"], "retry_after": resp.get("retry_after", 5)},
                status_code=429,
            )
        elif resp["status"] == "error":
            err = resp.get("error", "")
            if "busy" in err.lower():
                return JSONResponse({"error": err, "retry_after": 2}, status_code=429)
            return JSONResponse({"error": err or "Analysis failed"}, status_code=500)
        else:
            return JSONResponse(
                {"error": resp.get("error", "Unknown error")}, status_code=500
            )
    except ValueError as e:
        if "busy" in str(e).lower():
            return JSONResponse({"error": str(e), "retry_after": 2}, status_code=429)
        return JSONResponse({"error": str(e)}, status_code=400)
    except httpx.HTTPError as e:
        log.info(f"Web analyze could not fetch {req.url}: {e!r}")
        return JSONResponse({"error": "Could not fetch that URL."}, status_code=502)
    except Exception as e:
        log.error(f"Web analyze failed: {e}", exc_info=True)
        return JSONResponse(
            {"error": "Analysis failed. Please try again."}, status_code=500
        )


@router.get("/report/{report_id}", response_class=HTMLResponse)
async def report_page(request: Request, report_id: str):
    templates = request.app.state.templates
    if not report_id or len(report_id) > 12 or not report_id.isalnum():
        return templates.TemplateResponse(
            request,
            "not_found.html",
            {
                "title": "Invalid report link",
                "message": "This report link is not valid. Check the address or start a new scan.",
            },
            status_code=400,
        )

    report = await get_report(report_id)
    if not report:
        return templates.TemplateResponse(
            request,
            "not_found.html",
            {
                "title": "Report not found",
                "message": "This report does not exist or has expired. If this server deletes old reports, the retention window may have passed.",
            },
            status_code=404,
        )
    engines = get_engine_list_rich()
    return templates.TemplateResponse(
        request,
        "report.html",
        {
            "report": report,
            "engines": engines,
            "engine_count": len(engines),
            "bands": BANDS,
            "band_info": BAND_INFO,
            "notes": _report_notes(report),
        },
    )


@router.get(
    "/api/stream/{report_id}",
    tags=["Web UI"],
    summary="Stream analysis progress via SSE",
)
async def sse_stream(report_id: str):
    """Server-Sent Events endpoint — streams engine results as they complete."""
    if not report_id or len(report_id) > 12 or not report_id.isalnum():
        raise HTTPException(status_code=400, detail="Invalid report ID")

    report = await get_report(report_id)
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    async def event_generator():
        has_stream = False
        try:
            async for (
                key,
                result,
                updated_report,
                score_final,
                score_range,
            ) in stream_results(report_id):
                has_stream = True
                if result is None:
                    # A named event: clients that only listen to plain
                    # messages ignore it.
                    yield f"event: running\ndata: {json.dumps({'key': key})}\n\n"
                    continue
                data = json.dumps(
                    {
                        "key": key,
                        "engine_name": result.engine_name,
                        "score": result.score,
                        "verdict": result.verdict.value,
                        "details": result.details,
                        "description": result.description,
                        "overall_score": updated_report.overall_score,
                        "overall_verdict": updated_report.overall_verdict,
                        "engines_flagged": updated_report.engines_flagged,
                        "engines_total": updated_report.engines_total,
                        "engines_done": len(updated_report.engine_results),
                        "score_final": score_final,
                        # where the score can still land: [low, high]
                        "score_range": list(score_range) if score_range else None,
                    }
                )
                yield f"data: {data}\n\n"
        except Exception as e:
            log.error(f"Error in SSE stream: {e}")

        # If no stream was available (analysis already finished), replay stored results
        if not has_stream and report.engine_results:
            for result in report.engine_results:
                eng_key = ""
                for ek, ename, _ in get_engine_list():
                    if ename == result.engine_name:
                        eng_key = ek
                        break
                data = json.dumps(
                    {
                        "key": eng_key,
                        "engine_name": result.engine_name,
                        "score": result.score,
                        "verdict": result.verdict.value,
                        "details": result.details,
                        "description": result.description,
                        "overall_score": report.overall_score,
                        "overall_verdict": report.overall_verdict,
                        "engines_flagged": report.engines_flagged,
                        "engines_total": report.engines_total,
                        "engines_done": len(report.engine_results),
                        "score_final": True,
                    }
                )
                yield f"data: {data}\n\n"

        yield f"data: {json.dumps({'done': True})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
