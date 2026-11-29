"""采收读数解析：把「19.9%」「20.0%」「18」这类文本统一成可比较的数值和单位。

分流判断必须同时看数值和单位：缺少单位的读数不能直接参与阈值比较，
否则 18 与 18% 会被当成同一件事放行。
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

_NUMBER = re.compile(r"^[+-]?\d+(?:\.\d+)?$")

DEFAULT_SHIFT = "默认班次"


def parse_percent(raw: Any) -> tuple[Decimal | None, str]:
    """解析百分数文本。返回 (数值, 单位)；单位为空串表示缺单位，数值为 None 表示无法识别。"""
    if raw is None:
        return None, ""
    text = str(raw).strip().replace("％", "%").replace(" ", "")
    if not text:
        return None, ""
    unit = "%" if text.endswith("%") else ""
    number = text[:-1] if unit else text
    if not _NUMBER.match(number):
        return None, ""
    try:
        return Decimal(number), unit
    except InvalidOperation:
        return None, ""


def format_percent(value: Decimal) -> str:
    """阈值和读数统一保留一位小数，19.9% 与 20.0% 不会因为尾零被写成 20%。"""
    return f"{value:.1f}%"


def truthy(raw: Any) -> bool:
    return str(raw).strip().lower() in {"1", "true", "是", "需复测", "yes"}


def reading_of(entry: dict[str, Any] | None) -> dict[str, Any]:
    """取采收批次当前生效的含水率读数。

    复测值（复测含水率 + 复测单位）有效时覆盖原值，原值保留在 source 里，
    供已开工的过滤回执复核历史。
    """
    if entry is None:
        return {"value": None, "unit": "", "source": "", "text": ""}

    retest_value, retest_unit = parse_percent(entry.get("复测含水率"))
    override_unit = str(entry.get("复测单位") or "").strip().replace("％", "%")
    if retest_value is not None and override_unit:
        return {
            "value": retest_value,
            "unit": override_unit,
            "source": "复测值",
            "text": f"{retest_value.normalize():f}{override_unit}",
        }

    value, unit = parse_percent(entry.get("含水率"))
    return {
        "value": value,
        "unit": unit,
        "source": str(entry.get("读数来源") or "").strip() or "原值",
        "text": str(entry.get("含水率") or "").strip(),
    }


def shift_of(entry: dict[str, Any] | None) -> str:
    if entry is None:
        return DEFAULT_SHIFT
    return str(entry.get("采收班次") or "").strip() or DEFAULT_SHIFT


def source_of(entry: dict[str, Any] | None) -> str:
    if entry is None:
        return ""
    for field in ("蜜源", "备注说明"):
        value = str(entry.get(field) or "").strip()
        if value:
            return value
    return ""
