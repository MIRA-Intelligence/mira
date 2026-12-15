# Mira Engine & Mira UI 全量代码质量评估报告

- **评估日期**：2026-12-08
- **评估范围**：
  - `mira`（`/Users/cwang/Code/mira`）：`mira_engine/`（184 个 Python 文件，67,466 行）与 `mira_server/`（核心后端约 3,500 行）
  - `mira-ui`（`/Users/cwang/Code/mira-ui`）：`src/`（271 个 TS/TSX/CSS 文件，51,458 行）与 `electron/`（20 个文件，7,609 行）
- **评估维度**：冗余与死代码、临时 Hotfix / 脆弱补丁、效率与性能瓶颈、可靠性 / 并发 / 安全缺陷、架构与可维护性、跨仓库（Engine ↔ UI）契约偏移
- **严重级别定义**：
  - **P0（严重）**：存在安全漏洞、主线程/事件循环长时间卡死、资源/进程持续泄漏、数据损坏或高频请求风暴，建议立即修复
  - **P1（高）**：存在明确功能缺陷、并发竞态、严重性能瓶颈或跨模块行为漂移
  - **P2（中）**：明显冗余复制、临时性补丁/启发式逻辑、中等性能浪费或巨型模块维护债
  - **P3（低）**：死代码、未清理旧逻辑、样式/类型/脚本整洁度问题

---

## 1. 量化基线与静态扫描概览

### 1.1 巨型文件与高圈复杂度热点

#### Mira Engine（`mira_engine` / `mira_server`）

| 维度 | Top 热点（文件 / 函数） | 量化指标 |
|---|---|---|
| 最大单文件 | `mira_engine/channels/ui.py` | **5,078 行**（55+ 路由 + WS 多路复用 + git 恢复 + 上传/解压） |
| 巨型文件 | `mira_engine/cli/commands.py` / `agent/base_loop.py` / `agent/research_loop.py` / `cli/agent_service.py` / `workflows/service.py` | 3,354 / 2,310 / 1,839 / 1,790 / 1,545 行 |
| 最高圈复杂度 | `mira_engine/workflows/service.py:866` `_transition` | **CC = 190**（408 行） |
| 次高圈复杂度 | `mira_engine/agent/research_loop.py:1213` `_process_message` | **CC = 121**（624 行） |
| 超长 WS 处理器 | `mira_engine/channels/ui.py:2229` `_ws_handler` | **642 行，CC = 102** |
| 超长 CLI / 配置函数 | `cli/commands.py:1942` `_run_cli_agent_session`（CC=96, 440 行）；`config/ui_runtime.py:660` `apply_ui_runtime_update`（CC=95, 260 行） | 复杂度远超维护阈值 |
| 静默/裸异常捕获 | 全库 `except:` 或单行 `except Exception: pass/return/continue` | **144 处**（`commands.py` 15、`workflows/http.py` 13、`ui.py` 10、`weixin.py` 8） |
| Ruff 静态检查 | `.venv/bin/ruff check mira_engine mira_server` | 55 处告警，含 **1 处 `F821` 未定义名称**（`channels/telegram.py:814` 的 `Any`）及 **`B039` 可变 `ContextVar` 默认值**（`observability.py:33`） |

#### Mira UI（`src/` & `electron/`）

| 维度 | 热点与统计 | 量化指标 |
|---|---|---|
| 最大单文件 | `src/i18n/index.ts` / `ProvidersPage.tsx` / `SettingsModal.tsx` / `electron/engine/manager.ts` / `electron/remoteSsh.ts` | 2,058 / 1,548 / 1,377 / 1,356 / 1,164 行 |
| 其它超千行文件 | `WorkflowWorkspace.tsx` (1,137) / `services/api.ts` (1,070) / `AgentPanel.tsx` (1,022) | 逻辑与 UI 强耦合 |
| TypeScript 检查 | `npx tsc --noEmit` | 0 编译错误，但 `projectStore.ts:130-343` 用 `eslint-disable` 屏蔽了 214 行 `any`（13 处） |
| 无 selector 订阅 Zustand | 非测试代码中裸调用 `use*Store()` | **12 处**（含 3 个常驻挂载 Modal 与高频轮询页面） |
| 轮询定时器 | 非测试代码中 `setInterval` | **9 处**（部分无清理条件或无并发防重入） |
| 空 `catch` 块 | 非测试代码中吞异常 | **20 处** |
| i18n 健康度 | `src/i18n/index.ts`（en/zh 各 1,017 key，1:1 对齐） | **82 个未使用死 key（8.1%）**，同时 21 个组件存在约 **270 处** `lang === 'zh' ? ... : ...` 硬编码绕过 |
| 仓库卫生（`mira` 根目录） | 残留目录 `/Users/cwang/Code/mira/~/`（内含 `.mira/`）与 `.medpilot/`（旧品牌遗留） | 疑似测试/脚本未展开 `~` 产生的误建目录 |

---

## 2. P0 严重问题总览（建议立即修复）

| 编号 | 模块 | 位置 | 类别 | 问题摘要 |
|---|---|---|---|---|
| **E-P0-01** | `mira_engine` | `channels/ui.py:2038-2139` | 性能/可靠性 | `GET /api/plan` 在事件循环同步执行最多 41 次 `git` 子进程/实验，且无负缓存，反复冻结整服 |
| **E-P0-02** | `mira_engine` | `agent/base_loop.py:1627-1757` | 并发/可靠性 | 流式回合（全部桌面 UI 对话）绕过 `_processing_lock`，与 `reconfigure_runtime` 及并发回合直接竞态 |
| **E-P0-03** | `mira_engine` | `agent/tools/shell.py:665-677` | 可靠性/性能 | 每次非沙箱 `exec` 额外启动一个 `true`/`ver` 子进程且丢弃句柄，持续泄漏僵尸进程与管道 FD |
| **E-P0-04** | `mira_engine` | `agent/tools/filesystem.py:290` | 性能/可靠性 | `ReadFileTool.execute` 无大小检查直接同步 `fp.read_bytes()`，大文件（CSV/权重/日志）直接 OOM |
| **E-P0-05** | `mira_engine` | `security/network.py:10-43,70-108` & `security/egress.py:133,210-222,315-349` | 安全 | SSRF 与沙箱 Egress 代理被 `::ffff:127.0.0.1`、`::`、带 zone ID 的 IPv6 及用户可控 `ssrfWhitelist` 绕过；`CONNECT` 未限制端口 |
| **E-P0-06** | `mira_engine` | `providers/openai_codex_provider.py:97-107` | 安全/Hotfix | 捕获 `CERTIFICATE_VERIFY_FAILED` 后自动降级为 `verify=False`，明文中间人暴露 OAuth Bearer Token 与 prompt |
| **E-P0-07** | `mira_engine` | `channels/dingtalk.py:374-377` & `channels/feishu.py:830-831` | 安全 | 未对远端附件文件名（及 `sender_id`）做 `basename` / 越界校验，直接 `media_dir / filename` 任意文件写入 |
| **E-P0-08** | `mira_engine` | `config/ui_runtime.py:620-658` | 可靠性 | `save_ui_runtime_update` 无锁非原子覆写 `config.json`、泄露 `host_policy` 值、还会误写入 `channels.ui.enabled: false` 导致重启后 UI 网关失效 |
| **E-P0-09** | `mira_engine` | `mcp_hub/bundle.py:128-137` | 安全 | MCP bundle 解压仅信任 ZIP 头中的 `info.file_size`，未统计真实解压字节数，易受 ZIP 炸弹耗尽磁盘 |
| **U-P0-01** | `mira-ui` | `src/components/settings/LanMeshSection.tsx:39-65,380-384` | 性能/缺陷 | `load` 依赖 `[joinHubUrl]` 且挂在 `useEffect([load])`，输入框每敲一个字符触发 3 个 API 请求，清空输入还会瞬间弹回旧值 |
| **U-P0-02** | `mira-ui` | `electron/main.ts:92-95` & `electron/updateCheck.ts:206-218` | 安全 | `setWindowOpenHandler` 直接 `shell.openExternal(url)` 无协议白名单；`update:open-release` 仅校验 `github.com` 域名未校验 `https:` 协议 |
| **U-P0-03** | `mira-ui` | `electron/main.ts:270-272`、`electron/engine/manager.ts:536-539`、`electron/sshAskpass.ts:92-95` | 安全 | `engine:upgrade` 未校验 `packageName` 且在 Windows 兜底 `shell: true` 触发 `cmd.exe` 命令注入；Windows `askpass.cmd` 使用 `%*` 存在批处理注入 |

---

## 3. Mira Engine（`mira_engine` & `mira_server`）详细评估

### 3.1 效率低下与性能瓶颈

#### [E-PERF-01] `GET /api/plan` 事件循环同步执行最多 41 次 `git` 子进程且无负缓存（P0）
- **位置**：`mira_engine/channels/ui.py:2038-2139`（`_recover_snapshot_from_git_history`、`_attach_experiment_snapshots`、`_load_plan_data`）
- **问题**：每次 `GET /api/plan` 都会为所有 `status == "completed"` 且缺少快照的实验，在 aiohttp 主事件循环上同步执行 `git log -n 40` + 最多 40 次 `git show <commit>:task_plan.json`（单次超时 6s，最坏 246s/实验）。更糟的是未找到快照时不落盘负缓存，导致后续每次 `GET /api/plan` 重复全部 41 次子进程调用。
- **优化建议**：移至 `asyncio.to_thread`、合并单次 `git log -p` 或限制回溯深度，并对“无历史快照”写入负缓存标记（按 `HEAD` commit hash 失效）。

