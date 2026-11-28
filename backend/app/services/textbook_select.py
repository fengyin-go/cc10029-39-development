"""教材选用领域服务：选用单登记、审核、订购，含跨学期教材冲突检测。

按选用单逐笔订购和按课程组集中订购共用 purchase_registry 里的订单索引：
同一课程 + 同一学期最多只有一笔订单，两个入口不会各下一单。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services import purchase_registry as registry
from app.store import store


class TextbookSelectService(BaseModuleService):
    MODULE = "textbook_select"
    ENTITY = "选用单"
    OPERATION_TERM = "审核选用"
    LIST_FIELDS = [
        "教材名称", "主编", "出版社", "适用课程", "选用理由", "选用学期",
        "审批结果", "订单编号", "备注说明",
    ]
    REQUIRED_FIELDS = ["教材名称", "主编", "出版社"]
    STATUS_ORDER = ["草稿", "待审核", "审核通过", "已订购"]
    ACTION_RULES = {"审核选用": "审核通过", "退回重选": "草稿", "确认订购": "已订购"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """创建选用单：同一课程 + 同一学期不能重复选用。"""
        course = str(values.get("适用课程", "") or "").strip()
        semester = str(values.get("选用学期", "") or "").strip()

        if course and semester:
            for row in store.rows("textbook_select"):
                if (str(row.get("适用课程", "")).strip() == course
                        and str(row.get("选用学期", "")).strip() == semester
                        and row.get("status") in ("审核通过", "待审核")):
                    raise ValueError(
                        f"教材冲突：{course} 在 {semester} 学期已有选用的教材"
                    )

        return super().create_entry(values)

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """执行动作，含状态约束和订单唯一性校验。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        # 确认订购：必须先审核通过
        if action == "确认订购":
            if entry.get("status") != "审核通过":
                return None, f"{self.ENTITY} {entry_id} 必须先审核通过，才能订购"

            course = str(entry.get("适用课程", "") or "").strip()
            semester = str(entry.get("选用学期", "") or "").strip()
            with registry.ORDER_LOCK:
                conflict = registry.existing_order(
                    course, semester,
                    exclude_textbook_id=registry.row_id(entry),
                )
                if conflict is not None:
                    owner = str(conflict.get("申购册编号", "") or conflict.get("跟单班组", "")
                                or conflict.get("回执编号", "") or "课程组批量订购").strip()
                    return None, (
                        f"订单重复：{course} 在 {semester} 学期已有订单 "
                        f"{registry.order_number_of(conflict)}（{owner}），"
                        "同一课程同一学期不能重复下单"
                    )
                order_no = entry.get("订单编号") or registry.allocate_order_no(
                    str(entry.get("选用学期", "") or "SQ"))
                result, message = super().run_action(entry_id, action)
                if result is not None:
                    result["订单编号"] = order_no
                    group = registry.course_owner(course, semester)
                    group_name = (
                        str((group or {}).get("组名", "")).strip()
                        or str(entry.get("跟单班组", "") or "").strip()
                        or "教材管理员"
                    )
                    teacher = str((group or {}).get("组长教师", "") or "").strip() or "教材管理员"
                    registry.ensure_todo(
                        course=course,
                        semester=semester,
                        group=group_name,
                        teacher=teacher,
                        order_no=order_no,
                        reason=f"{course}按选用单逐笔订购，订单 {order_no}",
                    )
                    result["跟单班组"] = group_name
                return result, f"{self.ENTITY}已确认订购，订单编号 {order_no}"

        return super().run_action(entry_id, action)
