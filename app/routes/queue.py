import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("sloptotal.routes.queue")

router = APIRouter(
    prefix="/api/queue",
)


@router.get(
    "/status",
    tags=["Queue"],
    summary="Queue capacity status",
)
async def api_queue_status(request: Request):
    """Returns capacity info for all endpoint queues."""
    queue_manager = request.app.state.queue_manager
    if not queue_manager:
        return {"error": "Queue not initialized"}
    return queue_manager.queue_status()


@router.get("/ticket/{ticket_id}", tags=["Queue"], summary="Poll queued request result")
async def api_queue_ticket(request: Request, ticket_id: str):
    """Poll for a queued request's result.

    Returns 200 with result if done, 202 with position if queued, 404 if expired.
    """
    queue_manager = request.app.state.queue_manager
    if not queue_manager:
        raise HTTPException(status_code=404, detail="Queue not initialized")

    status = queue_manager.get_ticket_status(ticket_id)
    # Follow a fallback redirect from the quick lane into full/short without holding quick slots.
    for _ in range(2):
        if (
            status
            and status["status"] == "completed"
            and isinstance(status.get("result"), dict)
            and status["result"].get("redirect_ticket_id")
        ):
            status = queue_manager.get_ticket_status(
                status["result"]["redirect_ticket_id"]
            )
            continue
        break
    if status is None:
        raise HTTPException(status_code=404, detail="Ticket not found or expired")

    if status["status"] == "completed":
        res = status["result"]
        if isinstance(res, dict) and res.get("error") and not res.get("report_id"):
            code = 429 if "retry_after" in res else 503
            return JSONResponse(res, status_code=code)
        return res
    else:
        return JSONResponse(status, status_code=202)
