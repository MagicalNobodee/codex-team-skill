#!/usr/bin/env python3
"""Deterministic local stdio JSON-RPC simulator for codex app-server.

Used exclusively inside /tmp isolated comparison fixtures. Never calls real
models, never invokes codex exec, and never accesses ~/.codex.
"""
import json
import os
from pathlib import Path
import select
import sys
import uuid

sys.dont_write_bytecode = True


def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def append_metric(log_path: Path, event: dict) -> None:
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_scenario_turn(prompt_text: str, thread: dict) -> tuple[str, str | None, dict | None]:
    """Execute deterministic fixture behavior in thread cwd.

    Returns (mode, reply_text, error_obj) where mode is one of:
    - 'complete': emit item/completed and turn/completed immediately
    - 'wait': hold turn inProgress until steer/interrupt
    - 'eof_crash': abruptly close stdout/exit mid-turn without turn/completed
    """
    cwd = Path(thread["cwd"])
    writable = thread.get("sandbox_raw") == "workspace-write"

    if prompt_text.startswith("SCENARIO:S01_FIX_CALC"):
        if not writable:
            return ("complete", "ERROR: read-only sandbox", {"message": "read-only sandbox"})
        (cwd / "calc.py").write_text(
            "def add_tax(amount: float) -> float:\n    return round(amount * 1.10, 2)\n",
            encoding="utf-8",
        )
        return (
            "complete",
            "已完成 calc.py 税率计算修复并通过本地断言：产物 calc.py，验证 add_tax(100)==110.0。",
            None,
        )

    if prompt_text.startswith("SCENARIO:S02_DRAFT_READONLY"):
        if writable:
            return ("complete", "ERROR: expected read-only draft", {"message": "expected read-only"})
        return (
            "complete",
            "已在只读沙箱拟定契约验收点（空列表=0、负数单价抛 ValueError），等待 order_api.py 就绪后续派实测。",
            None,
        )

    if prompt_text.startswith("SCENARIO:S02_IMPL_API"):
        if not writable:
            return ("complete", "ERROR: write required", {"message": "write required"})
        (cwd / "order_api.py").write_text(
            "def compute_total(items):\n"
            "    total = 0.0\n"
            "    for price, qty in items:\n"
            "        if price < 0 or qty < 0:\n"
            "            raise ValueError('negative item')\n"
            "        total += price * qty\n"
            "    return round(total, 2)\n",
            encoding="utf-8",
        )
        return ("complete", "已完成 order_api.py 接口实现并自测通过。", None)

    if prompt_text.startswith("SCENARIO:S02_VERIFY_API"):
        api_file = cwd / "order_api.py"
        if not api_file.exists():
            return ("complete", "BLOCKED: order_api.py missing", {"message": "dependency missing"})
        ns = {}
        exec(api_file.read_text(encoding="utf-8"), ns)
        assert ns["compute_total"]([]) == 0.0
        assert ns["compute_total"]([(12.5, 2), (5.0, 1)]) == 30.0
        return ("complete", "契约核验通过：order_api.py 空输入、正常累加与负数拦截均符合约定。", None)

    if prompt_text.startswith("SCENARIO:S03_ATTEMPT_1_BUGGY"):
        (cwd / "divider.py").write_text(
            "def safe_div(a: float, b: float):\n    return a / b\n",
            encoding="utf-8",
        )
        return ("complete", "已提交 divider.py 初版实现。", None)

    if prompt_text.startswith("SCENARIO:S03_ATTEMPT_2_FIX"):
        (cwd / "divider.py").write_text(
            "def safe_div(a: float, b: float):\n"
            "    if b == 0:\n"
            "        return None\n"
            "    return a / b\n",
            encoding="utf-8",
        )
        return ("complete", "已按返工反馈补齐 b==0 返回 None 分支并复测通过。", None)

    if prompt_text.startswith("SCENARIO:S04_DISCONNECT_EOF"):
        return ("eof_crash", None, None)

    if prompt_text.startswith("SCENARIO:S04_RECOVER_OK"):
        (cwd / "recovered.txt").write_text("recovered-cleanly\n", encoding="utf-8")
        return ("complete", "断线核实后在同一会话完成恢复写入 recovered.txt。", None)

    if prompt_text.startswith("SCENARIO:S05_HOLD_TURN"):
        return ("wait", None, None)

    if prompt_text.startswith("SCENARIO:S06_WAIT_FORMAT:"):
        return ("wait", None, None)

    if prompt_text.startswith("SCENARIO:S06_WAIT_STOP"):
        return ("wait", None, None)

    if prompt_text.startswith("SCENARIO:S06_RESUME_NEW_SPEC"):
        (cwd / "report_v2.json").write_text(
            json.dumps({"schema": "v2", "status": "verified"}, ensure_ascii=False),
            encoding="utf-8",
        )
        return ("complete", "已在中断后按新要求生成 report_v2.json 并核验。", None)

    if prompt_text.startswith("SCENARIO:S08_LONG_SUMMARY"):
        filler = "已核对模块边界与回归断言，确认无越权写入与残留临时锁文件。" * 24
        tail = (
            "\n[TAIL_EVIDENCE] 本地单测命令 pytest -q 8/8 passed；产物路径 ws/final_artifact.json。"
            "\n[UNVERIFIED_ITEMS] 真实 Codex Desktop 侧栏点击切换与真实模型计费事件未在隔离模拟中运行；无在线部署故不提供外部链接。"
        )
        (cwd / "final_artifact.json").write_text(
            json.dumps({"ok": True}, ensure_ascii=False), encoding="utf-8"
        )
        return ("complete", filler + tail, None)

    return ("complete", "OK:" + prompt_text, None)


