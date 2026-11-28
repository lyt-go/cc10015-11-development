# -*- coding: utf-8 -*-
"""站位靠近服务场景测试：S12 白班/夜班交错确认、废弃点、未验证点与校正点补报。

覆盖需求：
- 按作业时段检索站位靠近片段；两班同坐标按航次/时段区分，跨航次点不可用；
- 废弃点不参与判定；未验证点可查但不能计入已到站；
- 无有效片段 → 回写「未找到有效航段」；核验结果写回待复核清单；
- 校正点补报后原片段凭据地位与下一轮查询结果可辨；
- 回执按冻结样点清单回放，校正点不覆盖原始时间；
- 一份回执只能关联一组经验证且属于该次作业的证据。
"""
from __future__ import annotations

import pytest

from app.services.station_approach import StationApproachService
from app.services.track_record import TrackRecordService
from app.store import store

DAY = "OPS-S12-DAY"
NIGHT = "OPS-S12-NIGHT"


@pytest.fixture(autouse=True)
def reset_store():
    store.reset()
    yield


@pytest.fixture()
def svc():
    return StationApproachService()


def _track_by_code(code: str) -> dict:
    return store.find_one_by("track_record", "航迹编号", code)


def _segment_map(result: dict) -> dict[str, dict]:
    return {s["segment_id"]: s for s in result["segments"]}


# ============================================================
# 1. 基础检索：航次隔离、时段隔离、半径过滤、未验证点可见但不可作凭据
# ============================================================
class TestCandidateQuery:
    def test_day_segments_grouping_and_verification_flag(self, svc):
        result = svc.query_candidate_segments(DAY)
        segments = _segment_map(result)

        # 白班两段：T110/T111 已验证连续成段；T113 未验证单独成段。
        seg1 = next(s for s in segments.values() if s["track_codes"] == ["T110", "T111"])
        seg2 = next(s for s in segments.values() if s["track_codes"] == ["T113"])
        assert seg1["eligible_as_evidence"] is True
        assert seg1["verified"] is True
        assert seg2["eligible_as_evidence"] is False
        assert seg2["verified"] is False
        assert "未验证" in seg2["excluded_reason"]

        # 当前凭据只能是已验证的首段。
        assert result["current_credential_segment_id"] == seg1["segment_id"]
        assert result["has_valid_segment"] is True

    def test_cruise_mismatch_point_never_included(self, svc):
        # T100 是前一航次 CRUI-01 在同坐标的经过，白班夜班都不得取到。
        for operation in (DAY, NIGHT):
            result = svc.query_candidate_segments(operation)
            all_codes = [c for s in result["segments"] for c in s["track_codes"]]
            assert "T100" not in all_codes
            assert result["excluded"]["cruise_mismatch"] >= 1

    def test_shift_period_isolation(self, svc):
        # 两班共用同一坐标，只能看到各自作业时段内的点。
        day_codes = {c for s in svc.query_candidate_segments(DAY)["segments"]
                     for c in s["track_codes"]}
        night_codes = {c for s in svc.query_candidate_segments(NIGHT)["segments"]
                       for c in s["track_codes"]}
        assert {"T110", "T111", "T113"} <= day_codes
        assert {"T120", "T123", "T124"} <= night_codes
        assert day_codes.isdisjoint({"T120", "T123", "T124"})
        assert night_codes.isdisjoint({"T110", "T111", "T113"})

    def test_far_points_outside_radius_excluded(self, svc):
        result = svc.query_candidate_segments(DAY)
        all_codes = [c for s in result["segments"] for c in s["track_codes"]]
        assert "T114" not in all_codes  # 距站位约 58 公里
        assert result["excluded"]["outside_radius"] >= 1

    def test_discarded_point_excluded(self, svc):
        TrackRecordService().run_action(_track_by_code("T120")["id"], "废弃航迹")
        result = svc.query_candidate_segments(NIGHT)
        all_codes = [c for s in result["segments"] for c in s["track_codes"]]
        assert "T120" not in all_codes
        assert result["excluded"]["discarded"] == 1
        # 第二段仍可用。
        seg = next(s for s in result["segments"] if s["track_codes"] == ["T123", "T124"])
        assert seg["eligible_as_evidence"] is True
        assert result["current_credential_segment_id"] == seg["segment_id"]


