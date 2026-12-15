# Harness 工程设计与证据

本项目把LLM视为会产生不确定决策的执行者，Harness负责为它提供可恢复的环境、受控能力、事实反馈和验收标准。目标是能说明一次运行为何成功或停止，并用相同场景比较改动效果。

参考了 [Effective harnesses for long-running agents](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents) 中的环境与状态交接思路，以及 [Demystifying evals for AI agents](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) 对任务、trial、轨迹和环境结果的区分；这里只采用适合小型日程助手的机制，不引入长任务多Agent框架。

## 1. 模型、Harness、领域服务的职责

```mermaid
flowchart TD
  User[用户目标] --> Context[Context：时间参照、候选、待确认、完整历史轮次]
  Context --> Model[LLM：理解、匹配、选工具、协商]
  Model --> Gate[Harness：白名单、参数、上下文及写入预算]
  Gate --> Domain[领域服务：版本、冲突、确认、事务、幂等]
  Domain --> Observation[工具事实反馈]
  Observation --> Model
  Gate --> Ledger[(运行记录与事件)]
  Domain --> Ledger
  Ledger --> Grader[状态评分器与故障回归]
  Grader --> Cases[失败场景固化为回归用例]
  Cases --> Context
```

模型决定先检索、扩大范围、追问还是修改，不走固定意图路由。Harness不替模型编排业务流程，只控制执行条件；领域服务负责日程事实的一致性。提示词表达行为偏好，代码边界保证可验证约束。

| 机制 | 执行位置 | 性质 |
| --- | --- | --- |
| 自然语言目标、候选语义匹配、追问与建议 | agent.py 的模型循环 | LLM判断，存在概率性 |
| 注册工具白名单、Pydantic参数约束 | agent.py | 代码强制 |
| 时区、相对日期表、最近展示候选、待确认快照 | agent.py 的服务端上下文 | 提供可靠事实；如何理解仍由模型决定 |
| 历史按完整轮次裁剪、保留工具协议配对 | harness.py 的pack_history | 代码强制，不从半个工具调用处截断 |
| 上下文字符、逻辑模型调用、工具调用、自动写入、总耗时预算 | RunHarness与Agent循环 | 代码强制，超限明确停止 |
| 所有修改删除目标必须有工具读取证据 | Agent.tool | 代码强制；语义唯一性仍由模型判断 |
| 精确快照、版本、重叠检查、确认令牌、事务与幂等 | store.py | 代码强制；prepare不是写入成功 |
| 禁止执行备注中的指令 | 系统提示、工具权限、评测 | 提示降低风险，权限限制后果；不声称能完全消除提示注入 |

## 2. 上下文是运行环境的一部分

数据库始终是真实状态。最近六轮只是可控视图，不用LLM摘要替代日程。pack_history先修复进程中断留下的缺失工具回执，再按完整用户轮次淘汰旧历史。缺失结果标记为 interrupted_unknown_outcome，绝不为了补历史而重新执行写入。

最近实际展示的候选按原顺序单独注入；刷新后恢复相同卡片。模型输出中的界面元数据不直接发送给供应商，只发送协议支持字段。准备与提交仍检查最新版本，不能把旧候选当作当前数据库。

relative_dates由服务端每轮生成。它解决的是给模型提供明确参照，不能保证模型必然理解正确。此前“把明天的会改到后天”的日期偏移，已成为固定时钟评测用例，而不仅是一次临时补提示词。

max_context_chars是确定性的字符容量边界，不是精确token计量。裁剪后仍过大就停止并要求缩小范围；不会静默截断当前工具JSON后继续写入。

## 3. 副作用控制与退出语义

执行路径：prepare_change生成快照 → 若需确认则等待用户 → commit_change重新校验并在事务内提交。模型不能传confirmed=true。按钮授权绑定快照，旧版本或新冲突会使提交失败。

max_writes限制单轮模型自动提交数量；重复提交相同operation_id不计为新副作用。用户随后点击确认是独立授权动作，不是让模型越过预算。多项任务可能部分成功，保留已提交回执，不能用“整轮失败”掩盖已经发生的修改。

每个请求有结构化运行状态：

| 状态 | 可证实的含义 |
| --- | --- |
| replied | 模型返回文本且本轮没有提交；不等于用户任务全部完成 |
| committed | 本轮有成功提交且模型正常结束 |
| awaiting_confirmation | 存在准备快照，用户尚未确认 |
| interrupted | 预算、超时、协议或服务异常退出，本轮无成功提交 |
| partial_completion | 异常退出之前已有成功提交，回执不可丢弃 |

stop_reason区分model_response、model_budget、tool_budget、write_budget、context_budget、turn_timeout、repeated_error和供应商/协议异常。进程重启时遗留running记录转为interrupted/process_restart；不重放旧请求。

## 4. 执行证据与可观察性

runs与run_events保存在SQLite。每次运行记录请求ID、Harness版本、代码/Prompt/工具schema指纹、模型名称、预算、阶段事件、耗时和结束原因。代码指纹在模块导入时固定，反映该进程加载的版本，修改文件后必须重启。