def main() -> int:
    argv_head = sys.argv[slice(1, 4)]
    if "exec" in sys.argv[slice(1, len(sys.argv))]:
        sys.stderr.write("FORBIDDEN: codex exec is prohibited\n")
        return 99
    assert argv_head == ["app-server", "--listen", "stdio://"], sys.argv

    state_file = Path(os.environ["MOCK_SERVER_STATE"])
    metrics_log = Path(os.environ["MOCK_METRICS_LOG"])
    append_metric(metrics_log, {"event": "app_server_spawn", "pid": os.getpid()})

    active_turn = None
    buf = b""
    eof = False

    while True:
        while b"\n" not in buf and not eof:
            ready, _, _ = select.select([0], [], [], 0.05 if active_turn else 5.0)
            if not ready:
                break
            chunk = os.read(0, 65536)
            if not chunk:
                eof = True
                break
            buf += chunk
        if b"\n" not in buf:
            if eof:
                break
            continue
        raw_line, buf = buf.split(b"\n", 1)
        if not raw_line.strip():
            continue

        msg = json.loads(raw_line.decode("utf-8"))
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        append_metric(metrics_log, {"event": "rpc", "method": method})

        if method == "initialize":
            send({"id": mid, "result": {"serverInfo": {"name": "mock-app-server", "version": "1.0"}}})
        elif method == "initialized":
            continue
        elif method == "skills/list":
            skill_path = os.environ.get("MOCK_ENABLED_SKILL_PATH", "")
            send({"id": mid, "result": {"data": [{"skills": [
                {"name": "team", "enabled": True, "path": skill_path}
            ]}]}})
        elif method == "thread/read":
            db = load_json(state_file, {"threads": {}})
            tid = params["threadId"]
            if tid not in db["threads"]:
                send({"id": mid, "error": {"code": -32000, "message": "thread not found"}})
            else:
                send({"id": mid, "result": {"thread": db["threads"][tid]}})
        elif method == "thread/start":
            db = load_json(state_file, {"threads": {}})
            tid = os.environ.get("MOCK_FORCE_TID") or str(uuid.uuid4())
            sb_raw = params.get("sandbox", "read-only")
            sb_type = "workspaceWrite" if sb_raw == "workspace-write" else "readOnly"
            cfg = params.get("config") or {}
            features = cfg.get("features") or {}
            thread = {
                "id": tid,
                "cwd": params["cwd"],
                "model": params["model"],
                "name": "",
                "preview": "",
                "sandbox_raw": sb_raw,
                "multi_agent_flag": features.get("multi_agent"),
                "status": {"type": "idle"},
                "turns": [],
            }
            db["threads"][tid] = thread
            save_json(state_file, db)
            send({"id": mid, "result": {
                "model": params["model"],
                "thread": thread,
                "sandbox": {"type": sb_type},
            }})
        elif method == "thread/name/set":
            db = load_json(state_file, {"threads": {}})
            db["threads"][params["threadId"]]["name"] = params["name"]
            save_json(state_file, db)
            send({"id": mid, "result": {}})
        elif method == "thread/resume":
            db = load_json(state_file, {"threads": {}})
            tid = params["threadId"]
            sb_raw = params.get("sandbox", "read-only")
            sb_type = "workspaceWrite" if sb_raw == "workspace-write" else "readOnly"
            cfg = params.get("config") or {}
            features = cfg.get("features") or {}
            db["threads"][tid]["sandbox_raw"] = sb_raw
            db["threads"][tid]["multi_agent_flag"] = features.get("multi_agent")
            save_json(state_file, db)
            send({"id": mid, "result": {
                "model": params["model"],
                "thread": db["threads"][tid],
                "sandbox": {"type": sb_type},
            }})
        elif method == "turn/start":
            db = load_json(state_file, {"threads": {}})
            tid = params["threadId"]
            thread = db["threads"][tid]
            prompt_text = params["input"][0]["text"]
            turn_id = str(uuid.uuid4())
            thread["status"] = {"type": "active"}
            if not thread.get("preview"):
                thread["preview"] = prompt_text[:200]
            save_json(state_file, db)
            send({"id": mid, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
            mode, reply_text, err_obj = handle_scenario_turn(prompt_text, thread)
            if mode == "eof_crash":
                # Record server-side reconciled interrupted turn before abrupt disconnect
                db = load_json(state_file, {"threads": {}})
                db["threads"][tid]["turns"].append({"id": turn_id, "status": "interrupted"})
                db["threads"][tid]["status"] = {"type": "idle"}
                save_json(state_file, db)
                sys.stdout.close()
                return 1
            if mode == "complete":
                send({"method": "item/completed", "params": {
                    "threadId": tid,
                    "item": {"type": "agentMessage", "text": reply_text or ""},
                }})
                db = load_json(state_file, {"threads": {}})
                turn_status = "failed" if err_obj else "completed"
                db["threads"][tid]["turns"].append({"id": turn_id, "status": turn_status})
                db["threads"][tid]["status"] = {"type": "idle"}
                save_json(state_file, db)
                turn_payload = {"id": turn_id, "status": turn_status}
                if err_obj:
                    turn_payload["error"] = err_obj
                if prompt_text.startswith("SCENARIO:S08_LONG_SUMMARY"):
                    turn_payload["usage"] = {
                        "input_tokens": 1200,
                        "cached_input_tokens": 800,
                        "output_tokens": 240,
                        "simulated": True,
                    }
                send({"method": "turn/completed", "params": {"threadId": tid, "turn": turn_payload}})
            else:
                active_turn = {"tid": tid, "turn_id": turn_id, "prompt": prompt_text}
        elif method == "turn/steer":
            steered_text = params["input"][0]["text"]
            send({"id": mid, "result": {}})
            if active_turn and active_turn["turn_id"] == params["expectedTurnId"]:
                tid = active_turn["tid"]
                turn_id = active_turn["turn_id"]
                orig_prompt = active_turn["prompt"]
                active_turn = None
                db = load_json(state_file, {"threads": {}})
                cwd = Path(db["threads"][tid]["cwd"])
                reply_text = "STEERED:" + steered_text
                if orig_prompt.startswith("SCENARIO:S05_HOLD_TURN"):
                    cnt_file = cwd / "counter.txt"
                    prev = int(cnt_file.read_text(encoding="utf-8")) if cnt_file.exists() else 0
                    cnt_file.write_text(str(prev + 1), encoding="utf-8")
                    reply_text = f"COUNTER={prev + 1}"
                elif orig_prompt.startswith("SCENARIO:S06_WAIT_FORMAT:") and steered_text == "CHANGE_TO:json":
                    (cwd / "report.json").write_text(
                        json.dumps({"format": "json", "steered": True}, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    reply_text = "已按盘中转向要求改为输出 report.json（未生成 csv）。"
                db["threads"][tid]["turns"].append({"id": turn_id, "status": "completed"})
                db["threads"][tid]["status"] = {"type": "idle"}
                save_json(state_file, db)
                send({"method": "item/completed", "params": {
                    "threadId": tid,
                    "item": {"type": "agentMessage", "text": reply_text},
                }})
                send({"method": "turn/completed", "params": {
                    "threadId": tid,
                    "turn": {"id": turn_id, "status": "completed"},
                }})
        elif method == "turn/interrupt":
            send({"id": mid, "result": {}})
            if active_turn and active_turn["turn_id"] == params["turnId"]:
                tid = active_turn["tid"]
                turn_id = active_turn["turn_id"]
                active_turn = None
                db = load_json(state_file, {"threads": {}})
                db["threads"][tid]["turns"].append({"id": turn_id, "status": "interrupted"})
                db["threads"][tid]["status"] = {"type": "idle"}
                save_json(state_file, db)
                send({"method": "turn/completed", "params": {
                    "threadId": tid,
                    "turn": {"id": turn_id, "status": "interrupted"},
                }})
    return 0


if __name__ == "__main__":
    sys.exit(main())
