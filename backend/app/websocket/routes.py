"""WebSocket routes for real-time streaming."""

import json
import logging
from typing import Optional
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query, status

from app.websocket import ws_manager
from app.auth.stream_tickets import redeem_ticket

logger = logging.getLogger("tradingagents.ws")

# Mounted under /ws in main.py, so the endpoint is /ws/{job_id}.
router = APIRouter(tags=["websocket"])


@router.websocket("/{job_id}")
async def websocket_endpoint(
    websocket: WebSocket,
    job_id: str,
    ticket: Optional[str] = Query(default=None),
):
    """WebSocket endpoint for streaming analysis updates.

    Supports:
    - Reconnect: clients can reconnect and receive the latest state
    - Heartbeat: server sends periodic heartbeat messages
    - Progress: streaming progress updates per agent
    - Errors: error messages when agents fail
    - Completion: final completion message when analysis finishes
    """
    # Same one-time ticket as the SSE stream (POST /api/analysis/{job_id}/stream-ticket),
    # which is only issued to the analysis owner.
    if redeem_ticket(ticket, job_id) is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await ws_manager.connect(job_id, websocket)
    try:
        while True:
            # Wait for any message from the client (heartbeat/ping)
            try:
                data = await websocket.receive_text()
                msg = json.loads(data)

                if msg.get("type") == "ping":
                    await ws_manager.send_to_job(job_id, {"type": "pong"})

            except WebSocketDisconnect:
                break

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.exception("WebSocket error for job %s", job_id)
        await ws_manager.send_to_job(
            job_id,
            {"agent": "system", "type": "error", "error": "The connection hit an error."},
        )
    finally:
        await ws_manager.disconnect(job_id, websocket)