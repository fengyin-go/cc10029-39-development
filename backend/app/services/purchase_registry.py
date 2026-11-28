"""课程组集中订购的共享索引与并发保护。

课程组申购册、分课程批量订购回执、跟单待办和教材选用单之间共享两条
硬约束：

1. 同一课程 + 同一学期最多只有一笔订单；
2. 同一课程 + 同一学期的跟单责任只落在一份待办上。

索引查询和写操作都集中在这里，并通过 ORDER_LOCK 串行化。批次下单、
调组、接续办理和按选用单逐笔确认走同一把锁、同一份判断，两个课程组
同时操作也不会各下一单。
"""
from __future__ import annotations

import re
import threading
from datetime import date, datetime
from typing import Any

from app.store import store

ORDER_LOCK = threading.RLock()

# 仍代表课程组负有跟单责任的待办状态。
ACTIVE_TODO_STATUSES = ("待办理", "办理中", "已中断", "已转组")

# 已经形成订单的回执状态（用于跨路径幂等判断）。
ORDERED_RECEIPT_STATUSES = ("已受理", "已办结")

APPROVED_SELECTION_STATUSES = ("审核通过", "已订购")


# ---------------------------------------------------------------------------
# 文本、编号与通用查询
# ---------------------------------------------------------------------------

def split_courses(value: Any) -> list[str]:
    """把「覆盖课程」等自由文本拆成课程列表，保持原顺序并去重。"""
    parts = re.split(r"[,，、;；/／\s]+", str(value or ""))
    result: list[str] = []
    for part in parts:
        course = part.strip()
        if course and course not in result:
            result.append(course)
    return result


def join_courses(courses: list[str]) -> str:
    return "、".join(course for course in courses if course)


def row_id(row: dict[str, Any]) -> int:
    return int(row.get("id", 0) or 0)


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def next_sequence(rows: list[dict[str, Any]], prefix: str) -> str:
    """按前缀生成模块内序号，例如 SQ-0004。"""
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    biggest = 0
    for row in rows:
        for value in row.values():
            match = pattern.match(str(value or ""))
            if match:
                biggest = max(biggest, int(match.group(1)))
    return f"{prefix}-{biggest + 1:04d}"


def allocate_order_no(batch_no: str) -> str:
    """在现有订单编号之外分配新编号。调用方必须持有 ORDER_LOCK。"""
    existing: set[str] = set()
    for module in ("purchase_receipt", "textbook_select"):
        for row in store.rows(module):
            order_no = str(row.get("订单编号", "") or "").strip()
            if order_no:
                existing.add(order_no)
    code = re.sub(r"[^0-9A-Za-z_-]", "", str(batch_no or "")) or "SQ"
    year = date.today().year
    index = 1
    while True:
        candidate = f"PO{year}-{code}-{index:02d}"
        if candidate not in existing:
            return candidate
        index += 1


def next_batch_no() -> str:
    """生成批次号，已有批次号的最大序号 +1。"""
    pattern = re.compile(r"^B(\d+)$")
    biggest = 0
    for module in ("course_purchase", "purchase_receipt"):
        for row in store.rows(module):
            for value in row.values():
                match = pattern.match(str(value or "").strip())
                if match:
                    biggest = max(biggest, int(match.group(1)))
    return f"B{biggest + 1:04d}"


def find_group(reference: Any) -> dict[str, Any] | None:
    """按 id、course_group:id 或组名定位课程组，也接受已有的课程组记录。"""
    if isinstance(reference, dict):
        return reference
    text = str(reference or "").strip()
    if not text:
        return None
    if text.startswith("course_group:"):
        text = text.split(":", 1)[1]
    if text.isdigit():
        row = store.find("course_group", int(text))
        if row is not None:
            return row
    for row in store.rows("course_group"):
        if str(row.get("组名", "")).strip() == text:
            return row
    return None


def group_name(reference: Any) -> str:
    row = find_group(reference)
    return str(row.get("组名", "")).strip() if row else str(reference or "").strip()


def group_courses(row: dict[str, Any] | None) -> list[str]:
    return split_courses((row or {}).get("覆盖课程", ""))


def group_lead(row: dict[str, Any] | None, fallback: str = "") -> str:
    if not row:
        return fallback
    return str(row.get("组长教师", "") or "").strip() or fallback


