# AWI · 离线核验

[工作项 #8](https://github.com/MJ-AgentLab/local-agent/issues/8) · [冻结接口与样例](DESIGN.md) · [分工](PLAN.md) · [验收条件](ACCEPTANCE.md)

沿用 V0.2.1 的 mock 接口样例。V0.3.2 按 SOT 的流式接口验证真实模式适配器，只使用合成响应、内存存储替身和本地工具。实际容器、跨进程恢复与真实端到端验收另行记录。

## 复核顺序

以下 PowerShell 命令均分别从本工作树根的独立 PowerShell 会话开始。首次备齐锁定包可访问软件包仓库。运行测试时关闭追踪、遥测与依赖更新。不要带入模型密钥或服务配置。两套 Python 环境分开，Web 依赖留在 web-app。

### 原客户端

按[项目本地验证](../../README.md#windows-本地验证)使用独立临时环境。原 agent-app/uv.lock 与整锁校验、原镜像过滤和 agent-app/compose.yaml 保持不变。默认 pytest 应只收集原套件，mock 成功时三步各一次，结果为 GREEN-BLUE-RED。

### Agent

使用 uv 0.11.21、CPython 3.12.13。以下测试经 FastAPI 和 create_agent 执行，使用内存检查点、Redis 哈希替身与内存 Store。它们不验证 Redis 或 PostgreSQL 实例。

```powershell
$env:LANGSMITH_TRACING = 'false'
$env:LANGCHAIN_TRACING_V2 = 'false'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$env:UV_PROJECT_ENVIRONMENT = (Join-Path $PWD 'agent-app/awi-runtime/.venv')
Push-Location agent-app
uv sync --project awi-runtime --locked --no-build --python 3.12.13
if ($LASTEXITCODE) { throw 'AWI sync failed' }
& ./awi-runtime/.venv/Scripts/python.exe -B -m pytest -c awi-runtime/pyproject.toml -p no:cacheprovider -q tests/awi
if ($LASTEXITCODE) { throw 'AWI tests failed' }
Pop-Location
```

重点查真实模式请求字段、长流、终态次序、超时与取消、重复提交、检查点恢复、会话隔离及显式事实。复核背压时观察上游实际读取次数，不能仅依据页面暂停更新来判断。合成传输代替 HTTPS，不读取本机配置，不连接外部服务。

### Web

确认项目使用 Node 22.24.0、pnpm 11.25.0。先核工具版本，再以冻结锁安装。不要忽略 peer 约束或允许未审查的安装脚本。个别 pnpm 启动器使用自带的 Node，须一起检查 pnpm 子进程的版本。若不同，用已核对的 Node 22.24.0 直接执行本机 pnpm 11.25.0 的 bin/pnpm.mjs，向它传入下列 pnpm 子命令。项目首次安装可使用本地已核缓存，后续保持相同的 store-dir 和独立 node_modules。

```powershell
$env:COPILOTKIT_TELEMETRY_DISABLED = 'true'
$env:NEXT_TELEMETRY_DISABLED = '1'
Push-Location web-app
if ((node --version) -ne 'v22.24.0') { throw 'Check Node version' }
if ((pnpm --version) -ne '11.25.0') { throw 'Check pnpm version' }
if ((pnpm exec node --version) -ne 'v22.24.0') { throw 'Check pnpm child Node version' }
pnpm install --frozen-lockfile --ignore-scripts
if ($LASTEXITCODE) { throw 'Web install failed' }
pnpm run typecheck
if ($LASTEXITCODE) { throw 'Typecheck failed' }
pnpm test
if ($LASTEXITCODE) { throw 'Web tests failed' }
pnpm run build
if ($LASTEXITCODE) { throw 'Next build failed' }
Pop-Location
```

### 交界与限制

- 比对 DESIGN 的四段 JSON、`agent-app/tests/awi/awi_api.py` 成功及超时常量和 `web-app/tests/awi-v1.json`。逐个比较解析值，按事件顺序核对 ID、正文与唯一终态。
- 区分写入前失败、提交成功后确认丢失、提交状态暂时不可读。确认丢失时只读核对，不重复提交。检查 512 字节的有效事实可以保存，513 字节在两端都返回 413。
- React 代理只向同源 Runtime 发送本轮消息。Runtime 转发至固定 Agent，管理路由只允许 threads 和 memories。用内存传输代替网络，把实际 Web 路由接到 FastAPI 的合成测试应用，核对首增量在响应结束前到达、重复请求被拒、超时后历史不变、跨会话按键读写与删除。
- Compose 候选只核配置。先在根目录设置 `COMPOSE_DISABLE_ENV_FILE=1` 禁用隐式 .env 加载，设置只供静态解析的两个合成变量 AWI_REDIS_PASSWORD 和 AWI_POSTGRES_PASSWORD，执行 `docker compose -f compose.yaml config --quiet`，单独核对 web 与 agent 构建上下文、内部服务名及端口、依赖健康状态、独立持久卷和运行时凭据文件引用。不得在本阶段启动四服务或挂接真实凭据。
- 以上步骤只验证离线行为。[本机验收记录](ACCEPTANCE.md)另列真实浏览器结果。离线复测不发送真实请求。
