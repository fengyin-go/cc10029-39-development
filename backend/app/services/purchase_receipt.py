"""批量订购回执领域服务：逐门课程说明受理情况、订单编号和跟单班组。

回执是课程组集中订购的唯一事实来源。两个课程组交接同一门课时，
也以同一张回执上的「跟单班组 / 接续人 / 受理情况」判断谁还有权继续办。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services import purchase_registry as registry
from app.store import store


class PurchaseReceiptService(BaseModuleService):
    MODULE = "purchase_receipt"
    ENTITY = "批量订购回执"
    OPERATION_TERM = "确认受理"
    LIST_FIELDS = [
        "回执编号", "申购册编号", "接手申购册编号", "批次编号", "课程",
        "订购学期", "教材名称", "订单编号", "受理情况", "跟单班组",
        "接续人", "未完成原因", "回执时间",
    ]
    REQUIRED_FIELDS = ["课程", "订购学期"]
    STATUS_ORDER = ["未受理", "已受理", "已转组", "已中断", "已办结"]
    ACTION_RULES = {"确认办结": "已办结"}
    NEGATIVE_ACTIONS = ["未受理"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "确认办结":
            if entry.get("status") != "已受理":
                return None, f"{self.ENTITY} {entry_id} 只有已受理的回执可以办结"
            with registry.ORDER_LOCK:
                result, message = super().run_action(entry_id, action)
                if result is not None:
                    todo = registry.active_todo(
                        str(entry.get("课程", "")),
                        str(entry.get("订购学期", "")),
                    )
                    # 课程调组后跟单责任已转给新组，旧组不能用旧回执替新组办结。
                    if (todo is not None
                            and str(todo.get("关联回执", "")).strip()
                            == str(entry.get("回执编号", "")).strip()):
                        todo["status"] = "已办结"
                        todo["pending"] = False
                        todo["更新时间"] = registry.now_text()
                        entry["受理情况"] = (
                            f"已办结（订单 {entry.get('订单编号', '')}）")
                return result, message

        return super().run_action(entry_id, action)

    @staticmethod
    def list_for_course(course: str, semester: str = "") -> list[dict[str, Any]]:
        """课程在某个学期的全部回执，供两个课程组核对同一份交接依据。"""
        return [
            row for row in store.rows("purchase_receipt")
            if str(row.get("课程", "")).strip() == str(course or "").strip()
            and (not semester
                 or str(row.get("订购学期", "")).strip() == str(semester or "").strip())
        ]
