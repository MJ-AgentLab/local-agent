# Local-Agent

本机 Web 提供流式对话、按会话保存的历史和可跨会话读取的长期事实。默认使用模拟回复，可切换到现有 DCP HTTPS 网关。

Windows 命令行客户端用 LangChain Agent 执行一条固定指令，检查服务响应和 Agent 最终答案。默认使用禁网 mock，Windows 本机 Dev 可用合成端点。真实 Dev 使用单独授权的 Windows HTTPS 入口。命令行各路径都执行 `create_agent` 和 `ChatOpenAI`。两个模拟入口不需要密钥。

[v0.1.0](https://github.com/MJ-AgentLab/local-agent/releases/tag/v0.1.0) 已正式发布源码和使用说明，未附预构建镜像。

## 从哪里开始

- [启动 Web 对话与记忆](#启动-web-对话与记忆)。`plans/AWI-web-memory/` 下的 `OFFLINE.md` 说明离线复测步骤，`ACCEPTANCE.md` 记录本机验收范围。
- [项目定义](docs/PROJECT.md)列出四项需求、已审定的 C1/U3 版本和正式验收条件。
- [工程宪法](docs/CONSTITUTION.md)首版已于 2026-12-28 接受，原文保留首次入库时的状态。
- [任务指南](AGENTS.md)列出工作树核对步骤、固定版 SPE 规范和交付检查。

## 启动 Web 对话与记忆

这是单人本机测试配置。PostgreSQL 使用一个管理员 `admin` 连接 `awi` 库，Redis 使用内置 `default` 用户。两者分别设置密码，都只接内部网络。只有 Web 发布到 `127.0.0.1:3000`。Agent 具备本项目数据库的管理权限，适用范围限本机测试。

### 1. 填写本机配置

在 Windows 启动 Docker Desktop，使用 Linux 容器。在含有 `compose.yaml` 的工作树根打开 PowerShell。下例适用于 Local-Agent 项目根下有 `.bare` 和已核对权限的 `_local-config` 的布局。其他布局可直接将 `$awiEnv` 设为工作树外配置文件的绝对路径。

由本机配置保管人确认来源和读取权限。换工作树时核对同一份树外文件和 CA 的实际路径与文件身份，始终显式传入 `--env-file`。先排除同名进程变量覆盖，路径、权限或归属不明时停止。已有离线启动器仍依赖其验收时的工作树、覆盖文件和缓存，回收前须核实保留入口能独立使用。

两种模式下，Compose 分别将两份数据库密码作为 secrets 交给对应数据库和 Agent。真实模式另向 Agent 提供网关地址、模型名、API 密钥及只读 CA。Web 只需内部 Agent 地址和模式。CLI 继续使用独立的模拟配置或单次许可。验证 Web 配置用隔离合成材料，分别检查缺项、错误路径和无效材料，禁止回退到树内副本或系统信任。

```powershell
$common = git rev-parse --path-format=absolute --git-common-dir
if ($LASTEXITCODE -ne 0 -or (Split-Path -Leaf $common) -ne '.bare') { throw '请手动指定工作树外的配置路径' }
$awiEnv = Join-Path (Split-Path -Parent $common) '_local-config/.env'
if (-not (Test-Path -LiteralPath $awiEnv)) {
    [System.IO.File]::Copy((Resolve-Path -LiteralPath .env.example).Path, $awiEnv, $false)
}
notepad.exe "$awiEnv"
```

已有地址、模型和证书路径时，只需在本机填写以下三项，保存后再运行后续命令。每项写在一行，建议用英文单引号包住含特殊字符的值。不要将密码或 Key 写入模板、命令行、日志或聊天窗口。同名进程环境变量会覆盖文件中的值。

| 字段 | 填写内容 |
|---|---|
| `AWI_POSTGRES_PASSWORD` | 给新项目的 `admin` 设置密码，首次初始化后保留 |
| `AWI_REDIS_PASSWORD` | 给 Redis 的 `default` 设置另一个密码 |
| `AWI_API_KEY` | 由调用方本人在获准后填写有效 Key，不加 `Bearer` 前缀。模拟模式可留空 |

若从空模板开始，还需填写 `AWI_API_URL`（DCP 完整 HTTPS 地址，含端口和 `/v1/chat/completions`，无查询串）、`AWI_MODEL`（网关允许的模型名）和 `AWI_CA_FILE`（已核对的 DCP 公开 PEM 证书的宿主绝对路径，供 Agent 只读挂载）。项目根下的证书相对路径为 `_local-config/certificates/dgx-compute-platform/tls.crt`。不要提取 Windows DPAPI 密文或复制旧工作树的整份配置。

### 2. 保留旧卷，确认新项目名

默认用 `awi-mvp` 启动。首次运行前检查目标项目、卷和端口。以下检查只列名称及端口，不读取密码。

```powershell
docker --context desktop-linux ps -a --filter "label=com.docker.compose.project=awi-mvp" --format "{{.Names}}"
docker --context desktop-linux volume ls --filter "name=^awi-mvp_" --format "{{.Name}}"
Get-NetTCPConnection -LocalPort 3000 -State Listen -ErrorAction SilentlyContinue | Select-Object LocalAddress, LocalPort
```

首次启动应确认 Docker 可用、端口空闲且新项目名未占用。若发现其他用途的同名资源，先停下核对，勿覆盖。后续重启可复用自己创建的同名卷。

| 选择 | Redis 卷 | PostgreSQL 卷 | 处理方式 |
|---|---|---|---|
| 新项目，推荐 | `awi-mvp_redis_data` | `awi-mvp_postgres_data` | 首次启动自动创建，历史和长期事实从空白开始。原项目保持停止 |
| 保留旧测试数据 | `awi-dev_redis_data` | `awi-dev_postgres_data` | 原样保留。若要查看旧数据，使用原版本与原密码，避免两个项目同时占用 3000 端口 |

旧 PostgreSQL 卷初始化时使用了不同的角色与密码。修改环境变量不会给旧库补建 `admin` 或重置密码。不要把旧卷挂到新项目，也不要执行 `down -v`。若以后决定放弃旧测试数据，再单独核对并处理上表的两只旧卷。启动新版无需删除或迁移任何卷。

### 3. 启动真实模式

在同一 PowerShell 窗口执行。使用两份 Compose 文件和当前源码重新构建。首次构建需能访问镜像及依赖源。`config --quiet` 只检查结构，不能证明密码有效或网关可达。

```powershell
docker --context desktop-linux compose -p awi-mvp --env-file "$awiEnv" -f compose.yaml -f compose.live.yaml config --quiet
if ($LASTEXITCODE -ne 0) { throw '请检查配置文件路径和设置' }
docker --context desktop-linux compose -p awi-mvp --env-file "$awiEnv" -f compose.yaml -f compose.live.yaml up -d --build --wait
if ($LASTEXITCODE -ne 0) { throw '构建或启动失败，请先检查 Docker 和服务状态' }
docker --context desktop-linux compose -p awi-mvp --env-file "$awiEnv" -f compose.yaml -f compose.live.yaml ps
```

确认四个服务均健康，只有 Web 发布到回环地址。打开 [本机 Web](http://127.0.0.1:3000/)，确认显示“真实模型”。启动和健康检查不会请求模型。发送时，当前问题、近期会话历史和勾选的事实会传给网关。首次验证建议新建空会话，不选事实。

真实模式按 DCP SOT 接口发送模型名、消息和流式标记。长度和思考选项沿用模型服务行为，无需额外配置。

完整回答会随会话保存。若页面提示回复因长度限制截断，可先复制需要的文字。本轮问答不会自动保存或续写，下一次发送从上次完整对话继续。若连接中断，页面会核对已保存的历史，不会重发问题。

网关请求体最多 16 KiB。发送新问题时，应用只带上能完整放下的最近连续几轮。特别长的回答仍可在历史中查看。如需引用其中一段，可以把它复制到新问题中。

### 4. 可选模拟模式与停止

若只验证界面和本机记忆，填好两个数据库密码后，仅使用基础文件启动模拟模式。两种模式在同一项目中共用这两个新卷。切换后刷新页面再发送，页面模式与服务不一致时会拒绝提交。

```powershell
docker --context desktop-linux compose -p awi-mvp --env-file "$awiEnv" -f compose.yaml up -d --build --wait
```

停止四服务并保留卷。下次按所需模式重新启动，沿用相同项目名和密码。

```powershell
docker --context desktop-linux compose -p awi-mvp --env-file "$awiEnv" -f compose.yaml stop
```

## Windows 本地验证

使用 PowerShell、uv 0.11.21 和 CPython 3.12.13。在任务树根执行。首次安装从 PyPI 获取锁定依赖，测试和运行均不访问模型服务。用树外新目录隔离环境与报告。

```powershell
Set-Location agent-app
$dev = Join-Path $env:TEMP ("lam-" + [guid]::NewGuid())
$env:UV_PROJECT_ENVIRONMENT = Join-Path $dev "venv"
$env:LAM_REPORT_DIR = (New-Item -ItemType Directory -Path (Join-Path $dev "reports")).FullName
uv lock --check --offline --python 3.12.13
uv sync --frozen --no-build --python 3.12.13
$python = Join-Path $env:UV_PROJECT_ENVIRONMENT "Scripts/python.exe"
& $python -B -m pytest -p no:cacheprovider -q
& $python -B -m lam --mode mock --scenario success --report "$env:LAM_REPORT_DIR/windows.json"
$LASTEXITCODE
Get-Content -Raw -Encoding utf8 "$env:LAM_REPORT_DIR/windows.json"
```

成功时退出 0，三步调用数各为 1，最终答案为 `GREEN-BLUE-RED`。运行 `-m lam --help` 查看反例。每次指定新文件名，同名报告保留原件并退出 22。报告标明 mock 模式、版本、步骤、断言与失败原因。可设置 `LAM_SOURCE_SHA` 为本次源码快照的 64 位十六进制 SHA-256，缺失时记录原因。完整判据见 `agent-app/quality/U3-v0.2.1.md`。

| 场景 | 退出码 | 观察点 |
|---|---:|---|
| wire_drift | 11 | 最终请求多出长度字段，推理发送次数为 0 |
| missing_model | 17 | 原始响应缺少模型名，拒绝 SDK 回填 |
| agent_wrong | 19 | 原始正文正确，Agent 输出错误 |
| cleanup_failure | 22 | 保留原用例结果，另记清理失败 |

`--mode dev` 单独运行只验证拒绝路径。缺配置返回 10，给出配置引用也因缺少实际授权返回 12，均为零请求。不要写入真实连接信息。

## 托管离线检查

在 [v0.1.0 对应提交 `affce85`](https://github.com/MJ-AgentLab/local-agent/commit/affce85e96be7c36c75c70aedd0081fddc033f69) 的 [Windows 离线测试](https://github.com/MJ-AgentLab/local-agent/actions/runs/52649825227/job/162932087734)中，324 项测试全部通过。此结果仅适用于该次运行。

GitHub Actions 在 Windows 上按同一份 uv.lock 备齐依赖，随后以离线方式运行单元测试和模拟合同检查。测试用合成身份和模拟传输，不需要用户交接目录或模型服务。仓库中的 U3 公开版保留原用例，移除内部证据引用。仅使用与当前源码和文档摘要绑定的许可。

## Docker Desktop 离线运行

沿用上面的 PowerShell 会话，在 `agent-app` 下执行。使用 WSL2、Linux amd64、BuildKit 和 Compose v2。备料步骤仅下载与锁中摘要匹配的 Linux 运行依赖，首次构建还需取得 Dockerfile 固定的 Python 基础镜像。构建中的安装步骤和容器运行禁网。使用专属空目录，勿向构建上下文或报告目录放入配置、凭据或无关文件。

```powershell
$wheels = Join-Path $dev "wheels"
& $python -B prepare_wheels.py $wheels
docker --context desktop-linux build --network=none --platform linux/amd64 --build-context "packages=$wheels" -t lam3-dev:local .
docker --context desktop-linux compose --env-file mock.env.example run --rm --no-deps -T client --mode mock --scenario success --report /reports/docker.json
$LASTEXITCODE
Get-Content -Raw -Encoding utf8 "$env:LAM_REPORT_DIR/docker.json"
```

每步成功后再继续。Compose 只挂载输出目录，使用专用 Dev 项目、非特权用户、只读根和禁网模式，不发布端口。遇到网络或绑定问题立即停止，不扩大监听范围。真实接入和正式首测、重建、复测另行核权。

## Windows Dev 本机回环

沿用上面的 agent-app 目录、依赖和备料。仅在获准做本机回环验证时使用。以当前工作树清单的 SHA-256 绑定镜像，保留镜像完整 ID。以下命令不会使用模型服务。

```powershell
$source = & $python -B -m lam.snapshot
if ($LASTEXITCODE) { throw "source" }
$idFile = Join-Path $dev "dev-image.id"
docker --context desktop-linux build --network=none --platform linux/amd64 --build-context "packages=$wheels" --build-arg "LAM_SOURCE_SHA=$source" --iidfile $idFile .
if ($LASTEXITCODE) { throw "image" }
$image = (Get-Content -Raw $idFile).Trim()
& $python -B -m lam.local --config dev.local.json --image $image --report "$env:LAM_REPORT_DIR/dev.json"
$LASTEXITCODE
Get-Content -Raw -Encoding utf8 "$env:LAM_REPORT_DIR/dev.json"
```

只用本机可信工作树和本次构建的镜像。模板 local/1 固定 host.docker.internal 和自动端口，禁止填入地址、密钥或既有服务端口。Windows 启动器仅在 127.0.0.1 创建临时合成监听，通过独占管道向一次性 Linux 容器授予单步许可。容器的内部 `--local` 参数依赖受信启动器，请勿自行提供管道输入。启动器在每步前核监听 PID、请求顺序和连接计数，由 Windows 端统一落盘，结束后释放自有资源。子报告中断时 evidence_status 为 incomplete_client_report，已确认的请求计入调用，已授权且未确认的调用数为 null，禁止按零请求处理或自动补跑。Docker Desktop 的 bridge 需要能解析宿主专用名称。该 bridge 不保证其他容器不可达。

依次检查健康、发现和一次 Agent 推理。单步截止为 5、10、60 秒，共用 75 秒，无重试。以返回码、同一次报告的 exit_code、cleanup 和三步 calls 共同判定。拒绝错配的配置或绑定、失去归属和重定向。报告的 scs_ref 为 synthetic/C1，不能用于真实服务验收。真实转发及模型调用需另行核权。

## Windows 局域网 Dev

使用上述 Windows 锁定环境，在 agent-app 目录运行。仅在获准的客户端和当前用户下使用 DCP 受控交接。确认本地来源地址、项目证书指纹、有效期和 IP SAN，停用调试与追踪。凭据由调用进程用 DPAPI CurrentUser 解封，只用于单个 HTTPS Bearer 头。不得复制到容器、参数、仓库或日志。

```powershell
& $python -B -m lam.snapshot
& $python -B -m lam.lan --permit $permit --approval-sha256 $approvedDigest --report $report
$LASTEXITCODE
```

单次授权记录由当次调度提供。$permit 和 $report 分别指向树外许可和未使用的报告绝对路径。$approvedDigest 是授权记录原始字节的 SHA-256。lan/1 绑定 Windows 令牌 SAM、UTC 起止时间、源码清单、依赖锁、U3、一次调用和报告路径。核对与审验候选完全一致后才能执行。保留占用标记，出现错误、超时或交付不明都停止，按请求 ID 与服务方对账。

[本轮合同](docs/PROJECT.md#正式消费契约与-u3)只允许一次推理。核对报告的三步计数为 0、0、1，前两步跳过，推理 HTTP 200、模型匹配、stop、原始响应与 Agent 答案一致且通过断言、清理成功及退出码 0。镜像内的离线验证不能证明容器具备真实访问权限。

## 受控转发 Dev

历史路径保留供复查。本轮不使用，也不得用作 HTTPS 失败后的备用入口。


`lam.forward` 是单独的 Windows 入口。仅在获得单次具名授权后使用。日常测试用上面的模拟入口。镜像仍按同一份源码清单构建，模板为 `agent-app/dev.ssh.json`。只支持系统自带的 64 位 Windows OpenSSH、已登记的专用主机信任文件和已加载指定 Ed25519 身份的本机 Windows ssh-agent。真实连接参数、授权文件和凭据均保存在受控树外目录。

运行入口接收 `--image` 完整 ID、`--permit` 授权文件绝对路径、`--approval-sha256` 独立批准的授权文件摘要、`--proof` 本机同版回环成功报告绝对路径、`--report` 全新输出路径。不得自行生成批准值、复用先前窗口或手动给容器内部管道发送许可。摘要用来核对文件，审批和当次服务身份由操作者从独立授权记录确认。

授权文件使用 UTF-8 JSON 对象，字段如下。

| 字段 | 有效范围 |
|---|---|
| version、operator、start、end | ssh/2、Windows 当前令牌的域和用户名（SAM 格式）、UTC 起止时间 YYYY-MM-DDTHH:MM:SSZ。窗口最长 10 分钟，开始时至少余 110 秒。 |
| source_sha、image_id、config_sha256、proof_sha256 | 当前源码清单 SHA-256、完整镜像 ID、ssh/2 模板和同机 local/1 成功报告的 SHA-256。摘要均为小写十六进制。 |
| service、confirmation_sha256 | service 仅含模板的 model、revision、runtime、contract、max_tokens、enable_thinking 六项。另附服务方当次确认记录摘要，核实既有认证方式和模板透传适用。 |
| ssh | 仅含 host（受控私网 IPv4）、user（普通账户）、ssh_port、local_port（本机空闲非特权端口）、identity_file（仅指定单个普通 Ed25519 公钥的 .pub 文件）、public_file_sha256（该公钥文件原始字节的 SHA-256）、known_hosts、known_hosts_sha256。文件路径为固定盘绝对路径，使用 ASCII 字母、数字、空格、点、下划线和连字符。 |

入口只创建本次回环转发，远端固定为 127.0.0.1 的 8000 端口。每步前核时间、授权文件、信任材料、本轮 SSH 子进程存活和监听归属。固定 Windows 原生 Agent 管道，只由本机 Agent 代签。启动前和各步前核定公钥文件摘要与 Agent 中唯一匹配项。仅指定该公钥并启用 IdentitiesOnly。禁止其他身份、Agent 转发、默认 SSH 配置、交互、代理、连接复用和直接回退。不读私钥，不改变口令。密钥和主机地址不进入容器。容器仅经已核验的宿主别名访问本机获准端口，合成标记不会发往模型服务。若服务需要另加 HTTP 认证，当前合同不适用，应停止并重新核定。

首次启动前在授权文件同目录独占创建对应的 .used 记录，失败同样消耗本次许可。保留原件和记录，禁止迁移、删除或绕过后重跑。它只能防止同目录重复使用，不能替代外部授权台账。一次运行至多健康、发现、推理各一次，失败立即停止。报告中 forward_grants 只表示许可，不能证明对端已收。结果丢失时已授权的调用数未知，禁止补跑。转发独立计时，先于 Docker 释放。清理失败时，容器依据见 cleanup_ref，转发依据见同一 run_id 的 forward_cleanup。核对原始 Windows 进程创建时间、PID、监听状态及授权记录后再处置。身份不明时停止，不能单凭端口或 PID 结束进程。

## 在本地检查文档

回到工作树根，用 Node.js 22 运行 `node scripts/check-docs.mjs`。检查 README 和 AGENTS 是否直达两份正本，PROJECT 是否链接本期 INTENT，以及这五页的本地行内链接和标题锚点。外部网址跳过。按文件与行号修复，再用同一命令复查。

GitHub Actions 在 PR 以 `main` 为目标分支或提交推送到 `main` 时运行此检查。必需任务 `Local-Agent docs` 已验证失败阻断和修复放行。产品测试结果见[托管离线检查](#托管离线检查)。