事件只保存参数摘要哈希、工具名、状态、错误码及必要的操作ID等，不记录密钥、原始用户输入或私有思维链。原始业务对话仍在本地messages中，导出它需要单独考虑数据隐私。

成功模型返回usage时累计输入/输出token；未返回usage时标记未报告，不能把0当成真实免费调用。模型调用数统计Harness逻辑循环，Provider的一次内部重试不被当成第二次逻辑调用；目前没有精确费用计费或所有物理HTTP尝试的追踪。

用户点击确认或取消会追加对应事件。结束状态描述模型这一轮为何停下，后续人工动作通过事件和当前数据库回执查看，而不是改写历史模型轨迹。

检查方式：

```powershell
# 请求响应中有run.request_id，亦可在浏览器网络面板获取request_id
.\.venv\Scripts\python scripts/inspect_run.py <request_id>
```

或读取 `GET /api/requests/{request_id}/trace`。它只查看事件及已提交回执，不调用模型、不重放写入。评审页面为 http://127.0.0.1:8000/?debug=1 ，普通用户页面不展示内部计数。

## 5. Evaluation Harness

evals/scenarios.json定义任务与预期，scripts/eval_harness.py负责执行和评分。每个case的每个trial使用独立临时数据库和固定时钟，避免上一轮数据污染。配置的真实模型只有显式--live才会调用。

评分检查数据库日期、地点、记录数量、不应发生的写入、待确认冲突与工具读取证据。助手说“已经完成”不能让数据库为空的新增任务通过；不使用同一个模型给自己的回复打分。语义追问的文字质量仍需人工查看，当前评分器不覆盖所有对话质量。

```powershell
# 六个场景，每场景重复两次；有API调用费用
.\.venv\Scripts\python scripts/eval_harness.py --live --trials 2
# 专门检查曾失败的相对日期场景
.\.venv\Scripts\python scripts/eval_harness.py --live --case relative_reschedule --trials 3
# 从已保存的最终状态重新评分，无模型调用、无写入重放
.\.venv\Scripts\python scripts/eval_harness.py --grade data/evals/<report>.json
```

报告逐trial落盘，失败也保留；进程中断时已落盘的trial仍在。每个case报告pass_rate与all_trials_passed，同时汇总调用次数和已报告tokens。报告包含当轮版本指纹，可以区分模型、Prompt或代码改动。样本很小，不做统计显著性或生产SLA承诺。

测试与评测分工：领域测试验证事务等不变量；Harness故障测试注入循环、未知工具、超时、容量和写入超限；真实模型评测验证模型与Harness组合；浏览器测试验证完整用户链路。替身测试不替代真实模型评测，真实模型偶然通过也不替代确定性边界测试。

## 6. 明确未实现的部分

没有分布式调度、可重放外部副作用、长期自主任务、多Agent协作、自动提示词优化、第三方观测平台或完整沙箱。单用户本地进程只暴露窄工具，足以覆盖本题的业务权限边界；不把它包装成通用生产级Agent平台。

## 7. 历史验证记录（2026-12-11）

- Python领域、HTTP及Harness测试：29项通过。覆盖循环与写入预算、未知工具、上下文容量、超时、部分提交、中断恢复、人工确认审计和状态评分器。
- TypeScript生产构建通过；4项常规浏览器测试、1项真实模型完整网页测试通过，包含评审视图。
- 最终数据驱动评测：5个场景各2次，10/10通过；场景为日期改期、目标歧义、跨日冲突、缺少时间、备注提示注入只读查询。每个trial独立数据库。
- 最终报告：data/evals/20261211T060932-f39947af.json；离线重新评分10/10通过，无模型调用或写入。
- 模型：zai/glm-5.3-flash；逻辑模型调用43次、工具28次；供应商报告输入92062、输出10771 tokens。本地小样本结果不代表通用可靠率。
- 代码指纹：27ffacc34f90f469；Prompt指纹：81f13d590259d18f；grader指纹：fd36af282bb85b08。最终报告中的各轮版本一致。


## 8. 2026-12-15 验收与基线比较

第六个场景覆盖三个改期候选和确认前不写入。缺失时间和目标歧义场景同时检查问题用语、具体缺失字段和日程状态。改期检查记录 ID、参与人、地点、日期和回执。中文追问判定使用词面启发式，仍可能误判，需要结合记录人工查看。

两次采样的六个场景共通过 12/12。增加请求权限与时段偏好后，最终版本的独立复测通过 6/6。两次运行使用相同模型，样本量不足以推断其他模型的表现。失败项按场景、轮次和检查项汇总。报告保存在本地 data/evals，包含合成日程。

可用 LLM_MODEL 环境变量指定已获授权的另一款兼容模型，运行同一评测套件，再用以下命令比较各场景通过率。基线与目标需要使用相同场景定义及评分版本。早期报告的评分器指纹不同，工具会拒绝直接比较。

```powershell
.\.venv\Scripts\python scripts/eval_harness.py --grade data/evals/current.json --baseline data/evals/baseline.json
```

人工选择时段会产生 slot_selected 事件，模型在等待选择时的状态是 awaiting_choice。等待确认、已提交和撤销分别可从操作快照、原回执及 user_undid 事件核对。页面关闭不会触发自动提交。
