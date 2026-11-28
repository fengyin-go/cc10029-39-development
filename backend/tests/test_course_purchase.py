"""课程组集中订购的业务约束测试。

覆盖：重选课程不产生订单且不占资格、批量回执逐门说明、调组后
同一份回执决定办理资格、跟单待办唯一、并发不重复下单、中断恢复。
"""
import threading

import pytest

from app.services.course_group import CourseGroupService
from app.services.course_purchase import CoursePurchaseService
from app.services.follow_up_todo import FollowUpTodoService
from app.services.purchase_receipt import PurchaseReceiptService
from app.services.textbook_select import TextbookSelectService
from app.store import store

SEMESTER = "2026-秋季"


def clear_all():
    for name in store.module_names():
        store.rows(name).clear()


def make_group(name: str, courses: str, lead: str) -> dict:
    service = CourseGroupService()
    entry, _ = service.create_entry({
        "组名": name, "覆盖课程": courses, "组长教师": lead,
        "成立学期": SEMESTER,
    })
    service.run_action(entry["id"], "确认建组")
    return entry


def make_selection(course: str, status: str = "审核通过", name: str = "") -> dict:
    service = TextbookSelectService()
    entry, _ = service.create_entry({
        "教材名称": name or f"{course}教材",
        "主编": "某主编",
        "出版社": "某出版社",
        "适用课程": course,
        "选用学期": SEMESTER,
    })
    if status == "审核通过":
        service.run_action(entry["id"], "审核选用")
    elif status == "待审核":
        entry["status"] = "待审核"
    elif status == "退回重选":
        service.run_action(entry["id"], "退回重选")
    return entry


def receipts_of(course: str) -> list[dict]:
    return [row for row in store.rows("purchase_receipt")
            if row.get("课程") == course]


def todos_of(course: str) -> list[dict]:
    return [row for row in store.rows("follow_up_todo")
            if row.get("课程") == course
            and row.get("status") in ("待办理", "办理中", "已转组", "已中断")]


class TestBatchPurchaseRules:
    def setup_method(self):
        clear_all()
        self.groups = CourseGroupService()
        self.purchase = CoursePurchaseService()
        self.group = make_group("第一课程组", "甲课、乙课、丙课", "王老师")
        self.target = make_group("第二课程组", "丁课", "李老师")

    def _register(self, courses: str = "甲课、乙课、丙课") -> dict:
        entry, _ = self.purchase.create_entry({
            "课程组": "第一课程组",
            "覆盖课程": courses,
            "订购学期": SEMESTER,
        })
        return entry

    def test_reselect_course_gets_no_order_and_does_not_block_others(self):
        make_selection("甲课")
        make_selection("乙课")
        make_selection("丙课", status="退回重选")
        register = self._register()

        result, message = self.purchase.execute(register["id"], "发起整组订购", {})

        assert result is not None, message
        assert result["已受理课程"] == "甲课、乙课"
        assert result["未受理课程"] == "丙课"
        assert result["办理进度"] == "已受理 2/3 门"
        assert receipts_of("甲课")[0]["订单编号"].startswith("PO")
        assert receipts_of("乙课")[0]["订单编号"].startswith("PO")
        assert receipts_of("丙课")[0]["订单编号"] == ""
        assert receipts_of("丙课")[0]["status"] == "未受理"
        assert "重选" in receipts_of("丙课")[0]["未完成原因"]

    def test_each_course_receipt_reports_status_and_follow_up_group(self):
        make_selection("甲课")
        make_selection("乙课")
        make_selection("丙课", status="退回重选")
        register = self._register()

        self.purchase.execute(register["id"], "发起整组订购", {})

        for course in ("甲课", "乙课"):
            receipt = receipts_of(course)[0]
            assert receipt["status"] == "已受理"
            assert receipt["跟单班组"] == "第一课程组"
            assert receipt["订单编号"] in receipt["受理情况"]
        pending = receipts_of("丙课")[0]
        assert pending["跟单班组"] == "第一课程组"
        assert "未受理" in pending["受理情况"]
        assert pending["接续人"] == "王老师"

    def test_rebatch_reuses_receipt_and_keeps_orders(self):
        make_selection("甲课")
        register = self._register("甲课")
        self.purchase.execute(register["id"], "发起整组订购", {})
        first_order = receipts_of("甲课")[0]["订单编号"]

        second = self._register("甲课")
        self.purchase.execute(second["id"], "发起整组订购", {})

        assert receipts_of("甲课")[0]["订单编号"] == first_order
        assert len(receipts_of("甲课")) == 1

    def test_pending_selection_is_not_ordered(self):
        make_selection("甲课", status="待审核")
        register = self._register("甲课")
        result, _ = self.purchase.execute(register["id"], "发起整组订购", {})
        assert result["未受理课程"] == "甲课"
        assert receipts_of("甲课")[0]["订单编号"] == ""


