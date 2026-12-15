# 时序 · 简易日程安排 Agent

Python FastAPI 后端 + React / TypeScript 前端。用中文连续对话添加、查询、修改、删除日程，LLM 自主检索和调用工具，SQLite 持久化保存。遇到歧义会追问，遇到重叠、历史时间或批量删除会显示确认卡片。

项目将 Harness Engineering 落实在执行约束、状态持久化、人工确认、故障恢复与评测中。模型负责理解意图和选择工具，Python 后端核验权限与数据版本，通过事务提交变更，并返回数据库操作回执。评审页面可打开 http://127.0.0.1:8000/?debug=1 查看执行证据。

## 项目能力

| 能力 | 行为 |
| --- | --- |
| 中文多轮对话 | 新增、查询、修改和删除日程，支持相对日期和上下文指代 |
| 目标消歧 | 返回候选，目标不唯一时追问 |
| 冲突处理 | 检查跨日重叠，提交前再次核对，可由用户确认接受重叠 |
| 改期协商 | 提供多个空闲时段，选择并确认后提交 |
| 执行模式 | 常规、仅查询、写入前确认，支持浏览器保存时段偏好 |
| 恢复与撤销 | 刷新后恢复待确认操作，支持撤销修改和删除 |
| 评审证据 | 查看模型调用、工具执行、状态变化和真实操作回执 |

## 架构与 Harness

```mermaid
flowchart LR
    UI["React / TypeScript"] --> API["FastAPI"]
    API --> Harness["Harness 执行上下文与预算"]
    Harness --> Agent["LLM 多步工具调用"]
    Agent --> Policy["权限与目标版本核验"]
    Policy --> Store["SQLite 事务与确认快照"]
    Store --> Receipt["回执与执行轨迹"]
    Receipt --> UI
    Eval["场景评测与离线复评"] --> Store
```

- 上下文与预算控制限制模型调用、工具调用、执行时长、上下文长度和写入次数。
- 准备和提交分离，确认卡片绑定操作快照与令牌，提交时重新检查版本和冲突。
- 只读策略、工具权限、批量目标完整性和事务约束由后端执行。
- 持久化对话、待确认操作和审计轨迹，重复确认保持幂等，过期或被替代的操作无法提交。
- 评测核对数据库最终状态、目标 ID、候选和回执，记录代码、提示词与评分器指纹，支持多次采样与基线比较。

详细说明见 [Harness 设计](docs/HARNESS.md) 和 [架构设计](DESIGN.md)。

## 目录导航

```text
backend/app/       FastAPI、Agent、策略、Harness 与 SQLite 存储
backend/tests/     领域、接口、策略与故障恢复测试
frontend/src/      React 对话、日程、确认卡片与评审界面
frontend/tests/    Playwright 浏览器验收
evals/             数据驱动的模型评测场景
scripts/           真实模型联调与离线评分工具
docs/              验收记录、Harness 说明与演示步骤
config.example.json  不含真实凭证的配置模板
```

## 体验改期和撤销

输入框下方可选择常规模式、仅查询、写入前确认，以及默认推荐时段。选择会保存在当前浏览器。仅查询会禁止该轮模型准备和提交变更，已有卡片的人工操作独立授权。写入前确认适合需要逐项核对的演示。

1. 输入“明天下午3点和老王在会议室A开项目会”。
2. 输入“把项目会挪到下周上午，给三个空闲时段，等我确认后再改”。
3. 在卡片上选定时段，确认前原日程保持不变。刷新页面也能恢复尚未过期的卡片。
4. 确认后展开“撤销最近一次修改”，核对原时间，点击恢复。原时段已占用或日程有后续修改时，恢复会被拒绝。

模型生成方案的能力受到语义理解影响。需要强制人工把关时，请直接选择“写入前确认”。当前支持撤销修改和删除。新增的日程可通过删除移除。

## 快速运行（Windows PowerShell）

在项目根目录执行，建议 Python 3.11+、Node.js 22.12+。本项目实际验证环境为 Python 3.14、Node.js 24。

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.lock.txt
npm --prefix frontend ci
npm --prefix frontend run build

$env:LLM_API_KEY = "你的密钥"
$env:LLM_MODEL = "支持工具调用的模型名称"
# 可选，完整的 Chat Completions 地址，不能只写 /v1
$env:LLM_ENDPOINT = "https://api.openai.com/v1/chat/completions"

.\.venv\Scripts\python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

打开 http://127.0.0.1:8000 。接口文档为 http://127.0.0.1:8000/docs 。只启动一个 worker。

无需激活虚拟环境。已安装依赖时，可直接从设置环境变量和最后一条启动命令开始。服务启动时读取配置，修改后需要重启。

也可复制 `config.example.json` 为 `config.json`，设置 endpoint、model、api_key。`${LLM_API_KEY}` 会解析为环境变量；同名环境变量覆盖文件字段。`SCHEDULE_CONFIG` 可指定其他配置文件路径。密钥不发送到前端，不要提交真实配置。

未配置模型时，服务和页面仍可启动，显示“待配置模型”；发送消息返回明确的503错误，不进行规则模拟或写入。真实中文理解必须调用 LLM。

## 开发模式

后端从根目录运行：

```powershell
.\.venv\Scripts\python -m uvicorn backend.app.main:app --reload --host 127.0.0.1 --port 8000
```

另一个终端从根目录运行：

```powershell
npm --prefix frontend run dev
```

打开 Vite 显示的本地地址（默认5173），`/api` 自动代理到8000。前端构建后由 FastAPI 托管，不需要另启前端服务器。

## 演示流程

