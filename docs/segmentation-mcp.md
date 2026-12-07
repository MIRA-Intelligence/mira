# Segmentation MCP 现状与计划

> 最后更新：2026-11-06
> 涉及仓库：`mira`（引擎）、`mira-ui`（前端）、`mira-mcps`（新建的 MCP 服务器仓库）

---

## 1. 背景与目标

最初的分割功能是「界面驱动」的：前端有 Runs 标签页、全参数表单、命令预览，MCP 只是背后的执行器。实际使用下来方向是反的——**分割应该由 AI 在对话里通过 MCP 工具完成**，人只需要安装好、配置好，然后说「把某个项目的数据分割一下」。

因此这一轮（v3）的目标是：

1. **移除分割运行界面**，让 AI 成为唯一的调用方；
2. 用 **skill + MCP prompt** 告诉 AI 正确的工作流：先整理数据，再按模态/部位选择 task；
3. 把 MCP 配置页做成 **通用页面**，任何 stdio / SSE / streamable HTTP 服务器都能新增、编辑、删除、测试；
4. 把分割服务器从引擎中抽出来，放进 **`mira-mcps` 独立仓库**，用主流方式分发（`uvx --from mira-mcps mira-segmentation-mcp` 和标准 `mcpServers` 配置片段）。

已确认的四个决策：

| 决策点 | 选择 |
|---|---|
| 分割运行界面 | 直接移除（Runs 标签页、参数表单、预览全部删除） |
| MCP 归属 | 新建 `mira-mcps` 仓库，现在就拆 |
| MCP 配置页 | 通用：内置 + 用户自建服务器统一管理 |
| 流程提示 | Skill + MCP Prompt（同一份 workflow，两处入口） |

---

## 2. 当前架构

```
mira-mcps/（新仓库）                    mira/（引擎）                      mira-ui/
  mira_mcps.core           <── 无依赖    依赖 mira-mcps，           通用 MCP 配置页
  mira_mcps.segmentation                 不再包含 segmentation 实现  （无 Runs 标签页）
    server.py（23 个工具 + prompt）      mcp/servers.py 只做注册/状态
    setup / environment / operations     channels/ui.py 只留 setup/fs
    cli.py / __main__.py                 skills/.../segmentation
```

依赖方向只有一条：**引擎 → mira-mcps**。新包不 import `mira_engine`，因此可以单独安装、单独运行，也能被 Claude Desktop / Cursor / VS Code 直接使用。

### 数据与状态目录

```
~/.mira/
  config.json                    # tools.mcpServers 里注册的服务器
  runtime/gateway-token          # 网关鉴权 token
  workspace/                     # 项目根（MIRA_PROJECTS_ROOT）
    PRJ-xxxx/
      data/
      outputs/segmentation/<run_id>/   # 分割结果
  tools/segmentation/
    toolenv/                     # TotalSegmentator 的 Python 环境
    bin/                         # 命令 shim
    home/                        # license + nnunet/results 模型权重
    setup.json / setup.log
```

`MIRA_HOME` 可覆盖 `~/.mira`；`TOTALSEG_HOME_DIR` 指向 `tools/segmentation/home`，因此 MIRA 安装的权重、license 与独立运行的 MCP 服务器共用同一份。

---

## 3. 已经完成的工作

### 3.1 新仓库 `mira-mcps`

位置：`/homes/dxli/Code/MIRA/mira-mcps`

```
pyproject.toml                 # 发行包 mira-mcps，依赖 mcp + loguru
src/mira_mcps/
  core/paths.py                # mira_home()（MIRA_HOME 否则 ~/.mira）
  core/uv.py                   # detect_uv() + uv_environment()
  core/venvs.py                # 项目 .venv 的 python 探测
  segmentation/                # 从引擎迁移（约 4.9k 行）
    __main__.py                # python -m mira_mcps.segmentation [--run|--setup-worker]
    server.py                  # 23 个工具 + segmentation_workflow prompt
    workflow.md                # 唯一的流程说明（skill 与 prompt 共用）
    cli.py                     # mira-segmentation setup/status/uninstall/doctor
    setup.py / environment.py / operations.py / runner.py / ...
tests/                         # 81 个用例
README.md                      # 安装、uvx、mcpServers 配置片段
```

入口：

- `mira-segmentation-mcp` → MCP stdio 服务器
- `mira-segmentation` → 命令行（安装/卸载/诊断）
- `python -m mira_mcps.segmentation --run <id> --project <dir>` → 批次 worker
- `python -m mira_mcps.segmentation --setup-worker` → 安装 worker

