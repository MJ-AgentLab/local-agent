# Local-Agent 任务指南

先读[工程宪法](docs/CONSTITUTION.md)和[项目定义](docs/PROJECT.md)。宪法首版的接受依据见[阶段记录](docs/PROJECT.md#阶段与后续条件)。从 [README](README.md#从哪里开始) 找使用入口，从当前 Issue 或已有计划核对交付范围、验收条件与有效委托。

## 开工与交付

1. 核对 `MJ-AgentLab/local-agent` 的读写远端、公共裸仓、登记工作树、分支、基线提交和现有改动。从核实的 `main` 建立或复用 Issue 对应的短分支，只在授权的任务工作树内修改。保留任务外改动。
2. 简单任务沿用 Issue。多阶段工作先查已有记录，按需在 `plans/<Work-ID>-<slug>/` 维护可公开的材料。提交前检查完整差异，排除凭据、私有配置、内部证据和运行产物。
3. 在工作树根用 Node.js 22 运行 `node scripts/check-docs.mjs`，按[本地检查说明](README.md#在本地检查文档)修复并复测。记录候选提交、检查结果、失败与未验范围。
4. 按[协作规则](docs/PROJECT.md#版本控制与协作)和有效委托向 `main` 提交 PR。平台必需人工批准数为 0。独立技术审查和独立成品验收仍须通过。由未参与实施、彼此独立的审查者和验收者分别核对同一候选的实际差异和真实入口行为。修复后重验受影响项。
5. 合并前核实保护生效、分支与主线严格同步、指定来源的必需 CI 通过、讨论已解决、无阻断意见且独立审验均通过。文档检查已验证失败阻断，合并前按实际候选复核，不降低已有保护。分别核对推送、开 PR、合并和关单委托，获准后以 Merge commit 合入。

## 固定版 SPE

执行前查 PROJECT 的[工程能力采用清单](docs/PROJECT.md#工程能力采用清单)。按所用能力的现行来源和范围，从交接记录核对仓库及完整提交。除插件预览外，下表路径相对对应源码根。拟采用项不替代现行规则。无法取回或证据冲突时暂停依赖步骤，禁止切换到浮动分支。

| 工作 | 固定版入口 |
|---|---|
| 存量采用预览 | 显式调用已核验的 `project-adoption`，按 `skills/project-adoption/SKILL.md` 核对包外回执、同提交验证器和安装包，再读完整详细步骤 |
| 接收需求 | `supporting-library/skills/intake-requirement/SKILL.md` |
| 工作树与分支 | `supporting-library/skills/manage-git-workspace/SKILL.md` |
| 提交协作 | `standards/collaboration/README.md`、`supporting-library/skills/create-or-reuse-pr/SKILL.md` |
| 独立代码审查 | `supporting-library/skills/review-github-change/SKILL.md` |
| 执行及交接 | `standards/execution/README.md`、`standards/execution/session-maintenance.md` |
| 实施与恢复 | `supporting-library/skills/execute-task/SKILL.md` |
| 维护文档 | `supporting-library/skills/maintain-docs/SKILL.md`、`standards/documentation/README.md` |
| 核验交付 | `supporting-library/skills/verify-delivery/SKILL.md`、`standards/quality/README.md` |
| 工作树与授权 | `standards/version-control/README.md`、`standards/execution/secrets-management.md` |
| 配置、脚本、执行批次与产物 | `standards/documentation/local-assets.md` |
| 正式证据与恢复点 | `standards/documentation/engineering-assets.md`、`supporting-library/automation/eac.mjs` |

按需选用 `supporting-library/templates/` 下的 `CONSTITUTION.md`、`PROJECT.md`、`INTENT.md`、`DESIGN.md`、`PLAN.md`。复核导航时，在目标工作树根用 Node.js 22 运行固定版 `supporting-library/automation/check-docs.mjs`，依次传入目标根、`README.md`、`AGENTS.md`。另行核对外部引用与正文含义。

## 资源与证据

- [本机配置](README.md#1-填写本机配置)只核无值引用、实际消费者、路径边界与 Git 保护。保留已验运行树和绑定，未经授权不迁移或清理。
- [远程资源登记](docs/PROJECT.md#远程资源登记)是唯一 RRG，沿用原表及[授权依据](docs/PROJECT.md#授权依据)。仅被动登记参数名称，不查找连接配置、不探测服务。托管 CI 只做离线检查，禁止访问 DGX、内网凭据或本地资产。
- [工程资产中心](docs/PROJECT.md#工程资产中心eac)选用本地树外专属根。每次新写前核实际根及父目录身份、有效权限、用途、来源、绑定、操作授权、预算和余量。从 PROJECT 引用同范围有效决定，在批次索引登记复核结果。只在实质变化时重核相应范围。条件不明时暂停写入。封存后依据独立保存的回执，用固定版资产工具的 `readAsset` 读回核对。
- [LDC #6](https://github.com/MJ-AgentLab/local-agent/issues/6) 的单批例外已结束。仅复查该批证据时，按原交接记录核对提交、树和五个对象，用封存时的工具及原回执读回。