def set_group_courses(row: dict[str, Any], courses: list[str]) -> None:
    row["覆盖课程"] = join_courses(courses)
    row["更新时间"] = now_text()


def course_owner(course: str, semester: str | None = None) -> dict[str, Any] | None:
    """查找当前覆盖某门课程的课程组，优先已建组、再取较新记录。"""
    course = str(course or "").strip()
    candidates: list[dict[str, Any]] = []
    for row in store.rows("course_group"):
        if row.get("status") == "已解散":
            continue
        if course not in group_courses(row):
            continue
        if semester:
            semesters = split_courses(row.get("成立学期", ""))
            if semesters and semester not in semesters:
                continue
        candidates.append(row)
    if not candidates:
        return None
    candidates.sort(
        key=lambda row: (1 if row.get("status") == "已建组" else 0, row_id(row)),
        reverse=True,
    )
    return candidates[0]


# ---------------------------------------------------------------------------
# 教材选用单与订单
# ---------------------------------------------------------------------------

def latest_selection(course: str, semester: str) -> dict[str, Any] | None:
    """返回课程 + 学期最新的一张选用单（id 最大的一版）。

    退回重选会复用同一张选用单，因此最新一版的状态就是课程当前的
    选用状态；只要它还是草稿/重选中，就不能产生订单。
    """
    course = str(course or "").strip()
    semester = str(semester or "").strip()
    rows = [
        row for row in store.rows("textbook_select")
        if str(row.get("适用课程", "")).strip() == course
        and str(row.get("选用学期", "")).strip() == semester
    ]
    if not rows:
        return None
    return max(rows, key=row_id)


def approved_selection(
    course: str, semester: str, *, preferred_id: int | None = None
) -> dict[str, Any] | None:
    """取可下单的审核通过选用单；优先与回执已记录的选用单保持一致。"""
    course = str(course or "").strip()
    semester = str(semester or "").strip()
    rows = [
        row for row in store.rows("textbook_select")
        if str(row.get("适用课程", "")).strip() == course
        and str(row.get("选用学期", "")).strip() == semester
        and row.get("status") in APPROVED_SELECTION_STATUSES
    ]
    if not rows:
        return None
    if preferred_id is not None:
        for row in rows:
            if row_id(row) == preferred_id:
                return row
    return max(rows, key=row_id)


def selection_state(course: str, semester: str) -> tuple[str, dict[str, Any] | None]:
    """判断课程当前能否进入订购，返回 (状态, 选用单)。

    approved：已有审核通过/已订购的选用单，可下单；
    reselect：仍是草稿/重选中/已驳回，说明尚在重选，不产生订单；
    pending：选用单待审核，不能下单；
    none：尚未提交教材选用。
    """
    row = latest_selection(course, semester)
    if row is None:
        return "none", None
    status = str(row.get("status", ""))
    if status in APPROVED_SELECTION_STATUSES:
        return "approved", row
    if status == "待审核":
        return "pending", row
    return "reselect", row


def existing_order(
    course: str,
    semester: str,
    *,
    exclude_receipt_id: int | None = None,
    exclude_textbook_id: int | None = None,
) -> dict[str, Any] | None:
    """查找同一课程 + 学期已经形成的订单。

    同时扫描批量订购回执和教材选用单，保证「按选用单逐笔确认」与
    「按课程组集中订购」共用同一条幂等边界。
    """
    course = str(course or "").strip()
    semester = str(semester or "").strip()
    if not course or not semester:
        return None

    for row in store.rows("purchase_receipt"):
        if exclude_receipt_id is not None and row_id(row) == exclude_receipt_id:
            continue
        if (str(row.get("课程", "")).strip() == course
                and str(row.get("订购学期", "")).strip() == semester
                and str(row.get("订单编号", "")).strip()
                and row.get("status") in ORDERED_RECEIPT_STATUSES):
            return row

    for row in store.rows("textbook_select"):
        if exclude_textbook_id is not None and row_id(row) == exclude_textbook_id:
            continue
        if (str(row.get("适用课程", "")).strip() == course
                and str(row.get("选用学期", "")).strip() == semester
                and str(row.get("订单编号", "")).strip()
                and row.get("status") == "已订购"):
            return row

    return None


def order_number_of(order: dict[str, Any] | None) -> str:
    if not order:
        return ""
    return str(order.get("订单编号", "") or "").strip()