#### [E-PERF-02] 事件循环上的大面积同步阻塞 I/O（P1）
- **位置**：
  - `mira_engine/channels/ui.py:4451`（`_handle_delete_project` 同步 `shutil.rmtree`，而同文件 `_handle_delete_chat:4178` 已正确使用 `asyncio.to_thread`）
  - `mira_engine/channels/ui.py:1041-1071, 4528-4573, 4636-4741, 4969-5029`（上传与 ZIP 解压同步写盘，且无总上传体积与解压字节上限）
  - `mira_engine/channels/ui.py:2948-3086`（每次 `GET /api/sessions/{id}/history` 新建一次性 `SessionManager` 同步重读整个 `.jsonl` 与无界 `.mira/logs/actions.jsonl`）
  - `mira_engine/channels/ui.py:1374-1410, 4010-4059`（`_audit` 每条消息同步开关写两个无界 JSONL；`_handle_list_projects` 在 `GET` 时同步读写 `task_plan.json`）
  - `mira_engine/knowledge/ingest/code.py:140-164`（`async def git_clone` 内 4 次同步 `shutil.rmtree` + 同步 `subprocess.run("git rev-parse")`）
  - `mira_engine/mcp_hub/bundle.py:381`（`async def install_bundle` 内同步 `shutil.rmtree`）、`mira_engine/mcp_hub/api.py:333-338`（`_stage_upload` 在 async 循环内同步写高达 2GB 文件）
  - `mira_engine/channels/whatsapp.py:86`（`async def login` 内同步 `subprocess.run`）
  - `mira_engine/agent/memory.py:1100-1163`（`Dream._run` 同步执行 `git.init` / `git.auto_commit`）
- **优化建议**：将目录删除、ZIP 解压、git 操作、大文件流式落盘统一封装到线程池执行器；为所有上传和解压增加流式字节计数上限；复用已有 `SessionManager` 实例并支持按尾部偏移增量读取。

#### [E-PERF-03] `guard_task_plan_file` 触发 O(E × F) 全仓遍历与无超时同步 `git` 风暴（P1）
- **位置**：`mira_engine/task_plan/guardrails.py:528-640, 944-1074, 1124-1194`
- **问题**：研究自动模式下每轮都会调用 `guard_task_plan_file(..., auto_fix=True)`，`reconcile_task_plan_data` 为**每个实验**（包括已完成实验）调用 `_recover_results`：每实验执行一次完整 `os.walk(project_dir)` + 最多两次**无 timeout** 的同步 `subprocess.run(["git", ...])`；同一调用内还会重复读取 `.mira/project.json` 3–5 次并两次非原子写回 `task_plan.json`。
- **优化建议**：跳过已有完整 `results` 的实验；单次 `os.walk` 预先索引 JSON 路径；`git` 命令加超时并移出事件循环；合并为单次原子写回。

#### [E-PERF-04] 流式输出 O(N²) 正则清洗与字符串拼接（P1）
- **位置**：
  - `mira_engine/agent/base_loop.py:1089-1137, 1151-1199`（每次 token delta 拼接 `streamed_raw += delta` 并对全量文本执行 `_strip_think` 双正则 + `normalize_citations`）
  - `mira_engine/channels/ui.py:1857-1859`（`_stream_buffers[chat_id] += msg.content` 逐 token 拷贝字符串）
- **优化建议**：用状态机增量过滤 `<think>...</think>`（仅保留尾部边界缓冲），并在 `ui.py` 改用 `list[str]` 收集 chunk，结束时 `"".join(...)`。

#### [E-PERF-05] 技能扫描与缓存多重低效（P1）
- **位置**：`mira_engine/agent/skills.py:181-227, 328-362`、`mira_engine/agent/skill_plugins.py:104, 810-818, 928-956`
- **问题**：
  1. `SkillPluginManager` 已索引全部 builtin skill，`SkillsLoader._build_index()` 仍执行未剪枝的 `rglob("SKILL.md")` 然后把结果 100% 跳过。
  2. `SkillPluginManager.list_plugins()` 每次返回整棵插件树的 `copy.deepcopy`，内部只读调用（`list_enabled_skills`、`get_managed_skill_names`）也全量深拷贝。
  3. `_builtin_manifest_cache` 为实例级属性，每次为项目/子代理新建 `SkillPluginManager` 都绕过预热缓存重扫磁盘。
  4. `build_skills_listing()` 对每个 skill 调 4 次 `get_skill_metadata()`，单次构建系统提示词触发 200+ 次多余 `stat()` / JSON 解析。
- **优化建议**：内置技能清单改为模块级不可变缓存；只读内部方法不深拷贝；单次元数据解析复用；并在插件安装/卸载/切换时补全 `invalidate_skill_caches()`。

#### [E-PERF-06] `Workflows` 只读 `GET` 触发写盘+双 `fsync` 与 O(N²) 事件扫描（P1）
- **位置**：`mira_engine/workflows/repository.py:80-125, 225-255`、`mira_engine/workflows/service.py:145-148`、`mira_engine/modules/runtime.py:176-265`
- **问题**：
  - `GET` 快照调用 `ensure_workflow()`：拿跨进程锁、反序列化全部 `events.jsonl`、将每个 `module.json` 读并 Pydantic 校验 **3 遍**、在只读请求里原子重写 `project.json` 并双 `os.fsync`。
  - `find_command_event()` 每次命令在持锁期间从头逐行 Pydantic 解析 `events.jsonl`（O(N²)）。
  - `NativeModuleRuntime.process()` 在每个工具调用钩子都同步重读并校验 `module.json`。
- **优化建议**：区分只读快照与初始化迁移路径（不在 GET 时写盘）；为 `command_id -> event` 维护内存/轻量索引；对 `module.json` 做基于 `mtime_ns` 的轻量缓存。

#### [E-PERF-07] `mira_server`：SQLite 无 WAL、N+1 查询与 128 MiB 代理体内存峰值（P1）
- **位置**：`mira_server/store.py:139-153, 230-239, 277-287`、`mira_server/app.py:665-679, 723-748, 855-859`、`mira_server/usage.py:174-184`
- **问题**：
  - SQLite 以 autocommit 打开却未开启 `PRAGMA journal_mode = WAL`，高频审计/用量写入在事件循环上同步 fsync 并与 CLI 锁冲突；`on_cleanup` 未关闭 `store`；`audit` 表永不清理且 `audit_events()` 无 `LIMIT` 全表加载。
  - `@property def quotas` 每次访问重查 SQLite + `json.loads`；`handle_admin_usage` 对每个用户循环再发 2 条 `SUM` 查询（N+1）。
  - `handle_llm` 读取最多 64 MiB 请求体后再 `b"".join(chunks)`（单并发峰值 128 MiB），并在事件循环同步 `json.loads` 整包（含大图 base64）仅为了提取 `"model"` 字段。
- **优化建议**：启用 SQLite WAL 与连接关闭；给 `audit` 增加保留期清理与分页；聚合 `handle_admin_usage` 为单条 SQL；用 `bytearray` 避免双倍拷贝，或用正则/流式 JSON 仅提取顶层 `"model"` 并将解析放到线程池。

#### [E-PERF-08] 启动时急切导入 13 个渠道与 `litellm`（P1）
- **位置**：`mira_engine/channels/manager.py:99-109`、`mira_engine/channels/registry.py:55-71`、`mira_engine/providers/factory.py:86-92`
- **问题**：即使仅启用 `ui` 渠道、`ChannelManager._init_channels()` 仍调用 `discover_all()` 急切导入全部 13 个渠道（含 `matrix.py` 顶层构造 `mistune` + `nh3.Cleaner`）；`_make_provider()` 在直连 `nvidia`/`deepseek`/`custom` 时也无条件 `import litellm`，显著拖慢冷启动与内存占用。
- **优化建议**：按 `config.channels` 已启用项按需导入渠道模块；把 `LiteLLMProvider` 延后到实际命中 LiteLLM 路由分支再导入。

