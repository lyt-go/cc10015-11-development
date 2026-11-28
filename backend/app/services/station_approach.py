# -*- coding: utf-8 -*-
"""站位靠近服务：从一次站位作业检索候选靠近片段，并完成到站核验与回执管理。

领域规则（与航迹记录、站位布设、队员排班协作）：

1. 一次站位作业由「站位 × 航次 × 作业时段」唯一标识。两班经过同一坐标时，
   按航次和作业时段区分；交接给另一班的站位不得取前一航次的点。
2. 废弃航迹点（status=已废弃）不参与靠近判定。
3. 确认之前尚未验证的点（status=已记录）仍能被检索到，但不能计入已到站凭据。
4. 复核员确认期间船长补报的校正点单独成组（校正批次）。校正点未验证前，
   原片段继续作为确认凭据；校正点经验证后，下一次查询优先使用校正批次。
5. 到站回执在确认时冻结当时的样点清单快照，之后的校正/废弃不覆盖其原始时间，
   可按回执原样回放。
6. 一份到站回执只能关联一组「经验证且属于该次作业」的证据；成功确认不可重复。
7. 没有有效片段时复核请求回写「未找到有效航段」，该失败结论允许日后补点后重试。
"""
from __future__ import annotations

import math
from copy import deepcopy
from datetime import datetime
from typing import Any

from app.store import store

# 靠近判定半径（米）：站位坐标 2 公里范围内的航迹点才算靠近。
APPROACH_RADIUS_M = 2000.0
# 同一片段内相邻样点的最大时间间隔（分钟），超过即切分为新片段。
SEGMENT_GAP_MINUTES = 30

TRACK_MODULE = "track_record"
OP_MODULE = "station_operation"
REVIEW_MODULE = "arrival_review"
RECEIPT_MODULE = "arrival_receipt"
VERIFIED_STATUS = "已验证"
DISCARDED_STATUS = "已废弃"


