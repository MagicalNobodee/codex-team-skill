"""One foreground App Server per managed turn. Private control channel, no daemon."""
import argparse
import asyncio
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import uuid
from titles import MODELS, title as sidebar_title

APP = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "team-managed"


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode()


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def identifier(value):
    return str(uuid.UUID(value))


def save(path, state):
    temp = path.with_suffix(".tmp")
    temp.write_bytes(encode(state))
    temp.replace(path)


def load(path):
    state = json.loads(path.read_bytes())
    if state["threadId"] != path.stem or state["model"] not in MODELS:
        raise ValueError("Invalid member record")
    if Path(state["cwd"]) != Path.cwd():
        raise ValueError("Use this member's original working directory")
    return state


def address(path):
    return str(HOME / (hashlib.sha256(str(path).encode()).hexdigest()[:24] + ".sock"))


def inputs(text):
    return [{"type": "text", "text": text, "text_elements": []}]


class Server:
    def __init__(self, proc):
        self.proc = proc
        self.requests = {}
        self.finished = asyncio.get_running_loop().create_future()
        self.answer = ""
        self.thread_id = None

    async def rpc(self, method, **params):
        key = uuid.uuid4().hex
        future = self.requests[key] = asyncio.get_running_loop().create_future()
        try:
            self.proc.stdin.write(encode(dict(id=key, method=method, params=params)))
            return await asyncio.wait_for(future, 30)
        finally:
            self.requests.pop(key, None)

    async def read(self):
        try:
            while line := await self.proc.stdout.readline():
                event = json.loads(line)
                key = event.get("id")
                method = event.get("method")
                if method and key is not None:
                    self.proc.stdin.write(encode(dict(id=key, error=dict(
                        code=-32601, message="Interactive requests unavailable"))))
                elif key in self.requests:
                    f = self.requests[key]
                    if not f.done():
                        if "error" in event:
                            f.set_exception(RuntimeError(event["error"]["message"][:400]))
                        else:
                            f.set_result(event["result"])
                else:
                    p = event.get("params") or {}
                    if not self.thread_id or p.get("threadId") != self.thread_id:
                        continue
                    if method == "item/completed" and p["item"]["type"] == "agentMessage":
                        self.answer = p["item"]["text"]
                    if method == "turn/completed" and not self.finished.done():
                        self.finished.set_result(p["turn"])
        finally:
            for f in self.requests.values():
                if not f.done():
                    f.set_exception(RuntimeError("App Server disconnected"))
            if not self.finished.done():
                self.finished.cancel()


async def control(server, state, reader, writer):
    try:
        try:
            req = json.loads(await asyncio.wait_for(reader.readline(), 5))
            if req["turnId"] != state["turnId"] or server.finished.done():
                raise ValueError("Stale turn")
            tid = state["threadId"]
            if req["command"] == "steer":
                await server.rpc("turn/steer", threadId=tid, expectedTurnId=state["turnId"],
                                 input=inputs(req["text"]))
            elif req["command"] == "stop":
                await server.rpc("turn/interrupt", threadId=tid, turnId=state["turnId"])
            else:
                raise ValueError("Unknown command")
            reply = dict(accepted=True, threadId=tid, turnId=state["turnId"])
        except Exception as exc:
            reply = dict(error=str(exc))
        writer.write(encode(reply))
        await writer.drain()
    finally:
        writer.close()


