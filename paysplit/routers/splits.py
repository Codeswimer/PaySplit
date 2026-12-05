from __future__ import annotations

import json
from typing import Any, Dict

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import User
from ..schemas import ManualRunSplitRequest
from ..security import get_db, require_verified_email
from ..services.execution import execute_split_for_user

router = APIRouter()


@router.post("/api/v1/splits/run-now", tags=["Split Execution"])
async def manual_run_split(
    payload: ManualRunSplitRequest,
    user: User = Depends(require_verified_email),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    run = await execute_split_for_user(
        session,
        user=user,
        idempotency_key=f"manual:{user.id}:{payload.idempotency_key}",
        trigger_source="manual",
        gross_salary_kobo=payload.gross_salary_kobo,
    )
    await session.commit()
    return {
        "run_id": run.id,
        "status": run.status,
        "trigger_source": run.trigger_source,
        "gross_salary_kobo": run.gross_salary_kobo,
        "total_allocated_kobo": run.total_allocated_kobo,
        "remainder_kobo": run.remainder_kobo,
        "allocations": json.loads(run.summary_json),
    }
