# AWI · Web 对话与记忆设计 V0.3.2 · SOT 流式适配

Local-Agent · 2026-12-31 · 阶段四契约 · [实施计划](PLAN.md) · [验收清单](ACCEPTANCE.md)

## 需求与修订依据

单用户从本机浏览器向现有 Agent 发送文本，在模型结束前看到增量。返回原会话能延续上下文，新会话只共享用户明确保存的事实。重启后两类记忆均可取回，用户可分别删除。学习和体验主流组件是本次 MVP 的目的。范围不含多用户、业务工具、语义检索、自动抽取、后台任务、公网服务和正式发行。

V0.3 承接已接受的 V0.2.1 本机模拟集成，保留合成样例、旧 CLI、双镜像和四服务。V0.3 提供可配置的真实流式模式，复用 LangChain、AG-UI 与两类记忆。V0.3.1 简化个人本机测试的数据库账号，新旧项目分卷。

| 核对对象 | 确认范围 |
|---|---|
| Local-Agent `e277b8d8d11f7513585474067caf36d803534911` | 本地 main、origin/main 和远端 main 一致。原 `agent-app/lam/runner.py` 使用 create_agent，关闭 streaming 与重试。`contract.py` 要求 stream=false。`lan.py` 与 `lan_transport.py` 负责既有原生调用。 |
| DCP SOT `edb07f66e56ca440196a3167359501e72d1a7192` | 按该版 `lag/contract.mjs` 与 `lag/gateway.mjs` 消费流式契约。网关负责调用方、来源 IP、路由与模型授权。 |
| SPE v0.2.0 `ee3a2a083c1219a238d6b269b9ee7c84d80f875d` | 沿用工程指南与项目定义。保留 CLI、LAN、原离线 mock、既有测试与发布流程。 |

## 目录与运行边界

下列是目标位置，阶段一只落文档。两个应用同仓，后端新增专用 Dockerfile.web，避免更改旧镜像入口。

```text
compose.yaml  compose.live.yaml
agent-app/
  pyproject.toml  uv.lock                  (原 CLI 只读)
  awi-runtime/{pyproject.toml,uv.lock}
  Dockerfile.web  Dockerfile.web.dockerignore
  Dockerfile  compose.yaml                 (原离线入口)
  lam/
    agent/{graph,model,context,live}.py
    memory/{short_term,long_term}.py
    api/{app,chat}.py
    runner.py  contract.py  lan.py  ...    (保留)
  tests/awi/awi_*.py
web-app/
  package.json  pnpm-lock.yaml  Dockerfile
  src/
    app/{layout,page}.tsx
    app/api/copilotkit/[[...path]]/route.ts
    app/api/awi/[...path]/route.ts
    components/
    runtime/
  tests/
```

React + Next.js App Router 以 Node 服务托管本地 CopilotKit Runtime，注册唯一 `awi` HttpAgent。浏览器只用同源 `/api/copilotkit` 和 `/api/awi`。前者走 Runtime 的 AG-UI 路径，后者仅代理下表已列管理操作。固定 Agent 目标，校验 Host 与同源写请求，拒绝任意目标、跨域和浏览器认证头透传。关闭遥测、云依赖、调试内容与客户端重放。不得再接第二个模型、useStream、Intelligence 或外部追踪。

| 服务 | 镜像与网络 | 数据和启动 |
|---|---|---|
| web | 从 web-app 构建；仅发布 `127.0.0.1:3000:3000`，接前端网络及内部 app 网 | 只访问 agent:8000，无数据库挂载或模型凭据。运行时禁止访问公网。 |
| agent | 保留内部 app 和 data 网络，真实模式附加普通 Docker bridge 访问局域网，不发布端口 | 单进程 FastAPI 运行 LangChain。默认模拟，显式加载 compose.live.yaml 才使用真实源。 |
| redis | 官方 Redis 8，仅内部 data 网 | 使用内置 `default` 用户和 `requirepass`。密码从文件读取，经标准输入送入配置。保留 /data 卷、AOF、JSON 和检索能力。 |
| postgres | 官方 PostgreSQL 17，仅内部 data 网 | 空卷由镜像创建管理员 `admin` 与数据库 `awi`，健康检查与 PostgresStore 共用该账号。保留 /var/lib/postgresql/data 卷，启动时初始化 Store。 |