#### [E-PERF-09] 其它高频路径同步 I/O、重复计算与无界缓存（P2）
- **`ListDirTool` & `MiraCompleter` 未剪枝 `rglob("*")`**：`agent/tools/filesystem.py:594-603`、`cli/commands.py:495-522`（不剪枝 `.git`/`.venv`/`node_modules`，按 `@` 或列目录直接卡死；且 `ListDirTool` 非递归模式漏检 `_is_private_data`）。
- **热路径重复构建 Prompt / 读配置**：
  - `memory.py:916-933, 1002` 与 `base_loop.py:1991` / `research_loop.py:1472` 每回合构建两遍完整系统提示词。
  - `context.py:155-173, 215-269` 每回合重读最多 16 个 bootstrap 文件算 SHA-256，并从头逐行解析整个 `history.jsonl`。
  - `research_loop.py` 每自动轮次同步读取 `task_plan.json` 6–8 次。
  - `channels/ui.py:134-158, 2883-2921`：`GET /api/status` 单请求重读 `config.json` 两次并同步探测沙箱（冷启动最坏 15s `subprocess.run`）；`GET /version` 每次重算 sidecar SHA-256；每请求算两遍 `_allowed_origins()`。
  - `security/outbound.py:276-312` 每次 `is_marked`/`is_private_record` 同步读盘 `marks.json`；`security/send_log.py:155-206` 每次 LLM 请求在事件循环同步 base64 解码图片 + 排序 JSON + SHA-256 + `chmod` + 写盘。
  - `projects.py:315-324, 670-685`：`save()` 持全局锁重读/写全部已注册项目；`list_projects()` 每次全量读盘。
  - `agent/token_usage.py:64-70`：每次模型响应新建 SQLite 连接并执行两遍 `CREATE TABLE IF NOT EXISTS`。
- **HTTP 客户端未复用 & 无界响应**：`web.py:311`（`WebFetchTool` 无上限读完整响应体再截断，且每次新建 `httpx.AsyncClient`）、`openai_codex_provider.py:195`（每次请求新建 `httpx.AsyncClient`，且 `_prompt_cache_key` 对整段对话 JSON 序列化算 SHA-256 反而导致每次 key 不同失效缓存）、`modules/tools.py:213`（`PubMedSearchTool` 每次新建客户端）。
- **无界内存增长**：`subagent.py:193`（`_consult_sessions`/`_consult_scopes` 永不清理）、`bg.py:238`（`_jobs`/`_reapers` 永不淘汰）、`session/manager.py:302`（`_cache` 无 LRU 上限）、`skills.py:24-25`（模块级缓存无上限）、`outbound.py:86`（`_upgraded`/`_write_grants`）、`mira_server/app.py:178`（`_plan_usage`）、`mira_server/engines.py:95`（`_engines`）；`mira_server` 后台健康巡检为串行 O(N) 而非受限并发；`mira_server/spawner/launcher.py:82-101` 每活跃用户常驻一个 `time.sleep(5)` 轮询 Python 进程并泄漏 `devnull` FD。
- **二次方工具/搜索路径**：`search.py:278, 489, 530` 对每个文件重复 `_resolve` 且用 `list` 做 `not in` 去重（O(M²)）；`filesystem.py:500-510` 的 `SequenceMatcher` 窗口匹配在事件循环同步跑 O(N×W)；`runner.py:632-651` 每迭代重扫全部历史工具输出；`ToolRegistry.get_definitions` 每请求深拷贝全部 schema。

---

### 3.2 临时 Hotfix、脆弱补丁与启发式逻辑

| 编号 | 位置 | 症状与隐患 | 优化方向 |
|---|---|---|---|
| **E-FIX-01** | `agent/tools/shell.py:665-677` | **（P0）** 每次非沙箱 `exec` 前莫名执行 `await create_subprocess_shell("true"/"ver")` 且丢弃 `Process`，泄漏僵尸进程与 2 个管道 FD | 直接移除该探针，或查明历史原因后改用明确的一次性探测并 `wait()` |
| **E-FIX-02** | `providers/openai_codex_provider.py:97-107` | **（P0）** 遇到 `CERTIFICATE_VERIFY_FAILED` 自动改用 `verify=False` 重试 | 移除静默 TLS 降级，明确提示用户配置系统 CA 证书包 |
| **E-FIX-03** | `providers/nvidia_provider.py:101-160, 290-303` | **（P1）** `_curl_json_post` 把 `endpoint`/`api_key`/`headers` 未转义拼进 curl 配置文件（可注入）并将 prompt/密钥写入 `/tmp`；`_secure_temp_file` 异常时双关 FD 且调用 Unix 专有 `os.fchmod`（Windows 崩溃）；`_post_json` 在 base 重试循环内部嵌套阻塞 `time.sleep` 重试造成重试放大 | 统一迁至 `httpx.AsyncClient`（支持代理/SSL/连接池），移除临时文件 curl 补丁与嵌套重试 |
| **E-FIX-04** | `providers/openai_compat_provider.py:589-590, 649-650` | **（P2）** 为兼容 StepFun 将空 `content` 替换为 `reasoning`，但未限定厂商，导致**所有** `OpenAICompatProvider` 工具调用回合把内部思维链泄露给用户 | 仅针对明确需要的模型/网关开启，或由独立字段承载而非污染 `content` |
| **E-FIX-05** | `cli/commands.py:609-619, 1261-1386` | **（P2）** `_is_llm_error` 用 `"Internal Server Error"` / `"Error:"` 子串判断失败，误伤讨论错误的正常回答；网关占坑逻辑含拼写错误环境变量 `MIRA_SKIP_GATEWAY_FAILSAVE`、硬编码中文提示、仅支持 IPv4、`atexit` 无锁修改 `gateways.json` | 传递结构化错误标志；合并 `port_guard`/`engine_lease`/占坑为单一原语 |
| **E-FIX-06** | `agent/routing.py:296-341` & `providers/base.py:470-518` | **（P1）** 用 `"429"`/`"500"` 等裸数字子串判定是否重试，导致正文里出现数字的 4xx 错误被误重试；LiteLLM/Azure 未填 `error_status_code`，导致配额耗尽的不可重试 429 被误判为瞬时错误无限重试 | 所有 provider 统一填充 `error_status_code` / `error_code`；4xx 默认不重试，禁止裸数字子串匹配 |
| **E-FIX-07** | `agent/tools/shell.py:141-176, 1006-1055` | **（P2）** `sandbox_denied` 只要非零退出输出包含 `"sandbox"` 或 `"permission denied"` 就误弹“沙箱外运行”；`_extract_absolute_paths` 漏掉单引号路径与 `--flag=/path` | 根据沙箱后端退出码/特定拒绝信号判断；改用 `shlex` 解析参数 |
| **E-FIX-08** | `agent/skills.py:563-574` & `task_plan/guardrails.py:71-81` | **（P2）** 通用 `SkillsLoader` 硬编码医学影像别名（`dicom2nifti`/`monai`）；通用 `guardrails` 硬编码特定实验指标键（`mean_r`/`best_transform`/`overall_r2`） | 将领域别名/指标下沉到 skill metadata 或 profile 配置 |
| **E-FIX-09** | `agent/research_loop.py:276-361, 656-670` & `base_loop.py:1631` | **（P2）** 依赖中英文子串启发式控制自动模式停止与结果写权限；魔法前缀 `"MIRA_SKILL_FALLBACK_REQUIRED:"` 在 4 处硬拷贝 | 收敛为结构化工具返回值/枚举事件与共享常量 |
| **E-FIX-10** | `cli/agent_service.py:725-739, 854-862` | **（P2）** `WindowsBackgroundProcessManager.start` 用 `time.sleep(0.3)` + 全量读日志兜底；`_stage_wrapper` 用 3× `time.sleep(0.5)` 规避文件锁 | 改为等待健康探针/句柄释放与尾部读取 |
| **E-FIX-11** | `channels/feishu.py:340-357` & `channels/telegram.py:482-496` | **（P2）** 飞书直接 monkey-patch 全局 `lark_oapi.ws.client.loop`；Telegram 对已完成消息发最多 8 次假 `send_message_draft` + `sleep` 并静默吞异常 | 隔离飞书 WS 客户端生命周期；移除或真实化 Telegram 流式草稿 |
| **E-FIX-12** | `mira_server/spawner/launcher.py:277-310` | **（P2）** `read_engine_python` 用 `value[1:-1]` 切片解析 Python 字面量（遇转义即坏）；`granted_launcher_rules` 朴素按逗号切 `sudo -l` 输出（遇换行或标签即坏） | 改用 `ast.literal_eval` 与健壮 sudoers 解析 |

---

### 3.3 冗余代码、重复实现与死代码

1. **三套 Agent 循环严重重复且已出现功能漂移（P1）**
   - `BaseAgentLoop._run_agent_loop`（`base_loop.py:1048-1387`）未复用 `AgentRunner.run`（`runner.py:92-325`），导致主对话缺失 `_microcompact`、`_snip_history`、并发工具调度、长度恢复与 checkpoint；且 `_run_agent_loop` 内部把 50 行流式闭包按 `use_routed_runtime` 完整复制了两份（`1089-1137` vs `1151-1199`）。
   - `ResearchAgentLoop._process_message`（`research_loop.py:1223-1836`）整体复制了 `BaseAgentLoop._process_message`（~300 行）并已产生漂移：丢了 `chat_dir`/`working_dir` 透传、丢了 `_audit_context`、**回归打印了未脱敏的用户/助手内容预览**（`1265, 1814` vs `base_loop.py:1861, 2098`）、漏掉 `completion_guard`/`turn_stop_guard` 参数；文件内还把 18 行 UI restore 块复制了 **4 遍**（`1562, 1636, 1720, 1776`）。
   - `RoutedProviderManager.chat` 与 `chat_stream_with_retry`（`routing.py:72-256`）复制了 85% 回退循环，且流式路径漏调 `effective_reasoning_effort()`。
