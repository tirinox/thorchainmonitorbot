from fastapi import APIRouter, Depends, Query

from dashboard.context import DashboardContext
from dashboard.routes.deps import get_ctx
from dashboard.services import halts

router = APIRouter(prefix='/halts', tags=['halts'])


@router.get('')
async def get_halts(days: float = Query(7, gt=0, le=30), ctx: DashboardContext = Depends(get_ctx)):
    """When every halt mimir was on in the last days, with the number of halts and their durations."""
    return await halts.get_halts(ctx, days)