async def manage(server, args, folder, text):
    await server.rpc("initialize", clientInfo=dict(name="team_managed", version="1.0"),
                     capabilities=dict(experimentalApi=True))
    server.proc.stdin.write(encode(dict(method="initialized")))
    if args.command == "start":
        title = sidebar_title(args.role, args.model)
        state = dict(role=args.role, model=args.model, cwd=str(Path.cwd()), write=args.write)
    else:
        path = folder / (args.thread + ".json")
        state = load(path)
    options = dict(model=state["model"], cwd=state["cwd"], approvalPolicy="never",
                   sandbox="workspace-write" if state["write"] else "read-only",
                   config={"features": {"multi_agent": False}, "model_reasoning_effort": "none"})
    if args.command == "start":
        result = await server.rpc("thread/start", **options)
        tid = state["threadId"] = identifier(result["thread"]["id"])
        path = folder / (tid + ".json")
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == "resume":
            state = load(path)
            tid = args.thread
            current = (await server.rpc("thread/read", threadId=tid, includeTurns=True))["thread"]
            if (current["status"]["type"] not in ("idle", "notLoaded") or not current["turns"]
                    or current["turns"][-1]["id"] != state["turnId"]
                    or current["turns"][-1]["status"] == "inProgress"):
                raise ValueError("Thread changed or active; use Desktop")
            result = await server.rpc("thread/resume", threadId=tid, **options)
        if (result["model"] != state["model"] or result["thread"]["id"] != tid
                or result["sandbox"]["type"] != ("workspaceWrite" if state["write"] else "readOnly")):
            raise ValueError("Thread, model or sandbox mismatch")
        if args.command == "start":
            await server.rpc("thread/name/set", threadId=tid, name=title)
        server.thread_id = tid
        socket = Path(address(path))
        socket.unlink(missing_ok=True)
        listener = await asyncio.start_unix_server(
            lambda r, w: control(server, state, r, w), path=str(socket), limit=1024*1024)
        try:
            async with listener:
                turn = (await server.rpc("turn/start", threadId=tid, input=inputs(text),
                                         model=state["model"], effort="none"))["turn"]
                state.update(turnId=turn["id"], status="inProgress")
                state.pop("result", None)
                state.pop("error", None)
                save(path, state)
                emit(state)
                try:
                    done = await asyncio.wait_for(asyncio.shield(server.finished), args.timeout)
                    if done["id"] != state["turnId"]:
                        raise ValueError("Turn mismatch")
                    state.update(status=done["status"], result=server.answer[:700],
                                 truncated=len(server.answer)>700)
                    if done.get("error"):
                        state["error"] = done["error"]["message"][:400]
                except BaseException:
                    state.update(status="unknown")
                    if not server.finished.done():
                        try:
                            await asyncio.wait_for(server.rpc("turn/interrupt", threadId=tid,
                                                               turnId=state["turnId"]), 4)
                            final = await asyncio.wait_for(asyncio.shield(server.finished), 4)
                            state.update(status=final["status"])
                        except Exception:
                            pass
                    raise
                finally:
                    save(path, state)
                    emit(state)
                return 0 if done["status"] == "completed" else 1
        finally:
            socket.unlink(missing_ok=True)


async def run(args):
    owner = identifier(os.environ["CODEX_THREAD_ID"])
    folder = HOME / owner
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = ""
    if args.command == "resume":
        load(folder / (args.thread + ".json"))
    if args.command in ("start", "resume", "steer"):
        text = sys.stdin.read().strip()
        if not text:
            raise ValueError("Missing stdin task")
    if args.command in ("status", "steer", "stop"):
        path = folder / (args.thread + ".json")
        state = load(path)
        if args.command == "status":
            if state["status"] == "inProgress":
                with path.with_suffix(".lock").open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        state = load(path)
                        if state["status"] == "inProgress":
                            state["status"] = "unknown"
            emit(state)
            return 0
        if state["status"] != "inProgress":
            raise ValueError("No active turn")
        reader, writer = await asyncio.open_unix_connection(address(path))
        try:
            writer.write(encode(dict(command=args.command, turnId=state["turnId"], text=text)))
            result = json.loads(await asyncio.wait_for(reader.readline(), 35))
            emit(result)
            return int("error" in result)
        finally:
            writer.close()
    proc = await asyncio.create_subprocess_exec(
        APP, "app-server", "--listen", "stdio://", stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=64*1024*1024)
    server = Server(proc)
    task = asyncio.create_task(server.read())
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    try:
        return await manage(server, args, folder, text)
    finally:
        task.cancel()
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 4)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for command in ("start", "resume", "status", "steer", "stop"):
        sub = subs.add_parser(command)
        if command == "start":
            sub.add_argument("role")
            sub.add_argument("model", choices=MODELS)
            sub.add_argument("--write", action="store_true")
        else:
            sub.add_argument("thread", type=identifier)
        if command in ("start", "resume"):
            sub.add_argument("--timeout", type=int, default=1800)
    try:
        sys.exit(asyncio.run(run(parser.parse_args())))
    except (Exception, asyncio.CancelledError, KeyboardInterrupt) as exc:
        emit(dict(error=str(exc) or type(exc).__name__))
        sys.exit(1)
