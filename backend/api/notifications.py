"""Shared notification center (see notifications.py): the bell in A/R's top bar."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

import notifications
from api.auth import get_current_user

router = APIRouter()


class SeenRequest(BaseModel):
    up_to_id: int


@router.get("")
def list_my_notifications(
    limit: int = Query(30, ge=1, le=notifications.MAX_LIST),
    before_id: Optional[int] = Query(None, ge=1),
    current_user=Depends(get_current_user),
):
    try:
        return notifications.list_notifications(current_user, limit=limit, before_id=before_id)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Notifications are unavailable right now.") from exc


@router.post("/seen")
def mark_my_notifications_seen(req: SeenRequest, current_user=Depends(get_current_user)):
    try:
        return {"last_seen_id": notifications.mark_seen(current_user, req.up_to_id)}
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Notifications are unavailable right now.") from exc
