"""分流领料综合测试：采收确认 → 阈值分流 → 复核排队 → 过线核销。

覆盖需求里的几个硬约束：
- 结论必须同时关联当班适用阈值和实际采收读数；
- 同一蜜源先 19.9% 走常规，读数更正到 20.1% 后两桶都进入复核候选；
- 复核位按核验申请先后分配，线旁到得早不改变次序；
- 同一桶同一份液量最多一条可核销凭证，复测不重复增加领料量；
- 缺单位/缺复测结果的桶有明确去向，修正后仍未被领过才放行；
- 过滤工段凭凭证核销常规线和复核线；核销失败保留原待办。
"""
from __future__ import annotations

import pytest

from app.services import service_for
from app.store import store

SHIFT = "白班"
SOURCE = "杨槐测试蜜源"


MODULES = ("honey_extract", "split_voucher", "filter_station", "split_config")


@pytest.fixture()
def env():
    """每个用例一份独立的采收/阈值/凭证数据，避免用例之间相互干扰。"""
    snapshot = {name: [dict(row) for row in store.rows(name)] for name in MODULES}
    extract = service_for("honey_extract")
    config = service_for("split_config")
    voucher = service_for("split_voucher")

    cfg = _confirmed_config(config, "20.0%", seats=1)
    try:
        yield extract, config, voucher, cfg
    finally:
        for name, rows in snapshot.items():
            store.rows(name)[:] = rows


def _confirmed_config(config, threshold: str, seats: int = 1) -> dict:
    entry, missing = config.create_entry({
        "班次": SHIFT, "蜜源": SOURCE, "阈值含水率": threshold,
        "复核工位数": seats, "登记编号": f"SPCFG-T-{threshold}-{seats}",
    })
    assert entry is not None, missing
    entry, msg = config.run_action(entry["id"], "确认配置")
    assert entry is not None, msg
    return entry


def _extract(extract, moisture: str, shift: str = SHIFT, source: str = SOURCE) -> dict:
    entry, missing = extract.create_entry({
        "采收日期": "2026-11-29", "蜜脾数量": 30, "含水率": moisture,
        "采收班次": shift, "蜜源": source,
        "关联蜂群": 1, "关联蜂场": 1,
    })
    assert entry is not None, missing
    entry, msg = extract.run_action(entry["id"], "登记采收")
    assert entry is not None, msg
    return entry


def _voucher(voucher, extract_id: int, drum: str, amount: str = "300") -> dict:
    entry, missing = voucher.create_entry({
        "关联采收批次": extract_id, "桶号": drum,
        "液量": amount, "液量单位": "kg",
    })
    assert entry is not None, missing
    return entry


class TestJudgement:
    def test_regular_below_threshold_records_threshold_and_reading(self, env):
        extract, _, voucher, cfg = env
        batch = _extract(extract, "19.9%")
        entry = _voucher(voucher, batch["id"], "甲桶")
        assert entry["分流结论"] == "常规"
        assert entry["status"] == "待领料"
        assert entry["适用阈值"] == "20.0%"
        assert entry["实际采收读数"] == "19.9%"
        assert entry["关联阈值配置"] == cfg["登记编号"]

    def test_at_threshold_goes_to_review(self, env):
        extract, _, voucher, _ = env
        batch = _extract(extract, "20.0%")
        entry = _voucher(voucher, batch["id"], "乙桶")
        assert entry["分流结论"] == "复核"

    def test_retest_moves_both_drums_into_review_candidates(self, env):
        extract, _, voucher, _ = env
        batch = _extract(extract, "19.9%")
        first = _voucher(voucher, batch["id"], "甲桶", "300")
        second = _voucher(voucher, batch["id"], "乙桶", "280")
        assert first["分流结论"] == "常规"
        assert second["分流结论"] == "常规"

        ok, msg = extract.run_action(batch["id"], "更新读数", {"复测含水率": "20.1%"})
        assert ok is not None, msg

        for entry in (first, second):
            judged, msg = voucher.run_action(entry["id"], "分流判定")
            assert judged is not None, msg
            assert judged["分流结论"] == "复核"
            assert judged["实际采收读数"] == "20.1%"
            assert judged["读数来源"] == "复测值"

    def test_missing_unit_is_deferred_then_released_after_fix(self, env):
        extract, _, voucher, _ = env
        batch = _extract(extract, "19")
        entry = _voucher(voucher, batch["id"], "丙桶", "120")
        assert entry["分流结论"] == "暂缓"
        assert entry["status"] == "已暂缓"

        blocked, msg = voucher.run_action(entry["id"], "核销领料", {"领料线": "常规线"})
        assert blocked is None
        assert "已暂缓" in msg

        ok, msg = extract.run_action(batch["id"], "更新读数", {"含水率": "19.2%"})
        assert ok is not None, msg
        judged, msg = voucher.run_action(entry["id"], "分流判定")
        assert judged is not None, msg
        assert judged["分流结论"] == "常规"
        assert judged["status"] == "待领料"

        settled, msg = voucher.run_action(entry["id"], "核销领料", {"领料线": "常规线"})
        assert settled is not None, msg
        assert settled["status"] == "已核销"

    def test_missing_retest_stays_blocked_until_retest_recorded(self, env):
        extract, _, voucher, _ = env
        batch = _extract(extract, "18.5%")
        entry = _voucher(voucher, batch["id"], "丁桶")

        ok, msg = extract.run_action(batch["id"], "更新读数", {"复测需复核": "是"})
        assert ok is not None, msg
        judged, _ = voucher.run_action(entry["id"], "分流判定")
        assert judged["分流结论"] == "复核"
        assert "缺少复测结果" in judged["核销说明"]

        blocked, msg = voucher.run_action(entry["id"], "核销领料", {"领料线": "复核线"})
        assert blocked is None
        assert "复测" in msg

        ok, _ = extract.run_action(batch["id"], "更新读数", {"复测含水率": "18.4%"})
        assert ok is not None
        judged, _ = voucher.run_action(entry["id"], "分流判定")
        assert judged["分流结论"] == "常规"
        assert judged["实际采收读数"] == "18.4%"


