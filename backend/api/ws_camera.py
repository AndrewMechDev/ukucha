"""WebSocket ingest for live browser webcam frames (/ws/camera).

Allows any browser client (local or deployed) to stream JPEG frames from
`getUserMedia` into the shared DetectionWorker pipeline, which then broadcasts
enriched detections and annotated video over /ws/stream.
"""
from __future__ import annotations

import itertools
import logging
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

logger = logging.getLogger(__name__)

router = APIRouter()

_JPEG_SOI = b"\xff\xd8"
_MAX_FRAME_BYTES = 2_000_000


@router.websocket("/ws/camera")
async def ws_camera(websocket: WebSocket) -> None:
    await websocket.accept()
    clients: set = websocket.app.state.browser_cam_clients
    clients.add(websocket)

    if not hasattr(websocket.app.state, "browser_frame_seq"):
        websocket.app.state.browser_frame_seq = itertools.count(100_000)
    seq = websocket.app.state.browser_frame_seq

    logger.info("Browser camera connected to /ws/camera (%d active)", len(clients))
    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            data = message.get("bytes")
            if not data or len(data) > _MAX_FRAME_BYTES or not data.startswith(_JPEG_SOI):
                continue
            worker = getattr(websocket.app.state, "detection_worker", None)
            if worker is None:
                continue
            worker.submit_frame(next(seq), data, int(time.time() * 1000))
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(websocket)
        logger.info("Browser camera disconnected from /ws/camera (%d active)", len(clients))