1. “明天下午3点和老王在会议室A开会”——保存并返回操作回执；默认持续60分钟。
2. “我明天有什么安排”——展示日程候选和时间。
3. 再添加另一条老王会议，再问“把和老王的会改到后天上午10点”——验证多候选追问。
4. “明天下午3点写周报”——与已有安排冲突时先暂停，允许选择其他时间或点击确认接受重叠。
5. “取消明天所有安排”——核对完整目标列表后点击确认；不确认就不删除。
6. 刷新或重启，验证对话和日程保留。

自然语言“确认”不会直接授权高影响操作，助手会引导点击卡片。通过可见快照和一次性令牌绑定确切内容；这样能避免把“那就四点”误当成同意原来的三点。

## 验证

```powershell
.\.venv\Scripts\python -m pytest backend/tests -q
npm --prefix frontend run build
```

浏览器测试需要安装 Chromium，仅首次执行下载：

```powershell
cd frontend
npx playwright install chromium
npx playwright test
```

浏览器测试会自动在8001端口启动独立后端，强制未配置模型并使用临时数据库；无需移走真实config.json，也不会复用8000端口的正式预览。测试图片在 `frontend/test-results`，不会提交。

后端测试使用临时 SQLite 和脚本化模型替身，验证实际工具执行、HTTP接口、版本冲突、原子删除、幂等、重启及故障回执。替身只在测试中注入。测试通过不等于真实 LLM 的语义评估通过；现场演示前必须使用目标供应商跑上面的多轮流程。

截至 2026-12-15，后端 36 项测试、常规 Chromium 浏览器 5 项测试和 React 生产构建通过。真实模型网页流程覆盖新增、查询、歧义追问、冲突确认、刷新恢复、改期选择、提交与撤销。后端测试依赖存在一条 Starlette 测试客户端弃用提示，当前不影响测试通过。

同日使用 `zai/glm-5.3-flash` 完成真实服务联调：新增两条日程、歧义追问、按“第二个”修改地点、冲突暂停并推荐空闲时间、批量删除准备与人工确认协议均通过。测试使用固定时钟和临时数据库，不污染正式日程。模型回复复制历史回执造成的重复显示已修正，由后端统一附上当前真实回执。

后续扩展到16轮，新增验证缺失时间、改时间、相对日期、单条删除、跨日冲突、“下周五”和“这周”查询。真实React网页端到端流程也已验证：新增、查询、刷新保留候选卡片、改时间保留地点、冲突确认重叠、单条删除和再次刷新。完整映射见 [需求验收清单](docs/ACCEPTANCE.md)，现场讲解见 [演示说明](docs/DEMO.md)。

配置好模型后，可从根目录显式运行以下真实联调（会调用外部模型并产生调用费用）：

```powershell
.\.venv\Scripts\python scripts/smoke_llm.py
```

运行真实模型网页验收（同样会产生模型调用）：

```powershell
cd frontend
$env:SCHEDULE_E2E_LIVE = "1"
npx playwright test
Remove-Item Env:SCHEDULE_E2E_LIVE
```

该测试使用固定时钟2026-09-04和临时数据库，正式日程不会改变。普通网页测试与真实网页测试通过配置分开选择。

合成测试报告保存到被Git忽略的 `data/live-smoke-report.json`。真实凭证仅存本地配置，不纳入代码仓库。当前供应商的API在HTTP端点可用，HTTPS对应路由返回404；HTTP会明文传输凭证，若供应商提供HTTPS API地址，应更新私有配置。

## 实现与限制

- 模型只选择公开工具，不能执行 SQL。后端验证字段、时区、版本和重叠；修改删除目标必须先在本会话中检索或读取。
- 时间统一存 UTC，界面按配置时区展示；半开区间允许相邻安排。修改开始时间时保留原时长，其他字段不变。
- 数据在 `data/schedule.db`，新建对话不会清空日程。备份时停止后端再复制 data 目录。没有提醒、周期日程或外部日历同步。
- 对话保留最近六轮完整工具消息供模型使用，完整历史保存在数据库。首版未实现自动摘要，超长对话可新建会话。
- 确认操作10分钟有效，跨会话变更会使旧快照失效。批量删除固定 ID 集合、整笔提交；多项独立操作允许部分成功，通过回执逐项说明。
- 后端单用户、单 worker，仅本地演示；尚无公网认证和用户数据隔离。不要直接公开部署。
- 模型语义选择仍存在不确定性。非写入完成的自然语言依赖模型遵循提示，真实数据库与操作回执是判断执行结果的依据。

## 文档与评测

- [架构与实现取舍](DESIGN.md)
- [Harness 运行时、评测和基线比较](docs/HARNESS.md)
- [需求映射与验收记录](docs/ACCEPTANCE.md)
- [演示流程](docs/DEMO.md)

最近一次真实评测使用 `zai/glm-5.3-flash`，6 个场景各采样一次，6/6 通过，离线复评通过。前一轮同模型两次采样 12/12 通过。两轮之间有代码调整，结果分别记录。样本量较小，尚未验证跨模型稳定性，追问语义的评分仍使用启发式规则。

从项目根目录运行评测，会产生外部模型调用费用。离线复评只读取已保存的报告。

```powershell
.\.venv\Scripts\python scripts/eval_harness.py --live --trials 2
.\.venv\Scripts\python scripts/eval_harness.py --grade data/evals/current.json
.\.venv\Scripts\python scripts/eval_harness.py --grade data/evals/current.json --baseline data/evals/baseline.json
```

将示例报告路径替换为本地实际文件。基线比较要求场景定义与评分版本一致。真实配置、数据库、报告、依赖目录和构建产物均由 `.gitignore` 排除，首次克隆后需安装依赖并构建前端。