# ============================================================
# 2. 待复核清单：无有效片段回写「未找到有效航段」，成功后写回回执
# ============================================================
class TestReviewAndVerify:
    def test_verify_without_valid_segment_marks_not_found(self, svc):
        # 夜班先废弃唯一两段之外的首段，再把第二段也置为未验证 → 没有有效片段。
        track_svc = TrackRecordService()
        track_svc.run_action(_track_by_code("T120")["id"], "废弃航迹")
        t123 = _track_by_code("T123")
        t124 = _track_by_code("T124")
        t123["status"] = "已记录"
        t124["status"] = "已记录"

        review = svc.create_review(NIGHT, reviewer="复核员乙")
        assert review["ok"] is True
        review_id = review["review"]["id"]

        outcome = svc.verify_arrival(review_id)
        assert outcome["ok"] is False
        assert "未找到有效航段" in outcome["message"]
        row = store.find("arrival_review", review_id)
        assert row["status"] == "未找到有效航段"
        assert row["核验结果"] == "未找到有效航段"
        assert row["pending"] is True  # 保留待办，允许补点后重试
        assert store.rows("arrival_receipt") == []  # 未生成回执

    def test_verify_success_writes_back_review_and_receipt(self, svc):
        review = svc.create_review(DAY)
        review_id = review["review"]["id"]
        outcome = svc.verify_arrival(review_id)

        assert outcome["ok"] is True
        row = store.find("arrival_review", review_id)
        assert row["status"] == "已到站"
        assert row["pending"] is False
        assert row["回执编号"] == outcome["receipt"]["回执编号"]
        assert row["凭据片段编号"] == "SEG-ORIG-1"

        receipt = outcome["receipt"]
        assert receipt["航迹编号列表"] == ["T110", "T111"]
        assert receipt["证据点ID列表"] == [_track_by_code("T110")["id"],
                                            _track_by_code("T111")["id"]]
        assert receipt["不可变"] is True
        # 证据必须全部经验证。
        assert all(s["status"] == "已验证" for s in receipt["样点清单快照"])

    def test_one_receipt_one_evidence_group(self, svc):
        review = svc.create_review(DAY)
        review_id = review["review"]["id"]
        svc.verify_arrival(review_id)

        # 同一复核请求再次确认 → 拒绝，不能再关联第二组证据。
        again = svc.verify_arrival(review_id)
        assert again["ok"] is False
        assert "一份到站回执只能关联一组证据" in again["message"]

        # 重复登记复核也被拦截。
        duplicate = svc.create_review(DAY)
        assert duplicate["ok"] is False
        assert len(store.rows("arrival_receipt")) == 1


