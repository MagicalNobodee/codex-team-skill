# Codex Team Skill (`$team`)

[![Agent Skill](https://img.shields.io/badge/Agent%20Skill-Codex%20Desktop-111827?style=flat-square)](skills/team/SKILL.md)
[![Python](https://img.shields.io/badge/Python-3.10%2B%20stdlib%20only-3776AB?style=flat-square)](#环境要求)
[![CI](https://github.com/MagicalNobodee/codex-team-skill/actions/workflows/ci.yml/badge.svg)](https://github.com/MagicalNobodee/codex-team-skill/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg?style=flat-square)](LICENSE)

面向 **Codex Desktop** 的多代理团队协作技能（Explicit-Only Agent Skill）。主对话担任**总控（Leader）**，负责拆解需求、亲写派单、按风险审样与最终成品验收；具体调研、编码、实测与排障派发给通过本机 [Gemini Enterprise Bridge](https://github.com/MagicalNobodee/Gemini-Enterprise-Responses-Bridge) 接入的独立执行成员。

> **English Summary**: `codex-team-skill` is an explicit-only (`$team`) Agent Skill for Codex Desktop following the standard `skills/<name>/SKILL.md` packaging convention. It separates Leader judgment (spec, sampling review, final verification) from Member execution across tiered local Gemini Bridge models (`Helium` -> `Neon` -> `Carbon`), with zero external Python dependencies, an optional file-locked task ledger, and an atomic install/rollback CLI.

---

## 核心特性

- **显式触发，零日常干扰**：在 `agents/openai.yaml` 中声明 `allow_implicit_invocation: false`，仅在主对话明确点名 `$team` 时启用，日常普通对话不触发。
- **总控与执行清晰边界**：总控模型无关（沿用主会话当前模型），专注需求判断、编写含验收标准与反例的派单、高风险场景审样及交付前独立验收；执行与实测完全下沉到成员会话。
- **三档模型自动路由与升级**：按任务复杂度自动匹配本机 Bridge 与分流器共同可用的模型，默认 `Neon`，轻量任务用 `Helium`，复杂长难任务用 `Carbon`，失败时按 `Helium -> Neon -> Carbon` 停写交接升级。
- **双运行模式**：
  - **桌面模式（默认推荐）**：通过 Codex Desktop 原生线程在侧栏运行，带游标长等待（`wait_threads`），用户随时可直接查看或接手成员会话。
  - **受控模式（App Server）**：通过 `managed.py` 启动受控成员，默认只读沙箱，支持显式 `--write` 授权、实时 `steer`、`stop` 强制中断与 `resume` 续跑。
- **按需任务账本（`ledger.py`）**：基于 `fcntl.flock` 文件锁的本地任务状态机，支持写范围冲突检测、路径逃逸防护、幂等派发与下游失效级联。
- **零第三方依赖 + 原子安装回退**：全部脚本仅依赖 Python 标准库；附带默认只读的原子切换与快照回退工具 `tools/switch.py`。

---

## 协作架构

```mermaid
flowchart LR
    U["用户（显式调用 $team）"] --> L["总控 · 主对话<br/>定方向 · 写派单 · 审样 · 终验"]
    L -->|"doctor / list / title"| S["team.py + titles.py<br/>席位与模型探测"]
    S -->|"查询空闲席位与可用模型"| B["本机 Gemini Bridge (:8000)<br/>& 模型分流器 (:18001)"]
    L -->|"默认桌面模式 (mcp__codex_app)"| D["Helium / Neon / Carbon<br/>侧栏可见 · 游标长等 · 可人工接手"]
    L -.->|"受控隔离模式 (managed.py)"| M["App Server 受控成员<br/>默认只读 · 支持 steer / stop"]
    L -.->|"复杂依赖按需启用"| G["ledger.py 本地账本<br/>写冲突校验 · 幂等状态机"]
```

---

## 环境要求

| 依赖项 | 说明 |
| --- | --- |
| **Codex Desktop** | macOS 桌面端（内置 `codex app-server` 与 `mcp__codex_app` 工具） |
| **Python 3.10+** | 仅使用标准库，无需 `pip install` |
| **本机 Gemini Bridge 与分流器** | 默认监听 `127.0.0.1:8000`（Bridge）与 `127.0.0.1:18001`（Router），可配合 [Gemini-Enterprise-Responses-Bridge](https://github.com/MagicalNobodee/Gemini-Enterprise-Responses-Bridge) 使用 |

---

## 安装方式

本仓库严格遵循官方 Agent Skills 目录规范（`skills/team/SKILL.md`），支持以下 4 种安装方式：

### 方式一：使用 Codex 官方 `skill-installer`（推荐）

在 Codex 对话中直接让 `skill-installer` 安装，或在终端运行：

```sh
python3 ~/.codex/skills/.system/skill-installer/scripts/install-skill-from-github.py \
  --repo MagicalNobodee/codex-team-skill \
  --path skills/team
```

### 方式二：使用 Agent Skills CLI（`npx skills`）

```sh
npx skills add MagicalNobodee/codex-team-skill
```

### 方式三：使用仓库自带的原子安装与快照回退工具

`tools/switch.py` 默认只读，写入前会自动校验清单、在同级目录暂存、保存安装前快照并支持随时回退：

```sh
git clone https://github.com/MagicalNobodee/codex-team-skill.git
cd codex-team-skill

# 1. 生成当前候选清单
python3 tools/switch.py manifest --source skills/team --output /tmp/team-candidate.json --apply

# 2. 只读预检（不修改 ~/.codex/skills/team）
python3 tools/switch.py check --candidate-manifest /tmp/team-candidate.json

# 3. 确认后执行原子安装（自动保存安装前快照）
python3 tools/switch.py install --candidate-manifest /tmp/team-candidate.json --apply

# 如需回退到安装前快照
python3 tools/switch.py rollback --apply
```

### 方式四：手动复制安装

```sh
mkdir -p ~/.codex/skills
cp -R skills/team ~/.codex/skills/team
```

> 安装完成后，在 Codex Desktop 开启新对话或下一轮即可识别 `$team`。

---

## 快速上手

1. **显式启用**：在主对话中点名 `$team` 并说明你的目标，例如：
   ```text
   请用 $team 重构当前项目的导出模块，补齐单元测试并跑通验证。
   ```
2. **环境自检**：总控会先在项目根目录运行 `doctor` 探测本机席位、技能状态与可用路由：
   ```sh
   python3 ~/.codex/skills/team/scripts/team.py doctor
   ```
3. **三档成员路由策略**：

| 档位（Tier） | 首选模型 | 适用场景 | 失败升级路径 |
| --- | --- | --- | --- |
| `light` | `gemini-4-helium`（Helium） | 简单明确的提取、整理、机械核对 | Helium -> Neon -> Carbon |
| `default` | `gemini-4-neon`（Neon） | 日常开发、设计、分析与代码审查（默认） | Neon -> Carbon |
| `hard` | `gemini-4-carbon`（Carbon） | 长链依赖、复杂架构、疑难排障 | Carbon 失败即报阻塞 |

> 仅派发 Bridge 与分流器共同列出的模型；若原成员失败需换模，先确认停写并交接已改文件、实测结果与卡点，再派新模型。

4. **按需使用进阶能力**：
   - 桌面线程派发、游标长等与续派规范：[skills/team/references/desktop.md](skills/team/references/desktop.md)
   - 受控 App Server（只读沙箱 / 强制中断）：[skills/team/references/managed.md](skills/team/references/managed.md)
   - 复杂多依赖任务账本与证据校验：[skills/team/references/tasks.md](skills/team/references/tasks.md)

---

## 环境变量配置

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `CODEX_HOME` | `~/.codex` | Codex 配置与技能根目录 |
| `TEAM_CODEX_BIN` | `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex` | 本机 `codex` 可执行文件路径 |
| `TEAM_BRIDGE_PORT` | `8000` | 本机 Gemini Bridge 监听端口 |
| `TEAM_ROUTER_PORT` | `18001` | 本机模型分流器监听端口 |

---

## 仓库结构

```text
codex-team-skill/
├── skills/
│   └── team/                      # 权威 Agent Skill 目录（可直接安装）
│       ├── SKILL.md               # 技能主规则、路由策略与成员提示词模板
│       ├── agents/
│       │   └── openai.yaml        # Codex UI 元数据与显式调用策略
│       ├── references/            # 渐进式按需加载参考文档
│       │   ├── desktop.md         # 桌面模式派发、游标等待与续派协议
│       │   ├── managed.md         # App Server 受控模式指南
│       │   └── tasks.md           # 本地任务账本状态机与证据协议
│       └── scripts/               # 零外部依赖 Python 辅助脚本
│           ├── team.py            # doctor / title / register / list CLI
│           ├── ledger.py          # 文件锁任务账本、写范围互斥与幂等状态机
│           ├── managed.py         # App Server 受控会话生命周期管理
│           └── titles.py          # 侧栏短标题校验与三档路由计算
├── tools/
│   └── switch.py                  # 默认只读的原子安装、双清单校验与快照回退工具
├── tests/                         # 全离线、零模型调用自动化验证套件
│   ├── audit.py                   # 黑盒审计（重放防护、写冲突、路径逃逸、并发竞态）
│   ├── test_switch.py             # 原子切换与故障注入测试
│   ├── unit/test_team_scripts.py  # 脚本单元测试
│   └── prompts/test_prompts.py    # 规则边界、路由与 JS 片段 VM 执行验证
├── .github/workflows/ci.yml       # GitHub Actions 持续验证流水线
├── LICENSE                        # MIT 许可证
└── README.md
```

---

## 本地离线测试

所有测试均在临时目录离线运行，不调用真实模型、不读写 `~/.codex`：

```sh
PYTHONDONTWRITEBYTECODE=1 python3 tests/unit/test_team_scripts.py -v
PYTHONDONTWRITEBYTECODE=1 python3 tests/audit.py -v
PYTHONDONTWRITEBYTECODE=1 python3 tests/prompts/test_prompts.py -v
PYTHONDONTWRITEBYTECODE=1 python3 tests/test_switch.py -v
```

---

## 安全边界

- 仅处理当前显式点名 `$team` 的任务；不修改全局配置、账号、默认模型或其他项目。
- 禁止成员递归派发、覆盖他人改动、读取密钥/其他会话历史，或擅自执行提交、推送与线上部署。
- 任务账本内置路径逃逸拦截、写范围互斥校验与文件锁；`tools/switch.py` 内置符号链接（`O_NOFOLLOW`）拦截与移走后二次校验，防止覆盖并行修改。

## License

[MIT](LICENSE)
