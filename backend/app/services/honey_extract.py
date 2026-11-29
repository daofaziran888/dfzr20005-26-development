"""蜂蜜采收领域服务：采收前需检查蜂群是否有活跃病害防治记录（休药期内），确保蜂蜜安全。采收批次进入加工链起点。

采收确认时的含水率读数会作为下游过滤分流的依据；读数有误时用「更新读数」登记，
复测值单独保存，保留原值供已开工的过滤回执复核。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.reading import parse_percent, truthy
from app.store import store


class HoneyExtractService(BaseModuleService):
    MODULE = "honey_extract"
    ENTITY = "采收批次"
    OPERATION_TERM = "登记采收"
    LIST_FIELDS = [
        "采收日期", "蜜脾数量", "含水率", "波美度", "采收班次", "蜜源",
        "复测含水率", "复测单位", "复测需复核",
        "关联蜂群", "关联蜂场", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["采收日期", "蜜脾数量", "含水率", "关联蜂群", "关联蜂场"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "登记采收": "已确认",
        "提交确认": "待确认",
        "更新读数": "已确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def validate_create(self, values: dict[str, Any]) -> tuple[bool, str]:
        colony_id = values.get("关联蜂群")
        apiary_id = values.get("关联蜂场")

        if colony_id is not None:
            try:
                cid = int(colony_id)
            except (ValueError, TypeError):
                return False, f"关联蜂群 ID 无效：{colony_id}"
            if not store.exists("colony", cid):
                return False, f"关联蜂群 {cid} 不存在或已被撤回"

        if apiary_id is not None:
            try:
                aid = int(apiary_id)
            except (ValueError, TypeError):
                return False, f"关联蜂场 ID 无效：{apiary_id}"
            if not store.exists("apiary_site", aid):
                return False, f"关联蜂场 {aid} 不存在或已被撤回"

        return True, ""

    def validate_action(self, entry: dict[str, Any], action: str) -> tuple[bool, str]:
        if action in ("登记采收", "提交确认"):
            colony_id = entry.get("关联蜂群")
            apiary_id = entry.get("关联蜂场")

            if colony_id is not None:
                try:
                    cid = int(colony_id)
                except (ValueError, TypeError):
                    return False, f"关联蜂群 ID 无效：{colony_id}"
                if not store.exists_confirmed("colony", cid):
                    return False, f"关联蜂群 {cid} 未确认，请先确认蜂群"

                # 检查休药期 - 是否有活跃的病害防治记录
                active_treatments = store.get_active_treatments("disease_ctrl", cid)
                if active_treatments:
                    treatment_ids = [str(t["id"]) for t in active_treatments]
                    return False, (
                        f"蜂群 {cid} 仍有活跃的病害防治记录（ID: {', '.join(treatment_ids)}），"
                        f"尚在休药期内，禁止采收蜂蜜。请等待休药期满后再登记采收"
                    )

            if apiary_id is not None:
                try:
                    aid = int(apiary_id)
                except (ValueError, TypeError):
                    return False, f"关联蜂场 ID 无效：{apiary_id}"
                if not store.exists_confirmed("apiary_site", aid):
                    return False, f"关联蜂场 {aid} 未确认，请先确认蜂场"

            reading_value, _ = parse_percent(entry.get("含水率"))
            if reading_value is None:
                return False, f"含水率无法识别：{entry.get('含水率')}"

            retest_value, _ = parse_percent(entry.get("复测含水率"))
            if str(entry.get("复测含水率") or "").strip() and retest_value is None:
                return False, f"复测含水率无法识别：{entry.get('复测含水率')}"

        if action == "更新读数":
            if entry.get("status") != "已确认":
                return False, "只有已确认的采收批次可以更正读数"
        return True, ""

    def apply_action(
        self,
        entry: dict[str, Any],
        action: str,
        values: dict[str, Any] | None = None,
    ) -> str:
        if action != "更新读数":
            return ""
        values = dict(values or {})

        original = values.get("含水率")
        if original is not None and str(original).strip():
            entry["含水率"] = str(original).strip()

        retest = values.get("复测含水率")
        unit = str(values.get("复测单位") or "").strip().replace("％", "%")
        if unit and unit != "%":
            return f"复测单位无效：{unit}"

        if retest is not None and str(retest).strip():
            number, embedded_unit = parse_percent(retest)
            if number is None:
                return f"复测含水率无法识别：{retest}"
            resolved_unit = unit or embedded_unit
            if not resolved_unit:
                return "复测含水率缺少单位，请同时登记复测单位（%）"
            if resolved_unit != "%":
                return f"复测单位无效：{resolved_unit}"
            entry["复测含水率"] = str(number)
            entry["复测单位"] = "%"
            entry["读数来源"] = "复测值"
        if values.get("复测需复核") is not None:
            if truthy(values.get("复测需复核")):
                entry["复测需复核"] = "是"
            else:
                entry["复测需复核"] = "否"
        return ""