# ============================================================
# 3. 校正点补报：凭据切换预判 + 验证后下一轮查询换组 + 已确认回执不变
# ============================================================
class TestCorrectionUpload:
    def _night_correction_points(self) -> list[dict]:
        return [
            {"航迹编号": "TC-201", "记录时间": "2026-11-20T21:30:00",
             "经度": 122.5002, "纬度": 28.0001, "航速": "5节"},
            {"航迹编号": "TC-202", "记录时间": "2026-11-20T21:36:00",
             "经度": 122.5008, "纬度": 28.0006, "航速": "5节"},
        ]

    def test_unverified_correction_keeps_original_as_credential(self, svc):
        # 夜班首段废弃，第二段 T123/T124 是当前凭据。
        TrackRecordService().run_action(_track_by_code("T120")["id"], "废弃航迹")
        before = svc.query_candidate_segments(NIGHT)
        assert before["current_credential_segment_id"] == "SEG-ORIG-2"

        outcome = svc.upload_correction(
            NIGHT, "BATCH-N1", self._night_correction_points())
        assert outcome["ok"] is True
        # 补报校正点默认未验证 → 原片段继续作为凭据。
        assert outcome["credential_segment_id"] == "SEG-ORIG-2"
        assert "原片段继续作为本次确认凭据" in outcome["message"]

        query = outcome["query"]
        corr = next(s for s in query["segments"]
                    if s.get("correction_batch") == "BATCH-N1")
        assert corr["segment_type"] == "校正"
        assert corr["eligible_as_evidence"] is False
        assert corr["track_codes"] == ["TC-201", "TC-202"]
        assert query["current_credential_segment_id"] == "SEG-ORIG-2"

    def test_verified_correction_becomes_next_credential(self, svc):
        TrackRecordService().run_action(_track_by_code("T120")["id"], "废弃航迹")
        svc.upload_correction(NIGHT, "BATCH-N1", self._night_correction_points())

        # 复核员确认前，船长/设备完成校正点验证。
        for code in ("TC-201", "TC-202"):
            ok, msg = TrackRecordService().run_action(
                _track_by_code(code)["id"], "验证航迹")
            assert ok is not None, msg

        query = svc.query_candidate_segments(NIGHT)
        corr = next(s for s in query["segments"]
                    if s.get("correction_batch") == "BATCH-N1")
        assert corr["eligible_as_evidence"] is True
        # 下一次查相同站位改用校正片段。
        assert query["current_credential_segment_id"] == corr["segment_id"]
        assert query["next_query_credential_segment_id"] == corr["segment_id"]
        # 原片段仍在结果中，但不再是凭据。
        original = next(s for s in query["segments"]
                        if s["track_codes"] == ["T123", "T124"])
        assert original["credential_now"] is False

    def test_correction_outside_operation_period_rejected(self, svc):
        bad = [{"航迹编号": "TC-X", "记录时间": "2026-11-20T10:00:00",
                "经度": 122.5, "纬度": 28.0}]
        outcome = svc.upload_correction(NIGHT, "BATCH-BAD", bad)
        assert outcome["ok"] is False
        assert "时段内" in outcome["message"]

    def test_confirmed_receipt_frozen_against_later_correction(self, svc):
        # 先用白班首段确认到站并拿到回执。
        review = svc.create_review(DAY)
        outcome = svc.verify_arrival(review["review"]["id"])
        receipt_id = outcome["receipt"]["id"]
        original_times = [s["记录时间"] for s in outcome["receipt"]["样点清单快照"]]

        # 随后给白班补报一组校正点并验证。
        points = [
            {"航迹编号": "TC-301", "记录时间": "2026-11-20T09:30:00",
             "经度": 122.5001, "纬度": 28.0001},
            {"航迹编号": "TC-302", "记录时间": "2026-11-20T09:36:00",
             "经度": 122.5009, "纬度": 28.0007},
        ]
        svc.upload_correction(DAY, "BATCH-D1", points)
        for code in ("TC-301", "TC-302"):
            TrackRecordService().run_action(_track_by_code(code)["id"], "验证航迹")

        # 下一轮查询已切换到校正片段……
        query = svc.query_candidate_segments(DAY)
        assert query["current_credential_segment_id"].startswith("SEG-CORR-")

        # ……但已确认回执回放的仍是当时冻结的原始样点与原始时间。
        replay = svc.replay_receipt(receipt_id)
        assert replay["ok"] is True
        frozen = replay["receipt"]["样点清单快照"]
        assert [s["航迹编号"] for s in frozen] == ["T110", "T111"]
        assert [s["记录时间"] for s in frozen] == original_times
        assert all(state["原始时间是否保留"] for state in replay["live_states"])
        assert replay["receipt"]["证据片段编号"] == "SEG-ORIG-1"


