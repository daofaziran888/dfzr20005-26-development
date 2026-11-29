"""分流领料凭证领域服务：采收确认后按当班阈值判定常规线/复核线，领料时实际核销。

一条凭证对应「同一桶 + 同一份液量」，最多进入一条可核销的过滤队列；
常规线直接放行，复核线必须按核验申请先后取得当班复核工位并通过复核才能核销。
已开工的过滤回执锁定原读数，复测值只影响尚未开工的待办。
"""
from __future__ import annotations

import re
from typing import Any

from app.services.base import BaseModuleService
from app.services.reading import (
    DEFAULT_SHIFT,
    format_percent,
    parse_percent,
    reading_of,
    source_of,
    truthy,
)
from app.store import store

OPEN_STATUSES = ("待复核", "待领料")
LINE_ORDER = ("到线时间", "核验申请时间", "id")
QUEUE_ORDER = ("核验申请时间", "id")


def liquid_key(values: dict[str, Any]) -> str:
    """同一蜜源下同一桶同一份液量的唯一键，重名桶按蜜源区分。"""
    drum = str(values.get("桶号") or "").strip()
    if not drum:
        batch = str(values.get("关联采收批次") or "").strip()
        drum = f"采收{batch}"
    source = str(values.get("蜜源") or "").strip()
    lot = (
        str(values.get("液量") or "").strip()
        or str(values.get("份数") or "").strip()
        or "1份"
    )
    return f"{source}|{drum}|{lot}"


def _time_key(row: dict[str, Any], fields: tuple[str, ...]) -> tuple:
    return (
        *(str(row.get(field) or "9999-12-31T99:99") for field in fields),
        int(row.get("id", 0)),
    )