def mark_selection_ordered(
    course: str, semester: str, order_no: str, *, selection_id: int | None = None
) -> dict[str, Any] | None:
    """把课程审核通过的选用单标记为已订购，并记录订单编号。"""
    row = approved_selection(course, semester, preferred_id=selection_id)
    if row is None:
        return None
    row["订单编号"] = order_no
    row["status"] = "已订购"
    row["pending"] = False
    return row


# ---------------------------------------------------------------------------
# 跟单待办：同一课程 + 学期只保留一份责任
# ---------------------------------------------------------------------------

def active_todo(course: str, semester: str) -> dict[str, Any] | None:
    course = str(course or "").strip()
    semester = str(semester or "").strip()
    rows = [
        row for row in store.rows("follow_up_todo")
        if str(row.get("课程", "")).strip() == course
        and str(row.get("订购学期", "")).strip() == semester
        and row.get("status") in ACTIVE_TODO_STATUSES
    ]
    if not rows:
        return None
    return max(rows, key=row_id)


def _close_duplicate_todos(course: str, semester: str, keep_id: int | None) -> None:
    """防御性合并：同一课程 + 学期的活跃待办只允许一份。"""
    for row in store.rows("follow_up_todo"):
        if (str(row.get("课程", "")).strip() == course
                and str(row.get("订购学期", "")).strip() == semester
                and row.get("status") in ACTIVE_TODO_STATUSES
                and row_id(row) != keep_id):
            row["status"] = "已办结"
            row["pending"] = False
            note = str(row.get("备注说明", "") or "")
            row["备注说明"] = (note + "；" if note else "") + "重复跟单待办已合并"


def ensure_todo(
    *,
    course: str,
    semester: str,
    group: str,
    teacher: str,
    receipt_no: str = "",
    register_no: str = "",
    order_no: str = "",
    transferred: bool = False,
    reason: str = "",
) -> dict[str, Any]:
    """按课程 + 学期创建或更新唯一一份跟单待办。调用方持有 ORDER_LOCK。"""
    todo = active_todo(course, semester)
    if todo is None:
        rows = store.rows("follow_up_todo")
        todo = {
            "id": max((row_id(row) for row in rows), default=0) + 1,
            "status": "待办理",
            "pending": True,
            "abnormal": False,
            "待办编号": next_sequence(rows, "GD"),
        }
        rows.append(todo)

    if order_no:
        todo["status"] = "办理中"
        todo["办理事项"] = f"跟踪订单 {order_no} 的教材到位与发放"
        todo["订单编号"] = order_no
    else:
        todo["status"] = "已转组" if transferred else "待办理"
        todo["订单编号"] = ""
        todo["办理事项"] = "补正教材选用后继续下单"

    todo["pending"] = True
    todo["课程"] = course
    todo["适用课程"] = course
    todo["订购学期"] = semester
    todo["跟单班组"] = group
    todo["跟单教师"] = teacher
    todo["关联回执"] = receipt_no
    todo["申购册"] = register_no
    todo["接续人"] = teacher
    todo["接续说明"] = reason
    todo["未完成原因"] = "" if order_no else reason
    todo["异常说明"] = reason
    todo["abnormal"] = False
    todo["更新时间"] = now_text()
    _close_duplicate_todos(course, semester, row_id(todo))
    return todo


# ---------------------------------------------------------------------------
# 调组：办理资格随课程组同步，订单不重复
# ---------------------------------------------------------------------------

