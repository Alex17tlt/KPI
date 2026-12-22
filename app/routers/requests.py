"""Standalone buying-requests overview accessible to all authenticated users."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.security import current_user
from app.services.slack_requests import build_requests_view
from app.web import render

router = APIRouter()


@router.get("/requests")
def requests_overview(
    request: Request,
    req_period: str = "month",
    req_date: str | None = None,
    req_channel: str = "",
    req_handler: str = "",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    requests_view = build_requests_view(
        db,
        period=req_period,
        ref_date=req_date,
        channel_id=req_channel,
        handler_id=req_handler,
    )
    return render(request, "requests.html", requests_view=requests_view)