class SplitVoucherService(BaseModuleService):
    MODULE = "split_voucher"
    ENTITY = "分流领料凭证"
    OPERATION_TERM = "分流判定"
    LIST_FIELDS = [
        "凭证编号", "分流结论", "关联采收批次", "桶号", "蜜源", "班次",
        "液量", "液量单位", "领料量", "实际采收读数", "原采收读数", "适用阈值",
        "关联阈值配置", "复核位", "领料线", "核销时间", "核销说明",
        "到线时间", "核验申请时间", "复测需复核", "读数来源", "过滤回执",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["关联采收批次", "桶号", "液量"]
    STATUS_ORDER = ["待复核", "待领料", "已核销", "已暂缓", "已撤回"]
    ACTION_RULES = {
        "分流判定": "待复核",
        "到线报到": "待复核",
        "核销领料": "已核销",
        "暂缓处理": "已暂缓",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录", "暂缓处理"]

    # ------------------------------------------------------------------ 登记
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        values = dict(values)
        if not str(values.get("分流结论") or "").strip():
            # 结论由分流判定写入，占位以满足通用创建校验。
            values["分流结论"] = "待判定"
        values.pop("id", None)
        rows = store.rows(self.MODULE)
        if not str(values.get("凭证编号") or "").strip():
            next_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
            values["凭证编号"] = f"SPLIT-2026-{next_id:03d}"

        extract = self._extract(values.get("关联采收批次"))
        if extract is not None:
            if not str(values.get("班次") or "").strip():
                values["班次"] = str(extract.get("采收班次") or DEFAULT_SHIFT).strip()
            if not str(values.get("蜜源") or "").strip():
                values["蜜源"] = source_of(extract)
            if not str(values.get("关联阈值配置") or "").strip():
                # 出具凭证时锁定当班适用的阈值配置，之后配置调整不影响本凭证。
                config, _ = self._resolve_config(
                    {"班次": values["班次"], "蜜源": values["蜜源"]}, extract)
                if config is not None:
                    values["关联阈值配置"] = str(
                        config.get("登记编号") or config.get("id") or "")

        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing

        # 采收确认后立即判定分流，凭证出具时即带结论。
        if str(entry.get("分流结论")) == "待判定":
            entry["分流结论"] = ""
        error = self._judge(entry)
        if error:
            # 分流用的基础数据不完整时也出具凭证，明确记为暂缓，修正后可继续办理。
            self._defer(entry, error)
        self._sync_status(entry)
        return entry, []

    def validate_create(self, values: dict[str, Any]) -> tuple[bool, str]:
        extract = self._extract(values.get("关联采收批次"))
        if extract is None or extract.get("status") == "已撤回":
            return False, f"关联采收批次 {values.get('关联采收批次')} 不存在或已被撤回"
        if extract.get("status") != "已确认":
            return False, f"关联采收批次 {values.get('关联采收批次')} 尚未确认，不能出具分流领料凭证"

        key = liquid_key(values)
        for row in store.rows(self.MODULE):
            if row.get("status") == "已撤回":
                continue
            # 老凭证可能没写蜜源，按桶号 + 液量兜底比较。
            same = liquid_key(row) == key
            if not same and not str(row.get("蜜源") or "").strip():
                same = liquid_key({**row, "蜜源": values.get("蜜源")}) == key
            if same:
                return False, (
                    f"桶 {values.get('桶号')} 的同一份液量已有凭证"
                    f"（{row.get('凭证编号')}，{row.get('status')}），"
                    f"不能重复领料；复测请在该凭证上办理"
                )
        return True, ""

    # ------------------------------------------------------------------ 动作
    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if action == "分流判定":
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            ok, msg = self.validate_action(entry, action)
            if not ok:
                return None, msg
            started = self._started(entry)
            error = self._judge(entry)
            if error:
                return None, error
            self._sync_status(entry)
            if started:
                return entry, (
                    f"过滤回执已开工，复核保留原读数 {entry.get('实际采收读数')}"
                    f" 与适用阈值 {entry.get('适用阈值')}"
                )
            return entry, f"{self.ENTITY}已分流判定"
        if action == "到线报到":
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            ok, msg = self.validate_action(entry, action)
            if not ok:
                return None, msg
            entry["到线时间"] = str((values or {}).get("到线时间") or "").strip() or "已到线旁"
            return entry, f"{self.ENTITY}已到线报到"
        return super().run_action(entry_id, action, values)

    def validate_action(self, entry: dict[str, Any], action: str) -> tuple[bool, str]:
        status = entry.get("status")
        if action == "分流判定":
            if status == "已核销":
                return False, f"凭证 {entry.get('凭证编号')} 已核销，复测不能重复增加领料量"
            if status == "已撤回":
                return False, f"凭证 {entry.get('凭证编号')} 已撤回，不能重新分流"
            if status == "已暂缓" and str(entry.get("领料量") or "").strip():
                return False, f"凭证 {entry.get('凭证编号')} 已领过料，不能重新分流"
        elif action == "到线报到":
            if status not in OPEN_STATUSES:
                return False, f"凭证当前状态为{status}，不能报到"
        elif action == "核销领料":
            if status == "已核销":
                return False, f"凭证 {entry.get('凭证编号')} 已核销，不能重复核销"
            if status not in OPEN_STATUSES:
                return False, f"凭证当前状态为{status}，不能核销领料"
        return True, ""

    def apply_action(
        self,
        entry: dict[str, Any],
        action: str,
        values: dict[str, Any] | None = None,
    ) -> str:
        values = dict(values or {})
        if action == "核销领料":
            return self._settle(entry, values)
        if action == "暂缓处理":
            entry["核销说明"] = (
                str(values.get("原因") or "").strip()
                or entry.get("核销说明")
                or "数据修正后重新提交"
            )
        return ""

    # ------------------------------------------------------------------ 分流判定
    def _judge(self, entry: dict[str, Any]) -> str:
        """已开工的过滤回执复核原值；未开工的待办才按最新读数重算。"""
        extract = self._extract(entry.get("关联采收批次"))
        if extract is None or extract.get("status") != "已确认":
            return f"关联采收批次 {entry.get('关联采收批次')} 未确认，不能分流"
        if not str(entry.get("班次") or "").strip():
            entry["班次"] = str(extract.get("采收班次") or DEFAULT_SHIFT).strip()
        if not str(entry.get("蜜源") or "").strip():
            entry["蜜源"] = source_of(extract)

        # 过滤回执已开工：分流结论和读数定格，复测只在原值上复核，不重算。
        if self._started(entry):
            entry["原采收读数"] = str(
                entry.get("原采收读数") or entry.get("实际采收读数") or ""
            )
            return ""

        # 数据修正后重新分流：清掉上次暂缓时的结论，避免旧结论残留。
        previous = str(entry.get("分流结论") or "")
        if str(entry.get("status")) == "已暂缓" and previous == "暂缓":
            entry["分流结论"] = ""

        reading = reading_of(extract)
        if (
            str(entry.get("实际采收读数") or "").strip()
            and not str(entry.get("原采收读数") or "").strip()
            and entry.get("读数来源") == "原值"
        ):
            entry["原采收读数"] = str(entry.get("实际采收读数"))
        entry["实际采收读数"] = ""
        entry["读数来源"] = reading["source"]
        entry["复核位"] = ""
        if reading["source"] == "复测值":
            entry["复测需复核"] = "否"

        if reading["value"] is None:
            self._defer(entry, f"采收批次 {entry.get('关联采收批次')} 的含水率无法识别或缺少单位")
            return ""
        if not reading["unit"]:
            self._defer(entry, f"采收批次 {entry.get('关联采收批次')} 的含水率缺少单位")
            return ""
        entry["实际采收读数"] = format_percent(reading["value"])
        needs_retest = truthy(entry.get("复测需复核")) or truthy(extract.get("复测需复核"))
        if needs_retest:
            entry["复测需复核"] = "是"
        if needs_retest and reading["source"] != "复测值":
            # 缺复测结果时明确去向：进入复核待办，复测补录前不能核销。
            entry["分流结论"] = "复核"
            entry["核销说明"] = "缺少复测结果，暂缓处理；补录复测值后重新分流"
            return ""

        config, reason = self._resolve_config(entry, extract)
        if config is None:
            self._defer(entry, reason)
            return ""

        threshold, threshold_unit = parse_percent(config.get("阈值含水率"))
        if threshold is None or threshold_unit != "%":
            return self._defer(entry, f"当班阈值配置 {config.get('登记编号')} 无效")
        if reading["unit"] != threshold_unit:
            return self._defer(
                entry,
                f"实际读数单位 {reading['unit']} 与当班阈值单位 {threshold_unit} 不一致",
            )

        entry["适用阈值"] = format_percent(threshold)
        entry["关联阈值配置"] = str(config.get("登记编号") or config.get("id") or "")
        entry["分流结论"] = "复核" if reading["value"] >= threshold else "常规"
        return ""

    def _retest_pending(self, entry: dict[str, Any]) -> bool:
        if str(entry.get("读数来源")) == "复测值":
            return False
        if truthy(entry.get("复测需复核")):
            return True
        extract = self._extract(entry.get("关联采收批次")) or {}
        return truthy(extract.get("复测需复核"))

    @staticmethod
    def _defer(entry: dict[str, Any], reason: str) -> str:
        entry["分流结论"] = "暂缓"
        entry["核销说明"] = f"{reason}，暂缓处理；数据修正后可继续办理"
        return ""

    def _resolve_config(
        self,
        entry: dict[str, Any],
        extract: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        config_id = str(entry.get("关联阈值配置") or "").strip()
        if config_id:
            config = self._find_config(config_id)
            if config is not None:
                if config.get("status") != "已确认":
                    return None, f"阈值配置 {config_id} 未确认，不能作为分流依据"
                return config, ""

        shift = str(entry.get("班次") or extract.get("采收班次") or "").strip()
        source = str(entry.get("蜜源") or source_of(extract) or "").strip()
        if not shift:
            return None, f"采收批次 {entry.get('关联采收批次')} 未记录采收班次，不能判定适用阈值"
        if not source:
            return None, f"采收批次 {entry.get('关联采收批次')} 未记录蜜源，不能判定适用阈值"

        from app.services.split_config import SplitConfigService
        config = SplitConfigService().find_active(shift, source)
        if config is None:
            return None, f"班次 {shift} / 蜜源 {source} 没有已确认的分流阈值配置"
        return config, ""

    @staticmethod
    def _find_config(config_id: str) -> dict[str, Any] | None:
        return next(
            (
                row for row in store.rows("split_config")
                if str(row.get("登记编号")) == config_id
                or str(row.get("id")) == config_id
            ),
            None,
        )

    @staticmethod
    def _extract(extract_id: Any) -> dict[str, Any] | None:
        try:
            return store.find("honey_extract", int(extract_id))
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _started(entry: dict[str, Any]) -> bool:
        """过滤回执已开工：报到线时间、已有复核位或已领过料。"""
        return (
            bool(str(entry.get("到线时间") or "").strip())
            or bool(str(entry.get("复核位") or "").strip())
            or bool(str(entry.get("领料量") or "").strip())
        )

    @staticmethod
    def _sync_status(entry: dict[str, Any]) -> None:
        conclusion = str(entry.get("分流结论"))
        if conclusion == "常规":
            entry["status"] = "待领料"
            entry["pending"] = True
            entry["abnormal"] = False
        elif conclusion == "复核":
            entry["status"] = "待复核"
            entry["pending"] = True
            entry["abnormal"] = False
        else:
            entry["status"] = "已暂缓"
            entry["pending"] = False
            entry["abnormal"] = True

    # ------------------------------------------------------------------ 复核排队
    def _peers(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        config_id = str(entry.get("关联阈值配置") or "")
        return [
            row for row in store.rows(self.MODULE)
            if row.get("status") in OPEN_STATUSES
            and str(row.get("分流结论")) == "复核"
            and str(row.get("关联阈值配置") or "") == config_id
        ]

    def review_queue(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        """待复核队列：按核验申请时间先后，线旁到得早不改变次序。"""
        return sorted(self._peers(entry), key=lambda row: _time_key(row, QUEUE_ORDER))

    def wait_position(self, entry: dict[str, Any]) -> int:
        if str(entry.get("分流结论")) != "复核" or entry.get("status") not in OPEN_STATUSES:
            return 0
        for index, row in enumerate(self.review_queue(entry), start=1):
            if row.get("id") == entry.get("id"):
                return index
        return 0

    def _seat_capacity(self, entry: dict[str, Any]) -> int:
        from app.services.split_config import SplitConfigService
        config = self._find_config(str(entry.get("关联阈值配置") or ""))
        return SplitConfigService.seat_count(config) if config else 1

    def _occupied_seats(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            row for row in store.rows(self.MODULE)
            if row.get("status") == "已核销"
            and str(row.get("复核位") or "")
            and str(row.get("班次") or "") == str(entry.get("班次") or "")
        ]

    def review_via(self, entry: dict[str, Any]) -> tuple[bool, str]:
        """复核工位按申请先后放行；线旁到达时间只用于记录，不抢队列。"""
        queue = self.review_queue(entry)
        if not queue or queue[0].get("id") != entry.get("id"):
            ahead = queue[0] if queue else None
            who = ahead.get("凭证编号") if ahead else "其他凭证"
            return False, f"复核位按核验申请先后分配，{who} 的申请更早，请先核销该凭证"

        seats = self._seat_capacity(entry)
        if seats <= 0:
            return False, "当班没有复核工位，复核凭证只能暂缓处理"
        occupied = self._occupied_seats(entry)
        if len(occupied) >= seats:
            return False, f"当班复核工位（{seats} 个）已满，请等待或暂缓处理"
        entry["复核位"] = f"REV-{len(occupied) + 1}"
        return True, ""

    # ------------------------------------------------------------------ 核销
    def _settle(self, entry: dict[str, Any], values: dict[str, Any]) -> str:
        if str(entry.get("status")) == "已暂缓":
            return "凭证已暂缓，数据修正后重新分流才能领料"
        if str(entry.get("分流结论")) == "暂缓":
            return "凭证已暂缓，数据修正后重新分流才能领料"

        line = str(values.get("领料线") or "").strip()
        if not line:
            line = "复核线" if str(entry.get("分流结论")) == "复核" else "常规线"
        if line not in ("常规线", "复核线"):
            return f"未知领料线：{line}"

        if str(entry.get("分流结论")) == "复核":
            if line != "复核线":
                return "需要单独复核的凭证只能从复核线领料"
            # 已开工的回执按原值复核，不因后补复测而卡住。
            if not self._started(entry) and self._retest_pending(entry):
                return "缺少复测结果，补录复测值后重新分流才能领料"
            if str(entry.get("status")) == "待复核":
                # 复核线之前尚未报到；先按到线时间报到，复核位仍按申请顺序分配。
                entry["到线时间"] = str(values.get("到线时间") or "").strip() or "已到线旁"
            ok, msg = self.review_via(entry)
            if not ok:
                return msg
        else:
            entry["复核位"] = ""

        entry["领料线"] = line
        entry["领料量"] = f"{entry.get('液量')}{entry.get('液量单位') or ''}"
        entry["核销时间"] = str(values.get("核销时间") or "").strip() or "已现场核销"
        entry["核销说明"] = (
            f"{line}核销，阈值 {entry.get('适用阈值')}，"
            f"实际读数 {entry.get('实际采收读数')}（{entry.get('读数来源') or '原值'}）"
        )
        return ""

    def settle_queue(
        self,
        shift: str | None = None,
        source: str | None = None,
        config_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """过滤工段过线：按到线时间实际核销待领料凭证，复核线同时受工位约束。"""
        rows = [
            row for row in store.rows(self.MODULE)
            if row.get("status") in OPEN_STATUSES
            and (shift is None or str(row.get("班次") or "") == shift)
            and (source is None or str(row.get("蜜源") or "") == source)
            and (config_id is None or str(row.get("关联阈值配置") or "") == config_id)
        ]
        settled: list[dict[str, Any]] = []
        for row in sorted(rows, key=lambda item: _time_key(item, LINE_ORDER)):
            err = self._settle(row, {})
            if err:
                # 核销失败保留原待办，不占用复核位，可换下一班重新提交。
                continue
            row["status"] = "已核销"
            row["pending"] = False
            row["abnormal"] = False
            settled.append(dict(row))
        return settled

    def available_actions(self, entry: dict[str, Any]) -> list[str]:
        """按凭证状态给出可执行动作，页面据此隐藏不能再次核销的入口。"""
        status = entry.get("status")
        conclusion = str(entry.get("分流结论"))
        if status == "已核销":
            return []
        if status == "已撤回":
            return []
        if status == "已暂缓":
            # 数据修正后重新分流，从未领过料才放行。
            return ["分流判定", "暂缓处理", "撤回记录"]
        actions: list[str] = ["到线报到", "核销领料", "暂缓处理", "撤回记录"]
        return actions

    # ------------------------------------------------------------------ 查询视图
    def quality_gate(self, voucher_id: Any) -> dict[str, Any]:
        """过滤工段过线前查凭证：结论、阈值、读数、复核位和可领料性。"""
        text = str(voucher_id or "").strip()
        voucher = None
        if text.startswith("SPLIT-"):
            voucher = next(
                (row for row in store.rows(self.MODULE)
                 if str(row.get("凭证编号")) == text),
                None,
            )
        else:
            try:
                voucher = store.find(self.MODULE, int(text))
            except (ValueError, TypeError):
                voucher = None
        if voucher is None:
            return {"ok": False, "message": f"分流领料凭证 {text} 不存在或已归档"}
        conclusion = str(voucher.get("分流结论"))
        expected = "复核线" if conclusion == "复核" else "常规线" if conclusion == "常规" else ""
        blocking = ""
        if voucher.get("status") == "已核销":
            blocking = "该凭证已核销，不能重复领料"
        elif voucher.get("status") == "已暂缓":
            blocking = "该凭证已暂缓，需数据修正后重新分流"
        return {
            "ok": voucher.get("status") in OPEN_STATUSES,
            "blocking_reason": blocking,
            "凭证编号": voucher.get("凭证编号"),
            "分流结论": conclusion,
            "状态": voucher.get("status"),
            "适用阈值": voucher.get("适用阈值"),
            "实际采收读数": voucher.get("实际采收读数"),
            "读数来源": voucher.get("读数来源"),
            "领料线": expected,
            "复核位": voucher.get("复核位"),
            "复核位名额": (
                self._seat_capacity(voucher) - len(self._occupied_seats(voucher))
                if conclusion == "复核" else 0
            ),
            "排队名次": self.wait_position(voucher),
            "领料量": voucher.get("领料量"),
            "message": str(voucher.get("核销说明") or ""),
        }

    def queue_state(self, config_id: str) -> dict[str, Any]:
        """当班复核队列：谁在队首、工位占用和候补情况。"""
        config = self._find_config(config_id)
        seats = 0
        if config is not None:
            from app.services.split_config import SplitConfigService
            seats = SplitConfigService.seat_count(config)
        rows = [
            row for row in store.rows(self.MODULE)
            if row.get("status") in OPEN_STATUSES
            and str(row.get("分流结论")) == "复核"
            and str(row.get("关联阈值配置") or "") == str(config_id)
        ]
        ordered = sorted(rows, key=lambda row: _time_key(row, QUEUE_ORDER))
        occupied = [
            row for row in store.rows(self.MODULE)
            if row.get("status") == "已核销"
            and str(row.get("复核位") or "")
            and (config is None or str(row.get("班次") or "") == str(config.get("班次") or ""))
        ]
        remaining = max(seats - len(occupied), 0)
        queue = []
        for index, row in enumerate(ordered, start=1):
            queue.append({
                "id": row.get("id"),
                "凭证编号": row.get("凭证编号"),
                "桶号": row.get("桶号"),
                "实际采收读数": row.get("实际采收读数"),
                "核验申请时间": row.get("核验申请时间"),
                "到线时间": row.get("到线时间"),
                "wait_position": index,
                "可取得复核位": index == 1 and remaining > 0,
                "说明": (
                    "可进入复核位" if index == 1 and remaining > 0
                    else "等待前序凭证完成复核" if index > 1
                    else "当班复核工位已满，保留原待办等下一班"
                ),
            })
        return {
            "config_id": config_id,
            "seats": seats,
            "occupied": len(occupied),
            "remaining": remaining,
            "queue": queue,
        }
