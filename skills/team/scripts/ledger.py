"""Optional file-locked task ledger isolated by (project, leader)."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import uuid

sys.dont_write_bytecode = True

from titles import MODELS

TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SYNC_STATES = ("reserved", "claimed", "delivered", "running", "idle", "blocked", "unknown", "released")
IN_FLIGHT_STATES = frozenset({"delivered", "running"})
LOCKED_STATES = frozenset({
    "reserved", "claimed", "delivered", "running", "idle", "blocked", "unknown", "rework", "stale"
})


def is_case_insensitive_fs(root):
    text = str(Path(root).resolve())
    for idx in range(len(text) - 1, -1, -1):
        ch = text[idx]
        swapped = ch.swapcase()
        if swapped != ch:
            probe = Path(text[:idx] + swapped + text[idx + 1:])
            try:
                return probe.exists() and os.path.samefile(text, probe)
            except OSError:
                return False
    return False


def clean_uuid(value, label="ID"):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"无效的{label}: {value}") from exc


def scope_dir(home, project_root, leader):
    resolved = Path(project_root).resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    return Path(home) / "team" / "projects" / digest / clean_uuid(leader, "总控会话 ID")


def members_dir(home, project_root, leader):
    return scope_dir(home, project_root, leader) / "members"


def legacy_members_dir(home, leader):
    return Path(home) / "team" / "members" / clean_uuid(leader, "总控会话 ID")


def save_member_record(directory, tid, data, legacy_dir=None):
    folder = Path(directory)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = folder / ".members.lock"
    file_path = folder / f"{tid}.json"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if legacy_dir is not None:
                legacy_file = Path(legacy_dir) / f"{tid}.json"
                if legacy_file.exists():
                    legacy_existing = json.loads(legacy_file.read_text(encoding="utf-8"))
                    if legacy_existing != data:
                        raise ValueError("已有旧名单登记不同，请先核对")
            if file_path.exists():
                existing = json.loads(file_path.read_text(encoding="utf-8"))
                if existing != data:
                    raise ValueError("已有登记不同，请先核对")
                return existing
            tmp = folder / f".{tid}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(file_path)
            return data
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def load_members(home, project_root, leader):
    records = {}
    legacy = legacy_members_dir(home, leader)
    if legacy.exists():
        records.update(_locked_read_members(legacy))
    folder = members_dir(home, project_root, leader)
    if folder.exists():
        records.update(_locked_read_members(folder))
    return dict(sorted(records.items()))


def _locked_read_members(folder):
    lock_path = folder / ".members.lock"
    if lock_path.exists():
        with lock_path.open("a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
            try:
                return _read_member_files(folder)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    return _read_member_files(folder)


def _read_member_files(folder):
    records = {}
    for path in sorted(folder.glob("*.json")):
        row = json.loads(path.read_text(encoding="utf-8"))
        if row.get("model") in MODELS and row.get("threadId") == path.stem:
            records[row["threadId"]] = row
    return records


def require_member(home, project_root, leader, thread_id, expected_model=None):
    tid = clean_uuid(thread_id, "成员会话 ID")
    if expected_model is not None and expected_model not in MODELS:
        raise ValueError("成员模型不在 Team 白名单内")
    members = load_members(home, project_root, leader)
    member = members.get(tid)
    if not member:
        raise ValueError(f"成员未在当前项目与总控下登记: {tid}")
    if member.get("model") not in MODELS:
        raise ValueError("已登记成员模型不受支持")
    if expected_model and member["model"] != expected_model:
        raise ValueError(f"成员模型不匹配: 期望 {expected_model}，实际 {member['model']}")
    return member


def normalize_write_paths(project_root, raw_paths):
    root = Path(project_root).resolve()
    fold = is_case_insensitive_fs(root)
    cleaned = []
    for raw in raw_paths or []:
        text = str(raw).strip()
        if not text:
            raise ValueError("写范围路径不能为空")
        candidate = (root / text).resolve()
        try:
            rel = candidate.relative_to(root).as_posix()
        except ValueError as exc:
            raise ValueError(f"写范围超出当前项目根目录: {raw}") from exc
        cleaned.append(rel)
    unique = sorted(cleaned, key=lambda p: (0 if p == "." else p.count("/") + 1, p.casefold() if fold else p))
    collapsed = []
    for item in unique:
        if not any(path_within(item, existing, fold=fold) for existing in collapsed):
            collapsed.append(item)
    return collapsed


def path_within(child, parent, fold=False):
    c = child.casefold() if fold else child
    p = parent.casefold() if fold else parent
    return p == "." or c == p or c.startswith(p + "/")


def paths_overlap(left, right, fold=False):
    l = left.casefold() if fold else left
    r = right.casefold() if fold else right
    return (
        l == r
        or l == "."
        or r == "."
        or l.startswith(r + "/")
        or r.startswith(l + "/")
    )


def check_write_conflicts(tasks, candidate_paths, exclude_ids=frozenset(), fold=False):
    for other_id, other in tasks.items():
        if other_id in exclude_ids or other["status"] not in LOCKED_STATES:
            continue
        for left in candidate_paths:
            for right in other["write"]:
                if paths_overlap(left, right, fold=fold):
                    raise ValueError(
                        f"写范围冲突: '{left}' 与在途任务 '{other_id}' ('{right}', 状态={other['status']}) 重叠"
                    )


def check_member_available(tasks, tid, exclude_task_id=None):
    for other_id, other in tasks.items():
        if other_id == exclude_task_id or other.get("member") != tid:
            continue
        if other["status"] == "unknown":
            raise ValueError(f"成员 {tid} 存在 unknown 未知态任务 '{other_id}'，请先人工只读核对确认")
        if other["status"] in IN_FLIGHT_STATES:
            raise ValueError(f"成员 {tid} 正在执行任务 '{other_id}' ({other['status']})，请等待完成或停写后再派单")


def validate_task_id(task_id):
    text = str(task_id or "").strip()
    if not TASK_ID_RE.fullmatch(text):
        raise ValueError("任务编号需为 1-64 位字母、数字、点、下划线或连字符，且以字母数字开头")
    return text


def require_task(state, task_id):
    tid = validate_task_id(task_id)
    task = state["tasks"].get(tid)
    if not task:
        raise ValueError(f"任务不存在: {tid}")
    return task


def has_dep_path(tasks, start_id, target_id):
    stack = [start_id]
    seen = set()
    while stack:
        cur = stack.pop()
        if cur == target_id:
            return True
        if cur in seen or cur not in tasks:
            continue
        seen.add(cur)
        stack.extend(tasks[cur]["after"])
    return False


def normalize_deps(tasks, task_id, raw_after):
    deps = []
    for raw in raw_after or []:
        dep_id = validate_task_id(raw)
        if dep_id == task_id:
            raise ValueError("任务不能依赖自身")
        if dep_id not in tasks:
            raise ValueError(f"前置依赖任务不存在: {dep_id}")
        if has_dep_path(tasks, dep_id, task_id):
            raise ValueError(f"任务依赖存在环路: {task_id} <-> {dep_id}")
        if dep_id not in deps:
            deps.append(dep_id)
    return deps


def find_downstream_tasks(tasks, root_task_id):
    queue = [root_task_id]
    visited = set()
    affected = []
    while queue:
        cur = queue.pop(0)
        for tid, task in tasks.items():
            if tid in visited:
                continue
            if cur in task["after"]:
                visited.add(tid)
                queue.append(tid)
                if task["status"] != "released":
                    affected.append(tid)
    return affected


def ensure_downstream_safe_to_invalidate(tasks, downstream_ids):
    for did in downstream_ids:
        dst = tasks[did]["status"]
        if dst in ("delivered", "running", "unknown"):
            raise ValueError(
                f"下游依赖任务 '{did}' 当前处于 {dst} 在途/未知态，请先等待其停稳并 sync 为 idle/blocked 后再变更上游"
            )


def invalidate_turn(task):
    turn_id = task.get("turnId")
    if turn_id and turn_id not in task["invalidatedTurns"]:
        task["invalidatedTurns"].append(turn_id)
    task["turnId"] = None
    task["syncedRev"] = None
    task["syncedSeq"] = None
    task["inFlightDraft"] = False
    task["verifiedRev"] = None
    task["verifiedTurn"] = None
    task["verifiedSeq"] = None
    task["evidence"] = []


def empty_state(project_root, leader):
    return {
        "version": 1,
        "project": str(Path(project_root).resolve()),
        "leader": leader,
        "seq": 0,
        "cursors": {},
        "memberTurns": {},
        "tasks": {},
    }


def _active_dependents(tasks, target_id):
    return [
        tid for tid, t in tasks.items()
        if target_id in t["after"] and t["status"] not in ("verified", "released")
    ]


def _turn_ever_used(state, turn_id):
    for turns in state.get("memberTurns", {}).values():
        if turn_id in turns:
            return True
    for other in state["tasks"].values():
        if turn_id in {other.get("turnId"), other.get("verifiedTurn"), *other.get("invalidatedTurns", [])}:
            return True
    return False


@contextlib.contextmanager
def locked_state(home, project_root, leader, write=True):
    folder = scope_dir(home, project_root, leader)
    state_path = folder / "tasks.json"
    if not write and not state_path.exists():
        yield empty_state(project_root, leader)
        return
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = folder / "tasks.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        try:
            if state_path.exists():
                state = json.loads(state_path.read_text(encoding="utf-8"))
            else:
                state = empty_state(project_root, leader)
            yield state
            if write:
                tmp = folder / f".tasks.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
                payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
                with tmp.open("w", encoding="utf-8") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                tmp.replace(state_path)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def claim_task(home, project_root, leader, task_id, member=None, model=None,
               goal=None, accept=None, write=None, after=None, allow_draft=False,
               release=False, reason=None):
    tid = validate_task_id(task_id)
    fold = is_case_insensitive_fs(project_root)
    if model is not None and model not in MODELS:
        raise ValueError("成员模型不在 Team 白名单内")
    with locked_state(home, project_root, leader, write=True) as state:
        tasks = state["tasks"]
        if release:
            existing = require_task(state, tid)
            if existing["status"] == "unknown":
                raise ValueError("任务处于 unknown 未知态，请先人工只读核对后用 sync --state released --confirm-checked 释放")
            if existing["status"] != "reserved" or existing["member"] is not None:
                raise ValueError(f"仅未绑定成员的 reserved 预占任务可直接释放（当前状态={existing['status']}）")
            dependents = _active_dependents(tasks, tid)
            if dependents:
                raise ValueError(f"存在依赖该预占的未完成下游任务: {', '.join(dependents)}")
            existing["status"] = "released"
            existing["summary"] = (reason or "首次创建前预占已释放").strip()[:500]
            return dict(existing)

        prev_released = None
        if tid in tasks:
            existing = tasks[tid]
            if existing["status"] == "released":
                prev_released = existing
            elif existing["status"] != "reserved" or existing["member"] is not None or not member:
                raise ValueError(f"任务 '{tid}' 已存在（状态={existing['status']}），请勿重复认领")
            else:
                rec = require_member(home, project_root, leader, member, expected_model=model or existing["model"])
                check_member_available(tasks, rec["threadId"], exclude_task_id=tid)
                if goal is not None and goal.strip() != existing["goal"]:
                    if existing["goal"]:
                        raise ValueError("任务目标与预占记录不一致，改要求请用 amend")
                    existing["goal"] = goal.strip()
                if accept is not None and accept.strip() != existing["accept"]:
                    if existing["accept"]:
                        raise ValueError("验收条件与预占记录不一致，改要求请用 amend")
                    existing["accept"] = accept.strip()
                if write is not None and normalize_write_paths(project_root, write) != existing["write"]:
                    raise ValueError("写范围与预占记录不一致，改要求请用 amend")
                if after is not None and normalize_deps(tasks, tid, after) != existing["after"]:
                    raise ValueError("前置依赖与预占记录不一致，改要求请用 amend")
                existing["member"] = rec["threadId"]
                existing["status"] = "claimed"
                return dict(existing)

        if member:
            rec = require_member(home, project_root, leader, member, expected_model=model)
            resolved_model = rec["model"]
            bound_member = rec["threadId"]
            check_member_available(tasks, bound_member, exclude_task_id=tid)
            initial_status = "claimed"
        else:
            if not model:
                raise ValueError("创建前预占任务必须指定 --model")
            resolved_model = model
            bound_member = None
            initial_status = "reserved"

        deps = normalize_deps(tasks, tid, after)
        unverified = [d for d in deps if tasks[d]["status"] != "verified"]
        if unverified and not allow_draft:
            raise ValueError(f"前置依赖尚未验收通过: {', '.join(unverified)}（仅先行拟稿可加 --allow-draft）")
        write_paths = normalize_write_paths(project_root, write)
        check_write_conflicts(tasks, write_paths, exclude_ids={tid} if prev_released else frozenset(), fold=fold)

        task = {
            "taskId": tid,
            "status": initial_status,
            "rev": (prev_released["rev"] + 1) if prev_released else 1,
            "model": resolved_model,
            "member": bound_member,
            "goal": (goal or "").strip(),
            "accept": (accept or "").strip(),
            "write": write_paths,
            "after": deps,
            "draft": bool(unverified and allow_draft),
            "inFlightDraft": False,
            "turnId": None,
            "syncedRev": None,
            "syncedSeq": None,
            "verifiedRev": None,
            "verifiedTurn": None,
            "verifiedSeq": None,
            "reworkCount": prev_released["reworkCount"] if prev_released else 0,
            "reworkReason": None,
            "unknownReason": None,
            "lastChecked": None,
            "summary": None,
            "evidence": [],
            "invalidatedTurns": list(prev_released["invalidatedTurns"]) if prev_released else [],
            "handoffs": list(prev_released["handoffs"]) if prev_released else [],
        }
        tasks[tid] = task
        return dict(task)


def sync_task(home, project_root, leader, task_id, new_state, member=None, turn=None,
              cursor=None, summary=None, reason=None, confirm_checked=None):
    if new_state not in SYNC_STATES:
        raise ValueError(f"不支持的状态: {new_state}")
    with locked_state(home, project_root, leader, write=True) as state:
        tasks = state["tasks"]
        task = require_task(state, task_id)
        if task["status"] == "verified":
            raise ValueError("任务已验收通过；若需求调整或需返工，请先用 amend 或 review --rework")
        if task["status"] == "released":
            raise ValueError("预占已释放；若需重新派发请重新执行 claim")
        if task["status"] == "unknown" and new_state != "unknown":
            checked = (confirm_checked or "").strip()
            if not checked:
                raise ValueError("任务处于 unknown 未知态，必须先人工只读核对并通过 --confirm-checked 说明依据")
            task["lastChecked"] = checked
            task["unknownReason"] = None

        if new_state == "released":
            if task["member"] is not None or member is not None:
                raise ValueError("已绑定成员的任务不能释放预占；如需停写转派请用 handoff")
            dependents = _active_dependents(tasks, task["taskId"])
            if dependents:
                raise ValueError(f"存在依赖该预占的未完成下游任务: {', '.join(dependents)}")
            task["status"] = "released"
            task["summary"] = (reason or summary or "预占已释放").strip()[:500]
            return dict(task)

        if member:
            clean_mid = clean_uuid(member, "成员会话 ID")
            if task["member"] is None:
                rec = require_member(home, project_root, leader, clean_mid, expected_model=task["model"])
                check_member_available(tasks, rec["threadId"], exclude_task_id=task["taskId"])
                task["member"] = rec["threadId"]
            elif task["member"] != clean_mid:
                raise ValueError("任务已绑定其他成员，改派请用 handoff")

        if new_state == "unknown":
            task["status"] = "unknown"
            task["unknownReason"] = (reason or "执行状态未知，待人工只读核对").strip()[:300]
            if cursor and task["member"]:
                state["cursors"][task["member"]] = cursor
            if summary is not None:
                task["summary"] = summary.strip()[:500]
            out = dict(task)
            if task["member"] in state["cursors"]:
                out["afterCursor"] = state["cursors"][task["member"]]
            return out

        if new_state == "reserved":
            if task["member"] is not None:
                raise ValueError("已绑定成员的任务不能退回 reserved")
        else:
            if task["member"] is None:
                raise ValueError(f"状态 {new_state} 需要先绑定已登记成员")
            require_member(home, project_root, leader, task["member"], expected_model=task["model"])
            if new_state in IN_FLIGHT_STATES:
                check_member_available(tasks, task["member"], exclude_task_id=task["taskId"])

        unverified_deps = [d for d in task["after"] if tasks[d]["status"] != "verified"]
        if unverified_deps and not task["draft"] and new_state in ("delivered", "running", "idle"):
            raise ValueError(f"前置依赖尚未验收通过: {', '.join(unverified_deps)}")

        started_before_deps = bool(task.get("inFlightDraft"))
        if new_state in IN_FLIGHT_STATES:
            started_before_deps = started_before_deps or bool(unverified_deps)
            task["inFlightDraft"] = started_before_deps

        if turn is not None:
            turn_id = turn.strip()
            if not turn_id:
                raise ValueError("--turn 不能为空")
            if turn_id in task["invalidatedTurns"]:
                raise ValueError(f"轮次 '{turn_id}' 属于旧版本或已退回返工轮次，不能复用")
            if turn_id == task["turnId"]:
                if task["syncedRev"] != task["rev"]:
                    raise ValueError(f"轮次 '{turn_id}' 属于旧版本，当前 rev={task['rev']} 需提供新轮次")
            else:
                if _turn_ever_used(state, turn_id):
                    raise ValueError(f"轮次 '{turn_id}' 已是历史旧轮次，禁止重放")
                if task["turnId"] and task["turnId"] not in task["invalidatedTurns"]:
                    task["invalidatedTurns"].append(task["turnId"])
                member_turns = state.setdefault("memberTurns", {}).setdefault(task["member"], [])
                member_turns.append(turn_id)
                state["seq"] += 1
                task["turnId"] = turn_id
                task["syncedRev"] = task["rev"]
                task["syncedSeq"] = state["seq"]
                # Starting a brand-new turn when all upstream deps are already verified clears in-flight draft taint
                if not unverified_deps and new_state in IN_FLIGHT_STATES:
                    started_before_deps = False
                    task["inFlightDraft"] = False
                if task["draft"] and not unverified_deps and not started_before_deps:
                    if all(task["syncedSeq"] > (tasks[d]["verifiedSeq"] or 0) for d in task["after"]):
                        task["draft"] = False

        if new_state not in IN_FLIGHT_STATES:
            task["inFlightDraft"] = False

        if new_state == "idle":
            if not task["turnId"] or task["syncedRev"] != task["rev"] or task["turnId"] in task["invalidatedTurns"]:
                raise ValueError(f"置为 idle 需记录当前版本 (rev={task['rev']}) 的有效 --turn")

        if cursor:
            if not task["member"]:
                raise ValueError("记录 --cursor 需要任务已绑定成员")
            state["cursors"][task["member"]] = cursor
        if summary is not None:
            task["summary"] = summary.strip()[:500]
        elif reason is not None and new_state == "blocked":
            task["summary"] = reason.strip()[:500]

        task["status"] = new_state
        out = dict(task)
        if task["member"] in state["cursors"]:
            out["afterCursor"] = state["cursors"][task["member"]]
        return out


def review_task(home, project_root, leader, task_id, passed=False, rework=False,
                turn=None, evidence=None, reason=None, note=None):
    if passed == rework:
        raise ValueError("请明确指定 --pass 或 --rework 之一")
    root = Path(project_root).resolve()
    with locked_state(home, project_root, leader, write=True) as state:
        tasks = state["tasks"]
        task = require_task(state, task_id)
        if task["status"] == "unknown":
            raise ValueError("任务处于 unknown 未知态，请先人工只读核对并 sync 确认状态")

        if passed:
            if not task["member"]:
                raise ValueError("任务未绑定成员，无法验收通过")
            require_member(home, project_root, leader, task["member"], expected_model=task["model"])
            if task["status"] != "idle":
                raise ValueError(f"仅 idle 待验收任务可通过验收（当前状态={task['status']}）")
            if not task["turnId"] or task["syncedRev"] != task["rev"] or task["turnId"] in task["invalidatedTurns"]:
                raise ValueError(f"缺少当前版本 (rev={task['rev']}) 的有效执行轮次")
            if turn is not None and turn.strip() != task["turnId"]:
                raise ValueError(f"验收轮次不匹配: 记录为 {task['turnId']}，传入为 {turn}")
            for dep_id in task["after"]:
                dep = tasks[dep_id]
                if dep["status"] != "verified":
                    raise ValueError(f"前置依赖 '{dep_id}' 尚未验收通过（状态={dep['status']}）")
                if (task["syncedSeq"] or 0) <= (dep["verifiedSeq"] or 0):
                    raise ValueError(f"当前轮次早于前置依赖 '{dep_id}' 的最新验收，请续派联调并 sync 新轮次")
            if task.get("draft"):
                raise ValueError("草稿任务需在全部前置依赖验收通过后补跑正式验证轮次并 sync 新 turn")
            if not evidence:
                raise ValueError("验收通过必须提供 --evidence 真实证据路径")
            normalized_ev = []
            for item in evidence:
                raw = str(item).strip()
                if not raw:
                    raise ValueError("证据路径不能为空")
                p = Path(raw)
                resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
                if not resolved.exists():
                    raise ValueError(f"证据路径不存在: {raw}")
                try:
                    normalized_ev.append(resolved.relative_to(root).as_posix())
                except ValueError:
                    normalized_ev.append(str(resolved))
            state["seq"] += 1
            task["status"] = "verified"
            task["verifiedRev"] = task["rev"]
            task["verifiedTurn"] = task["turnId"]
            task["verifiedSeq"] = state["seq"]
            task["draft"] = False
            task["reworkReason"] = None
            task["evidence"] = normalized_ev
            if note is not None:
                task["summary"] = note.strip()[:500]
            unlocked = [
                tid for tid, t in tasks.items()
                if task["taskId"] in t["after"]
                and t["status"] not in ("verified", "released")
                and all(tasks[d]["status"] == "verified" for d in t["after"])
            ]
            return {**task, "unlockedTasks": unlocked}

        gap = (reason or "").strip()
        if not gap:
            raise ValueError("退回返工必须通过 --reason 说明具体问题")
        if not task["member"]:
            raise ValueError("任务尚未绑定成员，无法退回返工")
        if task["status"] in ("reserved", "claimed", "delivered", "running", "unknown", "released"):
            raise ValueError(f"任务当前状态为 {task['status']}，请先等待本轮停稳并 sync 为 idle/blocked 后再退回返工")
        fold = is_case_insensitive_fs(root)
        downstream = find_downstream_tasks(tasks, task["taskId"])
        ensure_downstream_safe_to_invalidate(tasks, downstream)
        reopen_ids = {task["taskId"], *downstream}
        for rid in reopen_ids:
            check_write_conflicts(tasks, tasks[rid]["write"], exclude_ids=reopen_ids, fold=fold)
        for did in downstream:
            invalidate_turn(tasks[did])
            if tasks[did]["status"] != "reserved":
                tasks[did]["status"] = "stale"
        invalidate_turn(task)
        task["reworkCount"] += 1
        task["reworkReason"] = gap[:400]
        task["status"] = "rework"
        scope_txt = ", ".join(task["write"]) or "只读"
        accept_txt = task["accept"] or "按原验收标准复测"
        delta = (
            f"[返工 {task['taskId']} rev={task['rev']} #{task['reworkCount']}] "
            f"仅修复：{task['reworkReason']}。可写范围：{scope_txt}。验收：{accept_txt}。"
        )
        return {**task, "deltaPrompt": delta, "invalidatedDownstream": downstream}


def amend_task(home, project_root, leader, task_id, goal=None, accept=None,
               write=None, after=None, allow_draft=False):
    if goal is None and accept is None and write is None and after is None:
        raise ValueError("amend 至少需要指定 --goal、--accept、--write 或 --after 之一")
    fold = is_case_insensitive_fs(project_root)
    with locked_state(home, project_root, leader, write=True) as state:
        tasks = state["tasks"]
        task = require_task(state, task_id)
        if task["status"] == "released":
            raise ValueError("预占已释放；请直接用 claim 创建新预占")
        if task["status"] in ("delivered", "running", "unknown"):
            raise ValueError(
                f"任务当前处于 {task['status']} 在途/未知态，禁止直接 amend；请先等待本轮结束或确认停写并 sync 为 idle/blocked"
            )
        tid = task["taskId"]
        new_after = normalize_deps(tasks, tid, after) if after is not None else list(task["after"])
        unverified = [d for d in new_after if tasks[d]["status"] != "verified"]
        if unverified and not (allow_draft or task["draft"]):
            raise ValueError(f"前置依赖尚未验收通过: {', '.join(unverified)}（仅草稿可加 --allow-draft）")
        new_write = normalize_write_paths(project_root, write) if write is not None else list(task["write"])
        if write is not None and task["member"] is not None:
            for old_path in task["write"]:
                if not any(path_within(old_path, nw, fold=fold) for nw in new_write):
                    raise ValueError(
                        f"已绑定成员的任务 amend 不可直接释放原写范围 '{old_path}'（防止未验收改动失去写锁保护）"
                    )
        downstream = find_downstream_tasks(tasks, tid)
        ensure_downstream_safe_to_invalidate(tasks, downstream)
        reopen_ids = {tid, *downstream}
        check_write_conflicts(tasks, new_write, exclude_ids=reopen_ids, fold=fold)
        for did in downstream:
            check_write_conflicts(tasks, tasks[did]["write"], exclude_ids=reopen_ids, fold=fold)
            for left in new_write:
                for right in tasks[did]["write"]:
                    if paths_overlap(left, right, fold=fold):
                        raise ValueError(f"变更后的写范围 '{left}' 与下游任务 '{did}' 重叠")

        task["rev"] += 1
        if goal is not None:
            task["goal"] = goal.strip()
        if accept is not None:
            task["accept"] = accept.strip()
        task["write"] = new_write
        task["after"] = new_after
        task["draft"] = bool(unverified)
        invalidate_turn(task)
        if task["status"] != "reserved":
            task["status"] = "stale"
        for did in downstream:
            invalidate_turn(tasks[did])
            if tasks[did]["status"] != "reserved":
                tasks[did]["status"] = "stale"
        return {**task, "invalidatedDownstream": downstream}


def handoff_task(home, project_root, leader, task_id, to_member, model=None,
                 confirm_stopped=None, files=None, note=None):
    fold = is_case_insensitive_fs(project_root)
    with locked_state(home, project_root, leader, write=True) as state:
        tasks = state["tasks"]
        task = require_task(state, task_id)
        if task["status"] in ("verified", "released"):
            raise ValueError(f"任务当前为 {task['status']}，无需转派")
        if task["status"] in ("delivered", "running", "unknown"):
            raise ValueError(
                f"任务当前为 {task['status']}，请先确认原成员停写并 sync 为 idle/blocked/rework/stale/claimed 后再转派"
            )
        stopped = (confirm_stopped or "").strip()
        if task["member"] is not None and not stopped:
            raise ValueError("转派已绑定成员的任务必须通过 --confirm-stopped 说明原成员停写依据")
        rec = require_member(home, project_root, leader, to_member, expected_model=model)
        new_tid = rec["threadId"]
        if new_tid == task["member"]:
            raise ValueError("目标成员与当前负责成员相同")
        check_member_available(tasks, new_tid, exclude_task_id=task["taskId"])
        touched = normalize_write_paths(project_root, files) if files else []
        for item in touched:
            if not task["write"] or not any(path_within(item, allowed, fold=fold) for allowed in task["write"]):
                raise ValueError(f"交接文件 '{item}' 超出该任务声明的写范围")

        prev_member = task["member"]
        invalidate_turn(task)
        task["handoffs"].append({
            "from": prev_member,
            "to": new_tid,
            "model": rec["model"],
            "rev": task["rev"],
            "confirmStopped": stopped,
            "files": touched,
            "note": (note or "").strip()[:300],
        })
        task["member"] = new_tid
        task["model"] = rec["model"]
        task["status"] = "claimed"
        summary = (
            f"[交接 {task['taskId']} rev={task['rev']}] 目标：{task['goal'] or '见原任务'}。"
            f"原成员已改：{', '.join(touched) or '无'}。交接说明：{(note or '').strip() or '无'}。"
            f"可写范围：{', '.join(task['write']) or '只读'}。验收：{task['accept'] or '按原标准'}。"
        )
        return {**task, "handoffSummary": summary}


def next_snapshot(home, project_root, leader):
    members = load_members(home, project_root, leader)
    with locked_state(home, project_root, leader, write=False) as state:
        tasks = state["tasks"]
        cursors = state["cursors"]
        wait_map = {}
        ready_dispatch = []
        ready_review = []
        waiting_deps = []
        manual_check = []
        busy_members = set()

        for tid, task in tasks.items():
            st = task["status"]
            mid = task.get("member")
            if st not in ("verified", "released") and mid:
                busy_members.add(mid)
            if st in ("verified", "released"):
                continue
            if st in IN_FLIGHT_STATES:
                if mid and mid not in wait_map:
                    entry = {"threadId": mid, "hostId": "local"}
                    if mid in cursors:
                        entry["afterCursor"] = cursors[mid]
                    wait_map[mid] = entry
                continue
            if st in ("unknown", "blocked"):
                manual_check.append({
                    "taskId": tid,
                    "status": st,
                    "member": mid,
                    "model": task["model"],
                    "rev": task["rev"],
                    "reason": task["unknownReason"] if st == "unknown" else task["summary"],
                })
                continue

            unverified_deps = [d for d in task["after"] if tasks[d]["status"] != "verified"]
            if st == "idle":
                if unverified_deps:
                    waiting_deps.append({
                        "taskId": tid, "status": st, "member": mid,
                        "waitingOn": unverified_deps, "reason": "draft_waiting_upstream",
                    })
                elif (
                    task["syncedRev"] != task["rev"]
                    or any((task["syncedSeq"] or 0) <= (tasks[d]["verifiedSeq"] or 0) for d in task["after"])
                ):
                    ready_dispatch.append({
                        "taskId": tid, "status": st, "member": mid, "model": task["model"],
                        "rev": task["rev"], "action": "verify_after_deps",
                    })
                else:
                    ready_review.append({
                        "taskId": tid, "member": mid, "model": task["model"],
                        "rev": task["rev"], "turnId": task["turnId"],
                    })
                continue

            if unverified_deps and not task["draft"]:
                waiting_deps.append({
                    "taskId": tid, "status": st, "member": mid,
                    "waitingOn": unverified_deps, "reason": "waiting_upstream",
                })
            else:
                action = "bind_and_dispatch" if st == "reserved" else (
                    "dispatch_draft" if unverified_deps else st
                )
                ready_dispatch.append({
                    "taskId": tid, "status": st, "member": mid, "model": task["model"],
                    "rev": task["rev"], "reworkCount": task["reworkCount"], "action": action,
                })

        idle_members = [
            row for mid, row in members.items() if mid not in busy_members
        ]
        active_tasks = [t for t in tasks.values() if t["status"] != "released"]
        return {
            "project": str(Path(project_root).resolve()),
            "leader": clean_uuid(leader, "总控会话 ID"),
            "waitTargets": list(wait_map.values()),
            "readyToDispatch": ready_dispatch,
            "readyToReview": ready_review,
            "waitingOnDeps": waiting_deps,
            "needsManualCheck": manual_check,
            "idleMembers": idle_members,
            "stats": {
                "total": len(active_tasks),
                "verified": sum(1 for t in tasks.values() if t["status"] == "verified"),
                "released": sum(1 for t in tasks.values() if t["status"] == "released"),
                "inFlight": sum(1 for t in tasks.values() if t["status"] in IN_FLIGHT_STATES),
                "readyToDispatch": len(ready_dispatch),
                "readyToReview": len(ready_review),
                "waitingOnDeps": len(waiting_deps),
                "needsManualCheck": len(manual_check),
                "reworkTotal": sum(t["reworkCount"] for t in tasks.values()),
            },
        }