class StationApproachService:
    """站位靠近检索与到站核验领域服务（纯内存实现，线程安全由 store 锁兜底）。"""

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_time(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            return None

    @staticmethod
    def _haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
        """两点球面距离（米）。"""
        radius = 6_371_000.0
        rlat1, rlat2 = math.radians(lat1), math.radians(lat2)
        dlat = math.radians(lat2 - lat1)
        dlon = math.radians(lon2 - lon1)
        a = (math.sin(dlat / 2) ** 2
             + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2)
        return 2 * radius * math.asin(math.sqrt(a))

    def _station_coords(self, station_id: str) -> tuple[float, float] | None:
        station = store.find_one_by("station_deploy", "站位编号", station_id)
        if station is None:
            return None
        lon, lat = station.get("经度"), station.get("纬度")
        if lon is None or lat is None:
            return None
        try:
            return float(lon), float(lat)
        except (TypeError, ValueError):
            return None

    def _get_operation(self, operation_id: str) -> dict[str, Any] | None:
        return store.find_one_by(OP_MODULE, "作业编号", operation_id)

    # ------------------------------------------------------------------
    # 候选片段检索
    # ------------------------------------------------------------------
    def query_candidate_segments(self, operation_id: str) -> dict[str, Any]:
        """按作业时段检索该次站位作业的候选靠近片段。

        返回片段分组、每段是否可作凭据、当前（即下一次同条件查询会使用的）
        凭据片段编号，以及被排除样点的分类计数，便于复核员判断数据缺口。
        """
        operation = self._get_operation(operation_id)
        if operation is None:
            return {"ok": False, "message": f"站位作业 {operation_id} 不存在",
                    "segments": [], "has_valid_segment": False,
                    "current_credential_segment_id": None}

        station_id = str(operation["站位编号"])
        cruise_id = str(operation["航次编号"])
        window_start = self._parse_time(operation.get("作业时段开始"))
        window_end = self._parse_time(operation.get("作业时段结束"))
        coords = self._station_coords(station_id)

        excluded = {
            "cruise_mismatch": 0,      # 航次不符（含前一航次同坐标点）
            "outside_period": 0,       # 航次相符但落在作业时段之外
            "discarded": 0,            # 时段内已废弃点
            "outside_radius": 0,       # 时段内但超出靠近半径
            "unverified_points": 0,    # 时段内、半径内但尚未验证的点
        }

        if coords is None or window_start is None or window_end is None:
            return {"ok": False, "message": "站位坐标或作业时段缺失，无法检索靠近片段",
                    "operation": dict(operation), "segments": [],
                    "has_valid_segment": False,
                    "current_credential_segment_id": None, "excluded": excluded}

        included: list[dict[str, Any]] = []
        # 全部靠近点（含废弃点）：仅用于稳定的原始片段编号，废弃点本身不返回。
        all_approach: list[dict[str, Any]] = []
        for point in store.rows(TRACK_MODULE):
            if str(point.get("站位编号", "")) != station_id:
                continue
            # 规则1：航次隔离——前一航次的点一律排除。
            if str(point.get("航次编号", "")) != cruise_id:
                excluded["cruise_mismatch"] += 1
                continue
            point_time = self._parse_time(point.get("记录时间"))
            # 规则1：作业时段隔离——两班共用坐标，按时间窗区分。
            if point_time is None or not (window_start <= point_time <= window_end):
                excluded["outside_period"] += 1
                continue
            try:
                lon, lat = float(point["经度"]), float(point["纬度"])
            except (KeyError, TypeError, ValueError):
                excluded["outside_radius"] += 1
                continue
            distance = self._haversine_m(coords[0], coords[1], lon, lat)
            if distance > APPROACH_RADIUS_M:
                excluded["outside_radius"] += 1
                continue
            wrapped = dict(point)
            wrapped["距离米"] = round(distance, 1)
            all_approach.append(wrapped)
            # 规则2：废弃点不作为靠近判定，但保留在 all_approach 中参与编号。
            if point.get("status") == DISCARDED_STATUS:
                excluded["discarded"] += 1
                continue
            if point.get("status") != VERIFIED_STATUS:
                excluded["unverified_points"] += 1
            included.append(wrapped)

        segments = self._group_segments(included, all_approach)
        eligible = [seg for seg in segments if seg["eligible_as_evidence"]]
        credential = self._pick_credential(eligible)
        for seg in segments:
            seg["credential_now"] = seg["segment_id"] == credential

        has_valid = credential is not None
        message = "找到有效航段" if has_valid else "未找到有效航段"
        if not has_valid and included:
            message = "未找到有效航段：靠近点均未验证，不能计入已到站"
        return {
            "ok": True,
            "message": message,
            "operation": dict(operation),
            "approach_radius_m": APPROACH_RADIUS_M,
            "segments": segments,
            "has_valid_segment": has_valid,
            "current_credential_segment_id": credential,
            # 下一次以相同条件查询时，仍会得到同一凭据片段（纯函数式检索）。
            "next_query_credential_segment_id": credential,
            "excluded": excluded,
        }

    def _split_runs(self, ordered_points: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """按相邻样点时间间隔把已排序的点切成连续片段。"""
        runs: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        previous_time: datetime | None = None
        for point in ordered_points:
            point_time = self._parse_time(point.get("记录时间"))
            if (current and previous_time is not None and point_time is not None
                    and (point_time - previous_time).total_seconds()
                    > SEGMENT_GAP_MINUTES * 60):
                runs.append(current)
                current = []
            current.append(point)
            previous_time = point_time
        if current:
            runs.append(current)
        return runs

    def _group_segments(self, points: list[dict[str, Any]],
                        all_approach: list[dict[str, Any]] | None = None
                        ) -> list[dict[str, Any]]:
        """把靠近点按「校正批次 + 时间连续性」切分成片段。

        原始片段编号基于全部原始靠近点（含被过滤的废弃点）的时间顺序预先
        分配，废弃点被移除后其余片段编号保持稳定（例如首段废弃后，第二段
        仍叫 SEG-ORIG-2）。
        """
        # 先按点类型/校正批次分组，组内按时间排序后再按时间间隔切段。
        groups: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
        for point in points:
            key = (str(point.get("点类型", "原始")), point.get("校正批次"))
            groups.setdefault(key, []).append(point)

        # 预分配原始片段编号：基于全部原始靠近点（含废弃点），编号不受过滤影响。
        numbering_pool = all_approach if all_approach is not None else points
        original_points = sorted(
            (p for p in numbering_pool
             if str(p.get("点类型", "原始")) == "原始"),
            key=lambda p: str(p.get("记录时间", "")),
        )
        original_id_by_codes: dict[tuple[str, ...], str] = {}
        for index, run in enumerate(self._split_runs(original_points), start=1):
            codes = tuple(str(p.get("航迹编号", p["id"])) for p in run)
            original_id_by_codes[codes] = f"SEG-ORIG-{index}"

        segments: list[dict[str, Any]] = []
        ordered_keys = sorted(
            groups,
            key=lambda k: (k[0] != "原始", str(k[1] or ""),
                           min(str(p.get("记录时间", "")) for p in groups[k])),
        )
        for point_type, batch in ordered_keys:
            group_points = sorted(groups[(point_type, batch)],
                                  key=lambda p: str(p.get("记录时间", "")))
            for run in self._split_runs(group_points):
                codes = tuple(str(p.get("航迹编号", p["id"])) for p in run)
                if point_type == "校正":
                    batch_tag = str(batch).replace(" ", "")
                    segment_id = f"SEG-CORR-{batch_tag}"
                    segment_type = "校正"
                else:
                    segment_id = original_id_by_codes[codes]
                    segment_type = "原始"
                verified_points = [p for p in run if p.get("status") == VERIFIED_STATUS]
                unverified_points = [p for p in run if p.get("status") != VERIFIED_STATUS]
                reason = None
                if not verified_points:
                    reason = "片段内航迹点均未验证，不能作为到站凭据"
                segments.append({
                    "segment_id": segment_id,
                    "segment_type": segment_type,
                    "correction_batch": batch,
                    "point_ids": [p["id"] for p in run],
                    "track_codes": [str(p.get("航迹编号", p["id"])) for p in run],
                    "sample_points": [self._sample_view(p) for p in run],
                    "start_time": str(run[0].get("记录时间", "")),
                    "end_time": str(run[-1].get("记录时间", "")),
                    "verified": bool(verified_points),
                    "verified_count": len(verified_points),
                    "unverified_count": len(unverified_points),
                    # 规则3：含已验证点才可作凭据；全未验证片段可查但不可用。
                    "eligible_as_evidence": bool(verified_points),
                    "excluded_reason": reason,
                    "credential_now": False,
                })
        segments.sort(key=lambda s: s["start_time"])
        return segments

    @staticmethod
    def _sample_view(point: dict[str, Any]) -> dict[str, Any]:
        """片段/回执中的样点视图：保留原始记录时间，校正点不覆盖它。"""
        return {
            "point_id": point["id"],
            "航迹编号": point.get("航迹编号", str(point["id"])),
            "记录时间": point.get("记录时间"),
            "经度": point.get("经度"),
            "纬度": point.get("纬度"),
            "距离米": point.get("距离米"),
            "status": point.get("status"),
            "点类型": point.get("点类型", "原始"),
            "校正批次": point.get("校正批次"),
            "航次编号": point.get("航次编号"),
        }

    @staticmethod
    def _pick_credential(eligible: list[dict[str, Any]]) -> str | None:
        """选择当前凭据片段：校正批次优先于原始片段，同类型取时间最新者。"""
        if not eligible:
            return None
        corrections = [seg for seg in eligible if seg["segment_type"] == "校正"]
        pool = corrections or eligible
        latest = max(pool, key=lambda s: (str(s.get("correction_batch") or ""),
                                          s["end_time"]))
        return latest["segment_id"]

    # ------------------------------------------------------------------
    # 复核请求与到站核验
    # ------------------------------------------------------------------
    def create_review(self, operation_id: str, reviewer: str = "复核员",
                      remark: str = "") -> dict[str, Any]:
        """站位布设复核请求登记到待复核清单。"""
        operation = self._get_operation(operation_id)
        if operation is None:
            return {"ok": False, "message": f"站位作业 {operation_id} 不存在"}
        existing = store.find_one_by(REVIEW_MODULE, "作业编号", operation_id)
        if existing is not None and existing.get("status") == "已到站":
            return {"ok": False,
                    "message": "该作业已生成到站回执，一份回执只能关联一组证据，不得重复复核",
                    "review": dict(existing)}
        if existing is not None:
            return {"ok": True, "message": "复核请求已在待复核清单中",
                    "review": dict(existing)}

        rows = store.rows(REVIEW_MODULE)
        review_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        review = {
            "id": review_id,
            "复核编号": f"REV-{review_id:04d}",
            "status": "待复核",
            "pending": True,
            "abnormal": False,
            "作业编号": operation_id,
            "站位编号": operation["站位编号"],
            "航次编号": operation["航次编号"],
            "所属班组": operation.get("所属班组"),
            "复核人": reviewer,
            "备注说明": remark,
            "核验结果": None,
            "核验说明": None,
            "核验时间": None,
            "回执编号": None,
            "凭据片段编号": None,
        }
        store.atomic_append(REVIEW_MODULE, review)
        return {"ok": True, "message": "复核请求已登记，等待凭站位靠近记录确认到站",
                "review": dict(review)}

    def verify_arrival(self, review_id: int) -> dict[str, Any]:
        """凭站位靠近记录执行到站核验，并把结果回写待复核清单。"""
        review = store.find(REVIEW_MODULE, review_id)
        if review is None:
            return {"ok": False, "message": f"复核请求 {review_id} 不存在"}
        # 规则6：成功确认终局，禁止再关联第二组证据。
        if review.get("status") == "已到站":
            return {"ok": False,
                    "message": "该复核请求已确认到站并生成回执，一份到站回执只能关联一组证据",
                    "review": dict(review)}

        result = self.query_candidate_segments(str(review["作业编号"]))
        if not result.get("ok"):
            return {"ok": False, "message": result["message"], "review": dict(review)}

        if not result["has_valid_segment"]:
            # 规则7：没有有效片段 → 回写未找到有效航段（保留待办，允许日后补点重试）。
            updates = {
                "status": "未找到有效航段",
                "pending": True,
                "abnormal": True,
                "核验结果": "未找到有效航段",
                "核验说明": result["message"],
                "核验时间": datetime.now().isoformat(timespec="seconds"),
                "排除计数": result["excluded"],
            }
            updated = store.atomic_update(REVIEW_MODULE, review_id, updates)
            return {"ok": False, "message": "未找到有效航段，已回写待复核清单",
                    "review": updated, "query": result}

        credential_id = result["current_credential_segment_id"]
        segment = next(s for s in result["segments"]
                       if s["segment_id"] == credential_id)
        receipt = self._issue_receipt(review, segment)
        updates = {
            "status": "已到站",
            "pending": False,
            "abnormal": False,
            "核验结果": "已到站",
            "核验说明": (f"凭{segment['segment_type']}片段 {credential_id} 确认到站，"
                       f"证据样点 {segment['verified_count']} 个（均已验证）"),
            "核验时间": datetime.now().isoformat(timespec="seconds"),
            "回执编号": receipt["回执编号"],
            "凭据片段编号": credential_id,
        }
        updated = store.atomic_update(REVIEW_MODULE, review_id, updates)
        return {"ok": True, "message": "到站核验通过，回执已生成并回写待复核清单",
                "review": updated, "receipt": receipt, "query": result}

    def _issue_receipt(self, review: dict[str, Any],
                       segment: dict[str, Any]) -> dict[str, Any]:
        """生成到站回执：深拷贝样点清单形成不可变快照。"""
        rows = store.rows(RECEIPT_MODULE)
        receipt_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        verified_samples = [s for s in segment["sample_points"]
                            if s["status"] == VERIFIED_STATUS]
        receipt = {
            "id": receipt_id,
            "回执编号": f"RCPT-{receipt_id:04d}",
            "status": "已到站",
            "pending": False,
            "abnormal": False,
            "复核编号": review.get("复核编号"),
            "作业编号": review["作业编号"],
            "站位编号": review["站位编号"],
            "航次编号": review["航次编号"],
            "所属班组": review.get("所属班组"),
            "证据片段编号": segment["segment_id"],
            "片段类型": segment["segment_type"],
            "校正批次": segment.get("correction_batch"),
            "航迹编号列表": [s["航迹编号"] for s in verified_samples],
            "证据点ID列表": [s["point_id"] for s in verified_samples],
            # 冻结确认当时的样点清单；之后校正点补传/原片段废弃都不改写这份快照。
            "样点清单快照": deepcopy(verified_samples),
            "片段开始时间": segment["start_time"],
            "片段结束时间": segment["end_time"],
            "确认时间": datetime.now().isoformat(timespec="seconds"),
            "不可变": True,
        }
        return store.atomic_append(RECEIPT_MODULE, receipt)

    def replay_receipt(self, receipt_id: int) -> dict[str, Any]:
        """按回执回放当时的样点清单，并附当前 live 状态供船长沿回执查原航迹。"""
        receipt = store.find(RECEIPT_MODULE, receipt_id)
        if receipt is None:
            return {"ok": False, "message": f"到站回执 {receipt_id} 不存在"}
        live_states = []
        for sample in receipt["样点清单快照"]:
            live = store.find(TRACK_MODULE, sample["point_id"])
            live_states.append({
                "point_id": sample["point_id"],
                "航迹编号": sample["航迹编号"],
                "快照记录时间": sample["记录时间"],
                "快照状态": sample["status"],
                "当前状态": live.get("status") if live else "已删除",
                "当前记录时间": live.get("记录时间") if live else None,
                "原始时间是否保留": (
                    live is not None
                    and str(live.get("记录时间")) == str(sample["记录时间"])
                ),
            })
        return {
            "ok": True,
            "message": "回执回放成功：样点清单为确认当时的冻结快照",
            "receipt": deepcopy(receipt),
            "live_states": live_states,
        }

    # ------------------------------------------------------------------
    # 校正点补报
    # ------------------------------------------------------------------
    def upload_correction(self, operation_id: str, batch: str,
                          points: list[dict[str, Any]],
                          reporter: str = "船长") -> dict[str, Any]:
        """补报一组落在同一作业时段内的航迹校正点（默认未验证，单独成批）。"""
        operation = self._get_operation(operation_id)
        if operation is None:
            return {"ok": False, "message": f"站位作业 {operation_id} 不存在"}
        if not batch:
            return {"ok": False, "message": "校正批次编号不能为空"}
        if not points:
            return {"ok": False, "message": "校正点列表不能为空"}

        window_start = self._parse_time(operation.get("作业时段开始"))
        window_end = self._parse_time(operation.get("作业时段结束"))
        track_rows = store.rows(TRACK_MODULE)
        next_id = max((int(r.get("id", 0)) for r in track_rows), default=0) + 1
        created: list[dict[str, Any]] = []
        for index, item in enumerate(points):
            point_time = self._parse_time(item.get("记录时间"))
            if point_time is None:
                return {"ok": False,
                        "message": f"第 {index + 1} 个校正点记录时间格式无效"}
            if not (window_start <= point_time <= window_end):
                return {"ok": False,
                        "message": (f"校正点 {item.get('记录时间')} 不在作业 "
                                    f"{operation_id} 的时段内，不能挂到该次作业")}
            try:
                lon, lat = float(item["经度"]), float(item["纬度"])
            except (KeyError, TypeError, ValueError):
                return {"ok": False,
                        "message": f"第 {index + 1} 个校正点经纬度无效"}
            entry = {
                "id": next_id + index,
                "status": "已记录",  # 补报后默认未验证
                "pending": True,
                "abnormal": False,
                "航迹编号": str(item.get("航迹编号", f"TC-{next_id + index}")),
                "记录时间": item["记录时间"],
                "经纬度": f"{lon},{lat}",
                "经度": lon,
                "纬度": lat,
                "航速": item.get("航速", ""),
                "航向": item.get("航向", ""),
                "水深": item.get("水深", ""),
                "记录人": reporter,
                "记录设备": item.get("记录设备", "补报终端"),
                "航次编号": operation["航次编号"],
                "作业时段开始": operation["作业时段开始"],
                "作业时段结束": operation["作业时段结束"],
                "站位编号": operation["站位编号"],
                "点类型": "校正",
                "校正批次": batch,
                "备注说明": item.get("备注说明", f"{reporter}补报校正点"),
            }
            store.atomic_append(TRACK_MODULE, entry)
            created.append(dict(entry))

        # 立即重查：让调用方看出原片段是否仍为凭据、下一次查询将使用哪组点。
        query = self.query_candidate_segments(operation_id)
        credential_id = query["current_credential_segment_id"]
        correction_segment = next(
            (s for s in query["segments"] if s.get("correction_batch") == batch), None)
        if correction_segment is not None and correction_segment["eligible_as_evidence"]:
            note = "校正批次已验证，下一次查询将以校正片段作为凭据"
        else:
            note = ("校正点尚未验证，原片段继续作为本次确认凭据；"
                    "校正批次验证通过后下一次查询将改用校正片段")
        return {"ok": True, "message": note, "created_points": created,
                "credential_segment_id": credential_id, "query": query}

    # ------------------------------------------------------------------
    # 清单查询
    # ------------------------------------------------------------------
    def list_reviews(self, operation_id: str | None = None) -> list[dict[str, Any]]:
        rows = store.snapshot(REVIEW_MODULE)
        if operation_id:
            rows = [r for r in rows if r.get("作业编号") == operation_id]
        return rows

    def list_receipts(self, operation_id: str | None = None) -> list[dict[str, Any]]:
        rows = store.snapshot(RECEIPT_MODULE)
        if operation_id:
            rows = [r for r in rows if r.get("作业编号") == operation_id]
        return rows
