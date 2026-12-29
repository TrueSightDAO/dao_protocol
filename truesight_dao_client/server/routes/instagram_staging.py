"""KAN-361: serve a staged local video to Meta while a Reel is being published.

``truesight-dao-instagram publish-reel --video-file`` copies the file into the staging dir
under a random 128-bit token and gives Meta this URL as ``video_url``. Unknown, malformed
or expired names are a plain 404; the file is deleted as soon as the post is published.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from ..services import instagram

router = APIRouter()


@router.get("/instagram/staged/{name}")
def staged(name: str):
    path = instagram.staged_video(name)
    if path is None:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(str(path), media_type="video/mp4")
