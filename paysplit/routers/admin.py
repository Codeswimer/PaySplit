from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AuditLog, LedgerTransaction, SplitExecutionRun, User
from ..security import get_db, require_admin

router = APIRouter()


@router.get("/api/v1/admin/overview", tags=["Admin"])
async def admin_overview(
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    users_count = (await session.execute(select(func.count(User.id)))).scalar_one()
    runs_count = (await session.execute(select(func.count(SplitExecutionRun.id)))).scalar_one()
    tx_count = (await session.execute(select(func.count(LedgerTransaction.id)))).scalar_one()
    recent_audits = list(
        (await session.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(20))).scalars().all()
    )
    return {
        "total_users": users_count,
        "total_split_runs": runs_count,
        "total_ledger_transactions": tx_count,
        "recent_audit_logs": [
            {
                "id": a.id,
                "actor_user_id": a.actor_user_id,
                "action": a.action,
                "resource_type": a.resource_type,
                "resource_id": a.resource_id,
                "created_at": a.created_at.isoformat(),
            }
            for a in recent_audits
        ],
    }