验证过：

- 独立启动并完成 MCP 握手，列出 23 个工具和 `segmentation_workflow` prompt；
- `uvx --from /homes/dxli/Code/MIRA/mira-mcps mira-segmentation-mcp` 能启动并列出工具；
- 包内没有 `mira_engine` 依赖（有专门测试断言）。

### 3.2 引擎侧接入

- `pyproject.toml` 增加 `mira-mcps>=0.1.0,<0.2.0`，并用 `[tool.uv.sources]` 指向兄弟目录（发布 PyPI 后删除该覆盖）。
- 删除 `mira_engine/mcp/segmentation/`；`mira_engine/mcp/servers.py` 只保留注册、状态、安装计划，并改为从 `mira_mcps.segmentation` 导入。
- `server_command("segmentation")` → `python -m mira_mcps.segmentation`；frozen 分支保留引擎 CLI 转发。
- 兼容旧配置：`mira mcp segmentation` 仍然可用，内部转发到新包。
- 注册时 `TOTALSEG_HOME_DIR` 指向**实际使用中的安装**（MIRA 管理时是 `~/.mira/tools/segmentation/home`），`run_env()` 也做了同样的兜底。
- 把 shell 的代理变量（`HTTP(S)_PROXY` / `ALL_PROXY` / `NO_PROXY`）带进 MCP 配置条目：stdio 子进程只拿到我们显式传入的 env，缺代理会导致模型权重下载失败（已实测）。
- 权重缓存检测使用 `scan().weights.dir`（安装实际使用的 home），MIRA 托管安装会检查 `~/.mira/tools/segmentation/home/nnunet/results`；此前固定看 `~/.totalsegmentator`，导致同一任务每次 plan 都误报首次下载。

### 3.3 Skill + MCP Prompt + recommend_task

- 新 skill：`mira_engine/skills/builtin_skills/segmentation/SKILL.md`
  - 环境检查 → 数据整理（`prepare_inputs` dry-run）→ 模态/部位（`recommend_task`）→ UI 内用 `ask_user` 逐个确认路径/任务/区域/输出/预览（一次一题，能推断的就不问）→ `plan_batch` → 对话内确认 → `submit_batch` → 轮询 → 结果；高级参数用 `present_mcp_form(schema_subset=...)`，MCP 页的完整向导只作为手动高级入口；
  - 明确禁止手写 TotalSegmentator 命令、禁止用 pip/conda 安装。
- 服务器新增 MCP prompt `segmentation_workflow`，正文来自 `workflow.md`，支持 `input_path` / `body_part` 参数；MIRA 的 MCP 客户端会把它包装成 `mcp_segmentation_prompt_segmentation_workflow` 工具。
- 新增工具 `recommend_task(input_path, body_part=None)`：预测 CT/MR、选择 `total` / `total_mr`、按部位匹配 `roi_subset` 候选类。
- `TOOLS.md` 缩短为「入口 + 硬约束」，细节交给 skill/prompt。

### 3.4 通用 MCP 配置页