2. **Provider 家族高度重复 + 生产死代码（P1/P2）**
   - `AnthropicProvider`（538 行）与 `CustomProvider`（82 行）在 `providers/factory.py` 中从未被实例化（生产死代码）。
   - `factory.py` 仅将 `custom`/`deepseek`/`github_copilot` 路由给 `OpenAICompatProvider`，导致 `OpenAICompatProvider` 内约 250 行 Responses API、OpenRouter header、prompt cache、dashscope/volcengine/byteplus thinking 分支全部不可达，而实际被调用的 `LiteLLMProvider` 反而缺少这些能力。
   - 消息清洗与 tool-call ID 归一化复制 3 遍、Responses API 转换/SSE 解析复制 2 遍（`openai_codex_provider.py` vs `openai_responses/`，两边各有修复却未同步）、prompt cache 标记复制 3 遍、温度/参数覆写复制 4 遍（5 个 Provider 忽略了用户 `model_params`）。
   - `AzureOpenAIProvider._handle_error`（`azure_openai_provider.py:133-151`）、`OpenAICompatProvider._get_nested_int`、`LLMProvider._enforce_role_alternation` 均为死代码。
3. **`mira_server/app.py` 复制 `channels/ui.py` Provider 接口并漂移损坏（P1）**
   - `mira_server/app.py:510-561, 1124-1136` 复制了模型拉取与连通性测试逻辑，却未同步 `ui.py:3573-3665` 的 `custom_<id>` 解析逻辑，导致团队自定义 Provider 全部报 `400 unknown provider`。
4. **配置更新双轨实现 & 常量多处重复（P2）**
   - `config/ui_runtime.py` 同时维护 `apply_ui_runtime_update`（260 行）与 `apply_ui_runtime_update_to_raw_data`（150 行），已出现校验漂移（如 `max_tool_iterations` 漏检 `bool`、模型更新绕过 `_normalize_candidates_input`）。
   - `_BUNDLE_SETUP_MODEL` 重复 3 次；非 provider 字段排除集重复 3 次；`camelCase <-> snake_case` 转换重复 5 次；默认 API Base 映射分散在 `commands.py`、`team.py`、`model_fetch.py`、`registry.py` 4 处；内置渠道名列表重复 2 次且 `channels/manager.py:86` 漏掉了 `wecom` 和 `weixin`。
5. **遗留副本与确认无调用者的死代码（P2/P3）**
   - 整文件废弃工具：`mira_engine/agent/shell.py`（166 行）与 `mira_engine/agent/filesystem.py`（255 行），无任何引用，且缺失全部安全防护。
   - 不可达代码块：`base_loop.py:568-589`（`return` 后 22 行死代码）、`task_plan/guardrails.py:730-800, 1029-1038`（调用条件 `< 2` 与函数内 `>= 2` 互斥，70 行永不执行）。
   - 零生产调用函数：`ui.py:822-852, 1074-1095, 1261`；`commands.py:679-697, 1093-1099, 1106-1114`（`_migrate_cron_store` 有单测却从未在启动时调用！）、`3098-3155`（`_get_bridge_dir` 58 行）；`base_loop.py:2189-2232`（`_restore_runtime_checkpoint`）；`subagent.py:248-259`（分配并缓存从未使用的 `provider_runtime`）；`skills.py:150-160`；`runner.py:454-462`（检查不存在的 `ToolRegistry.prepare_call`）；`routing.py:24-33, 60-70`（已删除的 `ModelRouter` 残留字段）。
   - 多处中等粒度重复：`context.py` vs `session/manager.py` 的 tool-pair 清洗（前者还漏处理孤立 `tool` 消息）；`registry.py` 与 `runner.py` 重复拼接同一条 `_HINT` 两次；`skills.py` vs `skill_plugins.py` 的 frontmatter 解析；`mcp.py` 三个 Wrapper 重复错误处理；`shell.py` vs `bg.py` 重复进程树终止/启动；`modules/tools.py` 重复 5 遍 `ContextVar` 模板；`workflows/legacy.py` vs `experiments.py` 重复正则和显示字段；`ui.py` 两个上传处理器重复 multipart 循环；`commands.py` 3 处重复 18 参数 `AgentLoop(...)` 构造。

---

### 3.4 可靠性、并发缺陷与架构问题

1. **流式回合绕过 `_processing_lock`（P0，`agent/base_loop.py:1627-1757`）**
   - `_wants_stream=True` 直接调用 `_process_message` 后 `return`，导致：`reconfigure_runtime()` 误判空闲并在对话中途 `_swap_runtime()` 销毁正在使用的 MCP 连接与工具表；多并发流式回合竞争 `self._last_usage`、`ResearchAgentLoop._last_task_plan_guard_*` 与 `SetPlanTool._project_dir`（可能把计划写进错误项目）。
2. **`_swap_runtime` 残留陈旧引用（P1，`agent/base_loop.py:462-485`）**
   - 重建 `self.tools` 后未更新 `self.subagents.shared_tools`，也未清理 `_project_contexts` / `_project_consolidators`，导致配置热更新后子代理与项目压缩器继续指向旧 provider/旧 MCP 工具。
3. **两套记忆压缩系统持不同锁竞态 + `MemoryStore`/`Dream` 数据损坏（P1，`agent/memory.py:397-404, 670-791, 990-1042, 1146-1164`）**
   - `MemoryStore.consolidate` 与 `Consolidator.maybe_consolidate_by_tokens` 持两把不同的锁并发改写 `session.last_consolidated`；`compact_history()` 无锁非原子截断覆写 `history.jsonl`；`Dream._run()` 在 Phase 2 抛异常时仍无条件推进游标并压缩，永久丢失最多 20 条历史。
4. **`SessionManager` 单行损坏清零整段会话（P1，`session/manager.py:259-288, 421-503, 571-603`）**
   - `_load()` 将整个 JSONL 解析包在单一 `try/except` 中，一行截断即丢弃全部历史，后续 `save()` 继续追加导致每次重启持续归零；`save()` 逐条开闭文件无锁写入；`retain_recent_legal_suffix()` 截断列表却未同步 `_persisted_messages`；`list_sessions()` 同步全量解析所有会话文件。
5. **Subagent 丢弃有效答案 & Vision/Workspace 缺失（P1，`agent/subagent.py:274, 467-503`）**
   - 只要执行过程中**任意**早先工具返回过一次错误，即使子代理自我纠错并成功完成任务，`if any(e.get("status") == "error" ...)` 也会强行覆写并丢弃最终答案、标为 `error`。另 `_build_tools` 检查主 provider 而非角色 provider 的 vision 能力，且 `AgentRunSpec` 漏传 `workspace` 与 `context_window_tokens`。
6. **全局状态污染与 Provider 边界缺陷（P1）**
   - `litellm_provider.py:68-98` & `openai_compat_provider.py:210-222` 改写进程全局 `litellm.api_base` 与 `os.environ["OPENAI_API_KEY"]`，多角色 `team` 模式下相互串味。
   - `BundleSetupRequiredProvider.__init__`（`providers/factory.py:18-37`）未调 `super().__init__()`，走 `chat_with_retry` 时直接 `AttributeError: no attribute 'generation'`。
   - `NvidiaProvider._http` 与 `GitHubCopilotProvider._openai_http_client` 的 `httpx.AsyncClient` 从未 `aclose()`；`GitHubCopilotProvider` 在事件循环同步读写 token 文件且无锁修改 `self._client`。
