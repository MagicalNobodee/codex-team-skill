# 可选任务账本与恢复指南

单人小任务直接沿用 `doctor -> title -> create_thread -> register -> wait_threads`，无需建立任务记录。仅在存在多任务依赖、写范围防抢写、断线未知态、返工追踪、中途改要求或成员交接时按需调用以下子命令。

所有状态保存在 `$CODEX_HOME/team/projects/<project_sha256_16>/<leader_thread_id>/`，按**项目根目录绝对路径 + 总控会话**双重隔离，采用本地 `fcntl` 文件锁，无常驻守护进程。

## 1. 最短可复用闭环（创建前预占 -> 绑定登记成员 -> 依赖解锁 -> 验收）

在项目根目录下执行（macOS 默认 `zsh` 不对变量自动拆词，统一设脚本路径并用 `python3 "$T"` 调用；正式安装后将 `T` 设为 `"$HOME/.codex/skills/team/scripts/team.py"`）：

```sh
T="team/scripts/team.py"

# 1) 创建桌面成员前先预占任务与写锁（防并发抢写、防重复派单）
python3 "$T" claim api --model gemini-4-neon --goal "实现接口" --accept "单测全过" --write src/api.py

# 2) 下游测试若暂未解锁，仅需先行拟用例时显式加 --allow-draft（无此参数会拒绝未就绪依赖）
python3 "$T" claim api-test --model gemini-4-neon --goal "验证接口" --accept "联调全过" \
  --write tests/test_api.py --after api --allow-draft

# 3) 桌面 create_thread + register 成功后，将已登记成员绑定到预占任务并同步运行轮次
python3 "$T" register "$NEON_TID" gemini-4-neon
python3 "$T" claim api --member "$NEON_TID"
python3 "$T" sync api --state running --turn "$TURN_1"

# 4) 获取精简等待目标（仅含在途成员及最新 afterCursor，避免空轮询已完成成员）
python3 "$T" next

# 5) wait_threads 返回完成后同步轮次与游标，凭真实存在的证据路径完成验收（自动释放写锁并解锁下游）
python3 "$T" sync api --state idle --turn "$TURN_1" --cursor "$CUR_1" --summary "接口与自测通过"
python3 "$T" review api --pass --turn "$TURN_1" --evidence src/api.py --note "单测通过"
```

若首次 `create_thread` 明确报错未创建会话，直接释放预占锁；若复用已登记空闲成员（含升级前 `$CODEX_HOME/team/members/<leader>` 旧名单成员，均可在 `list` / `next` 中读取），可一步完成认领：

```sh
# 首次创建明确失败（尚未绑定成员）：安全释放预占与写锁
python3 "$T" claim api --release --reason "create_thread 报错未创建"

# 复用已登记空闲成员一步认领
python3 "$T" claim api-test --member "$TEST_NEON_TID" --goal "联调验收" --write tests/test_api.py --after api
```

## 2. 验收返工、中途改要求与安全交接

```sh
# 验收未过：保持原成员与写锁，失效旧轮次并生成精简差量提示 deltaPrompt，避免重贴长历史
python3 "$T" review api --rework --reason "缺少空输入边界校验，补单测并复跑"
python3 "$T" sync api --state running --turn "$TURN_2"

# 用户中途改要求（须先等在途成员停稳为 idle/blocked，禁止在 running/unknown 时直接 amend 或缩小已绑写范围）：
# 递增 rev，并将当前任务及全部下游（含 verified 与 idle 待验）级联置为 stale
python3 "$T" sync api --state blocked --reason "暂停等待需求调整"
python3 "$T" amend api --goal "支持分页参数" --accept "分页与原单测均通过"

# 安全转派：原成员不得处于 running/delivered/unknown，须先核实停写并提供停写依据后原子移交写锁
python3 "$T" handoff api --to "$NEW_TID" --confirm-stopped "read_thread 与 git status 核实已停写" \
  --files src/api.py --note "已完成参数解析，待补分页查询"
```

## 3. 断线/超时未知态（`unknown`）只读核对与恢复

当 `create_thread`、`send_message_to_thread` 或 `wait_threads` 超时/报错且结果不明时，**严禁自动断言未送达或直接重发**（桌面侧栏与独立 App Server 刷新可能存在短暂滞后）：

```sh
# 1) 立即标记为 unknown，冻结该任务的写锁、返工、验收与转派
python3 "$T" sync api --state unknown --reason "send_message_to_thread 超时"

# 2) 总控执行人工只读核对：用 list_threads / read_thread 查最新轮次，配合只读 git status 查文件变动

# 3A) 若核实消息已在跑：附核对依据恢复为 running（create_thread 超时补绑成员可同传 --member）
python3 "$T" sync api --state running --turn "$TURN_REAL" \
  --confirm-checked "read_thread 核实新轮次已启动"

# 3B) 若核实新轮次确未产生且文件无改动：已绑成员退回 claimed 安全重发；未绑预占可退回 reserved 或置 released 释放写锁
python3 "$T" sync api --state claimed \
  --confirm-checked "read_thread 核实无新轮次且 git status 干净"
python3 "$T" sync pre_task --state released \
  --confirm-checked "list_threads 核实未创建线程，释放预占锁"
```

## 4. 关键边界与硬约束

| 约束项 | 强制行为 |
|---|---|
| 模型白名单 | 示例假定 Neon 可用，实际按[成员选模](../SKILL.md#成员选模)取对应档首项。Helium → Neon → Carbon，升级用 handoff，登记模型须匹配。Argon 仅收尾。 |
| 旧名单兼容 | 自动读取 `$CODEX_HOME/team/members/<leader>` 历史已登记成员，升级后无需重登即可 `list`、`claim`、`handoff` |
| 预占安全释放 | 仅未绑定成员的预占可 `claim --release`（未知态须人工核对后 `sync --state released --confirm-checked`）；已绑成员禁止直接释放 |
| 写锁与变更保护 | 路径归一化至项目内并适配 macOS 大小写不敏感路径；在途/未知态禁止直接 `amend` 或释放已绑写范围；全状态下游随上游变更同步失效 |
| 防旧轮次重放 | 全局记录成员历史 `turnId`，同轮状态同步不伪造新序号，严防草稿凭旧轮次转正或跨轮次/跨任务重放 |
| 证据真实性 | `review --pass --evidence ...` 逐项核查磁盘路径真实存在；草稿轮次早于上游最新 `verified` 时必须补跑新轮次才能过检 |
| 无常驻边界 | 本地脚本不后台轮询、不跨进程主动推送桌面对话；通过 `next` 输出精确 `waitTargets` 与 `afterCursor` 配合阻塞式 `wait_threads` |
