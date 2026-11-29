"""过滤工段领域服务：承接采收批次，执行过滤处理，上游采收批次必须已确认。

过线领料必须凭分流领料凭证：常规线核销常规凭证，复核线核销已取得复核位的
复核凭证；凭证上的阈值和实际读数随过滤回执一起留存，供事后复核原值。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class FilterStationService(BaseModuleService):
    MODULE = "filter_station"
    ENTITY = "过滤记录"
    OPERATION_TERM = "记录过滤"
    LIST_FIELDS = [
        "滤网目数", "过滤温度", "过滤时长", "杂质含量", "关联采收批次",
        "领料凭证", "领料线", "过线核销", "适用阈值", "实际采收读数", "读数来源",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["滤网目数", "过滤温度", "过滤时长", "关联采收批次"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"记录过滤": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def validate_create(self, values: dict[str, Any]) -> tuple[bool, str]:
        extract_id = values.get("关联采收批次")
        if extract_id is not None:
            try:
                eid = int(extract_id)
            except (ValueError, TypeError):
                return False, f"关联采收批次 ID 无效：{extract_id}"
            if not store.exists("honey_extract", eid):
                return False, f"关联采收批次 {eid} 不存在或已被撤回"

        voucher_id = values.get("领料凭证")
        if voucher_id:
            voucher, error = self.validate_voucher(voucher_id, extract_id)
            if voucher is None:
                return False, error
        return True, ""

    def apply_action(
        self,
        entry: dict[str, Any],
        action: str,
        values: dict[str, Any] | None = None,
    ) -> str:
        if action == "记录过滤":
            # 领料凭证可在登记时录入，也可在动作里补录；两者都走同一套核销。
            return self.validate_action_values(entry, values or {})
        return ""

    def validate_action(self, entry: dict[str, Any], action: str) -> tuple[bool, str]:
        if action == "记录过滤":
            extract_id = entry.get("关联采收批次")
            if extract_id is not None:
                try:
                    eid = int(extract_id)
                except (ValueError, TypeError):
                    return False, f"关联采收批次 ID 无效：{extract_id}"
                if not store.exists_confirmed("honey_extract", eid):
                    return False, f"关联采收批次 {eid} 未确认，请先确认采收批次后再过滤"
        return True, ""

    def validate_voucher(
        self,
        voucher_id: Any,
        extract_id: Any,
        line: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """领料凭证必须存在、指向同一采收批次，且未核销才可过线。"""
        voucher = None
        number = str(voucher_id or "").strip()
        if number in ("", "None"):
            return None, "请选择分流领料凭证后再过线"
        if number.startswith("SPLIT-"):
            voucher = next(
                (row for row in store.rows("split_voucher")
                 if str(row.get("凭证编号")) == number),
                None,
            )
            vid: Any = number
        else:
            try:
                vid = int(number)
            except (ValueError, TypeError):
                return None, f"领料凭证 ID 无效：{voucher_id}"
            voucher = store.find("split_voucher", vid)
        if voucher is None or voucher.get("status") == "已撤回":
            return None, f"分流领料凭证 {vid} 不存在或已被撤回"
        if str(voucher.get("关联采收批次")) != str(extract_id):
            return None, f"分流领料凭证 {vid} 不属于采收批次 {extract_id}"
        if str(voucher.get("分流结论")) == "暂缓" or voucher.get("status") == "已暂缓":
            return None, f"分流领料凭证 {vid} 已暂缓，数据修正后重新分流才能领料"
        if voucher.get("status") == "已核销":
            return None, f"分流领料凭证 {vid} 已核销，不能重复领料"

        expected = "复核线" if str(voucher.get("分流结论")) == "复核" else "常规线"
        if line and line != expected:
            return None, f"分流领料凭证 {vid} 只能走{expected}，不能从{line}领料"
        return voucher, ""

    def settle_receipt(self, entry: dict[str, Any], values: dict[str, Any]) -> str:
        """过线核销：常规线直接核销，复核线需要复核位；凭证结论回写到过滤回执。"""
        values = dict(values or {})
        declared = str(values.get("领料线") or entry.get("领料线") or "").strip()
        voucher, error = self.validate_voucher(
            values.get("领料凭证") or entry.get("领料凭证"),
            entry.get("关联采收批次"),
            declared or None,
        )
        if voucher is None:
            return error

        from app.services.split_voucher import SplitVoucherService
        line = "复核线" if str(voucher.get("分流结论")) == "复核" else "常规线"
        settled, message = SplitVoucherService().run_action(
            int(voucher["id"]), "核销领料", {"领料线": line},
        )
        if settled is None:
            return message

        settled["过滤回执"] = str(entry.get("id") or "")
        entry["领料凭证"] = str(settled.get("凭证编号") or "")
        entry["领料线"] = line
        entry["过线核销"] = "已核销"
        entry["适用阈值"] = str(settled.get("适用阈值") or "")
        entry["实际采收读数"] = str(settled.get("实际采收读数") or "")
        entry["读数来源"] = str(settled.get("读数来源") or "原值")
        return ""

    def validate_action_values(self, entry: dict[str, Any], values: dict[str, Any]) -> str:
        """记录过滤时可选择直接出示/引用领料凭证并过线核销。"""
        raw = str(values.get("领料凭证") or "").strip()
        if not raw and not str(entry.get("领料凭证") or "").strip():
            return ""
        if str(entry.get("过线核销")) == "已核销":
            return "过滤回执已过线核销，不能重复领料"
        staged = dict(entry)
        staged.update({key: value for key, value in values.items() if key in self.LIST_FIELDS})
        error = self.settle_receipt(staged, values).strip()
        if error:
            return error
        entry.update(staged)
        return ""