def transfer_course(
    *,
    course: str,
    source: Any,
    target: Any,
    semester: str,
    successor: str = "",
) -> dict[str, Any]:
    """把课程从一个课程组调到另一个组。

    调用方持有 ORDER_LOCK。调组只改变「谁有权接着办/跟单」，
    已经受理的订单编号保持不动；未受理的课程由新组接续。
    同一课程 + 学期只有一张批量回执，两个组都读这一张。
    """
    course = str(course or "").strip()
    semester = str(semester or "").strip()
    if not course:
        raise ValueError("调组必须指定课程")
    source_row = find_group(source)
    target_row = find_group(target)
    if source_row is None:
        raise ValueError(f"调组失败：原课程组 {source} 不存在")
    if target_row is None:
        raise ValueError(f"调组失败：目标课程组 {target} 不存在")
    if row_id(source_row) == row_id(target_row):
        raise ValueError("调组失败：原课程组与目标课程组相同")

    source_name = str(source_row.get("组名", "")).strip()
    target_name = str(target_row.get("组名", "")).strip()
    source_courses = group_courses(source_row)
    if course not in source_courses:
        raise ValueError(f"调组失败：{source_name} 未覆盖{course}，无法调出")
    if course not in group_courses(target_row):
        set_group_courses(target_row, [*group_courses(target_row), course])
    set_group_courses(source_row, [item for item in source_courses if item != course])

    successor = str(successor or "").strip() or group_lead(target_row, "待指派")

    receipt = _course_receipt(course, semester)
    order_no = ""
    if receipt is not None:
        order_no = str(receipt.get("订单编号", "") or "").strip()
        receipt["原课程组"] = (
            str(receipt.get("原课程组", "") or "").strip() or source_name
        )
        receipt["跟单班组"] = target_name
        receipt["接续人"] = successor
        if order_no:
            # 订单已经受理，编号保持原样，只转移跟单责任。
            receipt["status"] = "已受理"
            receipt["受理情况"] = (
                f"已受理（订单 {order_no}），跟单转至{target_name}，接续人{successor}")
            receipt["未完成原因"] = ""
            receipt["接续说明"] = (
                f"{course}订单已由{source_name}受理（{order_no}），"
                f"跟单责任转至{target_name}，接续人{successor}")
        else:
            # 尚未下单：办理资格随课程转到新组，原组不能再用原批次下单。
            receipt["status"] = "已转组"
            receipt["受理情况"] = f"已转组，由{target_name}接续办理（接续人{successor}）"
            receipt["未完成原因"] = (
                f"{course}已由{source_name}调组至{target_name}，"
                f"由{target_name}接续下单")
            receipt["接续说明"] = receipt["未完成原因"]
        receipt["备注说明"] = receipt["接续说明"]
        receipt["更新时间"] = now_text()
        ensure_todo(
            course=course,
            semester=str(receipt.get("订购学期", "") or semester),
            group=target_name,
            teacher=successor,
            receipt_no=str(receipt.get("回执编号", "") or ""),
            register_no=str(receipt.get("原申购册编号", "") or ""),
            order_no=order_no,
            transferred=not order_no,
            reason=str(receipt.get("接续说明", "")),
        )

    # 即使该课程还没有任何批次回执，也要把责任沿到新组，避免旧组继续持有待办。
    if receipt is None:
        todo = active_todo(course, semester)
        if todo is not None:
            has_order = bool(str(todo.get("订单编号", "") or "").strip())
            todo["跟单班组"] = target_name
            todo["跟单教师"] = successor
            todo["接续人"] = successor
            todo["status"] = "办理中" if has_order else "已转组"
            todo["接续说明"] = (
                f"{course}已由{source_name}调组至{target_name}，"
                f"由{target_name}接续办理，接续人{successor}")
            todo["未完成原因"] = "" if has_order else todo["接续说明"]
            todo["更新时间"] = now_text()

    # 所有涉及这门课的批次都要能看出课程已经转出。
    for register in store.rows("course_purchase"):
        if course not in split_courses(register.get("覆盖课程", "")):
            continue
        if semester and str(register.get("订购学期", "")).strip() not in ("", semester):
            continue
        refresh_register(register)

    return {
        "课程": course,
        "原课程组": source_name,
        "目标课程组": target_name,
        "接续人": successor,
        "回执编号": str((receipt or {}).get("回执编号", "") or ""),
        "订单编号": order_no,
        "订购学期": semester,
        "生效说明": (
            f"{course}已由{source_name}调至{target_name}，接续人{successor}；"
            + ("已受理订单 " + order_no + " 保持原编号不变，跟单责任转至新组"
               if order_no else "未完成下单由新组接续")
        ),
    }


def _course_receipt(course: str, semester: str = "") -> dict[str, Any] | None:
    """同一课程 + 学期只有一张批量回执。"""
    candidates = [
        row for row in store.rows("purchase_receipt")
        if str(row.get("课程", "")).strip() == course
        and (not semester
             or str(row.get("订购学期", "")).strip() == semester)
    ]
    if not candidates:
        return None
    return max(candidates, key=row_id)