引擎 API：

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/mcp/servers` | 内置 + 用户配置的全部服务器 |
| POST | `/api/mcp/servers` | 新增用户服务器 |
| PUT | `/api/mcp/servers/{name}` | 编辑（内置只允许 env/timeout） |
| DELETE | `/api/mcp/servers/{name}` | 删除用户服务器（内置只能注销） |
| POST | `/api/mcp/servers/{name}/test` | 连接测试，列出 tools/resources/prompts |

支持三种传输：stdio、SSE、streamable HTTP；校验必填项（stdio 需要 command，HTTP 需要 url）。

UI：

- MCP 页从「单卡片」改为「通用列表」：内置 segmentation 卡片保留安装/卸载/检测/磁盘占用；用户服务器卡片显示传输方式、命令或 URL、测试、编辑、复制 JSON 配置、删除。
- 新增 `ServerEditorDialog`：名称、传输方式、命令/参数/环境变量 或 URL/请求头、超时、启用工具列表。
- 每张卡可复制标准 `mcpServers` JSON，方便贴到 Claude Desktop / Cursor / VS Code。

### 3.5 移除分割运行界面

- 删除 `AgentWorkspacePanel` 的 Runs 标签页、`src/components/segmentation/`（含测试）、资源浏览器里的 ✂ 快捷入口。
- `services/segmentation.ts` 收缩为 `segmentationSetup.ts`，只保留安装/卸载相关函数。
- 删除 run / prepare / options / preview 类型与 92 个无用 i18n 键；中英文 689/689 对齐。
- 删除引擎中对应的项目级 HTTP 端点（run / prepare / options / command 预览）。

### 3.6 两个仓库 rebase 到最新 dev

| 仓库 | 原分支 | 处理 |
|---|---|---|
| `mira-ui` | `feat/workbench-chat-files` | 旧 4 个提交 dev 已包含；重置到 `origin/dev`（59105b4），保留 dev 没有的 `gatewayEndpoints`/`promote`，再应用 v3 改动 |
| `mira` | `feat/project-files-api` | 旧 2 个提交 dev 已包含（#144）；重置到 `origin/dev`（ac3794d），skills 子模块更新到 dev 指针，再应用 v3 改动 |

备份分支：

- `backup/feat-workbench-chat-files`
- `backup/feat-project-files-api`
- 远端原分支也仍然保留

合并中处理的冲突：`uiStore`（知识库 + MCP 页面开关并存）、`PipelineProgress`（两个按钮并存）、`AgentWorkspacePanel`/`types`（采用 dev 新结构 + 补回 MCP 类型）、`channels/ui.py`（dev 的 workflow/knowledge 路由与 MCP/segmentation 路由合并；两套 `/api/fs/list` 合并为同时返回 `is_dir/mtime` 和 `kind/hint/root`）、`pyproject`（dev 的 `uv/jieba/pypdf` 与 `mira-mcps` 并存）。

### 3.7 运行时修复

| 问题 | 处理 |
|---|---|
| UI 从局域网访问提示「无法连接本地引擎」 | 引擎绑定从 `127.0.0.1` 改为 `0.0.0.0:18790` |
| 浏览器 CORS 拦截 | dev 把旧 `corsOrigins: ["*"]` 迁移成默认白名单；在 `mira-engine.service` 加 `MIRA_GATEWAY_ALLOWED_ORIGINS=http://172.29.12.233:5173,...` |
| UI 提示引擎版本过旧（0.5.0rc2） | 临时用 `SETUPTOOLS_SCM_PRETEND_VERSION=0.5.0rc2` 重装元数据 |
| Vite 服务启动失败 | systemd 单元改用 `/usr/local/bin/node`（v24；系统 `/usr/bin/node` 是 v18，无法加载 ESM 版 Tailwind 插件） |
| 新服务走同源 `/api` 但 dev 没有代理 | 改为与 dev 一致的 `settings.apiUrl`，并自动走 `installEngineAuth` |
| 首次 MR 分割权重下载失败 | `RemoteDisconnected`；确认 GitHub Releases 必须走代理；代理变量写入 MCP 配置条目后成功 |

### 3.8 通用 MCP 调用通道（本 PR）

分割只是第一个验证用例；这一层不依赖具体 server：

| 能力 | 位置 | 说明 |
|---|---|---|
| 工具清单 + schema | `GET /api/mcp/servers/{name}/tools` | 返回 `name / description / input_schema / annotations`，UI 不再需要知道业务字段 |
| 通用调用 | `POST /api/mcp/servers/{name}/tools/{tool}/call` | body `{arguments, timeout}`；结果规范化成 `content[] / structured / is_error` |
| 短会话实现 | `mira_engine/mcp/servers.py` 的 `list_tools` / `call_tool` | 每次调用起一个 stdio 会话，长任务由工具自身返回 job id |
| UI 运行面板 | `mira-ui/src/components/mcp/McpToolRunner.tsx` | 工具列表 + schema 表单 + JSON 兜底 + 结果渲染（text/image/resource） |
| 测试夹具 | `mira/tests/fixtures/echo_mcp.py` | `echo/add/slow_job/big_output/fail`，覆盖成功、错误、大输出、超时 |
| UI manifest | `GET /api/mcp/servers/{name}/manifest` | 可选 `mira.ui.json`：角色（inventory/preview/execute）、主字段、中英标签、任务解释、区域预设、路径推荐 |
| 交互原语 | `ask_user` / `present_mcp_form` | 模型决定问什么；UI 渲染通用问答卡、schema 表单卡和危险操作确认卡 |
| 权限策略 | `permission: auto / confirm / blocked` | 服务器级 + 工具级覆盖；`destructiveHint` 默认 `confirm`，`blocked` 不注册 |
| 分割专属接口 | 已迁移 | 向导的 options/tasks/discover/plan/submit 改为调用通用 MCP 工具；旧 `/api/segmentation/{options,discover,plan,submit,...}` 已删除，只保留 host-level setup |