class TestDedup:
    def test_same_drum_same_liquid_allowed_once(self, env):
        extract, _, voucher, _ = env
        batch = _extract(extract, "19.0%")
        _voucher(voucher, batch["id"], "甲桶", "300")
        duplicate, missing = voucher.create_entry({
            "关联采收批次": batch["id"], "桶号": "甲桶",
            "液量": "300", "液量单位": "kg",
        })
        assert duplicate is None
        assert "不能重复领料" in missing[0]

    def test_retest_cannot_increase_quantity_after_settlement(self, env):
        extract, _, voucher, _ = env
        batch = _extract(extract, "19.9%")
        entry = _voucher(voucher, batch["id"], "甲桶", "300")
        settled, msg = voucher.run_action(entry["id"], "核销领料", {"领料线": "常规线"})
        assert settled is not None, msg
        assert settled["领料量"] == "300kg"

        extract.run_action(batch["id"], "更新读数", {"复测含水率": "20.1%"})
        rejudged, msg = voucher.run_action(entry["id"], "分流判定")
        assert rejudged is None
        assert "复测不能重复增加领料量" in msg

        duplicate, missing = voucher.create_entry({
            "关联采收批次": batch["id"], "桶号": "甲桶",
            "液量": "300", "液量单位": "kg",
        })
        assert duplicate is None
        assert "不能重复领料" in missing[0]

    def test_started_receipt_keeps_original_reading(self, env):
        extract, _, voucher, _ = env
        batch = _extract(extract, "19.9%")
        entry = _voucher(voucher, batch["id"], "甲桶")
        voucher.run_action(entry["id"], "到线报到", {"到线时间": "2026-11-29T08:50"})

        extract.run_action(batch["id"], "更新读数", {"复测含水率": "20.1%"})
        judged, msg = voucher.run_action(entry["id"], "分流判定")
        assert judged is not None
        assert judged["分流结论"] == "常规"
        assert judged["实际采收读数"] == "19.9%"
        assert "原读数" in msg

        settled, msg = voucher.run_action(entry["id"], "核销领料", {"领料线": "常规线"})
        assert settled is not None, msg
        assert settled["实际采收读数"] == "19.9%"
        assert settled["领料量"] == "300kg"