def register_covers(register: dict[str, Any], course: str) -> bool:
    """判断一张申购册是否仍与某门课相关（含接手过的批次）。"""
    register_no = str(register.get("申购册编号", "") or "").strip()
    receipt = _course_receipt(course, str(register.get("订购学期", "") or ""))
    if receipt is not None:
        linked = split_courses(receipt.get("关联申购册", ""))
        if register_no and register_no in linked:
            return True
    return course in split_courses(register.get("覆盖课程", ""))


def refresh_registers_for(courses: list[str], semester: str = "") -> None:
    """课程状态变化后，刷新所有还挂着这些课程的申购册。"""
    for register in store.rows("course_purchase"):
        if semester and str(register.get("订购学期", "")).strip() not in ("", semester):
            continue
        if any(register_covers(register, course) for course in courses):
            refresh_register(register)


def refresh_register(register: dict[str, Any]) -> dict[str, Any]:
    """按回执重算申购册进度与接续说明。调用方持有 ORDER_LOCK。"""
    register_no = str(register.get("申购册编号", "") or "").strip()
    semester = str(register.get("订购学期", "") or "").strip()
    courses = split_courses(register.get("覆盖课程", ""))
    register_group = str(register.get("课程组", "") or "").strip()

    accepted: list[str] = []
    waiting: list[str] = []
    transferred: list[str] = []
    successors: list[str] = []
    reasons: list[str] = []
    notes: list[str] = []

    for course in courses:
        receipt = _course_receipt(course, semester)
        if receipt is None:
            # 还没生成回执时也要看课程归属：课程已经调走的，旧组
            # 重开原批次必须能看出它不再由本组办理。
            owner_row = course_owner(course, semester)
            owner_name = str((owner_row or {}).get("组名", "")).strip()
            if owner_name and register_group and owner_name != register_group:
                successor = group_lead(owner_row, "待指派")
                transferred.append(course)
                waiting.append(course)
                successors.append(successor)
                reason = (
                    f"{course}已调组至{owner_name}，由{owner_name}接续办理"
                )
                reasons.append(f"{course}：{reason}")
                notes.append(
                    f"{course} 未受理：{reason}；接续人 {successor}"
                    f"（跟单班组 {owner_name}）")
                continue
            waiting.append(course)
            reasons.append(f"{course}尚未生成回执")
            notes.append(f"{course}尚未生成回执")
            continue
        order_no = str(receipt.get("订单编号", "") or "").strip()
        owner = str(receipt.get("跟单班组", "") or "").strip()
        successor = str(receipt.get("接续人", "") or "").strip()
        reason = str(receipt.get("未完成原因", "") or "").strip()
        linked = split_courses(receipt.get("关联申购册", ""))
        moved = bool(
            (owner and register_group and owner != register_group)
            or (register_no and linked and register_no not in linked)
        )
        if moved:
            transferred.append(course)
        if order_no and receipt.get("status") == "已受理":
            accepted.append(course)
            note = f"{course} 已受理，订单编号 {order_no}"
            if moved:
                note += f"；跟单已转至{owner or '新组'}（接续人 {successor or '待指派'}）"
                if successor:
                    successors.append(successor)
            notes.append(note)
        else:
            waiting.append(course)
            if not reason:
                reason = str(receipt.get("受理情况", "") or "待受理")
            reasons.append(f"{course}：{reason}")
            if successor:
                successors.append(successor)
            suffix = f"；接续人 {successor}" if successor else ""
            notes.append(f"{course} 未受理：{reason}{suffix}（跟单班组 {owner or '待指派'}）")

    total = len(courses)
    if total and len(accepted) == total:
        register["status"] = "已完成"
        register["pending"] = False
    elif register.get("status") not in ("已中断", "已完成"):
        register["status"] = "订购中"
        register["pending"] = True

    register["办理进度"] = f"已受理 {len(accepted)}/{total} 门"
    register["接续说明"] = "；".join(notes)
    register["接续人"] = join_courses(_dedupe(successors))
    register["未完成原因"] = "；".join(reasons)
    register["已受理课程"] = join_courses(accepted)
    register["未受理课程"] = join_courses(waiting)
    register["已转组课程"] = join_courses(transferred)
    register["更新时间"] = now_text()
    return register


def _dedupe(items: list[str]) -> list[str]:
    result: list[str] = []
    for item in items:
        if item and item not in result:
            result.append(item)
    return result
