# -*- coding: utf-8 -*-
"""站位靠近专用接口：候选片段检索、复核登记、到站核验、回执回放、校正点补报。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.services.station_approach import StationApproachService

router = APIRouter(prefix="/api/station-approach", tags=["站位靠近"])
service = StationApproachService()


class ReviewPayload(BaseModel):
    operation_id: str
    reviewer: str = "复核员"
    remark: str | None = None


class CorrectionPoint(BaseModel):
    航迹编号: str | None = None
    记录时间: str
    经度: float
    纬度: float
    航速: str | None = None
    航向: str | None = None
    水深: str | None = None
    记录设备: str | None = None
    备注说明: str | None = None


class CorrectionPayload(BaseModel):
    operation_id: str
    batch: str
    reporter: str = "船长"
    points: list[CorrectionPoint] = Field(default_factory=list)


@router.get("/operations/{operation_id}/segments")
def query_segments(operation_id: str) -> dict[str, Any]:
    """从一次站位作业查到候选靠近片段（按航次与作业时段隔离）。"""
    return service.query_candidate_segments(operation_id)


@router.post("/reviews")
def create_review(payload: ReviewPayload) -> dict[str, Any]:
    """站位布设复核请求登记到待复核清单。"""
    return service.create_review(
        payload.operation_id, payload.reviewer, payload.remark or "")


@router.get("/reviews")
def list_reviews(operation_id: str | None = None) -> dict[str, Any]:
    rows = service.list_reviews(operation_id)
    return {"items": rows, "total": len(rows)}


@router.post("/reviews/{review_id}/verify")
def verify_review(review_id: int) -> dict[str, Any]:
    """凭站位靠近记录确认到站；无有效片段时回写「未找到有效航段」。"""
    return service.verify_arrival(review_id)


@router.get("/receipts/{receipt_id}/replay")
def replay_receipt(receipt_id: int) -> dict[str, Any]:
    """按回执回放确认当时冻结的样点清单，并附原航迹当前状态。"""
    return service.replay_receipt(receipt_id)


@router.get("/receipts")
def list_receipts(operation_id: str | None = None) -> dict[str, Any]:
    rows = service.list_receipts(operation_id)
    return {"items": rows, "total": len(rows)}


@router.post("/corrections")
def upload_correction(payload: CorrectionPayload) -> dict[str, Any]:
    """船长补报同作业时段的一组航迹校正点，并回显凭据切换预判。"""
    points = [item.model_dump() for item in payload.points]
    return service.upload_correction(
        payload.operation_id, payload.batch, points, payload.reporter)
