"""课程组跟单待办领域服务：每门课每学期只有一处跟单责任。

待办随批次受理、调组和中断同步变化。旧组重新打开原批次时，
从待办的跟单班组、接续人和状态就能看出课程仍由本组下单，
还是已经转到新组继续办理。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services import purchase_registry as registry
from app.store import store


class FollowUpTodoService(BaseModuleService):
    MODULE = "follow_up_todo"
    ENTITY = "跟单待办"
    OPERATION_TERM = "开始办理"
    LIST_FIELDS = [
        "待办编号", "课程", "订购学期", "跟单班组", "跟单教师",
        "关联回执", "订单编号", "接续人", "接续说明", "未完成原因", "更新时间",
    ]
    REQUIRED_FIELDS = ["课程", "订购学期"]
    STATUS_ORDER = ["待办理", "办理中", "已转组", "已中断", "已办结"]
    ACTION_RULES = {"开始办理": "办理中", "确认办结": "已办结"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        course = str(values.get("课程", "") or "").strip()
        semester = str(values.get("订购学期", "") or "").strip()
        if not course or not semester:
            return None, [field for field in ["课程", "订购学期"] if not values.get(field)]
        with registry.ORDER_LOCK:
            existing = registry.active_todo(course, semester)
            if existing is not None:
                raise ValueError(
                    f"跟单责任重复：{course} 在 {semester} 学期已有跟单待办 "
                    f"{existing.get('待办编号', '')}（跟单班组 {existing.get('跟单班组', '')}）"
                )
            entry, missing = super().create_entry(values)
            if entry is None:
                return None, missing
            entry["待办编号"] = registry.next_sequence(
                self._rows_excluding(entry), "GD")
            entry["status"] = "待办理"
            entry["pending"] = True
            entry["接续人"] = str(values.get("跟单教师", "") or "").strip()
            entry["接续说明"] = str(values.get("接续说明", "") or "")
            entry["未完成原因"] = str(values.get("未完成原因", "") or "")
            entry["更新时间"] = registry.now_text()
            return entry, []

    def _rows_excluding(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            row for row in store.rows(self.MODULE)
            if registry.row_id(row) != registry.row_id(entry)
        ]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "开始办理":
            if entry.get("status") not in ("待办理", "已转组", "已中断"):
                return None, f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，不可开始办理"
        if action == "确认办结":
            if entry.get("status") not in ("办理中", "待办理", "已转组", "已中断"):
                return None, f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，不可重复办结"

        result, message = super().run_action(entry_id, action)
        if result is not None:
            result["更新时间"] = registry.now_text()
            if action == "确认办结":
                result["未完成原因"] = ""
                result["接续说明"] = str(result.get("接续说明", "") or "") or "跟单已完成"
        return result, message