7. **功能性 Bug 汇总（P1/P2）**
   - **Cron 通知评估永久失效（P1）**：`cli/commands.py:1532-1542` 传错关键字参数 `provider_arg=provider`（实际签名为 `provider`），`TypeError` 被 `except Exception: pass` 静默吞掉，且返回值根本未判断。
   - **安全策略漏初始化（P1）**：`cli/commands.py` 的 `serve`、`agent`、`research` 未调用 `outbound`/`egress`/`vault.configure(...)`（仅 `gateway` 调用）；`serve` 也未注册 `close_mcp()` 清理钩子。
   - **CLI `SIGTERM`/`SIGHUP` 无法退出（P1）**：`cli/commands.py:2067-2131` 在后台 Task 内抛 `_CliSessionExit`，主交互循环永远捕获不到。
   - **Weixin 语音消息静默丢弃（P1）**：`channels/weixin.py:675, 737` 调用不存在的 `self.transcribe_audio`，异常被 `_poll_once:581` 吞掉。
   - **Discord / Mochat 渠道默认配置崩溃（P1）**：`config/schema.py:164, 179` 为空 `pass` 子类且 `ChannelManager._to_ns` 仅浅层转换，启用即报 `AttributeError`。
   - **Matrix 工作区限制失效（P1）**：`channels/manager.py:111-121` 未将 `restrict_to_workspace`/`workspace` 传给 `MatrixChannel`。
   - **Telegram 缺失 `Any` 导入（P2）**：`channels/telegram.py:814` 触发 Ruff `F821`。
   - **`strictHeuristics=False` 关闭了 Provider 错误熔断（P1）**：`agent/research_loop.py:1050` 把 `_looks_like_provider_error` 放进 `if strict_heuristics:`，报错时自动模式狂刷 100 轮。
   - **`BgTool` / Egress 令牌泄漏与竞态（P1）**：`shell.py:530` 后台任务创建的 egress proxy token 永不关闭；`bg.py:593, 607` 在 reaper 未写入 `exited_at` 时 `None - float` 报 `TypeError`。
   - **`UiChannel` 多个协议/状态 Bug（P1/P2）**：skill-plugins 路由在 `try` 外调用 `_skill_plugin_manager` 导致 500；`_handle_upload_project_files:4696` 拒收文件未 `release()` multipart 流；`_ws_handler` 同一连接切 `session_id` 泄漏旧绑定；异常终止不清理 `_stream_buffers`/`_active_turns`（永久卡死 `AutoDecider`）。
   - **大小写敏感路径校验风险（P1）**：`sandbox._inside`（被 `outbound.py` 复用）在 macOS/Windows 未做 `normcase`/`casefold`（而 `vault.inside` 做了）。
   - **`HubSearchTool` 绕过隐私出站门禁（P1）**：`agent/tools/hub.py:82-126` 未覆写 `outbound_request()`。
   - **`WorkflowHttpApi._subscribe` 事件丢失窗口（P1）**：`workflows/http.py:381-408` 先拍快照再注册订阅者，中间提交的事件永久丢失。
   - **`SystemdUserServiceManager` 多项缺口（P1）**：`cli/agent_service.py:539-639, 1717-1774` 无 `systemctl` 超时、丢弃 `--home`/`--config`、不等待启动完成，导致 Linux `upgrade` 误判失败并回滚；同文件 `doctor()` 查错包名 `"mira"` 而非 `"mira-engine"` 且 `*_dir_writable` 仅查 `.exists()`；日志轮转与活网关 FD 竞争。
   - **`mira_server/engines.py` 锁序竞态与孤儿进程（P1）**：`request_start`/`mark_unreachable` 无锁读写状态；`stop()` 结束前一直维持 `RUNNING`；`stop_or_forget()` 在 `identity is None` 时跳过终止进程。
   - **`mira_server/usage.py:120-125`**：超长 SSE 行清空 buffer 后未进入“跳过至下一 `\n`”状态，导致后续数据帧错位。
   - **`observability.py:33`**：`ContextVar("mira_diagnostics", default={})` 使用可变 dict 默认值（Ruff `B039`）。
   - **`onboard.py` / `commands.py:onboard` 多处 UX Bug（P2）**：查看摘要后立刻 `console.clear()` 擦屏；用户确认保留模型名后仍被 `_coerce_model_for_provider` 强行覆写；忽略本地模型 `is_local` 与 `typing.Optional`。
   - **`VaultTool` 并发元数据错误（P2）**：`agent/tools/vault.py:70-71` 对写盘操作 `action="copy"` 也返回 `read_only=True`，允许并发竞态覆盖文件名。

---

## 4. Mira UI（`src/` & `electron/`）详细评估

### 4.1 效率低下、渲染性能与主线程阻塞

#### [U-PERF-01] `LanMeshSection` 输入框每敲击一字触发 3 个 API 请求并重置输入（P0）
- **位置**：`src/components/settings/LanMeshSection.tsx:39-65, 380-384`
- **问题**：`load = useCallback(..., [joinHubUrl])` + `useEffect(() => { void load() }, [load])` 导致每次输入 Hub URL 都会连发 `fetchMeshStatus`、`fetchMeshPeers(true)`、`fetchMeshPairedNodes`；清空输入框时第 49-51 行立即把旧 `status.hub_url` 填回去，用户无法正常清空改写。
- **优化建议**：用 `useRef` 或函数式 `setJoinHubUrl((prev) => prev || nextStatus.hub_url)`，从 `load` 依赖中移除 `joinHubUrl`。

#### [U-PERF-02] `MeshPeersChip` 在引擎不支持时仍每 10 秒永久轮询（P1）
- **位置**：`src/components/layout/MeshPeersChip.tsx:32-60, 84`
- **问题**：引擎返回 `null`（不支持）后仅 `return null` 隐藏芯片，但未停止 `setInterval(..., 10_000)`，整个会话期间每 10s 无意义请求 `/api/mesh/status`。

#### [U-PERF-03] PPTX 预览：无界 Base64 图像内存泄漏 + 三重 ZIP 重打包（P1）
- **位置**：`src/components/artifacts/fixSlideTextContrast.ts:40-63, 127-142, 254-283`、`src/components/artifacts/PptxBody.tsx:28-35`
- **问题**：
  - `imageLuminanceCache` 是模块级无上限 `Map`，以整段 base64 `data:` URI 作 key，预览过的每张幻灯片图片永久驻留堆内存。
  - `PptxBody` 串联 `patchPptxTemplateShapes` → `patchPptxTextAlignment` → `patchPptxTextRuns`，每个步骤各自 `JSZip.loadAsync` + `zip.generateAsync`（对含媒体资源的 PPTX 解压再重压 **3 遍**）。
  - `fixSlideTextContrast` 每个近白 `<span>` 重复计算背景亮度、每次属性解析 `new RegExp`、且图片加载后未清理 400ms timer。
- **优化建议**：合并为单次 `JSZip.loadAsync` / `generateAsync` 管线；给亮度缓存加 LRU 上限并用短哈希/尺寸作 key。

#### [U-PERF-04] 常驻挂载弹窗与高频视图滥用裸 `use*Store()`（P1）
- **位置**：
  - 常驻挂载在 `AppLayout.tsx:281-287` 的弹窗：`SkillsPluginsModal.tsx:12, 27`（`useUiStore()`、`useSkillPluginsStore()`）、`SettingsModal.tsx:154`（`useSettingsStore()`）、`RemoteInstallDialog.tsx:41`（`useRemoteInstallStore()`）——即便弹窗关闭，每次 toast、分割线拖拽像素、引擎状态变动都会整组件重渲染（`AppLayout.tsx:134` 的注释本身就警告过这一点）。
  - `KnowledgePage.tsx:50, 203, 282, 318`（4 处裸调用，每 2s 轮询触发全树重渲染）、`McpPage.tsx:112`、`ProjectQueue.tsx:52`、`CreateProjectDialog.tsx:25`。
- **优化建议**：全部替换为细粒度 selector（或 `useShallow`），并对关闭状态的 Modal 延后挂载重内容。

#### [U-PERF-05] `workflow_event` 无节流并发重拉 + 三重叠加 Plan 刷新 + 重连 `2*N` 请求风暴（P1/P2）
- **位置**：`src/stores/workflowStore.ts:67-100, 248-257`、`src/hooks/useWorkflowWebSocket.ts:16-20`、`src/stores/agentStore.ts:151-208, 389, 541-562`、`src/stores/projectStore.ts:139-174, 737-743, 779-842`
- **问题**：
  - `workflowStore.handleSocketMessage` 丢弃事件载荷直接调 `loadProject` 且无并发去重/合并；mutation 自身又调 `loadProject`，短时间连发多个重复快照请求。
  - Plan 刷新同时存在 **3 套机制**：WS `projectSequence` 监听 + `agentStore` 3 秒 `setInterval` + `800ms`/`2200ms` 延迟 `setTimeout`。
  - 每次 WS 重连执行 `loadProjects({ refreshAll: true })` 并发轰炸 `2 * N` 个 HTTP 请求，并对刚 `resp.json()` 的对象做 `JSON.stringify` + 每实验 5 次 `structuredClone` + `N` 次独立 `set()`。
  - 每次 `turn_finished`（哪怕 Quick Chat）都会全量拉取 `GET /projects/__global__/skill-plugins`。

#### [U-PERF-06] 拖拽面板每帧同步写 `localStorage` + `settingsStore` 重型持久化（P1/P2）
- **位置**：`src/stores/uiStore.ts:66-72, 203-219`（`AppLayout.tsx:104-116`）、`src/stores/settingsStore.ts:461-505, 851-900`、`src/hooks/useWebSocket.ts:288-293`
- **问题**：
  - 拖拽侧栏/右侧面板宽度时 60–120Hz 每帧同步 `localStorage.setItem`。
  - `settingsStore.persist()` 每次微小切换都同步序列化含完整模型列表的所有 `engineProfiles`；`bootstrapPoll`（500ms）无防重入且 `setLocalEngineBootstrap` 缺少相等性判断，每秒两次重写 `engineProfiles`。

#### [U-PERF-07] Electron 主线程同步阻塞：`diagnostics.ts` 每错 `fsyncSync` & `remoteSsh.ts` 泄漏 5 分钟轮询（P1）
- **位置**：`electron/diagnostics.ts:26-41, 56-62, 72-90, 92-149, 170-203`、`electron/remoteSsh.ts:554-568, 580-587, 953, 1034`、`electron/engine/manager.ts:375-383`
- **问题**：
  - `DesktopDiagnostics.append()` 每行日志执行 4 次同步系统调用（含每次 `chmodSync`），每条 `ERROR`/`CRITICAL` 再执行 `openSync + fsyncSync + closeSync`（渲染层上限 60 次/秒即可卡死 Electron 主进程）；`exportBundle()` 虽为 `async` 却全量同步读写最大 4MB ZIP 与 500 个 crash dump；`prune()` 在 `.sort()` 里调 `statSync`。
  - `remoteSsh.ts` 的 `waitForFile` / `waitForPort` 不支持 `AbortSignal`，与 `exited` 做 `Promise.race` 后，只要 SSH 提前退出，失败分支继续空跑长达 **5 分钟**（每 100ms 一次主线程 `existsSync` 或每 200ms 一次回环 TCP 连接）。
  - `manager.ts:readLogTail()` 把整个 `agent-service.log` 全量读入主进程内存再 split（未像 `diagnostics.ts` 做尾部 seek）。