class TestTransferEligibility:
    def setup_method(self):
        clear_all()
        self.groups = CourseGroupService()
        self.purchase = CoursePurchaseService()
        self.group = make_group("第一课程组", "甲课、乙课、丙课", "王老师")
        self.target = make_group("第二课程组", "丁课", "李老师")
        make_selection("甲课")
        make_selection("乙课")
        make_selection("丙课", status="退回重选")
        self.register, _ = self.purchase.create_entry({
            "课程组": "第一课程组",
            "覆盖课程": "甲课、乙课、丙课",
            "订购学期": SEMESTER,
        })
        self.purchase.execute(self.register["id"], "发起整组订购", {})

    def _transfer(self, course: str, successor: str = "李老师") -> dict:
        result, message = self.groups.execute(
            self.group["id"], "课程调组",
            {"课程": course, "目标课程组": "第二课程组",
             "订购学期": SEMESTER, "接续人": successor},
        )
        assert result is not None, message
        return result

    def test_transfer_keeps_accepted_order_number(self):
        order = receipts_of("甲课")[0]["订单编号"]
        self._transfer("甲课")
        receipt = receipts_of("甲课")[0]
        assert receipt["订单编号"] == order
        assert receipt["跟单班组"] == "第二课程组"
        assert receipt["接续人"] == "李老师"

    def test_same_receipt_decides_who_may_finish_unaccepted_course(self):
        self._transfer("丙课")
        receipt = receipts_of("丙课")[0]
        assert receipt["status"] == "已转组"
        assert receipt["订单编号"] == ""
        assert receipt["跟单班组"] == "第二课程组"
        assert receipt["接续人"] == "李老师"
        assert "第二课程组" in receipt["未完成原因"]

        # 旧组重新打开原批次：不产生新订单，待办也仍指向新组。
        self.purchase.execute(self.register["id"], "恢复批次", {})
        assert receipts_of("丙课")[0]["跟单班组"] == "第二课程组"
        assert todos_of("丙课")[0]["跟单班组"] == "第二课程组"
        assert todos_of("丙课")[0]["status"] == "已转组"

    def test_old_group_cannot_order_transferred_course(self):
        self.purchase.run_action(self.register["id"], "中断批次")
        self._transfer("乙课")
        before = receipts_of("乙课")[0]["订单编号"]

        result, _ = self.purchase.execute(self.register["id"], "恢复批次", {})

        assert result is not None
        assert receipts_of("乙课")[0]["订单编号"] == before
        assert receipts_of("乙课")[0]["跟单班组"] == "第二课程组"

    def test_new_group_orders_transferred_unaccepted_course_once(self):
        self.purchase.run_action(self.register["id"], "中断批次")
        self._transfer("乙课")

        new_register, _ = self.purchase.create_entry({
            "课程组": "第二课程组",
            "覆盖课程": "乙课",
            "订购学期": SEMESTER,
        })
        result, message = self.purchase.execute(
            new_register["id"], "发起整组订购", {})

        assert result is not None, message
        receipt = receipts_of("乙课")[0]
        assert receipt["status"] == "已受理"
        assert receipt["订单编号"].startswith("PO")
        assert receipt["跟单班组"] == "第二课程组"
        assert len(receipts_of("乙课")) == 1

    def test_transfer_moves_single_follow_up_todo(self):
        self._transfer("甲课")
        assert len(todos_of("甲课")) == 1
        todo = todos_of("甲课")[0]
        assert todo["跟单班组"] == "第二课程组"
        assert todo["接续人"] == "李老师"

    def test_both_groups_read_same_receipt(self):
        self._transfer("乙课")
        receipt_no = receipts_of("乙课")[0]["回执编号"]
        assert PurchaseReceiptService.list_for_course("乙课", SEMESTER)[0]["回执编号"] == receipt_no

    def test_cannot_transfer_course_not_covered(self):
        result, message = self.groups.execute(
            self.group["id"], "课程调组",
            {"课程": "丁课", "目标课程组": "第二课程组"},
        )
        assert result is None
        assert "未覆盖" in message


class TestInterruptAndResume:
    def setup_method(self):
        clear_all()
        self.groups = CourseGroupService()
        self.purchase = CoursePurchaseService()
        self.group = make_group("第一课程组", "甲课、乙课、丙课", "王老师")
        make_selection("甲课")
        make_selection("乙课", status="待审核")
        self.register, _ = self.purchase.create_entry({
            "课程组": "第一课程组",
            "覆盖课程": "甲课、乙课、丙课",
            "订购学期": SEMESTER,
        })
        self.purchase.execute(self.register["id"], "发起整组订购", {})

    def test_interrupt_keeps_accepted_order_and_records_reason(self):
        order = receipts_of("甲课")[0]["订单编号"]
        result, message = self.purchase.run_action(self.register["id"], "中断批次")

        assert result is not None, message
        assert result["status"] == "已中断"
        assert order in result["接续说明"]
        assert "审核中" in result["未完成原因"]

    def test_resume_keeps_order_number_and_shows_successor(self):
        order = receipts_of("甲课")[0]["订单编号"]
        self.purchase.run_action(self.register["id"], "中断批次")

        result, message = self.purchase.execute(self.register["id"], "恢复批次", {})

        assert result is not None, message
        receipt = receipts_of("甲课")[0]
        assert receipt["订单编号"] == order
        assert "沿用原订单" in message or receipt["订单编号"] == order
        pending = receipts_of("乙课")[0]
        assert pending["订单编号"] == ""
        assert pending["接续人"] == "王老师"
        assert "审核中" in pending["未完成原因"]

    def test_resume_requires_interrupted_batch(self):
        result, message = self.purchase.execute(self.register["id"], "恢复批次", {})
        assert result is None
        assert "已中断" in message