### 3.9 通用交互与 manifest（本次收尾）

- `mira_engine/agent/interactions.py` 提供进程内 broker；`ask_user`、MCP 表单和确认卡都阻塞等待同一个 `POST /api/interactions/{id}/answer`。
- `ask_user` 每次只接受 1 个问题：模型必须先问当前最有价值的一题，拿到回答后再决定是否追问；长数据清单只在第一张卡展示，后续用一行摘要，避免上下文膨胀。
- 需要用户回答才能继续时，模型必须调用 `ask_user`（开放式问题用 `kind="text"`），不能用「长分析 + 结尾一句问题」的散文形式代替；同一轮 assistant 消息里出现多个交互工具调用时，后续调用会被 `base_loop` 拦截并返回错误。
- 是否提问完全由模型根据提示词和工具契约决定：`base_loop` 不做关键词或正则匹配，也不会根据用户措辞强制追加提醒。结构性约束只保留「一次一题」和「同一批工具调用最多一个交互工具」。
- `McpUiManifest` 让服务器自带 UI 元数据，但前端不写任何 server-specific 分支；服务器没有 manifest 时自动退化为 schema 表单。
- 危险工具确认卡不再由引擎写死英文：引擎只发送结构化数据（`server`、`tool`、`destructive`、扁平的 `fields` 和可选的 manifest `labels`），标题、说明和按钮文案由 UI 按用户语言渲染；原始 `arguments` 只放在默认折叠的「原始参数」里，不直接铺在卡片上。
- MCP 设置页的工具区从服务器实时拉取 `tools`（含 `annotations`），支持逐个勾选是否注册，并为每个工具单独选择 `auto / confirm / blocked`；未单独设置时跟随服务器策略，`destructiveHint: true` 显示为默认「需确认」。工具级策略写入 `permissionOverrides`，内置 segmentation 重新注册时也会保留。
- 环境扫描（`environment.scan`）只在需要时重扫：页面打开走 10 分钟缓存（约 0.2 s）；安装刚结束（`finished_at` 180 s 内）才强制 `refresh=1`。扫描内部把磁盘占用统计与解释器/`import torch` 探测并行执行，并在解释器和 TotalSegmentator 版本未变时复用硬件探测结果，`refresh=1` 从约 8 s 降到约 1.5 s。
- 分割向导的 `options/tasks/discover/plan/submit` 已经走 `POST /api/mcp/servers/segmentation/tools/{tool}/call`，分别对应 `workflow_options`、`task_classes`、`discover_inputs`、`plan_batch`、`submit_batch`。
- 仍然保留的 `/api/segmentation/setup*` 是宿主机安装器，不是 MCP 工具调用；它负责创建/删除工具环境，和任何具体 server 的业务参数无关。
- MCP 页统一为「标题 / transport / 注册与就绪 / 详情 / ⋯」；任意服务器的「详情」展示通用概览、工具定义和连接信息，结构完全一致。TotalSegmentator 的后端内容（安装、卸载、进度、硬件、权重、license）放在「编辑」里的「托管后端」区块：它由引擎安装和启动，安装/卸载立即生效，不受「保存」影响。

---

## 4. 当前状态（2026-11-04）

### 4.1 服务

| 服务 | 状态 | 地址 |
|---|---|---|
| `mira-engine.service` | enabled / active | `0.0.0.0:18790` |
| `mira-ui-dev.service` | enabled / active | `0.0.0.0:5173`（Vite） |

引擎上报版本：**0.5.0rc2**（临时 pretend version），API contract `v1`。

### 4.2 测试

| 范围 | 结果 |
|---|---|
| `mira-mcps` pytest | **81 passed** |
| 引擎全量（排除 7 个环境依赖文件） | **3074 passed / 10 skipped** |
| 引擎 `tests/mcp` | 17 passed |
| UI vitest | **1094 passed（120 文件）** |
| UI `tsc --noEmit` | 干净 |
| i18n 中英对齐 | 689 / 689 |

排除的环境依赖文件：`agent/test_memory_store`、`test_memory`、`test_context`、`cli/test_commands`、`test_gateway_shutdown`、`test_port_guard`、`test_remote_launcher`。原因是它们读取开发者真实的全局 memory，或把 `HOME` 指到临时目录后找不到用户 site-packages 里的 `loguru`；在干净 dev 上同样失败，不是本次改动引入。

