# App Server 控制

按[成员选模](../SKILL.md#成员选模)取最新 `doctor.routes` 对应档首项。下例假定 Neon 可用。失败升级须停写交接后用新模型 start，不用原线程 resume 换模。

在总控工作目录下执行。每轮独立运行，默认只读，用户授权改动时可在 start 添加 --write 允许工作区写入。通过标准输入提供限定范围的任务。用 exec_command 并设置 yield_time_ms 为 1500，保存 session_id。未出现 threadId 时用 write_stdin 空输入读取。不要把任务拼进 shell 命令。

```sh
python3 ~/.codex/skills/team/scripts/managed.py start '只读检查' gemini-4-neon --timeout 1800 <<'TASK'
在这里填写任务、范围、禁止递归派发、验收标准和简短回报要求。
TASK
```

取得 threadId 后用 `python3 ~/.codex/skills/team/scripts/team.py register <threadId> <model> --mode managed` 登记。以下命令中的 ID 用实际成员编号替换，每次调用都在原工作目录执行。

```sh
M="$HOME/.codex/skills/team/scripts/managed.py"
python3 "$M" status "$ID"
printf '%s\n' '在本轮调整范围' | python3 "$M" steer "$ID"
python3 "$M" stop "$ID"
printf '%s\n' '核实现状，继续未完成的事项' | python3 "$M" resume "$ID"
```

steer 和 stop 仅适用于运行中成员。accepted 只说明请求被接收。用 status 与原进程输出确认 interrupted 或 completed。resume 在原会话开始新一轮，沿用原权限，仍需追踪进程。用户已经在桌面接手、记录改变或状态未知时先核对，禁止强占。控制模式完成后回收进程输出，不用其他方式结束 App Server。若要让用户随时直接参与，优先采用默认桌面方式。