#### [U-PERF-08] 组件渲染浪费与未虚拟化长列表（P2）
- `TopBar.tsx:11-16`：`useTimer` 每秒重渲染整个 `TopBar`。
- `ExperimentDetail.tsx:163-192, 378`：每次渲染无 `useMemo` 做两次完整 `JSON.stringify`，并用 `JSON.stringify(ref)` 当 React `key`。
- `ProjectQueue.tsx:72-74, 148-174, 423, 460`：未缓存双 tab 分组排序，文件夹计数为 O(F × N)，每次发消息（`touchChat`）都分配新 `Set`。
- `DeliverablePreview.tsx:244, 308, 393-463`：内联 `remarkPlugins={[remarkGfm]}` 破坏 memo；依赖 `run.outputs` 数组引用反复重拉；`HEAD` 探测 effect 把自身修改的 `availablePaths` 放进依赖触发连环探测。
- `WorkflowWorkspace.tsx:285, 983`：仅为了折叠中的 `WorkflowDebugPanel` 让整页订阅 `activityByRun`。
- `AgentPanel.tsx`（全量聊天记录，每 token 重跑 O(N) `renderItems` 分组 + `logs.slice()`）、`ResourceExplorer.tsx`（`filterTree` 还原地 `delete` 修改树对象）、`ChatFolderExplorer.tsx`、`ResearchView.tsx` 均未虚拟化；`agentStore.logsByProject`、`projectStore._lastApplied`、`workflowStore.activityByRun`、`skillHistoryStore.events`、`knowledgeStore`/`privacyStore` localStorage 键均存在无界增长或删除不清理。

---

### 4.2 临时 Hotfix、脆弱补丁与兼容包袱

| 编号 | 位置 | 症状与隐患 | 优化方向 |
|---|---|---|---|
| **U-FIX-01** | `src/components/artifacts/patchPptxTemplateShapes.ts:9-50`、`pptxXml.ts:72-75`、`fixSlideTextContrast.ts` | 正则改写 PPTX XML（`.rels` 假定 `Type` 必在 `Target` 前）；直接抓取 `pptx-preview` 内部私有 CSS 类名与内联样式 | 用 DOM XML 序列化替代正则，统一 PPTX 渲染管线 |
| **U-FIX-02** | `src/components/workflow/WorkflowWorkspace.tsx:188-269, 982-1135` & `WorkflowDebugPanel.tsx` | 约 265 行临时遗留调试 UI（注释明写 `"Temporary legacy inspector ... remove with the debug UI"`）仍打包在线上代码 | 确认无需调试后整体移除 |
| **U-FIX-03** | `src/stores/agentStore.ts:74-77, 290-305, 439-449, 541-562` | 用英文前缀 `'auto-run stop reason:'` 判定结束；`serverSoftKeys` 仅按正文去重会误吞用户重复发的相同消息（如两次 `"continue"`）；`stream_reset` 仅看最后一条日志，遇穿插 `tool_call` 会残留半截 `_streaming` 气泡；硬编码 `800ms`/`2200ms` 延迟重拉 Plan | 由后端发结构化状态事件与唯一消息 ID，取代字符串/定时猜测 |
| **U-FIX-04** | `src/stores/settingsStore.ts:171-200, 430-438` & `feedbackStore.ts:18` / `clientId.ts:3` / `feedback/queue.ts:3` | `isStaleLocalhost` 不分端口剥离所有 `localhost`/`127.0.0.1` URL，与 SSH 隧道端口（`18791`）冲突；`migrateLegacyStorageKey()` 每次启动作模块副作用运行，而另外 3 个 key 仍永久叫 `medpilot-*` | 精确匹配旧失效端口；一次性统一完成 `medpilot-*` 迁移 |
| **U-FIX-05** | `src/lib/exportRequests.ts:19-100` | 硬编码推荐给 Agent 的 4 个 `SKILL.md` 路径与当前 `mira_engine/skills/` 真实目录不匹配（漏 `builtin_skills/` 前缀，且 `bento-slides` 已改名为 `mira-slides`） | 修正路径或由后端接口下发有效 skill 路径 |
| **U-FIX-06** | `electron/engine/manager.ts:80-82, 316-365, 395-519, 899-920` | Windows `probePortHolder()` 用英文 `LISTENING` 匹配 `netstat`（中文 Windows 为 `侦听`，直接失效）且 `includes(':' + port)` 误匹配端口前缀；`ensureBundleRuntimeConfig` 硬塞 `corsOrigins=['*']` 并保留 v0.4 `channels.web` 迁移；`diagnoseBootstrapFailure` 硬刮 7 条英文日志子串；`runInstallServiceWithRetry` 仅在一处做 3s sleep 补丁 | 改用 PowerShell `Get-NetTCPConnection` 或语言无关解析；后端返回结构化退出码/诊断码；收敛 CORS |
| **U-FIX-07** | `electron/remoteSsh.ts:38-43, 68-71, 357, 492-493` | 硬编码预发布依赖 `mira-engine>=0.4.0rc1`；手填路径禁空格与自动记忆允许空格不对称；`parseInstallOutput` 正则与 `installed !== '(unknown'` 哨兵逻辑自相矛盾 | 从 `compatibility.json` 或版本配置推导安装约束，统一路径校验 |
| **U-FIX-08** | `src/services/feedback/index.ts:137-148` | 邀请链接降级返回写死的 `PLACEHOLDER` 假飞书链接并直接渲染在弹窗中 | 未配置时隐藏入口而非展示假链接 |
| **U-FIX-09** | `SettingsModal.tsx:257, 1312`、`TeamServerLoginDialog.tsx:28, 59`、`AgentPanel.tsx:279`、`StatusBar.tsx:146-150` | 多处 `setTimeout(..., 0)` / 未清理 `requestAnimationFrame` DOM 时序补丁；`StatusBar` 用 500ms 固定轮询替代按最早过期时间单次 `setTimeout` | 使用标准 React 生命周期/ref 回调与单次精准定时器 |

---

### 4.3 冗余代码、重复实现与死代码

1. **两套并行文件预览栈 + 捆绑两个不同的 PPTX 渲染库（P1）**
   - `src/components/stages/DeliverablePreview.tsx`（45-372）与 `src/components/artifacts/ArtifactPreview.tsx` + `PptxBody.tsx` + `DocxBody.tsx` 各自实现文件类型识别与 DOCX/PPTX/PDF/Markdown 预览，且前者用 `pptxviewjs`、后者用 `pptx-preview`，增大包体积并造成同一文件在不同页面展示不一致。
2. **模块启动弹窗与发送逻辑复制且漂移（P1）**
   - `WorkflowWorkspace.tsx` 与 `ModuleStageControls.tsx` 复制了模块元数据、交付格式、实验参数与 `createRun` + `wsClient.send`，后者漏传停止条件（`goals`/`maxExperiments`/`maxTokens`）且显示输出数与实际提交产物不一致。
   - `AgentPanel.tsx` 的 `handleResend`（750-789）复制 `handleSend`（676-748），但漏了 `turn_id`（无法取消回合）、`selected_kb_ids`、`workflow_selection` 与 `enqueue` 步骤。
3. **HTTP 客户端、WS 客户端与工具函数大面积重复（P2）**
   - `services/api.ts`（1,070 行）内部竟混用 6 种互不一致的错误处理风格；`services/mcp.ts` 与 `services/knowledge.ts` 几乎逐字复制同一套 `request/json/base`；`mesh.ts`/`runtimeConfig.ts`/`teamUsage.ts`/`journals.ts` 再各写一套。
   - Electron 侧 3 套重复子进程封装（`manager.ts` ×2、`remoteSsh.ts` ×1）与 3 套不同 HTTP 栈（`https.request`、`global.fetch`、`net.fetch`）。
   - 小工具多处复制：`isRecord`（前端 4 处 + Electron 5 处）、`safeLocalStorage`（3 处）、`isLoopbackHost`（2 处实现不一致）、semver 比较（`services/engine.ts` 忽略 prerelease vs `lib/version.ts`）、Blob 下载（2 处）、`${sessionId}:run:${runId}` 拼接/拆解（分散在 7 个文件）、本地端口 `18790`（硬编码 6 处）、`preload.ts` 6 组重复 `ipcRenderer.on` 包装、`main.ts` 2 处内联 `isMainFrameSender` 与重复 `path` 导入。
