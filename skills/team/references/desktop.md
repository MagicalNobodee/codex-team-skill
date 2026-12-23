# 桌面派发

按[成员选模](../SKILL.md#成员选模)派发。取最新 `doctor` 输出的 `routes`。每单 `tier` 默认 default，轻量用 light，长难用 hard。失败后从 Helium 升至 default，Neon 升至 hard，Carbon 失败停止。按所选档首项填 model 并生成标题，空档不派。Argon 只续原任务。

用 `functions.exec`（查 `ALL_TOOLS`）或直调 `mcp__codex_app` 接口（禁运行成员代码）。`list_projects` 精确匹配 `doctor` 的 `cwd` 取 `projectId`（勿猜选），备 `tag` 与 `jobs`（`{role,model,title,prompt}`，`title` 由 `team.py title` 生成）。

```js
const ok=new Set(["gemini-4-helium","gemini-4-neon","gemini-4-carbon"])
if(jobs.some(j=>!ok.has(j.model)||routes[j.tier??"default"]?.[0]!==j.model))throw Error("模型不符合当前派单顺序")
const res=await Promise.allSettled(jobs.map(async j=>{
  const r=await tools.mcp__codex_app__create_thread({
    target:{type:"project",projectId,environment:{type:"local"}},
    title:j.title,model:j.model,prompt:`[Team ${tag}] ${j.prompt}`})
  if(r.isError)throw Error(r.content[0].text)
  const {threadId,hostId,instructions}=JSON.parse(r.content[0].text)
  return {threadId,hostId,instructions,model:j.model,role:j.role}
}))
text(res.map((x,i)=>x.status==="fulfilled"?x.value:{role:jobs[i].role,error:String(x.reason)}))
```

保留 `hostId`、`threadId`，按 `instructions` 展示入口。逐个跑 `python3 ~/.codex/skills/team/scripts/team.py register <threadId> <model>`；未落盘或不明先用 `list_threads`（`recent`）核项目、标题、模型与 `[Team <tag>]` 再补登，禁重创。重名换四字短名；复用只筛本轮成员；默认保留，仅用户要求时归档。

`targets` 仅放未完成者 `{threadId,hostId,afterCursor?}`（首次省，后续传上次 `cursor`），长超时等变化并按 ID 合并（超时非失败，续等不催停）。首轮 `turnId` 取自 `wait_threads` 的 `latestTurn.id`；发信前记旧完成 `prevTurn[id]` 或返回 `expectTurn[id]` 防旧回复混入。无新报错或关键截断禁反复调 `read_thread`（`turnLimit:2, maxOutputCharsPerItem:1000, includeOutputs:false`）。

```js
const r=await tools.mcp__codex_app__wait_threads({targets,timeoutMs:120000})
if(r.isError)throw Error(r.content[0].text)
text(JSON.parse(r.content[0].text).polls.map(p=>{
  const id=p.thread.id,t=p.latestTurn,m=p.latestAssistantMessage
  const prev=typeof prevTurn==="object"?prevTurn?.[id]:undefined
  const exp=typeof expectTurn==="object"?expectTurn?.[id]:undefined
  const done=t?.status==="completed"&&(exp?t.id===exp:t.id!==prev)&&m?.turnId===t.id
  return {id,cursor:p.cursor,state:p.thread.status,turnId:t?.id,turn:t,
    reply:done?m.text?.slice(0,700):undefined,
    truncated:done&&(m.text?.length??0)>700,tool:p.latestToolMarker?.status}
}))
```

续派、返工、停写均核 `team.py list` 的 `members` 与桌面 `current`（另开 App Server 或误报 `notLoaded`）。用户指令与安全止损优先；在途仅在有具体证据（高代价分叉、实质偏航/重复同错、真实下游被卡）且现在纠偏比等交付代价低时，发改变决策的差量，不把纠偏当停工，禁催进度；成功仅算已送达，超时先核防重派。真停写发“因【理由】在安全位置停写【范围】，保留进度并报已改文件；待【恢复条件】再续”，按返回 `turnId`（可能在原轮转向）核 `completed` 与明确停写回执后再转派或恢复。

```js
const m=members.find(x=>x.threadId===current.id&&x.mode==="desktop")
if(!m||!["gemini-4-helium","gemini-4-neon","gemini-4-carbon","gemini-4-argon"].includes(m.model)
  ||m.model!==current.model||current.hostId!=="local")throw Error("成员归属或模型不符")
const sent=await tools.mcp__codex_app__send_message_to_thread({
  threadId:current.id,hostId:current.hostId,model:m.model,prompt})
if(sent.isError)throw Error(sent.content[0].text)
text(JSON.parse(sent.content[0].text))
```