### 4.3 真实分割验证

对 `~/.mira/workspace/PRJ-0001/data/Inphase.nii.gz`（MR）执行：

```
run_id: seg-20261104-2043-totalsegmentator-a271
task: total_mr, speed: fastest, device: gpu
status: done
subjects: 1 / 1
runtime: 331.4 s（含首次 44.6 MB 权重下载与模型加载）
classes: 50
weights: ~/.mira/tools/segmentation/home/nnunet/results/Dataset853_TotalSegMRI_total_6mm_1088subj (51 MB)
output: ~/.mira/workspace/PRJ-0001/outputs/segmentation/seg-20261104-2043-totalsegmentator-a271/
```

`run_results` 能读回每个类的体积和平均强度；肝脏、脾、肾、心脏、肺等均有非零体积。

在此之前同一条命令失败过一次（`seg-20261104-2003-…`），错误是下载权重时 `RemoteDisconnected`——原因就是 MCP 子进程没有代理变量。加入代理继承后重跑成功，说明失败原因是网络路径而不是分割逻辑。

### 4.4 代码状态

- **没有提交**：三个仓库的改动都在工作区/暂存区。
- `mira_engine/skills` 是子模块（`MIRA-Intelligence/mira-skills`），新增的 segmentation skill 是子模块内的未跟踪文件，需要在子模块仓库提交并推送，再在父仓库 bump 指针。
- 分支相对原远端分支显示 ahead/behind 是因为原远端分支还是 rebase 前的旧历史；以 `origin/dev` 为基准即可。

### 4.5 临时配置（后续要收尾）

- 引擎版本号 `0.5.0rc2` 是 pretend version；
- `mira-engine.service` 手工加了 `MIRA_GATEWAY_ALLOWED_ORIGINS` 和 `--host 0.0.0.0`；
- `mira-ui-dev.service` 是为本次联调新建的 systemd 用户服务（Node 24 路径）；
- `mira-mcps` 尚未发布到 PyPI，引擎通过 `[tool.uv.sources]` 指向兄弟目录。

---

## 5. 下一步计划

### P0：先把代码落盘

1. **提交并推送三个仓库**
   - `mira-mcps`：初始提交 + README + 测试；
   - `mira`：v3 改动（`mira_engine/mcp/servers.py`、`channels/ui.py`、`cli/commands.py`、`pyproject`、`uv.lock`、`templates/TOOLS.md`、`tests/mcp/`）+ 子模块指针；
   - `mira-ui`：通用 MCP 页、PathPicker、移除 Runs、服务层调整。
2. **提交 skill 子模块**：在 `mira_skills` 仓库提交 `builtin_skills/segmentation/SKILL.md`，然后在 `mira` 仓库更新子模块指针。
3. **确认备份分支**：`backup/feat-*` 保留到 PR 合并后再删除。

### P0：版本与兼容性正式化

4. 引擎正式打 tag / 发布一个满足 UI `compatibility.json`（`min_agent_for_ui = 0.5.0rc2`）的版本，去掉 pretend version；
5. 或者反向评估：如果引擎 dev 的版本策略本来就不是 0.5.x，就应调整 UI 的 `compatibility.json`，而不是长期靠环境变量伪装。

### P1：`mira-mcps` 发布与分发

6. 配置 PyPI 发布（`mira-mcps 0.1.0`），CI 跑 `pytest` + `ruff`；
7. 发布后删除引擎 `pyproject.toml` 里的 `[tool.uv.sources]` 路径覆盖，改为正常的 PyPI 依赖；
8. README 增加 PyPI 安装方式，并在真实 Claude Desktop / Cursor / VS Code 里各验证一次 `mcpServers` 片段。

### P1：模型权重的网络问题

9. 评估是否把代理配置做成引擎设置项（而不是依赖 shell 环境变量）；
10. 在 `environment_status` / `plan_batch` 的警告里说明「权重下载需要能访问 GitHub Releases，必要时配置代理」；
11. 考虑为 `install_tool` 和首次运行提供更明确的下载进度/失败提示。

### P1：UI 端到端验收