4. **UI 基础组件与模式复制（P2）**
   - `inputClass` 在 **10 个文件**重复定义；自定义 `Switch`/`ToggleRow` 写了 **4 套**；StatusBar 弹出层壳（outside-click + Escape）复制 **4 套**；`QueueItem.tsx` 与 `ChatItem.tsx` 复制右键菜单/重命名/移动逻辑；`ResourceExplorer` 与 `ChatFolderExplorer` 复制文件树；`ProvidersPage` 与 `TeamUsagePage` 复制悬浮 Toast；`WorkflowWorkspace` 与 `ResearchView` 复制文献来源常量。
5. **i18n 体系割裂 + 82 个死 Key（P2）**
   - 21 个组件共约 **270 处**用 `lang === 'zh' ? ... : ...` 绕过 `t()`（`WorkflowWorkspace` 60 处、`LanMeshSection` 32 处、`ModuleStageControls` 24 处等），另有 `SettingsModal`/`StatusBar`/`CsvTable` 等多处硬编码纯英文。
   - `src/i18n/index.ts` 中 82 / 1,017 个 key（8.1%）无生产引用（主要为旧版设置、已删除温度控件、废弃反馈 webhook 配置）。
6. **类型冗余与死代码（P3）**
   - `src/types/index.ts` 把 14 个实验字段在 4 个接口里复制了 4 遍；`WsMessage`/`WsResponse` 为扁平大对象而非可辨识联合类型；`FeedbackPayload` 在 `api.ts` 和 `feedback/types.ts` 重复定义；`projectStore.ts:130-343` 存在 214 行 `eslint-disable no-explicit-any` 块且 `parseResearch` 丢弃了 `Reference.source` 和 `doi`。
   - 死文件/死组件/死 IPC：`src/stores/mockData.ts`、`DeleteConfirmDialog.tsx`、`JobMonitor.tsx`、`uiStore.resourcePanelWidth`、`settingsStore.setApiUrl/setWsUrl`、`feedbackStore` 全套废弃的 `channelOverrides`/`setOverride` 管道、`electron/main.ts:278-288` `dialog:select-data-path`、`electron/teamServer.ts:169` `serverErrorCode`、`manager.ts:815, 922` 无用参数与不可能为 `null` 的返回分支。

---

### 4.4 可靠性、安全、并发与架构问题

1. **Electron 安全缺陷（P0/P1）**
   - **P0**：`electron/main.ts:92-95` `setWindowOpenHandler` 无协议校验直接 `shell.openExternal`；`electron/updateCheck.ts:206-218` 仅校验域名不校验 `https:` 协议（允许 `file://github.com/...`）。
   - **P0**：`electron/main.ts:270-272` `engine:upgrade` 未校验 `packageName`（可注入 pip 参数/URL）且 `manager.ts:537` 在 Windows 兜底 `shell: true` 导致 `cmd.exe` 命令注入；`sshAskpass.ts:92-95` Windows `.cmd` 使用 `%*` 暴露给远端 SSH prompt 注入。
   - **P1**：IPC `isMainFrameSender` 校验不一致——所有本地引擎写操作（`engine:start/stop/restart/bootstrap/install/repair/upgrade`）、文件选择弹窗、`update:*` 均缺失主帧来源校验。
2. **Fetch `Response` 流二次读取崩溃（P1）**
   - `src/services/api.ts:675-683, 734-739, 783-788`、`src/services/runtimeConfig.ts:141-150` 先 `await resp.json()`，`catch` 里再 `await resp.text()`。真实浏览器遇到非 JSON 502/500 响应体时，流已被消费，`resp.text()` 必抛 `TypeError: body stream already read`（单测因 mock 未模拟 `bodyUsed` 而漏检）。
3. **双 WebSocket 客户端竞态 & Token 刷新缺失（P1）**
   - `src/services/websocket.ts` 与 `workflowWebsocket.ts` 关闭旧连接时不解绑 `onclose`/`onerror` 也不比对 `socket === this.socket`，切项目/切端点时旧 socket 异步回调会清空或关闭新活连接并触发多余重连；`workflowWebsocket` 重连不刷新托管引擎 token。
4. **前端核心 Store 状态与生命周期 Bug（P1/P2）**
   - `agentStore.ts:342, 393-413, 605-652`：`stop_ack` 用原始 `sessionId` 而非 `logSessionId`，停止 workflow run 后 `_streaming` 残留；断线/错误不停止 3s `setInterval` 轮询；`clearLogs` 泄漏所有 `${projectId}:run:*` 条目。
   - `useWebSocket.ts:40-79`：每次重连都无条件 `POST /organization/chats/import` 全量导入本地缓存 chat（可能复活已删除聊天），且无并发代际保护。
   - `settingsStore.ts:461-505`：`persist()` 缺少 `try/catch`（配额满时直接抛未捕获异常），且把远端网关 Bearer Token 明文存入 `localStorage`。
   - `projectStore.ts:532-548`：`duplicateTask` 仅改内存不调后端，下次重连整个复制项目凭空消失；`setAgentProfile`/`setMode`/`setContractVersion` 缺失 `.catch()` 和失败回滚。
   - `skillPluginsStore.ts:64-72`：调用吞错版 `fetchSkillPlugins()`，失败时静默清空列表且 `catch` 为死代码；`organizationStore` 失败回滚会覆盖并发成功的新操作。
   - `useUpdateCheck.ts:53-66`：`<StrictMode>` 双挂载导致首次自动更新检查被永久跳过；`feedback/index.ts:99-115` 在 `payload == null` 时仍返回 `queued: true`。
   - 多个组件存在异步竞态/未捕获 Rejection：`AgentPanel`（`enqueue` 无 `.catch()`、`fetchSessionHistory` 无 `try/catch`、`wasStreaming` 切项目误刷、`handleSkillFallback` 键错位）、`McpPage`（关弹窗不调用 `discardMcpBundle` 泄漏后端暂存包、轮询无取消保护）、`PlanView`（提交失败 `busy` 永不恢复）、`TeamUsagePage`（并发切换无序覆盖）、`KnowledgePage`（2s 轮询无防重入）。
   - 仅有根级单一 `ErrorBoundary`，任何预览组件或弹窗渲染异常都会炸毁整个应用界面。
5. **Electron 生命周期与并发缺陷（P1/P2）**
   - `manager.ts:535-692`：`runCommand` 超时只发 `SIGTERM` 不升级 `SIGKILL` 也不 resolve Promise，子进程卡死会**永久锁死 `bootstrapPromise`**；`runCommandElevated` 超时仅杀外层非提权 PowerShell，遗留孤儿提权进程与临时 `.ps1/.out/.err` 文件。
   - `manager.ts:711-1355`：启动自动 `bootstrap` 与用户 `repair`/`start`/`stop` 缺乏互斥锁；`repairLocalEngineService` 与 `reinstallBundledEngineService` 行为严重分裂；重装时白等 45s 超时再调 `start()`。
   - `appState.ts:71-139`：无写队列且直接 `writeFile` 非原子覆写，并发更新互相覆盖，损坏时静默丢弃全部偏好；旧 `update-state.json` 永不删除。
   - `teamServer.ts:302-393`：`adopt()` 落盘后不校验代际，可导致**已登出或 `dispose()` 后的会话死灰复燃**；`logout()` 在过期时先阻塞等 20s 刷新再删除。
   - `remoteSsh.ts:761-1115`：`void this.establish(...)` 未 `.catch()` 造成未处理拒绝并卡死状态机；`cancelInstall` 不调 `abort()` 留挂密码弹窗 120s；`scheduleReconnect` 覆盖定时器未先 clear；detached SSH 进程仅杀单 PID 不杀进程组；`getFreePort` 存在 TOCTOU 竞态。
   - `sshAskpass.ts:174-212`：`listen()` 与 `close()` 竞态泄漏监听套接字与 `/tmp/mira-ssh-*`；`main.ts:39, 132-137` 注册了重复 `will-quit` 且未等待 `sshAskpass.close()`。
   - `updateCheck.ts:47-86, 129-135`：手写 `https.request` 无限跟随重定向、不 `resume()` 泄漏连接、绕过系统代理与企业 CA、把开机瞬时离线负缓存 1 小时。
6. **架构耦合（P2）**
   - 前端 Store 存在直接 ESM 循环依赖（`projectStore` ↔ `workflowStore`）及多处用 `await import('@/stores/agentStore')` 绕行循环依赖的补丁；`outboundConfirmStore` 切工作区/断线不清理队列。
   - `window.fetch` 被 `diagnostics.ts` 和 `engineAuth.ts` 双重 monkey-patch，导致 503 重试与 401 刷新被误记为 HTTP 错误，且按非逆序卸载会永久泄漏。
   - 巨型单文件：`ProvidersPage.tsx` (1,548)、`SettingsModal.tsx` (1,377)、`WorkflowWorkspace.tsx` (1,137)、`api.ts` (1,070)、`AgentPanel.tsx` (1,022)、`electron/engine/manager.ts` (1,356)、`electron/remoteSsh.ts` (1,164)；`electron/appState.ts` 仅为一个 2 行函数依赖整个 1,164 行的 `remoteSsh.ts`。

---

## 5. 跨仓库（Engine ↔ UI）协同问题与契约漂移

