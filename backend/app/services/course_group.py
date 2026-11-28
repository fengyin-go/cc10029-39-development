"""课程组编排领域服务：课程组登记、确认、调组和成员变动。

课程调组时，办理资格以「同一份订购批次回执」为准：
已受理的订单保持原编号，只把跟单责任交给新组；尚未下单的课程，
办理资格随课程转到新组，旧组不能再拿原批次下单。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services import purchase_registry as registry
from app.store import store


class CourseGroupService(BaseModuleService):
    MODULE = "course_group"
    ENTITY = "课程组"
    OPERATION_TERM = "确认建组"
    LIST_FIELDS = [
        "组名", "覆盖课程", "组长教师", "成员名单", "成立学期", "活动周期",
        "本期主题", "调组说明", "备注说明",
    ]
    REQUIRED_FIELDS = ["组名", "覆盖课程", "组长教师"]
    STATUS_ORDER = ["草稿", "待确认", "已建组", "已解散"]
    ACTION_RULES = {
        "确认建组": "已建组",
        "调整成员": "已建组",
        "课程调组": "已建组",
        "解散课程组": "已解散",
    }
    NEGATIVE_ACTIONS = []

    def execute(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        if action == "课程调组":
            return self._transfer(entry_id, values or {})
        if action == "调整成员":
            return self._adjust_members(entry_id, values or {})
        return self.run_action(entry_id, action)

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """执行动作。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action in ("调整成员", "课程调组"):
            if entry.get("status") != "已建组":
                return None, f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，只有已建组可以办理"
            return super().run_action(entry_id, action)

        # 解散课程组：已解散的不能再次解散
        if action == "解散课程组":
            if entry.get("status") == "已解散":
                return None, f"{self.ENTITY} {entry_id} 已是已解散状态"
            if entry.get("status") not in ("已建组", "草稿", "待确认"):
                return None, f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，不可解散"
            if self._active_todos(entry):
                return None, (
                    f"{self.ENTITY} {entry_id} 仍有未办结的跟单待办，"
                    "请先调组或办结后再解散"
                )

        return super().run_action(entry_id, action)

    # ------------------------------------------------------------------
    def _adjust_members(
        self, entry_id: int, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if entry.get("status") != "已建组":
            return None, f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，只有已建组可以调整成员"
        members = str(values.get("成员名单", "") or "").strip()
        if not members:
            return None, "调整成员需要填写成员名单"
        lead = str(values.get("组长教师", "") or "").strip()
        with registry.ORDER_LOCK:
            entry["成员名单"] = members
            if lead:
                entry["组长教师"] = lead
            result, message = super().run_action(entry_id, "调整成员")
            if result is not None:
                result["调组说明"] = f"成员名单已调整：{members}"
            return result, "课程组成员已调整"

    def _transfer(
        self, entry_id: int, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if entry.get("status") != "已建组":
            return None, f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，只有已建组可以调组"
        course = str(values.get("课程", "") or "").strip()
        target = str(values.get("目标课程组", "") or "").strip()
        if not course:
            return None, "课程调组需要填写要调出的课程"
        if not target:
            return None, "课程调组需要填写目标课程组"
        semester = str(values.get("订购学期", "") or "").strip()
        successor = str(values.get("接续人", "") or "").strip()

        try:
            with registry.ORDER_LOCK:
                outcome = registry.transfer_course(
                    course=course,
                    source=entry,
                    target=target,
                    semester=semester,
                    successor=successor,
                )
                entry["调组说明"] = str(outcome.get("生效说明", ""))
                entry["最近调组课程"] = course
                entry["目标课程组"] = str(outcome.get("目标课程组", ""))
                entry["接续人"] = str(outcome.get("接续人", ""))
                entry["pending"] = True
                entry["abnormal"] = False
                result = entry
        except ValueError as error:
            return None, str(error)

        return result, str(outcome.get("生效说明", "课程已调组"))

    # ------------------------------------------------------------------
    def _active_todos(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        name = str(entry.get("组名", "")).strip()
        return [
            row for row in store.rows("follow_up_todo")
            if str(row.get("跟单班组", "")).strip() == name
            and row.get("status") in registry.ACTIVE_TODO_STATUSES
        ]

    def transfer_course(self, course: str, target: str, **kwargs: Any) -> dict[str, Any]:
        """供其他模块（申购册、批量回执）复用的调组入口。"""
        with registry.ORDER_LOCK:
            owner = registry.course_owner(course, kwargs.get("semester", ""))
            if owner is None:
                raise ValueError(f"调组失败：{course} 当前没有归属的课程组")
            return registry.transfer_course(
                course=course,
                source=owner,
                target=target,
                semester=str(kwargs.get("semester", "") or ""),
                successor=str(kwargs.get("successor", "") or ""),
            )
