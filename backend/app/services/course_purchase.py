"""课程组申购册领域服务：按课程组集中发起整组教材订购。

管理员在申购册里选中同一课程组下的一门或多门课，一次性生成整组订单。
每门课逐条落一张批量订购回执，说明受理情况、订单编号和跟单班组。
尚在重选的课程只回执「不产生订单」，不占用同组其他已审核通过课程的
办理资格。

同一课程 + 同一学期的回执只有一张：课程调组后，新组接手时在同一张
回执上续办，两组读到的是同一份批次回执，不会各自下一单。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services import purchase_registry as registry
from app.store import store


class CoursePurchaseService(BaseModuleService):
    MODULE = "course_purchase"
    ENTITY = "申购册"
    OPERATION_TERM = "发起整组订购"
    LIST_FIELDS = [
        "申购册编号", "申购册名称", "课程组", "覆盖课程", "订购学期",
        "经办教师", "跟单班组", "批次编号", "办理进度", "接续说明",
        "未完成原因", "备注说明",
    ]
    REQUIRED_FIELDS = ["课程组"]
    STATUS_ORDER = ["草稿", "待订购", "订购中", "已中断", "已完成"]
    ACTION_RULES = {
        "提交申购": "待订购",
        "发起整组订购": "订购中",
        "中断批次": "已中断",
        "恢复批次": "订购中",
    }
    NEGATIVE_ACTIONS = ["中断批次"]

    # ------------------------------------------------------------------
    # 登记
    # ------------------------------------------------------------------
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        group_ref = str(values.get("课程组", "") or "").strip()
        if not group_ref:
            return None, ["课程组"]
        group_row = registry.find_group(group_ref)
        if group_row is None:
            raise ValueError(f"申购册登记失败：课程组 {group_ref} 不存在")

        group_name = str(group_row.get("组名", "")).strip()
        semester = str(values.get("订购学期", "") or "").strip()
        requested = registry.split_courses(values.get("覆盖课程", ""))
        group_courses = registry.group_courses(group_row)
        if not requested:
            requested = group_courses

        foreign = [course for course in requested if course not in group_courses]
        if foreign:
            raise ValueError(
                f"申购册登记失败：{'、'.join(foreign)} 不在课程组「{group_name}」的覆盖课程内"
            )
        # 办理资格只有一处：课程如果已归别的课程组，本组不能建册受理。
        stolen = []
        for course in requested:
            owner = registry.course_owner(course, semester)
            owner_name = str((owner or {}).get("组名", "")).strip()
            if owner is not None and registry.row_id(owner) != registry.row_id(group_row):
                stolen.append(f"{course}（归{owner_name}）")
        if stolen:
            raise ValueError(
                f"申购册登记失败：{'、'.join(stolen)} 已由其他课程组负责，"
                "请先在课程组编排里调组"
            )

        register = super().create_entry({**values, "课程组": group_name})[0]
        assert register is not None
        register["申购册编号"] = registry.next_sequence(store.rows(self.MODULE), "SQ")
        register["申购册名称"] = (
            str(values.get("申购册名称", "") or "").strip()
            or f"{group_name}{semester or '本学期'}教材集中订购"
        )
        register["覆盖课程"] = registry.join_courses(requested)
        register["订购学期"] = semester
        register["经办教师"] = (
            str(values.get("经办教师", "") or "").strip()
            or registry.group_lead(group_row)
        )
        register["跟单班组"] = group_name
        register["批次编号"] = ""
        register["办理进度"] = f"已受理 0/{len(requested)} 门"
        register["已受理课程"] = ""
        register["未受理课程"] = registry.join_courses(requested)
        register["已转组课程"] = ""
        register["接续人"] = ""
        register["接续说明"] = "尚未发起整组订购"
        register["未完成原因"] = ""
        register["更新时间"] = registry.now_text()
        return register, []

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------
    def execute(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        if action in ("发起整组订购", "恢复批次"):
            return self._run_batch(entry_id, action, values or {})
        return self.run_action(entry_id, action)

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "提交申购":
            if entry.get("status") != "草稿":
                return None, (
                    f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，不可重复提交"
                )
            return super().run_action(entry_id, action)

        if action == "中断批次":
            if entry.get("status") != "订购中":
                return None, (
                    f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，"
                    "只有订购中的批次可以中断"
                )
            with registry.ORDER_LOCK:
                result, message = super().run_action(entry_id, action)
                assert result is not None
                self._mark_interrupted(entry)
                result["接续说明"] = self._resume_hint(entry)
                result["未完成原因"] = self._pending_reason(entry)
                return result, f"{message}，已受理订单保持原编号"

        if action == "发起整组订购":
            return self._run_batch(entry_id, action, {})

        return super().run_action(entry_id, action)

    # ------------------------------------------------------------------
    # 整组下单
    # ------------------------------------------------------------------
    def _run_batch(
        self, entry_id: int, action: str, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action == "发起整组订购" and entry.get("status") not in ("草稿", "待订购"):
            return None, (
                f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，"
                "不可重复发起；批次中断后请使用「恢复批次」"
            )
        if action == "恢复批次" and entry.get("status") != "已中断":
            return None, f"{self.ENTITY} {entry_id} 只有已中断的批次可以恢复"

        with registry.ORDER_LOCK:
            group_row = registry.find_group(entry.get("课程组"))
            group_name = (
                str((group_row or {}).get("组名", "")).strip()
                or str(entry.get("课程组", "")).strip()
            )
            semester = str(entry.get("订购学期", "") or "").strip()
            courses = registry.split_courses(entry.get("覆盖课程", ""))
            operator = str(values.get("经办教师", "") or entry.get("经办教师", "") or "").strip()
            if not operator:
                operator = registry.group_lead(group_row, "待指派")

            batch_no = str(entry.get("批次编号", "") or "").strip()
            if action == "恢复批次" and batch_no:
                pass
            else:
                batch_no = registry.next_batch_no()
                entry["批次编号"] = batch_no
            entry["经办教师"] = operator
            entry["跟单班组"] = group_name

            messages: list[str] = []
            for course in courses:
                _, note = self._process_course(
                    register=entry,
                    course=course,
                    semester=semester,
                    group_name=group_name,
                    group_row=group_row,
                    operator=operator,
                    batch_no=batch_no,
                )
                messages.append(note)

            registry.refresh_registers_for(courses, semester)
            registry.refresh_register(entry)
            entry["status"] = "已完成" if not entry.get("未受理课程") else "订购中"
            entry["pending"] = entry["status"] != "已完成"
            entry["abnormal"] = bool(entry.get("未受理课程"))
            if action == "恢复批次":
                # 恢复后的接续说明以「已受理课程仍用原编号、未受理课程给出接续人
                # 与未完成原因」为准，而不是把中断前的说明原样拼上去。
                entry["接续说明"] = self._resume_hint(entry, "恢复后进度")
            verb = "恢复" if action == "恢复批次" else "发起"
            summary = (
                f"{self.ENTITY} {entry.get('申购册编号')} 已{verb}整组订购"
                f"（批次 {batch_no}）：" + "；".join(messages)
            )
            return entry, summary

    def _process_course(
        self,
        *,
        register: dict[str, Any],
        course: str,
        semester: str,
        group_name: str,
        group_row: dict[str, Any] | None,
        operator: str,
        batch_no: str,
    ) -> tuple[dict[str, Any], str]:
        """处理单门课程：通过校验的下单，否则落一张不产生订单的回执。"""
        receipts = store.rows("purchase_receipt")
        receipt = self._course_receipt(course, semester)
        if receipt is None:
            receipt = {
                "id": max((registry.row_id(row) for row in receipts), default=0) + 1,
                "pending": True,
                "abnormal": False,
                "原申购册编号": str(register.get("申购册编号", "") or ""),
                "原申购册": str(register.get("申购册名称", "") or ""),
                "关联申购册": str(register.get("申购册编号", "") or ""),
                "接手申购册编号": "",
                "订单编号": "",
                "接续人": "",
                "未完成原因": "",
                "更新时间": registry.now_text(),
            }
            receipt["回执编号"] = registry.next_sequence(receipts, "HZ")
            receipts.append(receipt)
        else:
            self._attach_register(receipt, register)

        receipt["课程"] = course
        receipt["订购学期"] = semester
        receipt["回执时间"] = registry.now_text()
        receipt["更新时间"] = registry.now_text()

        # 课程可能已被调组：旧组重新打开原批次时，只能显示交接结果，
        # 不能再用原批次替新组下单，也不能把跟单责任拉回旧组。
        # 因此调组判断必须放在写入本批次信息之前。
        owner_row = registry.course_owner(course, semester)
        owner_name = str((owner_row or {}).get("组名", "")).strip() or group_name
        if owner_name != group_name:
            successor = registry.group_lead(owner_row, "待指派")
            order_no = str(receipt.get("订单编号", "") or "").strip()
            receipt["跟单班组"] = owner_name
            receipt["接续人"] = successor
            if order_no:
                receipt["status"] = "已受理"
                receipt["受理情况"] = (
                    f"已受理（订单 {order_no}），跟单已转至{owner_name}，接续人{successor}")
                receipt["未完成原因"] = ""
                receipt["接续说明"] = (
                    f"{course}订单已受理（{order_no}），跟单责任已转至{owner_name}，"
                    f"接续人{successor}")
                receipt["备注说明"] = receipt["接续说明"]
                receipt["pending"] = True
                receipt["abnormal"] = False
                registry.ensure_todo(
                    course=course, semester=semester, group=owner_name,
                    teacher=successor, receipt_no=str(receipt.get("回执编号", "")),
                    register_no=str(register.get("申购册编号", "")),
                    order_no=order_no, transferred=True, reason=receipt["接续说明"],
                )
                return receipt, (
                    f"{course}订单 {order_no} 保持原编号，跟单已转至{owner_name}")

            receipt["status"] = "已转组"
            receipt["订单编号"] = ""
            receipt["受理情况"] = f"已转组，由{owner_name}接续办理（接续人{successor}）"
            receipt["未完成原因"] = (
                f"{course}已调组至{owner_name}，原批次不再受理，由{owner_name}接续下单")
            receipt["接续说明"] = receipt["未完成原因"]
            receipt["备注说明"] = receipt["未完成原因"]
            receipt["pending"] = True
            receipt["abnormal"] = False
            registry.ensure_todo(
                course=course, semester=semester, group=owner_name,
                teacher=successor, receipt_no=str(receipt.get("回执编号", "")),
                register_no=str(register.get("申购册编号", "")),
                order_no="", transferred=True, reason=receipt["未完成原因"],
            )
            return receipt, f"{course}已转组，由{owner_name}接续办理"

        receipt["申购册"] = str(register.get("申购册名称", "") or "")
        receipt["批次编号"] = batch_no
        receipt["经办教师"] = operator
        receipt["跟单班组"] = group_name

        # 已受理的课程恢复时沿用原订单编号；选用单之后的变化不影响订单。
        order_no = str(receipt.get("订单编号", "") or "").strip()
        if order_no:
            # 中断恢复：已受理的课程保持原订单编号。选用单之后即使被
            # 退回重选，也不能把已经受理的订单抹掉。
            selection = registry.approved_selection(course, semester) or {}
            receipt["status"] = "已受理"
            receipt["受理情况"] = f"已受理（订单 {order_no}），恢复后沿用原订单编号"
            receipt["接续人"] = operator
            receipt["未完成原因"] = ""
            receipt["接续说明"] = (
                f"{course}订单已受理，订单编号 {order_no}，跟单班组{group_name}")
            receipt["备注说明"] = receipt["接续说明"]
            receipt["pending"] = True
            receipt["abnormal"] = False
            if selection:
                receipt["教材名称"] = str(selection.get("教材名称", "") or "").strip() or receipt.get("教材名称", "")
                receipt["选用单id"] = registry.row_id(selection)
                registry.mark_selection_ordered(
                    course, semester, order_no,
                    selection_id=registry.row_id(selection))
            registry.ensure_todo(
                course=course, semester=semester, group=group_name,
                teacher=operator, receipt_no=str(receipt.get("回执编号", "")),
                register_no=str(register.get("申购册编号", "")),
                order_no=order_no, reason=receipt["接续说明"],
            )
            return receipt, f"{course}沿用原订单 {order_no}"

        state, selection = registry.selection_state(course, semester)
        if state == "none":
            return self._reject(
                receipt, f"{course}尚未提交教材选用，不能下单",
                course, semester, group_name, operator), (
                f"{course}未产生订单（尚未提交教材选用）")
        if state == "pending":
            return self._reject(
                receipt, f"{course}的教材选用仍在审核中，不能下单",
                course, semester, group_name, operator), (
                f"{course}未产生订单（选用单待审核）")
        if state == "reselect":
            status = str((selection or {}).get("status", "") or "重选中")
            return self._reject(
                receipt,
                f"{course}尚在重选（选用单{status}），本批次不产生订单，"
                "也不占用其他课程资格",
                course, semester, group_name, operator), (
                f"{course}未产生订单（尚在重选）")

        selection = selection or {}
        receipt["教材名称"] = str(selection.get("教材名称", "") or "").strip()
        receipt["选用单id"] = registry.row_id(selection)

        conflict = registry.existing_order(
            course, semester,
            exclude_receipt_id=registry.row_id(receipt),
            exclude_textbook_id=registry.row_id(selection),
        )
        if conflict is not None:
            other_no = registry.order_number_of(conflict)
            return self._reject(
                receipt,
                f"{course}在 {semester} 学期已有订单 {other_no}，"
                "同一课程同一学期不能重复下单",
                course, semester, group_name, operator), (
                f"{course}未产生新订单（已存在订单 {other_no}）")

        order_no = registry.allocate_order_no(batch_no)
        receipt["订单编号"] = order_no
        receipt["status"] = "已受理"
        receipt["受理情况"] = f"已受理，订单编号 {order_no}"
        receipt["接续人"] = operator
        receipt["未完成原因"] = ""
        receipt["接续说明"] = (
            f"{course}订单已受理，跟单班组{group_name}，接续人{operator}")
        receipt["备注说明"] = receipt["接续说明"]
        receipt["pending"] = True
        receipt["abnormal"] = False
        registry.mark_selection_ordered(
            course, semester, order_no, selection_id=registry.row_id(selection))
        registry.ensure_todo(
            course=course, semester=semester, group=group_name,
            teacher=operator, receipt_no=str(receipt.get("回执编号", "")),
            register_no=str(register.get("申购册编号", "")),
            order_no=order_no, reason=receipt["接续说明"],
        )
        return receipt, f"{course}已受理（订单 {order_no}，跟单班组{group_name}）"

    def _reject(
        self,
        receipt: dict[str, Any],
        reason: str,
        course: str,
        semester: str,
        group_name: str,
        operator: str,
    ) -> dict[str, Any]:
        """落一张「不产生订单」的回执，并把待办指回课程组继续补正。"""
        receipt["订单编号"] = ""
        receipt["status"] = "未受理"
        receipt["受理情况"] = f"未受理：{reason}"
        receipt["未完成原因"] = reason
        receipt["接续人"] = operator
        receipt["接续说明"] = reason
        receipt["备注说明"] = reason
        receipt["pending"] = True
        receipt["abnormal"] = True
        registry.ensure_todo(
            course=course, semester=semester, group=group_name,
            teacher=operator, receipt_no=str(receipt.get("回执编号", "")),
            register_no=str(receipt.get("原申购册编号", "")),
            order_no="", transferred=False, reason=reason,
        )
        return receipt

    def _course_receipt(self, course: str, semester: str) -> dict[str, Any] | None:
        """同一课程 + 学期只有一张批量回执，两个课程组都读这一张。"""
        candidates = [
            row for row in store.rows("purchase_receipt")
            if str(row.get("课程", "")).strip() == course
            and str(row.get("订购学期", "")).strip() == semester
        ]
        if not candidates:
            return None
        return max(candidates, key=registry.row_id)

    def _attach_register(self, receipt: dict[str, Any], register: dict[str, Any]) -> None:
        register_no = str(register.get("申购册编号", "") or "").strip()
        associated = registry.split_courses(receipt.get("关联申购册", ""))
        if register_no and register_no not in associated:
            associated.append(register_no)
            if str(receipt.get("原申购册编号", "") or "").strip():
                receipt["接手申购册编号"] = register_no
                receipt["接手申购册"] = str(register.get("申购册名称", "") or "")
        receipt["关联申购册"] = registry.join_courses(associated)

    def _mark_interrupted(self, register: dict[str, Any]) -> None:
        """中断时把未受理课程标成已中断，保留接续人和未完成原因。"""
        semester = str(register.get("订购学期", "") or "")
        for course in registry.split_courses(register.get("覆盖课程", "")):
            receipt = self._course_receipt(course, semester)
            if receipt is None:
                continue
            if str(receipt.get("订单编号", "") or "").strip():
                # 已受理：订单编号原样保留，只记录批次中断。
                receipt["status"] = "已受理"
                receipt["受理情况"] = (
                    f"已受理（订单 {receipt['订单编号']}），批次中断不影响订单")
                receipt["接续人"] = str(
                    receipt.get("接续人", "") or register.get("经办教师", "") or "")
                receipt["未完成原因"] = ""
            else:
                receipt["status"] = "已中断"
                reason = str(receipt.get("未完成原因", "") or "批次中断时尚未受理")
                receipt["未完成原因"] = reason
                receipt["受理情况"] = f"已中断：{reason}"
                receipt["接续人"] = str(
                    receipt.get("接续人", "") or register.get("经办教师", "") or "")
            receipt["更新时间"] = registry.now_text()
        registry.refresh_register(register)

    def _pending_reason(self, register: dict[str, Any]) -> str:
        courses = registry.split_courses(register.get("未受理课程", ""))
        if not courses:
            return ""
        return "；".join(
            f"{course}未完成：{self._course_reason(register, course)}"
            for course in courses
        )

    def _course_reason(self, register: dict[str, Any], course: str) -> str:
        semester = str(register.get("订购学期", "") or "")
        receipt = self._course_receipt(course, semester)
        if receipt is None:
            return "尚未生成回执"
        return str(receipt.get("未完成原因", "") or "待受理")

    def _resume_hint(self, register: dict[str, Any], label: str = "中断时进度") -> str:
        courses = registry.split_courses(register.get("覆盖课程", ""))
        register_group = str(register.get("课程组", "") or "").strip()
        parts: list[str] = []
        for course in courses:
            receipt = self._course_receipt(course, str(register.get("订购学期", "") or ""))
            if receipt is None:
                parts.append(f"{course}尚未生成回执")
                continue
            order_no = str(receipt.get("订单编号", "") or "").strip()
            successor = str(receipt.get("接续人", "") or "").strip()
            owner = str(receipt.get("跟单班组", "") or "").strip()
            moved = bool(owner and register_group and owner != register_group)
            if order_no and receipt.get("status") == "已受理":
                note = f"{course}已受理，订单编号 {order_no}"
                if moved:
                    note += f"，跟单已转至{owner}（接续人 {successor or '待指派'}）"
                parts.append(note)
            else:
                reason = str(receipt.get("未完成原因", "") or "待受理")
                suffix = f"，接续人 {successor}" if successor else ""
                if moved:
                    suffix += f"，跟单班组 {owner}"
                parts.append(f"{course}未完成：{reason}{suffix}")
        return f"{label}：" + "；".join(parts)

    # ------------------------------------------------------------------
    # 调组辅助
    # ------------------------------------------------------------------
    def transfer_course(
        self,
        course: str,
        source: str,
        target: str,
        *,
        semester: str = "",
        successor: str = "",
    ) -> dict[str, Any]:
        with registry.ORDER_LOCK:
            return registry.transfer_course(
                course=course, source=source, target=target,
                semester=semester, successor=successor,
            )