本机单用户测试中，应用与健康检查共用各数据库的一个账号，无额外角色、权限脚本或 Redis 命令选择器。每个数据库的密码通过 Compose secret 仅交给对应服务和 Agent。PostgreSQL 使用密码认证，Redis 的默认账号可访问实例内全部数据。Agent 对项目数据有管理权限，限本机隔离测试。数据库健康后才启动 Agent，存储初始化和读写探针通过后 Web 才就绪。

Compose 项目名为 `awi-mvp`。首次启动创建 `awi-mvp_redis_data` 和 `awi-mvp_postgres_data`。旧 `awi-dev` 测试卷和账号保持原状。按 [README 的启动说明](../../README.md#启动-web-对话与记忆)在工作树根操作，显式传入项目名和工作树外的配置文件。不使用 host 网络，不挂载 Docker socket，不删除或跨项目复用卷。

## 依赖与锁定

按现有清单、锁及公开注册表元数据核对。下列为直接约束和待锁候选，不代表已完成完整解析、安装、构建、漏洞审计或运行验证。

- 本机有 uv 0.11.21 与 uv 管理的 CPython 3.12.13。保留 langchain 1.7.1、langchain-openai 1.8.11。基线 uv.lock SHA-256 为 `aa5c8550e6b76586112099cb671f86515983e4e751e91780ecabe7ca210ce466`，含 langgraph 1.3.6、langgraph-checkpoint 4.4.2、pydantic 2.14.4。
- I01 在独立的 `agent-app/awi-runtime/pyproject.toml` 固定同版 Python、langchain、langchain-openai、langgraph、langgraph-checkpoint、pydantic，另固定 [langgraph-checkpoint-redis 0.7.0](https://pypi.org/project/langgraph-checkpoint-redis/0.7.0/)、[langgraph-checkpoint-postgres 3.3.1](https://pypi.org/project/langgraph-checkpoint-postgres/3.3.1/)、psycopg[binary] 3.3.11、[ag-ui-protocol 1.0.1](https://pypi.org/project/ag-ui-protocol/1.0.1/)、fastapi 0.170.5、uvicorn 0.58.0。两适配器的 checkpoint 交集为 >=4.3.0 且 <5，Python 3.12 符合；协议与 FastAPI 均容纳当前 pydantic。redisvl 0.35.0 与 redis-py 8.2.1 符合声明范围，排除客户端 8.0.0。psycopg-binary 有 cp312 Windows x64 和 manylinux x86_64 轮子。只用协议类型与事件编码，后端自行适配现有 create_agent。
- 原 `lam/__main__.py` 和 runner、LAN 路径校验整份旧 uv.lock。修改内容即使不换原依赖版本也可能触发退出 21。禁止改写原清单、原锁与其绑定。独立 uv 项目不加入旧 workspace，使用自己的 .venv 与 uv.lock。阶段二获准后在 agent-app/awi-runtime 内执行 uv lock，审查新锁后 uv sync --locked --no-build，核 Windows 与 Linux amd64 可用性。保留默认旧 CI 与离线轮子路径。新测试限 `agent-app/tests/awi/awi_*.py`，文件名不得以 _test.py 结尾，避免旧 [pytest 默认发现](https://docs.pytest.org/en/stable/explanation/goodpractices.html)误收。新清单配置 python_files 为 awi_*.py，dev 组锁定 pytest 9.x。从 agent-app 以独立环境 Python 执行 `-m pytest -c awi-runtime/pyproject.toml tests/awi`，核收集数量大于零及旧套件隔离。
- I02 的根 Compose 以后端 context 为 ./agent-app、dockerfile 为 Dockerfile.web，前端 context 为 ./web-app、dockerfile 为 Dockerfile。旧 .dockerignore 仅放行 lam 顶层 Python 文件。I01 使用 [Dockerfile 专用忽略文件](https://docs.docker.com/build/concepts/context/) Dockerfile.web.dockerignore，默认拒绝，仅逐层放行 awi-runtime 清单与锁、lam 包入口及三个新子包所需 Python 源。排除 .venv、凭据、测试和旧配置。不得改旧过滤文件。后端在 agent-app 对应工作目录以独立环境启动 lam.api.app，沿用旧 Dockerfile 的固定 Python 基底。新镜像独立记录来源和锁，不复用旧 snapshot.py 的顶层文件摘要。
- 本机 Node 22.18.0、pnpm 11.25.0，前者满足 [pnpm](https://registry.npmjs.org/pnpm/11.25.0) 的 >=22.13 和 [Next](https://registry.npmjs.org/next/16.5.3) 的 >=20.9。文档检查沿用本机 Node。Web 项目另固定 Node 22.24.0（.node-version 与 engines.node，运行前核版本）、packageManager 为 pnpm@11.25.0。阶段二对齐宿主与镜像后再解析。
- I02 固定 next 16.5.3、react 与 react-dom 19.3.1、[@copilotkit/react-core](https://registry.npmjs.org/@copilotkit/react-core/1.93.2) 与 [@copilotkit/runtime](https://registry.npmjs.org/@copilotkit/runtime/1.93.2) 同为 1.93.2、@ag-ui/client 与 core 同为 1.0.5、zod 3.25.76（同时符合 Runtime 的 ^3.25.18 与 client 的 peer 范围）。Runtime 要求 Node >=20，React peer 支持 19，两个包共同依赖 client 1.0.5。显式满足 runtime 的 openai JS peer（候选 7.82.1），不配置或调用该服务。工具及类型包阶段二精确锁定。先 pnpm install --lockfile-only 并核 peer、生命周期脚本及来源，后 pnpm install --frozen-lockfile，依赖仅进项目 node_modules。两端分别审锁，禁止全局安装业务包、混用锁或忽略冲突。
- 经 Docker Hub library 标签元数据核对，固定以下多架构索引，均列有 linux/amd64。阶段三拉取前复核标签、平台、摘要与安全更新，任何差异由 Main 重核，不跟随浮动标签。

| 官方镜像 | 索引 SHA-256 |
|---|---|
| [redis:8.2.13-bookworm](https://hub.docker.com/v2/repositories/library/redis/tags/8.2.13-bookworm) | `af882a19a8c1a631440473ac3442aa399d0c3440a8f2634e74f3e8926d8038a8` |
| [postgres:17.12-bookworm](https://hub.docker.com/v2/repositories/library/postgres/tags/17.12-bookworm) | `b05ed042e6779f57c6a9b67eb475035c254a7ac8b6dfb1280491aa5bd83da3b8` |
| [node:22.24.0-bookworm-slim](https://hub.docker.com/v2/repositories/library/node/tags/22.24.0-bookworm-slim) | `c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e` |

## AWI v1 接口冻结

[CopilotKit 自托管接入](https://docs.copilotkit.ai/agent-spec/backend/ag-ui)使用 [AG-UI 事件](https://docs.ag-ui.com/concepts/events)。以下固定 Runtime 至 Agent 的线格式。管理接口从浏览器的 /api/awi 换前缀到 Agent 的 /v1，禁止透传其他路径。仅 UTF-8 JSON，ID 为 1–64 位 ASCII 字母、数字、下划线或连字符，服务端生成不透明 threadId，原样映射为 Redis thread_id。runId、消息 id 由请求端逐次唯一生成。已使用的 runId 或新消息 id 在该会话内拒绝重复执行。

| Agent 内部接口 | 请求与成功结果 |
|---|---|
| POST /v1/threads | 空对象，201 返回 threadId。GET /v1/threads 返回 threads 数组，元素仅含 threadId。使用 Redis 会话目录，不扫描全库。 |
| GET /v1/threads/{threadId} | 200 返回 threadId 和 messages 数组，每条含 id、role、content，仅含已完成轮次，按时间正序。 |
| DELETE /v1/threads/{threadId} | 204 只删除该线程的目录项、检查点、关联写入与去重记录。清空后以新线程继续，原 ID 返回 404。 |
| PUT /v1/memories/{key} | 用户显式提交含 value 的对象，非空 UTF-8 文本最多 512 字节。200 返回 key、value。key 为 1–32 位小写 ASCII 字母、数字、下划线。 |
| GET 或 DELETE /v1/memories/{key} | 读取返回 200 与 key、value；删除返回 204。固定服务端 namespace ("awi","local","facts")，不接受客户端 namespace。删除不改历史对话。 |
| POST /v1/chat | 仅 Runtime 调用。AG-UI RunAgentInput，200 text/event-stream。末项须为本轮新 user 纯文本，前缀可省略或与服务端已完成历史一致，禁止客户端注入 system、工具或伪造历史。 |

聊天 POST 在 HTTP 头 `X-AWI-Mode` 中带上页面显示的 `mock` 或 `live`。Web Runtime 和 Agent 在发送前逐层核对，缺失仅兼容旧模拟页面，重复、非法或不一致返回 412 MODE_CHANGED。拒绝时不调用网关，不提交历史。该头仅用于本机模式核对，不转发给 DCP。

每个请求只允许一个可选的 forwardedProps.memoryKey，由用户明确选择，按键读取一个长期事实。普通聊天不写 PG。未选键不附加事实。state 为空对象，tools、context 为空数组。前端适配器须将框架默认附加上下文规整到此约定，禁止自由转发参数。聊天和管理请求共用一个非排队准入锁。只读健康探针独立检查两项存储。流式持锁到完全结束或取消清理完毕。忙时 409 BUSY。流开启前错误为 JSON，例如 `{"code":"BUSY","message":"请求处理中"}`。无效输入 400、缺失 404、冲突或重复 409、请求体超限 413、配置或依赖未就绪 503。前端禁重复提交并展示可理解的错误。不得自动重试。

### 两岗共用样例 AWI-v1

合成前置为已创建空线程 t1。以下四段 JSON 是唯一基准，阶段二两岗分别读取或复制到各自测试，Main 比对解析后的值。两例分别从空状态开始。

成功请求

```json
{"threadId":"t1","runId":"r1","state":{},"messages":[{"id":"u1","role":"user","content":"问好"}],"tools":[],"context":[],"forwardedProps":{}}
```

成功事件

```json
[
  {"type":"RUN_STARTED","threadId":"t1","runId":"r1"},
  {"type":"TEXT_MESSAGE_START","messageId":"a1","role":"assistant"},
  {"type":"TEXT_MESSAGE_CONTENT","messageId":"a1","delta":"你"},
  {"type":"TEXT_MESSAGE_CONTENT","messageId":"a1","delta":"好"},
  {"type":"TEXT_MESSAGE_END","messageId":"a1"},
  {"type":"RUN_FINISHED","threadId":"t1","runId":"r1"}
]
```

超时请求

```json
{"threadId":"t1","runId":"r2","state":{},"messages":[{"id":"u2","role":"user","content":"问好"}],"tools":[],"context":[],"forwardedProps":{}}
```

超时事件

```json
[
  {"type":"RUN_STARTED","threadId":"t1","runId":"r2"},
  {"type":"TEXT_MESSAGE_START","messageId":"a2","role":"assistant"},
  {"type":"TEXT_MESSAGE_CONTENT","messageId":"a2","delta":"你"},
  {"type":"RUN_ERROR","code":"TIMEOUT","message":"响应超时"}
]
```

数组只表达顺序。每个对象单独编码为 `data: <单行 JSON>\n\n`，逐条刷新，不发数组或额外 [DONE]。以独立的测试源选择场景，禁用公开切换参数。成功拼接为“你好”，仅在模型终态、身份和持久化确认后完成。超时保留明确失败标识，半截文本不得进入下轮上下文。流中协议错误、断流、存储失败分别标 INVALID_EVENT、DISCONNECTED、STORE_ERROR。连接可写时以唯一 RUN_ERROR 终止；若物理断开或无有效终态直接 EOF，客户端本地判失败。重复终态、错 ID、倒序均判错，不显示成功。关闭流取消上游，确认释放前拒绝新请求。

## 状态与真实调用边界

- 同步 [RedisSaver](https://github.com/redis-developer/langgraph-redis) 与 [PostgresStore](https://docs.langchain.com/oss/python/langgraph/add-memory) 各自初始化。Redis 保存会话，不设自动 TTL。每次从上一个成功 checkpoint_id 分叉，按线程维护已提交指针。模型中间写入不可作为最新成功历史读取。成功后原子推进指针并登记完成轮次，失败保持原指针。首轮失败重试也须显式从空状态开始。网络丢失终态时通过只读历史对账，禁止重放。PG 只保存显式键值，不存聊天副本。长期事实仅在模型输入投影中作为数据使用，不写入系统指令或持久化图消息。
- 模型输入只含必要约束、选中事实、本轮文本与最近连续完整轮次。在最终发包点按实际序列化 JSON 的 UTF-8 字节计量，从最旧完整轮开始裁减。必需项超限直接 413，保留原历史。本地个人探索不新增 Token 管理、限速、配额或预算配置。禁止自动重试或自动续写。模型可见正文之外的内部推理、原始头和凭据均不记录。
- 使用工作树外 Local-Agent 项目根下的 `_local-config/.env`。从工作树根调用 Compose 时用 `--env-file` 显式指定其绝对路径。真实模式配置 `AWI_API_URL`（完整 HTTPS 地址，路径固定 /v1/chat/completions）、`AWI_MODEL`、`AWI_API_KEY`（现有合法 caller Key）及 `AWI_CA_FILE`（DCP 信任证书的宿主文件路径）。仅 Agent 通过 Compose secret 读取 Key，信任证书只读挂载。校验 TLS 证书链、有效期和主机名或 IP SAN。禁止跳转、代理、直接访问后端和失败回退。
- 地址、模型和信任证书路径为本机普通配置。DCP 公开证书副本放在 `_local-config/certificates/dgx-compute-platform/tls.crt`。本地配置不纳入 Git 或工程资产中心。首次建新卷时由使用者设置两个不同的密码，此后沿用。调用方本人在本地填写获准的 Key。旧 Windows CLI 的交接资料和共享工具保持原位。
- 不导出 Windows DPAPI 密钥，不向 Web、数据库、镜像、代码或日志传递 Key。配置缺项时真实模式拒绝启动。AWI 仅核对响应与配置的模型一致。网关维持既有 caller、模型及 TCP 对端限制。
- 真实模式只发一次 HTTPS POST。请求体只含 `model`、`messages`、`stream: true`，省略 `max_tokens` 和 `max_completion_tokens`。不发送 `chat_template_kwargs` 或 `stream_options`，不设默认思考开关。由模型服务决定实际输出长度。保留显式事实的用户数据投影，按最终序列化字节预检。请求预检与模型实际发送采用同一投影。旧 CLI、LAN 和离线 mock 的固定样例保持不变。

### V0.3.2 · 输出与会话连续性

网关 SSE 与浏览器 AG-UI 分层处理。以 `X-Request-Id` 核对响应身份与各数据帧，仅拼接 `delta.content`，首尾空白、空行及末段按原顺序保留。每个合法收口的流须有非空白正文、唯一的结束原因、唯一的 `[DONE]` 和正常 HTTP EOF。以帧序判定，允许同批到达。上游结束帧若仍带正文，网关先传出该段。下行结束帧的 `delta` 为空对象。仅在上游收齐且脱敏审计成功后发终帧和 `[DONE]`。Agent 仍须等自身收到完整 EOF 才判定结果。

| 结果 | 页面与记忆 |
|---|---|
| `stop` 完整收口 | 确认会话提交后发 `TEXT_MESSAGE_END` 和唯一 `RUN_FINISHED`。本轮问答进入 Redis 已提交历史，下一轮按请求体容量投影。 |
| `length` 完整收口 | 保留可复制的临时回答。Agent 以唯一 `RUN_ERROR`、代码 `TRUNCATED` 结束。本轮问答不推进 Redis 已提交指针，不写长期记忆。对账后提示“回复因长度限制截断，本轮未保存。下一轮将从上次完整对话继续。”首轮则提示下一轮从空历史开始。 |
| 断流、超时、其他结束原因、缺失或重复终态 | 显示相应错误。即使先收到 `length`，缺少后续完整收口也按失败处理。没有依据时不推断触顶。不得发成功终态、重放请求或提交残缺轮次。 |

页面在新发送、切换会话或刷新前允许复制临时内容。用户若希望接着讨论，可自行引用片段作为新消息。仅输入“继续”不会自动带上未保存内容。若浏览器丢失回执，只读核对已提交历史。未查明前显示保存状态待核对，确认已提交则恢复已保存轮次，不重复发送。

实时流按帧处理，不对整轮设置 60 或 75 秒截止，也不累计限制回复字节。Agent 仅对单条未解析完的 SSE 事件保留 256 KiB 边界。连接和上传保持超时保护，流建立后由客户端断开触发取消与资源释放。16 KiB 限制用于发往网关的请求体。已保存的长回答可在页面读回，最近一轮若无法整体放入下一次请求，就从本次投影中省略该轮及更早历史，原记录不变。