class TestFollowUpTodoUniqueness:
    def setup_method(self):
        clear_all()
        self.todo = FollowUpTodoService()

    def test_same_course_semester_has_one_todo(self):
        self.todo.create_entry({
            "课程": "甲课", "订购学期": SEMESTER, "跟单班组": "第一课程组",
        })
        with pytest.raises(ValueError, match="跟单责任重复"):
            self.todo.create_entry({
                "课程": "甲课", "订购学期": SEMESTER, "跟单班组": "第二课程组",
            })

    def test_closed_todo_allows_new_responsibility(self):
        entry, _ = self.todo.create_entry({
            "课程": "甲课", "订购学期": SEMESTER, "跟单班组": "第一课程组",
        })
        self.todo.run_action(entry["id"], "确认办结")
        second, message = self.todo.create_entry({
            "课程": "甲课", "订购学期": SEMESTER, "跟单班组": "第二课程组",
        })
        assert second is not None, message
        assert second["待办编号"] != entry["待办编号"]


class TestConcurrentBatchOrdering:
    def setup_method(self):
        clear_all()
        self.groups = CourseGroupService()
        self.purchase = CoursePurchaseService()
        make_group("第一课程组", "甲课、乙课", "王老师")
        make_selection("甲课")
        make_selection("乙课")

    def test_two_registers_cannot_create_two_orders(self):
        first, _ = self.purchase.create_entry({
            "课程组": "第一课程组", "覆盖课程": "甲课、乙课",
            "订购学期": SEMESTER,
        })
        second, _ = self.purchase.create_entry({
            "课程组": "第一课程组", "覆盖课程": "甲课、乙课",
            "订购学期": SEMESTER,
        })
        errors: list[str] = []

        def run(register: dict) -> None:
            try:
                self.purchase.execute(register["id"], "发起整组订购", {})
            except Exception as error:  # pragma: no cover - 只用于并发回归
                errors.append(repr(error))

        threads = [
            threading.Thread(target=run, args=(first,)),
            threading.Thread(target=run, args=(second,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert not errors
        for course in ("甲课", "乙课"):
            rows = [row for row in receipts_of(course) if row["订单编号"]]
            assert len(rows) == 1, f"{course} 被重复下单"
            assert len(todos_of(course)) == 1, f"{course} 出现多份跟单责任"


class TestSelectionMutationsAfterTransfer:
    """调组、重选、恢复之间互相穿插时的边界。"""

    def setup_method(self):
        clear_all()
        self.groups = CourseGroupService()
        self.purchase = CoursePurchaseService()
        self.selections = TextbookSelectService()
        make_group("第一课程组", "甲课、乙课、丙课", "王老师")
        make_group("第二课程组", "丁课", "李老师")

    def test_transfer_before_any_receipt_shows_in_register(self):
        register, _ = self.purchase.create_entry({
            "课程组": "第一课程组", "覆盖课程": "甲课、乙课",
            "订购学期": SEMESTER,
        })
        group = store.rows("course_group")[0]
        self.groups.execute(group["id"], "课程调组", {
            "课程": "乙课", "目标课程组": "第二课程组",
            "订购学期": SEMESTER, "接续人": "李老师",
        })
        assert "乙课" in register["已转组课程"]
        assert "第二课程组" in register["接续说明"]

    def test_accepted_course_keeps_order_when_selection_sent_back(self):
        make_selection("甲课")
        register, _ = self.purchase.create_entry({
            "课程组": "第一课程组", "覆盖课程": "甲课、丙课",
            "订购学期": SEMESTER,
        })
        self.purchase.execute(register["id"], "发起整组订购", {})
        order = receipts_of("甲课")[0]["订单编号"]

        selection = store.rows("textbook_select")[-1]
        self.selections.run_action(selection["id"], "退回重选")
        self.purchase.run_action(register["id"], "中断批次")
        result, message = self.purchase.execute(register["id"], "恢复批次", {})

        assert result is not None, message
        assert receipts_of("甲课")[0]["订单编号"] == order
        assert receipts_of("甲课")[0]["status"] == "已受理"

    def test_interrupt_marks_unaccepted_receipt(self):
        make_selection("甲课")
        make_selection("乙课", status="待审核")
        register, _ = self.purchase.create_entry({
            "课程组": "第一课程组", "覆盖课程": "甲课、乙课",
            "订购学期": SEMESTER,
        })
        self.purchase.execute(register["id"], "发起整组订购", {})
        self.purchase.run_action(register["id"], "中断批次")

        assert receipts_of("甲课")[0]["status"] == "已受理"
        assert receipts_of("乙课")[0]["status"] == "已中断"
        assert receipts_of("乙课")[0]["接续人"] == "王老师"