12. MCP 页：新增一个 stdio 服务器 → 测试连接 → 编辑 → 删除；内置 segmentation 安装/卸载/复制 JSON；
13. 对话：用自然语言触发 segmentation skill（而不是直接点名工具），确认它先 dry-run `prepare_inputs`、展示找到的路径和受试者，再用 `ask_user` 逐个询问任务/区域/输出/预览（一次一题，不把多个问题塞进同一张卡），`plan_batch` 后在对话内确认，最后才 `submit_batch`；确认参数卡位于消息流内部，不再遮挡历史消息；
14. 确认浏览器远程访问（`172.29.12.233:5173`）在 CORS/鉴权/版本三处修复后稳定工作；如果仍有问题，抓 Network 里第一条失败请求的 URL 和状态码。

### P2：工程化收尾

15. 桌面版 PyInstaller 构建：确认 `mira_mcps` 被打进包、`runner_command` 的 frozen 分支可用，跑一次单图分割；
16. 把本次手工的 systemd 修改整理成文档或安装脚本（至少写清楚要设置哪些环境变量）；
17. 更新 release notes / TOOLS.md / README，说明「分割不再有 UI，全部交给 AI + MCP」；
18. 评估是否把 `mira-mcps` 的通用核心（paths/uv/venvs）与引擎的 `runtime/python_env.py` 收敛成一份实现。

---

## 6. 关键文件索引

### `mira-mcps`

| 文件 | 作用 |
|---|---|
| `src/mira_mcps/core/{paths,uv,venvs}.py` | 引擎无关的路径、uv、项目 venv 工具 |
| `src/mira_mcps/segmentation/server.py` | 23 个 MCP 工具 + workflow prompt |
| `src/mira_mcps/segmentation/workflow.md` | 唯一的流程说明 |
| `src/mira_mcps/segmentation/setup.py` | 安装/卸载/状态机/progress |
| `src/mira_mcps/segmentation/environment.py` | 环境探测、权重/license/磁盘 |
| `src/mira_mcps/segmentation/operations.py` | plan/submit/status/results/prepare 的共享实现 |
| `src/mira_mcps/segmentation/cli.py` | 独立命令行 |

### `mira`

| 文件 | 作用 |
|---|---|
| `mira_engine/mcp/servers.py` | 内置服务器注册、通用 CRUD、连接测试 |
| `mira_engine/channels/ui.py` | MCP HTTP 端点、setup/fs、鉴权与 CORS |
| `mira_engine/cli/commands.py` | `mira mcp ...` 转发到 mira-mcps |
| `mira_engine/skills/builtin_skills/segmentation/SKILL.md` | AI 工作流 skill |
| `mira_engine/templates/TOOLS.md` | 工具使用约束 |
| `tests/mcp/` | HTTP 层、通用 MCP 页、skill 发现测试 |

### `mira-ui`

| 文件 | 作用 |
|---|---|
| `src/components/mcp/McpServersPage.tsx` | 通用 MCP 列表 + 内置卡片 |
| `src/components/mcp/ServerEditorDialog.tsx` | 新增/编辑服务器 |
| `src/components/common/PathPicker.tsx` | 目录选择器 |
| `src/services/{mcp,fs,segmentationSetup}.ts` | API 客户端 |
| `src/types/index.ts` | MCP / setup / fs 类型 |

---

## 7. 复现与验证

```bash
# 新仓库
cd /homes/dxli/Code/MIRA/mira-mcps
python3 -m pytest -q
python3 -m ruff check src tests

# 引擎
cd /homes/dxli/Code/MIRA/mira
python3 -m pytest tests/mcp -q
python3 -m pytest tests -q \
  --ignore=tests/agent/test_memory_store.py \
  --ignore=tests/test_memory.py \
  --ignore=tests/test_context.py \
  --ignore=tests/cli/test_commands.py \
  --ignore=tests/test_gateway_shutdown.py \
  --ignore=tests/test_port_guard.py \
  --ignore=tests/test_remote_launcher.py
python3 -m ruff check mira_engine tests/mcp

# UI
cd /homes/dxli/Code/MIRA/mira-ui
node ./node_modules/vitest/vitest.mjs run
node ./node_modules/typescript/bin/tsc --noEmit -p tsconfig.json

# 服务
systemctl --user status mira-engine mira-ui-dev
journalctl --user -u mira-engine -f
```

MCP 调用（CLI 方式）：

```bash
mira agent -m "调用 mcp_segmentation_environment_status 和 mcp_segmentation_list_tasks，只读，不要运行分割"
mira agent -m "提交 total_mr 分割 PRJ-0001/data/Inphase.nii.gz，速度 fastest"
```