class TestReviewQueue:
    def _two_review_candidates(self, env):
        extract, _, voucher, _ = env
        batch = _extract(extract, "19.9%")
        first = _voucher(voucher, batch["id"], "甲桶", "300")
        second = _voucher(voucher, batch["id"], "乙桶", "280")
        extract.run_action(batch["id"], "更新读数", {"复测含水率": "20.1%"})
        for entry in (first, second):
            voucher.run_action(entry["id"], "分流判定")
        # 甲桶先搬到线旁，但乙桶的核验申请更早。
        first["到线时间"] = "2026-11-29T08:50"
        first["核验申请时间"] = "2026-11-29T09:20"
        second["到线时间"] = "2026-11-29T09:25"
        second["核验申请时间"] = "2026-11-29T09:00"
        return first, second

    def test_queue_orders_by_application_not_arrival(self, env):
        _, _, voucher, cfg = env
        first, second = self._two_review_candidates(env)
        state = voucher.queue_state(cfg["登记编号"])
        assert [item["桶号"] for item in state["queue"]] == ["乙桶", "甲桶"]
        assert state["queue"][0]["可取得复核位"] is True
        assert state["queue"][1]["可取得复核位"] is False

    def test_seat_holder_is_earlier_applicant(self, env):
        _, _, voucher, _ = env
        first, second = self._two_review_candidates(env)

        rejected, msg = voucher.run_action(first["id"], "核销领料", {"领料线": "复核线"})
        assert rejected is None
        assert "申请更早" in msg

        settled, msg = voucher.run_action(second["id"], "核销领料", {"领料线": "复核线"})
        assert settled is not None, msg
        assert settled["复核位"] == "REV-1"

    def test_single_seat_blocks_second_and_it_stays_pending(self, env):
        _, _, voucher, _ = env
        first, second = self._two_review_candidates(env)
        voucher.run_action(second["id"], "核销领料", {"领料线": "复核线"})

        blocked, msg = voucher.run_action(first["id"], "核销领料", {"领料线": "复核线"})
        assert blocked is None
        assert "工位" in msg
        assert first["status"] == "待复核"
        assert not first.get("复核位")

    def test_failed_settlement_can_be_resubmitted_from_pending(self, env):
        _, _, voucher, _ = env
        first, second = self._two_review_candidates(env)
        voucher.run_action(second["id"], "核销领料", {"领料线": "复核线"})

        # 本班工位已满，甲桶保留原待办。
        assert voucher.run_action(first["id"], "核销领料", {"领料线": "复核线"})[0] is None
        assert first["status"] == "待复核"

        # 下一班腾出一个工位后，原待办重新提交即可核销。
        second["复核位"] = ""
        second["status"] = "待复核"
        second["核验申请时间"] = "2026-11-29T10:00"
        retried, msg = voucher.run_action(first["id"], "核销领料", {"领料线": "复核线"})
        assert retried is not None, msg
        assert retried["复核位"] == "REV-1"

    def test_sweep_settles_earliest_arrival_with_available_seat(self, env):
        _, _, voucher, _ = env
        first, second = self._two_review_candidates(env)
        settled = voucher.settle_queue(config_id=second["关联阈值配置"])
        # 甲桶到线更早，但复核位按申请顺序只能给乙桶。
        assert [(row["桶号"], row["复核位"]) for row in settled] == [("乙桶", "REV-1")]
        assert first["status"] == "待复核"


class TestFilterSettlement:
    def test_regular_line_settles_voucher_and_writes_receipt(self, env):
        extract, _, voucher, _ = env
        filter_svc = service_for("filter_station")
        batch = _extract(extract, "18.0%")
        entry = _voucher(voucher, batch["id"], "常规桶", "200")

        receipt, missing = filter_svc.create_entry({
            "滤网目数": "200目", "过滤温度": "35°C", "过滤时长": "45min",
            "关联采收批次": batch["id"],
        })
        assert receipt is not None, missing
        done, msg = filter_svc.run_action(
            receipt["id"], "记录过滤", {"领料凭证": entry["id"], "领料线": "常规线"})
        assert done is not None, msg
        assert done["过线核销"] == "已核销"
        assert done["适用阈值"] == "20.0%"
        assert done["实际采收读数"] == "18.0%"
        assert entry["status"] == "已核销"

    def test_review_line_settles_review_voucher(self, env):
        extract, _, voucher, _ = env
        filter_svc = service_for("filter_station")
        batch = _extract(extract, "21.0%")
        entry = _voucher(voucher, batch["id"], "乙桶", "280")

        receipt, _ = filter_svc.create_entry({
            "滤网目数": "200目", "过滤温度": "35°C", "过滤时长": "45min",
            "关联采收批次": batch["id"],
        })
        done, msg = filter_svc.run_action(
            receipt["id"], "记录过滤", {"领料凭证": entry["id"], "领料线": "复核线"})
        assert done is not None, msg
        assert done["领料线"] == "复核线"
        assert entry["status"] == "已核销"
        assert entry["复核位"] == "REV-1"

    def test_review_voucher_cannot_use_regular_line(self, env):
        extract, _, voucher, _ = env
        filter_svc = service_for("filter_station")
        batch = _extract(extract, "21.0%")
        entry = _voucher(voucher, batch["id"], "乙桶")
        receipt, _ = filter_svc.create_entry({
            "滤网目数": "200目", "过滤温度": "35°C", "过滤时长": "45min",
            "关联采收批次": batch["id"],
        })
        rejected, msg = filter_svc.run_action(
            receipt["id"], "记录过滤", {"领料凭证": entry["id"], "领料线": "常规线"})
        assert rejected is None
        assert "复核线" in msg
        assert entry["status"] == "待复核"

    def test_same_voucher_cannot_be_settled_twice(self, env):
        extract, _, voucher, _ = env
        filter_svc = service_for("filter_station")
        batch = _extract(extract, "18.0%")
        entry = _voucher(voucher, batch["id"], "常规桶")
        receipt, _ = filter_svc.create_entry({
            "滤网目数": "200目", "过滤温度": "35°C", "过滤时长": "45min",
            "关联采收批次": batch["id"],
        })
        filter_svc.run_action(receipt["id"], "记录过滤", {"领料凭证": entry["id"]})

        second, _ = filter_svc.create_entry({
            "滤网目数": "200目", "过滤温度": "35°C", "过滤时长": "45min",
            "关联采收批次": batch["id"],
        })
        rejected, msg = filter_svc.run_action(
            second["id"], "记录过滤", {"领料凭证": entry["id"]})
        assert rejected is None
        assert "已核销" in msg
