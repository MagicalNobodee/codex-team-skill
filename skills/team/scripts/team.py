"""Read-only checks and per-leader membership for desktop Team threads."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import urllib.request
import uuid

sys.dont_write_bytecode = True
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from ledger import (
    SYNC_STATES,
    amend_task,
    claim_task,
    clean_uuid,
    handoff_task,
    legacy_members_dir,
    load_members,
    members_dir,
    next_snapshot,
    review_task,
    save_member_record,
    sync_task,
)
from titles import MODELS, model_routes, title as sidebar_title

HOME = Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")
BINARY = os.environ.get("TEAM_CODEX_BIN") or "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
BRIDGE_PORT = int(os.environ.get("TEAM_BRIDGE_PORT") or 8000)
ROUTER_PORT = int(os.environ.get("TEAM_ROUTER_PORT") or 18001)

def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)

def timeout(*_):
    raise TimeoutError("App Server 未响应")

def read_rpc(method, params):
    with subprocess.Popen([BINARY,"app-server","--listen","stdio://"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as proc:
        signal.signal(signal.SIGALRM,timeout)
        signal.alarm(18)
        try:
            def send(data):
                print(json.dumps(data),file=proc.stdin,flush=True)
            def request(i,method,params):
                send(dict(id=i,method=method,params=params))
                for line in proc.stdout:
                    result=json.loads(line)
                    if result.get("id")==i and "method" not in result:
                        if "error" in result:
                            raise RuntimeError("App Server "+method+" 失败")
                        return result["result"]
                raise RuntimeError("App Server 连接中断")
            request(1,"initialize",dict(clientInfo=dict(name="team_check",version="1.0"),
                                       capabilities=dict(experimentalApi=True)))
            send(dict(method="initialized"))
            return request(2,method,params)
        finally:
            signal.alarm(0)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()

def metadata(tid):
    return read_rpc("thread/read",dict(threadId=tid,includeTurns=False))["thread"]

def get(port,path):
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            f"http://127.0.0.1:{port}/{path}",timeout=6) as resp:
        return json.load(resp)

def doctor(leader):
    info=metadata(leader)
    cwd=info["cwd"]
    summary=dict(leader=leader,model=info.get("model"),cwd=cwd,tag=leader[-6:],
                 leaderScope="总控定方向、亲写派单、按需审样、验收成品、无冲突合并和汇报。执行、测试、修复均派给成员。")
    skills=read_rpc("skills/list",dict(cwds=[cwd],forceReload=True))
    summary["skill"]=any(s["name"]=="team" and s["enabled"] and
                         Path(s["path"]).resolve()==Path(__file__).resolve().parents[1]/"SKILL.md"
                         for group in skills["data"] for s in group["skills"])
    try:
        hub=get(BRIDGE_PORT,"api/status")["hub"]
        router={m["slug"] for m in get(ROUTER_PORT,"v1/models")["models"]}
        bridge={m["id"] for m in get(BRIDGE_PORT,"v1/models")["data"]}
        free=max(0,hub["parallel_capacity"]-hub["active_slots_busy"]-hub["queued_requests"])
        models=sorted(bridge & router & MODELS) if hub.get("browser_connected") else []
        summary.update(models=models,free=free if models else 0,queued=hub["queued_requests"])
    except (OSError,ValueError,KeyError,TypeError):
        summary.update(models=[],free=0,error="无法确认 Gemini Bridge 和分流器状态")
    summary["routes"]=model_routes(summary["models"])
    emit(summary)

def register(directory,leader,tid,model,kind,expected_cwd=None):
    if model not in MODELS:
        raise ValueError("成员模型不在 Team 白名单内")
    if tid==leader:
        raise ValueError("不能登记总控自身")
    member=metadata(tid)
    parent=metadata(leader)
    parent_cwd=Path(parent["cwd"]).resolve()
    if expected_cwd is not None and parent_cwd!=Path(expected_cwd).resolve():
        raise ValueError("当前目录与总控工作目录不一致")
    if Path(member["cwd"]).resolve()!=parent_cwd:
        raise ValueError("成员与总控工作目录不一致")
    title=member.get("name") or ""
    if member.get("model")!=model:
        raise ValueError("成员模型不匹配")
    if kind=="managed":
        state=json.loads((HOME/"team-managed"/leader/(tid+".json")).read_text())
        if state["threadId"]!=tid or state["model"]!=model or title!=sidebar_title(state["role"],model):
            raise ValueError("控制成员不匹配")
    else:
        role=title.split(" · ")[-1].split(" ")[0]
        expected=sidebar_title(role,model)
        if not (member.get("preview") or "").startswith("[Team "+leader[-6:]+"]"):
            raise ValueError("缺少团队标记，先核对创建结果")
        if title!=expected:
            raise ValueError("成员标题核验失败")
    data=dict(threadId=tid,model=model,title=title,mode=kind)
    save_member_record(directory,tid,data,legacy_dir=legacy_members_dir(HOME,leader))
    emit(data)

def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser()
    sub=parser.add_subparsers(dest="command",required=True)
    sub.add_parser("doctor")
    sub.add_parser("list")
    sub.add_parser("next")
    names=sub.add_parser("title")
    names.add_argument("role")
    names.add_argument("model",nargs="?",choices=sorted(MODELS))
    reg=sub.add_parser("register")
    reg.add_argument("thread")
    reg.add_argument("model",choices=sorted(MODELS))
    reg.add_argument("--mode",choices=["desktop","managed"],default="desktop")

    claim=sub.add_parser("claim")
    claim.add_argument("task")
    claim.add_argument("--member")
    claim.add_argument("--model",choices=sorted(MODELS))
    claim.add_argument("--goal")
    claim.add_argument("--accept")
    claim.add_argument("--write",nargs="*")
    claim.add_argument("--after",nargs="*")
    claim.add_argument("--allow-draft",action="store_true")
    claim.add_argument("--release",action="store_true")
    claim.add_argument("--reason")

    sync=sub.add_parser("sync")
    sync.add_argument("task")
    sync.add_argument("--state",required=True,choices=SYNC_STATES)
    sync.add_argument("--member")
    sync.add_argument("--turn")
    sync.add_argument("--cursor")
    sync.add_argument("--summary")
    sync.add_argument("--reason")
    sync.add_argument("--confirm-checked")

    rev=sub.add_parser("review")
    rev.add_argument("task")
    group=rev.add_mutually_exclusive_group(required=True)
    group.add_argument("--pass",dest="passed",action="store_true")
    group.add_argument("--rework",action="store_true")
    rev.add_argument("--turn")
    rev.add_argument("--evidence",nargs="+")
    rev.add_argument("--reason")
    rev.add_argument("--note")

    amend=sub.add_parser("amend")
    amend.add_argument("task")
    amend.add_argument("--goal")
    amend.add_argument("--accept")
    amend.add_argument("--write",nargs="*")
    amend.add_argument("--after",nargs="*")
    amend.add_argument("--allow-draft",action="store_true")

    hand=sub.add_parser("handoff")
    hand.add_argument("task")
    hand.add_argument("--to",required=True)
    hand.add_argument("--model",choices=sorted(MODELS))
    hand.add_argument("--confirm-stopped")
    hand.add_argument("--files",nargs="*")
    hand.add_argument("--note")

    args=parser.parse_args()
    raw_leader=os.environ.get("CODEX_THREAD_ID")
    if not raw_leader:
        raise ValueError("缺少 CODEX_THREAD_ID 环境变量")
    leader=clean_uuid(raw_leader,"总控会话 ID")
    project=Path.cwd().resolve()
    directory=members_dir(HOME,project,leader)
    if args.command=="title":
        print(sidebar_title(args.role,args.model,not args.model))
    elif args.command=="doctor":
        doctor(leader)
    elif args.command=="register":
        register(directory,leader,clean_uuid(args.thread,"成员会话 ID"),args.model,args.mode,expected_cwd=project)
    elif args.command=="claim":
        emit(claim_task(HOME,project,leader,args.task,member=args.member,model=args.model,
                        goal=args.goal,accept=args.accept,write=args.write,
                        after=args.after,allow_draft=args.allow_draft,
                        release=args.release,reason=args.reason))
    elif args.command=="sync":
        emit(sync_task(HOME,project,leader,args.task,args.state,member=args.member,
                       turn=args.turn,cursor=args.cursor,summary=args.summary,
                       reason=args.reason,confirm_checked=args.confirm_checked))
    elif args.command=="review":
        emit(review_task(HOME,project,leader,args.task,passed=args.passed,rework=args.rework,
                         turn=args.turn,evidence=args.evidence,reason=args.reason,note=args.note))
    elif args.command=="amend":
        emit(amend_task(HOME,project,leader,args.task,goal=args.goal,accept=args.accept,
                        write=args.write,after=args.after,allow_draft=args.allow_draft))
    elif args.command=="handoff":
        emit(handoff_task(HOME,project,leader,args.task,to_member=args.to,model=args.model,
                          confirm_stopped=args.confirm_stopped,files=args.files,note=args.note))
    elif args.command=="next":
        emit(next_snapshot(HOME,project,leader))
    else:
        emit(list(load_members(HOME,project,leader).values()))

if __name__=="__main__":
    try:
        main()
    except (OSError,ValueError,RuntimeError,KeyError) as exc:
        sys.exit(str(exc))
