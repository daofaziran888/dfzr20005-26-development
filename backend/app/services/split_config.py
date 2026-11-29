"""分流阈值配置：按班次和蜜源配置当班适用的采收含水率阈值与复核工位数。

过滤分流的所有结论都必须关联到一条已确认的当班配置，保证同一份采收读数
在不同班次、不同蜜源下不会用错阈值。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store
from app.services.reading import parse_percent


class SplitConfigService(BaseModuleService):
    MODULE = "split_config"
    ENTITY = "分流阈值配置"
    OPERATION_TERM = "确认配置"
    LIST_FIELDS = [
        "班次", "蜜源", "阈值含水率", "复核工位数",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["班次", "蜜源", "阈值含水率"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认配置": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def validate_create(self, values: dict[str, Any]) -> tuple[bool, str]:
        value, unit = parse_percent(values.get("阈值含水率"))
        if value is None:
            return False, f"阈值含水率无法识别：{values.get('阈值含水率')}"
        if unit != "%":
            return False, "阈值含水率必须带百分号单位，例如 20.0%"
        seats = self._seat_count(values.get("复核工位数"))
        if seats is None:
            return False, f"复核工位数必须是非负整数：{values.get('复核工位数')}"
        return True, ""

    def validate_action(self, entry: dict[str, Any], action: str) -> tuple[bool, str]:
        if action == "确认配置":
            value, unit = parse_percent(entry.get("阈值含水率"))
            if value is None or unit != "%":
                return False, "阈值含水率必须带百分号单位后才能确认"
            if self._seat_count(entry.get("复核工位数")) is None:
                return False, "复核工位数必须是非负整数后才能确认"
        return True, ""

    @staticmethod
    def _seat_count(raw: Any) -> int | None:
        if raw is None or str(raw).strip() == "":
            # 未填写时默认只有一个复核工位。
            return 1
        try:
            seats = int(float(str(raw).strip()))
        except (TypeError, ValueError):
            return None
        return seats if seats >= 0 else None

    @classmethod
    def seat_count(cls, entry: dict[str, Any]) -> int:
        return cls._seat_count(entry.get("复核工位数")) or 0

    def find_active(self, shift: str, source: str) -> dict[str, Any] | None:
        """查找某班次、某蜜源最新一条已确认配置。"""
        candidates = [
            row for row in store.rows(self.MODULE)
            if row.get("status") == "已确认"
            and str(row.get("班次", "")).strip() == str(shift).strip()
            and str(row.get("蜜源", "")).strip() == str(source).strip()
        ]
        return candidates[-1] if candidates else None
