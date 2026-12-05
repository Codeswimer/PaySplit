from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Notification, User
from ..security import get_current_user, get_db

router = APIRouter()


@router.get("/api/v1/notifications", tags=["Notifications"])
async def list_notifications(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    items = list(
        (
            await session.execute(
                select(Notification).where(Notification.user_id == user.id).order_by(Notification.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": n.id,
            "event_type": n.event_type,
            "title": n.title,
            "message": n.message,
            "is_read": n.is_read,
            "created_at": n.created_at.isoformat(),
        }
        for n in items
    ]