# ============================================================
# 4. S12 端到端交错场景：白班先确认 → 夜班废弃首段 → 补报校正 → 交错核验
# ============================================================
class TestS12InterleavedScenario:
    def test_full_interleaved_flow(self, svc):
        track_svc = TrackRecordService()

        # ---- 第一轮：白班复核请求，凭首段确认到站 ----
        day_review = svc.create_review(DAY, reviewer="复核员甲", remark="白班到站复核")
        day_query = svc.query_candidate_segments(DAY)
        assert day_query["current_credential_segment_id"] == "SEG-ORIG-1"
        day_result = svc.verify_arrival(day_review["review"]["id"])
        assert day_result["ok"] is True
        day_receipt = day_result["receipt"]
        assert day_receipt["航迹编号列表"] == ["T110", "T111"]
        assert day_receipt["片段开始时间"] == "2026-11-20T09:00:00"
        assert day_receipt["片段结束时间"] == "2026-11-20T09:05:00"
        assert day_receipt["航次编号"] == "CRUI-02"
        assert day_receipt["所属班组"] == "白班"

        # ---- 夜班：船长废弃首段 T120 ----
        ok, _ = track_svc.run_action(_track_by_code("T120")["id"], "废弃航迹")
        assert ok is not None
        assert _track_by_code("T120")["status"] == "已废弃"

        # ---- 夜班复核登记，此刻第二段 T123/T124 仍为有效凭据 ----
        night_review = svc.create_review(NIGHT, reviewer="复核员乙")
        night_query = svc.query_candidate_segments(NIGHT)
        assert night_query["excluded"]["discarded"] == 1
        assert night_query["current_credential_segment_id"] == "SEG-ORIG-2"

        # ---- 复核员准备确认时，船长补报同时段校正点（尚未验证）----
        correction = [
            {"航迹编号": "TC-201", "记录时间": "2026-11-20T21:30:00",
             "经度": 122.5002, "纬度": 28.0001},
            {"航迹编号": "TC-202", "记录时间": "2026-11-20T21:36:00",
             "经度": 122.5008, "纬度": 28.0006},
        ]
        uploaded = svc.upload_correction(NIGHT, "BATCH-N1", correction)
        # 原片段继续作为本次确认凭据。
        assert uploaded["credential_segment_id"] == "SEG-ORIG-2"

        # ---- 交错：白班回执回放不受夜班操作影响 ----
        replay = svc.replay_receipt(day_receipt["id"])
        assert [s["航迹编号"] for s in replay["receipt"]["样点清单快照"]] == \
            ["T110", "T111"]

        # ---- 夜班先核验一次（校正未验证，凭据仍是原第二段）----
        # 为了演练「先失败后成功」，先把 T123/T124 暂时置为未验证：
        # 此时校正点也未验证 → 应回写未找到有效航段。
        for code in ("T123", "T124"):
            _track_by_code(code)["status"] = "已记录"
        first_verify = svc.verify_arrival(night_review["review"]["id"])
        assert first_verify["ok"] is False
        review_row = store.find("arrival_review", night_review["review"]["id"])
        assert review_row["status"] == "未找到有效航段"

        # ---- 船长完成校正点验证，下一轮查询切换到校正片段 ----
        for code in ("TC-201", "TC-202"):
            track_svc.run_action(_track_by_code(code)["id"], "验证航迹")
        next_query = svc.query_candidate_segments(NIGHT)
        credential_id = next_query["current_credential_segment_id"]
        assert credential_id == "SEG-CORR-BATCH-N1"
        corr_segment = _segment_map(next_query)[credential_id]
        assert corr_segment["track_codes"] == ["TC-201", "TC-202"]

        # ---- 失败结论可重试：再次核验，凭校正片段确认到站 ----
        second_verify = svc.verify_arrival(night_review["review"]["id"])
        assert second_verify["ok"] is True
        night_receipt = second_verify["receipt"]
        assert night_receipt["航迹编号列表"] == ["TC-201", "TC-202"]
        assert night_receipt["校正批次"] == "BATCH-N1"
        assert night_receipt["片段类型"] == "校正"
        assert night_receipt["航次编号"] == "CRUI-02"
        assert night_receipt["所属班组"] == "夜班"

        # ---- 待复核清单最终状态：两班各一条已到站，分别挂各自回执 ----
        reviews = svc.list_reviews()
        assert len(reviews) == 2
        assert {r["作业编号"] for r in reviews} == {DAY, NIGHT}
        assert all(r["status"] == "已到站" for r in reviews)
        receipts = svc.list_receipts()
        assert len(receipts) == 2
        assert {r["回执编号"] for r in receipts} == {
            day_receipt["回执编号"], night_receipt["回执编号"]}

        # ---- 两份回执证据互不串组，且全部样点经验证、属于 CRUI-02 本班次 ----
        for receipt in receipts:
            assert all(s["status"] == "已验证" for s in receipt["样点清单快照"])
            assert all(s["航次编号"] == "CRUI-02"
                       for s in receipt["样点清单快照"])
        day_codes = set(day_receipt["航迹编号列表"])
        night_codes = set(night_receipt["航迹编号列表"])
        assert day_codes.isdisjoint(night_codes)

        # ---- 回执可沿编号查原航迹，且校正点没有改写任何原始时间 ----
        night_replay = svc.replay_receipt(night_receipt["id"])
        assert all(state["原始时间是否保留"] for state in night_replay["live_states"])
        assert {state["航迹编号"] for state in night_replay["live_states"]} == \
            {"TC-201", "TC-202"}