1. **Skill 路径硬编码漂移**：`mira-ui/src/lib/exportRequests.ts:19-100` 引用的 4 个内建技能路径与 `mira/mira_engine/skills/` 现行结构不一致（缺 `builtin_skills/`、`bento-slides` 已更名为 `mira-slides`）。
2. **`config.json` 四头写入、锁与语义不一致**：
   - `mira_engine/config/loader.py:123`（带锁原子写 + 恢复 policy）
   - `mira_engine/config/ui_runtime.py:620-658`（无锁非原子写 + 漏恢复 `host_policy` + 误写 `channels.ui.enabled: false`）
   - `mira_engine/security/sandbox_settings.py:144`（原子写但无跨进程锁）
   - `mira-ui/electron/engine/manager.ts:316-365`（无锁直接 `writeFile` + 写入 `corsOrigins: ['*']` + 忽略 `MIRA_HOME`）
3. **诊断隐私白名单脱节**：`mira-ui/src/lib/diagnosticPrivacy.ts:11-22` 的路由白名单写了复数 `workflows`（实际接口为 `/workflow/v1/...`）且缺失 `mcp`/`knowledge`/`mesh`/`vault`/`sandbox`/`fs`/`send-log`/`private-memory`/`chats`/`turns`/`usage`/`journals` 等几乎全部新接口，导致诊断日志把路由全部脱敏为 `/:id/:id`；`electron/remoteSsh.ts` 上报的 `{ kind, retry, source, ok }` 也被白名单静默丢弃，且失败事件全被 `main.ts:58,72` 记为 `INFO`。
4. **Plan / Workflow 刷新双轨叠加**：新 Workflow WS 推送上线后，旧的 3 秒轮询、800ms/2200ms 延迟重试、后端 `GET /api/plan` 同步 git 恢复均未下线，叠加放大后端与浏览器负载。
5. **未提交 WIP 分支契约提示**：当前 `mira-ui` 工作区有未提交的新文件 `LanMeshSection.tsx` / `MeshPeersChip.tsx` / `services/mesh.ts` 调用 `/api/mesh/*`，而当前 `mira` 工作区 HEAD 尚未合入 `/api/mesh/*` 路由（位于独立 worktree），需在合入前先修复 `U-PERF-01`（输入框请求风暴）与 `U-PERF-02`（永久 10s 轮询）。

---

## 6. 分阶段优化路线图（Checklist）

### Phase 1：止血修复（P0 安全、崩溃与泄漏 — 建议 1–3 天）
- [ ] **E-P0-01**：修复 `ui.py` `_recover_snapshot_from_git_history` 同步 41 次 git 阻塞并加负缓存
- [ ] **E-P0-02**：为 `base_loop.py` 流式路径加会话/运行级锁，杜绝 `reconfigure_runtime` 与并发回合竞态
- [ ] **E-P0-03**：删除 `shell.py:665-677` 泄漏僵尸进程与管道 FD 的 `true`/`ver` 探针
- [ ] **E-P0-04**：给 `ReadFileTool.execute` 加上 `stat().st_size` 上限保护并移出事件循环
- [ ] **E-P0-05**：修补 `security/network.py`（`::/128`、`ipv4_mapped`、zone ID）与 `security/egress.py`（剥离用户 `ssrfWhitelist`、限制 `CONNECT` 端口与 HTTP keep-alive 复用）
- [ ] **E-P0-06**：移除 `openai_codex_provider.py` 的 `verify=False` TLS 降级
- [ ] **E-P0-07**：修复 `dingtalk.py` / `feishu.py` 附件保存路径穿越并改异步写盘
- [ ] **E-P0-08**：统一 `save_ui_runtime_update` 走带锁原子写，恢复 `host_policy`，剥离默认 `channels.ui`
- [ ] **E-P0-09**：`mcp_hub/bundle.py` 与 `ui.py` ZIP 解压改用流式实际字节计数上限
- [ ] **U-P0-01**：修复 `LanMeshSection.tsx` 输入框每击键触发 3 请求及清空弹回 Bug
- [ ] **U-P0-02**：`electron/main.ts` 与 `updateCheck.ts` 的 `shell.openExternal` 强制 `https:`/`http:` 协议白名单，并补全全部 IPC 的 `isMainFrameSender` 校验
- [ ] **U-P0-03**：严格校验 `engine:upgrade` 参数并移除 Windows `shell: true`；加固 `askpass.cmd` 参数传递

### Phase 2：高优可靠性与并发加固（P1 — 建议 1 周）
- [ ] **Engine**：修复 `commands.py` cron `provider_arg` 笔误、CLI `SIGTERM` 退出、`serve/agent/research` 安全配置初始化；修复 `weixin.py` 语音方法、`discord`/`mochat` schema、`matrix` 工作区限制、`telegram.py` `F821`、`observability.py` `B039`
- [ ] **Engine**：修复 `subagent.py` 丢弃已恢复答案、`research_loop.py` `strictHeuristics=False` 跳过 provider 报错、`memory.py` 双压缩竞态与 `Dream` 游标丢失、`session/manager.py` 单行损坏清零、`bg.py`/egress token 泄漏、`_swap_runtime` 陈旧引用、`BundleSetupRequiredProvider` 缺 `super().__init__()`、全局 `litellm.api_base`/`os.environ` 污染
- [ ] **Engine / Server**：修复 `mira_server` SQLite WAL + N+1 + 连接关闭、`engines.py` 锁序与孤儿进程、`mira_server/app.py` 复用 `ui.py` 自定义 provider 逻辑、`SystemdUserServiceManager` 超时/环境变量/健康等待
- [ ] **UI**：修复 4 处 Fetch `resp.json()` → `resp.text()` 双读崩溃；修复 `websocket.ts` / `workflowWebsocket.ts` 旧 socket 竞态与 token 刷新；修复 `agentStore` `stop_ack` 键错位/轮询泄漏、`settingsStore.persist` 异常保护、`projectStore.duplicateTask` 假创建、`useUpdateCheck` StrictMode 跳过、组件级 ErrorBoundary、`exportRequests.ts` 路径
- [ ] **Electron**：修复 `manager.ts` 子进程超时 `SIGKILL` 与生命周期互斥锁；修复 `remoteSsh.ts` 5 分钟僵尸轮询、`AbortSignal` 与未捕获 Rejection；修复 `appState.ts` 串行原子写；修复 `teamServer.ts` 登出/关闭后会话复活；修复 `sshAskpass.ts` 启停竞态；`updateCheck.ts` 改用 `net.fetch`

### Phase 3：性能优化与去重清理（P1/P2 — 建议 1–2 周）
- [ ] **Engine 性能**：异步化 `ui.py`/`guardrails.py`/`workflows`/`knowledge`/`mcp_hub` 事件循环阻塞 I/O；优化 `skills.py`/`skill_plugins.py` 缓存与深拷贝；增量流式 `_strip_think`；按需延迟导入 13 个渠道与 `litellm`；清理无界缓存
- [ ] **UI 性能**：消除 12 处裸 `use*Store()`；修复 `MeshPeersChip` 停止轮询；合并 PPTX 单次 ZIP 处理与有界缓存；去重/节流 `workflow_event` 与重连风暴；`uiStore` 拖拽结束再落盘；`diagnostics.ts` 改异步批量写；虚拟化 `AgentPanel` 与文件树
- [ ] **去重与死代码清理**：
  - Engine：让 `BaseAgentLoop` 委托 `AgentRunner` 并抽出 `ResearchAgentLoop` 共享模板；清理 `AnthropicProvider`/`CustomProvider`/`agent/shell.py`/`agent/filesystem.py` 等死代码；收敛 Provider 公共基类逻辑与 `config/ui_runtime.py` 单一更新路径
  - UI：下线 `DeliverablePreview` 中重复的 `pptxviewjs` 预览栈统一用 `ArtifactPreview`；合并 `WorkflowWorkspace` 与 `ModuleStageControls` 启动弹窗；抽离公共 `httpClient`、UI 基础组件（`Input`/`Switch`/`Popover`/`Toast`）、公共 util（`isRecord`/`safeLocalStorage`/session-run key）；移除 82 个死 i18n key、~265 行遗留 Debug 面板与死组件/死 IPC，并逐步收敛 ~270 处 `lang === 'zh'` 硬编码

### Phase 4：架构拆分与长效治理（持续）
- [ ] 拆分 Engine 巨型模块：`channels/ui.py`（按路由域拆分为 projects/sessions/config/files/ws/plugins 模块）、`cli/commands.py`、`workflows/service.py:_transition`（状态机表驱动）、`agent/base_loop.py`
- [ ] 拆分 UI 巨型模块：`ProvidersPage.tsx`、`SettingsModal.tsx`、`WorkflowWorkspace.tsx`、`AgentPanel.tsx`、`services/api.ts`、`electron/engine/manager.ts`、`electron/remoteSsh.ts`；解除 `projectStore` ↔ `workflowStore` 循环依赖，用统一 HTTP 拦截器取代双重 `window.fetch` monkey-patch
- [ ] 工程门禁：将 `ruff check`（含 `F`/`B`/`ASYNC`）、Python `pytest`、前端 `tsc --noEmit` + 禁止裸 `use*Store()` / i18n key 校验纳入 CI；清理 `mira` 根目录误建的 `~/` 与 `.medpilot/`
