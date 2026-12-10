# Mira Engine & Mira UI 综合代码质量修复计划（终稿）

- **制定日期**：2026-12-08
- **依据来源**：
  - 初版全量审计：[docs/code-quality-audit-2026-12-08.md](./code-quality-audit-2026-12-08.md)
  - Codex 二次逐项复核与实测：[docs/code-quality-audit-2026-12-08-review.md](./code-quality-audit-2026-12-08-review.md)
  - 源码二次核验（`mira` `bf6e439` + 未提交改动；`mira-ui` `f0ba457` + 未提交改动）
- **规划原则**：
  1. **以实测和源码事实为准**：剔除误报、纠正高估影响、补足复核中暴露的新细节。
  2. **先安全与数据边界，再并发与功能 Bug，再实测导向的性能与去重，最后架构拆分**。
  3. **不给拍脑袋工期**，按依赖关系拆分为 **Wave 0 ~ Wave 5** 与可独立合入/回滚的 **PR 工作包**，每项明确 **不可破坏的现有约束（Invariants）** 与 **验收条件（Acceptance）**。

---

## 1. 二次复核裁决与修订记录（避免误修或修坏现有功能）

在综合 Codex 复核及针对 `tests/test_tools_shell.py`、`tests/tools/test_exec_platform.py`、`mira_engine/security/egress.py`、`mira-ui/compatibility.json` 的二次查证后，对初版报告做以下修订：

### 1.1 明确剔除的误报 / 不成立推论（不列入修复项）

| 原项 | 裁决与事实依据 |
|---|---|
| `workflows/http.py:381-444` 单进程 WS 订阅丢事件（§3.4 #7.13） | **剔除**。`snapshot()` 到登记订阅者之间无 `await`，且后续按 watermark 回放并缓冲实时事件；实测事件 `1, 2, 3` 与游标 `1` 重连均无丢失。**切勿贸然调换两步顺序**，以免引入重复事件。 |
| `RoutedProviderManager` 流式遗漏 `reasoning_effort` 归一化（§3.3 #1c） | **降级为纯去重**。`providers/base.py:711` 在基类流式包装内已按模型归一化，不存在发错参数 Bug。 |
| `settingsStore.setLocalEngineBootstrap` 每 500ms 写 `localStorage`（U-PERF-06） | **剔除写盘指控**。`settingsStore.ts:851-870` 仅改内存不调 `persist()`（第 899 行属 `setRuntimeConfig`）；仅保留 `bootstrapPoll` 防重入与相等性跳过。 |
| `ResourceExplorer.filterTree` 原地污染原始 `files`（U-PERF-08c） | **剔除**。`filterTree` 操作的是 `useMemo` 新建的树副本，未修改原始 `files`。 |
| `AgentPanel.fetchSessionHistory` 未捕获异常（§4.4 #4g） | **修正描述**。底层 helper 已 catch 并返回 `[]` 且组件有取消标志，问题改为“无法区分空历史与拉取失败”。 |

### 1.2 级别调整与精确重定义

| 原项 | 调整后级别 | 关键事实修正 |
|---|---|---|
| **E-P0-09**（`mcp_hub/bundle.py` ZIP 炸弹） | **P0 → P2（纵深加固）**；真正的 P1 缺口转至 **`channels/ui.py:1041` 项目 ZIP 解压** | CPython 3.11 的 `ZipExtFile._read1` 会按声明的 `info.file_size` 截断读出数据，无法靠少报头部无限写盘；而 `ui.py:1041` 确实缺少总量与条目数限制。 |
| **E-P0-03**（`shell.py:665` `true`/`ver` 探针） | **P0 → P2（典型 Hotfix 清理）** | 实测 32 次短命探针 0 僵尸、FD `7→7`，不存在持续泄漏；二次核查确认该探针是**为迁就 `tests/test_tools_shell.py:92` 仍 monkeypatch `create_subprocess_shell` 而塞入生产代码的临时补丁**（`tests/tools/test_exec_platform.py:361,383` 也被迫同步 patch）。应一并清理生产探针并更新两个测试。 |
| **U-P0-01**（`LanMeshSection.tsx` 击键风暴） | **P0 → P1（随 `lan-mesh-v1` 合入阻塞项）** | 实测已复现（Hub 关/开每次输入发 2/3 次请求，清空弹回旧值），但 Mesh 为未合入功能分支，不阻塞其他主干发布；合入前必修。 |
| **U-FIX-07**（`remoteSsh.ts` 版本约束） | **P2 → P1** | 复核暴露更实质的契约错位：`remoteSsh.ts:357` 写死 `mira-engine>=0.4.0rc1`，而 `mira-ui/compatibility.json:6` 最低要求 **`0.5.0rc2`**，允许装出 UI 自己拒绝的旧版。 |
| **§3.1 E-PERF-09**（`launcher.py` 5s holder） | **收窄为 P3 仅关多余 FD** | `hold_session` 有意维持 Linux 登录会话与 IPC，**不可直接移除**；仅关闭未回收的 `devnull` fd。 |
| **§3.3 #2a / #5a / §4.3 #5 / U-FIX-02**（潜在死代码 & Debug 面板 & 死 i18n key） | **改为“先核兼容/产品入口再清理”** | `AnthropicProvider` 在 `providers/__init__.py` 公开导出；`WorkflowDebugPanel` 有线上可见排障入口；i18n 候选死键静态口径在 74–85 之间（存在动态键引用），不可一键盲删。 |
| **静态基线口径对齐** | 已校正 | `mira_server/` 为 22 文件 4,854 行；Ruff `C901` Top 5 圈复杂度为 93 / 74 / 67 / 86 / 78；非测试代码裸 `use*Store()` 实为 **11 处 / 7 文件**；`src` / `electron` 空 `catch` 分别为 28 / 8 处；默认 Ruff 55 处含 `telegram.py` `F821`，`B039` 为显式规则检出且暂无原地写污染。 |

---

## 2. 分波次可执行修复计划

### Wave 0：安全边界与配置完整性止血（最高优先级）

> 目标：消除已证实的信任边界缺口与必然触发的配置损坏回归。每个 PR 范围紧凑，可并行推进、独立合入。

#### PR-01｜[Engine] 移除 Codex TLS 静默降级（P0）
- **涉及**：`mira_engine/providers/openai_codex_provider.py:97-107`
- **改法**：删除 `CERTIFICATE_VERIFY_FAILED` 后自动 `verify=False` 重试逻辑；直接抛出并给出指向 `SSL_CERT_FILE` / 系统可信 CA 的清晰错误信息。
- **验收**：官方网关与企业代理 CA 场景下证书错误立即中止请求，修复证书配置后恢复正常；不再存在 `verify=False` 降级路径。

#### PR-02｜[Engine] 钉钉 / 飞书媒体附件落盘路径校验（P0）
- **涉及**：`mira_engine/channels/dingtalk.py:348-379`、`mira_engine/channels/feishu.py:792-835`
- **改法**：对 `sender_id` 与远端 `filename` 统一生成安全单段存储名（或服务端 UUID + 清洗后后缀），并对 `resolve()` 结果校验归属 `media_dir` 子树；避免同名静默覆盖；将 `write_bytes` 移入 `asyncio.to_thread`。
- **不变量**：保留原始展示文件名、扩展名、消息媒体引用与语音转录链路。
- **验收**：单测覆盖 `../`、绝对路径、含 `\` / 空字节 / 重复文件名场景，均被安全限制在 `media_dir` 内。

#### PR-03｜[Engine] SSRF 与沙箱 Egress 策略隔离及 IPv6 加固（P0）
- **涉及**：`mira_engine/security/network.py:10-108`、`mira_engine/security/egress.py:133,210-222,315-349`
- **改法**：
  1. `network._BLOCKED_NETWORKS` 补入 `::/128`；`_is_private()` 对 IPv6 地址先解包 `addr.ipv4_mapped` 再判定，并统一剥离 `%zone_id`（解析失败时 fail-closed 拒绝而非 `continue`）。
  2. 将**沙箱强制禁访私网规则**与**普通 Web 工具的用户 `ssrfWhitelist`** 拆开：`egress._resolve()` / `egress.validate_hosts()` 不再受用户可控 `tools.ssrfWhitelist` 削弱。
  3. `EgressProxy._serve()` 按配置白名单校验 `CONNECT` 端口（默认放行常用 HTTPS/HTTP 端口，允许管理员/策略扩展），普通 HTTP 连接逐请求校验目标与记录审计（或强制 `Connection: close` 避免未审计复用）。
- **不变量**：不破坏已获管理员批准的内网/科研代理服务，不全局删除 `tools.ssrfWhitelist`。
- **验收**：单测覆盖 `::ffff:127.0.0.1`、`::ffff:169.254.169.254`、`::`、带 `%en0` 的 link-local、用户配置 `ssrfWhitelist=["127.0.0.0/8"]` 时沙箱仍被拦截、普通 Web 工具获批内网仍可用。

#### PR-04｜[Electron] 外链协议白名单与 IPC 来源授权补齐（P0）
- **涉及**：`mira-ui/electron/main.ts:92-95,218-298`、`mira-ui/electron/updateCheck.ts:190-245`
- **改法**：
  1. `setWindowOpenHandler` 仅允许 `https:` / `http:`（如有需要再明确列举 `mailto:`）调用 `shell.openExternal`，其余一律拒绝并记录告警日志。
  2. `update:open-release` 强制要求 `u.protocol === 'https:'` 且主机为 `github.com` / `*.github.com`。
  3. 抽离统一 IPC 鉴权 helper（校验可信窗口 + 主帧 + 预期 origin，替代 `main.ts` 两处内联副本），覆盖全部 `engine:*` 写操作、`dialog:*` / `project:select-directory`、`update:*`。
- **不变量**：文档链接、反馈入口、GitHub Release 跳转、本地 Vite 开发服务器及现有 preload 正常调用不受影响。
- **验收**：单测覆盖 `file://`、`smb://`、`file://github.com/...`、非主帧 `ipcMain` 调用均被拒绝。

#### PR-05｜[Electron] `engine:upgrade` 参数收敛与 Windows `askpass` 安全传参（P0）
- **涉及**：`mira-ui/electron/main.ts:270-272`、`mira-ui/electron/engine/manager.ts:535-545,757-759`、`mira-ui/electron/sshAskpass.ts:92-95`
- **改法**：
  1. `engine:upgrade` 拒绝任意自由 `packageName`：桌面端仅允许固定包名 `mira-engine` 或经严格正则校验的批准版本规格（禁止 URL/路径/以 `-` 开头的 pip 选项）。
  2. `manager.ts:runCommand` 移除 Windows `shell: true` 兜底，改为显式解析可执行文件路径（`where` / PATH 查找）后以 `shell: false` 参数数组直启。
  3. Windows `askpass` 避免经 `.cmd` `%*` 展开不可信 prompt 文本（改为 Node/轻量包装或通过环境/stdin/安全转义路径传递，保留带空格安装路径与取消能力）。
- **验收**：单测拦截 `git+https://...`、`--extra-index-url`、含 `&`/`|`/`%` 的输入；原生 Windows 实测已安装路径、PATH 回落、密码与密钥提示均正常。

#### PR-06｜[Engine + Electron] `config.json` 四端写入统一与开关回归修复（P0）
- **涉及**：`mira_engine/config/ui_runtime.py:620-658`、`mira_engine/config/loader.py:100-130`、`mira_engine/security/sandbox_settings.py:144`、`mira-ui/electron/engine/manager.ts:266-278,316-365`
- **改法**：
  1. Engine 侧抽取共享的 `update_config_file(config_path, mutator)`：**同一把跨进程锁包住“读最新文件 → 合并补丁 → 还原 `host_policy` 与 `team_layer` 用户原值 → 剥离未显式修改的默认 `channels.ui` → 原子临时文件替换”**。切勿直接用 `save_config(config)` 覆盖，以防丢失未知键、`${ENV}` 表达式与候选模型列表。
  2. `sandbox_settings.py` 复用同一把跨进程锁与读改写流程。
  3. Electron `manager.ts` 统一遵循 `process.env.MIRA_HOME || path.join(home, '.mira')`（与 `main.ts:18` 一致），改用临时文件原子写 `config.json`，并停止写入裸 `corsOrigins: ['*']`（改为显式默认本地来源或交由 Engine 补全）。
- **不变量**：保留普通 gateway 缺省开启 / 显式 `false` 关闭 UI、桌面本地启动主动启用 UI、旧 `channels.web` 迁移、未知键与策略所有权。
- **验收**：实测最小 `config.json` 经 `load → apply → save` 后不再写入 `channels.ui.enabled=false`；策略撤销后缺省项不固化为策略值；双进程并发保存与中途故障均不损毁 `config.json`；自定义 `MIRA_HOME` 下 Electron 令牌/配置/日志指向同一目录。

---

### Wave 1：并发竞态、阻塞止血与传输可靠性（高优先级）

> 目标：解决流式热换竞态、大文件 OOM、事件循环长时间阻塞、Fetch/WS 传输竞态及 Electron 进程管理卡死。

#### PR-07｜[Engine] 流式回合并发隔离与运行时代际热切换（P0）
- **涉及**：`mira_engine/agent/base_loop.py:363-376,462-485,1627-1757`、`mira_engine/agent/tools/plan.py:87-91`、`mira_engine/agent/research_loop.py:64-68`
- **改法**：
  1. 将 `SetPlanTool._project_dir`、`_last_usage`、`_last_loop_tokens_used`、`ResearchAgentLoop._last_task_plan_guard_*` 改为 `ContextVar` / 回合级状态对象，彻底隔离并发流式回合。
  2. 将“热更新全局运行时（MCP / tools / provider）”与“在途流式回合”改用**代际/引用计数排空门控**（新回合用新代际，旧回合持有旧运行时直至结束再释放旧 MCP 与调用旧 provider 的 `aclose()`），避免用单把全局大锁把独立项目串行化。
  3. `_swap_runtime` 同步更新 `self.subagents.shared_tools` 并失效/重建项目级 `_project_consolidators`（依赖新 provider/tool definitions）。
- **不变量**：保存设置仍可立即响应；回合中途仍可响应 stop/cancel、出站确认和子代理回传；独立项目可并行流式对话。
- **验收**：回归用例覆盖“双项目并发流式对话 + 中途保存设置触发热切换 + 中途取消 + MCP 交接”，无串写、无旧引用崩溃。

#### PR-08｜[Engine] `ReadFileTool` 有界分页读取 + UI 上传/ZIP 流式限额（P0/P1）
- **涉及**：`mira_engine/agent/tools/filesystem.py:274-315`、`mira_engine/channels/ui.py:1041-1071,4528-4573,4636-4741`、`mira_engine/mcp_hub/bundle.py:128-137`
- **改法**：
  1. `ReadFileTool`：先读头部魔数判断图片（图片走独立格式与字节上限）；文本走有界流式按行读取以支持大日志 `offset`/`limit` 分页，并限制单行最大字符与单次读入上限，将文件 I/O 移入 `asyncio.to_thread`。保留无视觉提示、UTF-8 诊断和 `SKILL.md` 行号。
  2. `ui.py` 项目上传与 `_extract_zip_into_references`：补齐整请求总字节上限、ZIP 最大条目数与实际解压写盘总字节计数，移入 `asyncio.to_thread`，失败仅清本次临时文件；拒收分支确保释放 multipart part；同项目删除与上传串行化。
  3. `mcp_hub/bundle.py`：在已有声明校验基础上补实际拷贝字节计数作为纵深防御（不随意调低 4 GiB 限额，避免破坏大型科研 bundle）。
- **验收**：对 500MB 模拟日志分页读前 50 行不 OOM 且耗时极低；超限图片/超限 ZIP 上传稳定返回 413/400 且无残留临时文件。

#### PR-09｜[Engine] `GET /api/plan` 历史快照恢复异步化与去重缓存（P0）
- **涉及**：`mira_engine/channels/ui.py:2038-2139,3865-3892`
- **改法**：
  1. 将 `_recover_snapshot_from_git_history` 整体移至 `asyncio.to_thread`，且在同一 `GET /api/plan` 中对多个缺失实验**合并为单次** `git log` / 提交遍历（而非每实验各自跑 41 次）。
  2. 引入按 `(project_dir, git_head, plan_mtime_or_hash, exp_id)` 为键的未命中缓存；**若本次是 `TimeoutExpired` 或 `OSError`，不写负缓存**。
  3. 防止并发 `GET /api/plan` 的 reconcile 写回覆盖正在运行中的 agent 对 `task_plan.json` 的更新（统一走项目锁或比较 mtime/内容哈希）。
- **不变量**：保留旧项目历史快照恢复顺序、最近合格整份 JSON 优先级与已有持久快照优先策略。
- **验收**：40-commit 临时 git 仓连续两次 `GET /api/plan`，第二次 0 次 `git` 子进程调用；期间并发 `/api/status` 延迟不抖动。

#### PR-10｜[UI] Fetch 错误正文单次读取 + 双 WebSocket 代际防竞态（P1）
- **涉及**：`mira-ui/src/services/api.ts:675-683,734-739,783-788`、`src/services/runtimeConfig.ts:141-150`、`src/services/websocket.ts:62-148`、`src/services/workflowWebsocket.ts:43-107`
- **改法**：
  1. 抽取 `readResponseBody(resp)`（先 `await resp.text()` 再 `JSON.parse`），替换全部 4 处先 `json()` 再 `text()` 的双读代码，保留各函数原有状态码与返回/抛错契约。
  2. `WebSocketClient` 与 `WorkflowWebSocketClient` 均为每次连接绑定 `socket === this.ws` 身份与端点代际校验，关闭时主动置空回调，过滤迟到的 `onclose`/`onerror`/`onmessage`。
  3. `WorkflowWebSocketClient.scheduleReconnect` 补齐 `refreshManagedEngineTokens()`（与主 WS 对齐）。
- **验收**：用真实 `Response` 对象测试 502 HTML/纯文本错误正文不再抛 `body stream already read`；延迟派发旧 socket 的 `close`/`error` 帧不影响新活连接，也不产生多余重连。

#### PR-11｜[Electron] 持久化与会话/更新生命周期并发加固（P1）
- **涉及**：`electron/appState.ts:71-139`、`electron/teamServer.ts:302-393,518-529`、`electron/sshAskpass.ts:174-212`、`electron/main.ts:39,132-137`、`electron/updateCheck.ts:47-86,129-135,249-258`
- **改法**：
  1. `appState.ts`：引入内存态 + 串行写队列（包住整个读-改-原子替换），仅在成功迁移后考虑清理旧 `update-state.json`。
  2. `teamServer.ts`：`logout()` 先立即 bump generation + 清本地会话（不阻塞等待 20s 刷新），再异步尽最大努力撤销上游；`adopt()` 在 `await persist()` 后再次校验 generation；`dispose()` bump 全部 generation 并清空 timer/listeners；`persist()` 加密失败时不污染内存 `refreshTokens`。
  3. `sshAskpass.ts` & `main.ts`：给 `listen()` / `close()` 加关闭标志与幂等等待，确保启动中途关闭也能回收 socket 与 `/tmp/mira-ssh-*`；整合 `will-quit` 等待有界清理并保留干净退出标记。
  4. `updateCheck.ts`：改用 `net.fetch`（或为请求增加最大 5 跳重定向、响应体上限与总超时，重定向分支调用 `res.resume()`）；区分“暂时网络故障”（短退避，不负缓存 1 小时）与“确无更新”；`scheduleBootCheck` timer 支持取消/unref。
- **验收**：覆盖并发 `appState` 写入、`adopt` 与 `logout`/`dispose` 交错、`askpass` 启动中关闭、重定向循环/离线重查的单测。

#### PR-12｜[Electron] Engine 管理器与 Remote-SSH 进程超时/取消治理（P1）
- **涉及**：`electron/engine/manager.ts:521-692,711-1355`、`electron/remoteSsh.ts:540-587,645-650,761-1163`、`electron/sshPrompt.ts:28-46`
- **改法**：
  1. `manager.ts`：`runCommand` 超时后 `SIGTERM` → 宽限期后 `SIGKILL` 并强制 resolve（`ok: false, timedOut: true`），绝不永久锁死 `bootstrapPromise`；仅对短命 CLI 命令强制回收，不误杀已交由服务管理器托管的网关。
  2. `manager.ts`：引入统一的生命周期串行操作队列（内部步骤走私有 `_startLocked` 避免自锁），对齐 `repairLocalEngineService` 与 `reinstallBundledEngineService` 的配置/重试/失败记录逻辑，并按平台特性（macOS 自动拉起 vs Linux systemd 未带 `--now`）决定是否立刻调启动而非空等 45s。
  3. `remoteSsh.ts`：`waitForFile` / `waitForPort` 接入 `AbortSignal`，`Promise.race` 结束立刻中止败方（消灭最长 5 分钟的僵尸轮询）；所有 `void this.establish(...)` 补 `.catch()`；`cancelInstall` 同步触发 `this.abort?.abort()` 关闭密码弹窗；`scheduleReconnect` 先 `clearTimeout`；POSIX detached 进程组按 `-pid` 回收并清理失效 ControlMaster socket；`getFreePort` 绑定失败支持自动重试新端口；`dispose()` 清空 `outputListeners`。
  4. `sshPrompt.ts:request`：先发或捕获 `send()` 异常并立即撤销 map 与 120s timer。
- **验收**：覆盖超时卡死子进程、并发 bootstrap+repair、SSH 提前退出立即停止探测、取消安装同步关闭密码框的单测；并在 macOS / Linux / Windows 分别验证服务启停。

---

### Wave 2：已证实的功能缺陷与状态/契约修复（P1）

> 目标：逐类消灭用户可见的功能 Bug、数据丢失隐患与静默失效路径。

#### PR-13｜[Engine] Agent 核心状态、记忆、会话与工具缺陷修复
- **涉及**：`agent/subagent.py`、`session/manager.py`、`agent/memory.py`、`agent/research_loop.py`、`agent/tools/shell.py`、`agent/tools/bg.py`、`agent/tools/vault.py`、`providers/factory.py`
- **清单项**：
  - `subagent.py:274,467-503`：子代理中途工具报错但后续恢复成功时，保留最终成功答案（可将错误轨迹附于诊断元数据而非覆盖正文）；`_build_tools` 按解析后的角色 `(provider, model)` 判定 vision；`AgentRunSpec` 传入 `workspace` 与 `context_window_tokens`。
  - `session/manager.py:259-288,421-503`：`_load()` 改为逐行容错恢复（区分文件尾截断与中间损坏，不因单坏行清零全会话），`save()` 批量原子追加；修复 `retain_recent_legal_suffix` 同步持久化偏移。
  - `memory.py:397-404,670-791,990-1042,1146-1164`：统一两套压缩路径的会话锁，避免竞争 `session.last_consolidated`；`compact_history()` 加同款跨进程锁 + 原子替换；`Dream._run()` 在 Phase 2 异常或未完成时不推进游标（并确保重试幂等）。
  - `research_loop.py:1050`：将结构化 provider 错误熔断移出 `if strict_heuristics:`，保留关闭文本启发式后正常长研究能力。
  - `shell.py:530` & `bg.py:593,607`：把后台任务的 egress proxy token 所有权交给 `BackgroundJob`，进程退出/kill/启动失败时释放；修复 `exited_at is None` 时的 `TypeError`。
  - `providers/factory.py:18-37`：`BundleSetupRequiredProvider.__init__` 调用 `super().__init__()`。
  - `agent/tools/vault.py:70-71,260-264`：`action="copy"` 标为写操作并原子预留目标文件名（保留 `list`/`search` 只读并发）。

#### PR-14｜[Engine & Server] CLI、通信渠道与服务端功能修复
- **涉及**：`cli/commands.py`、`cli/onboard.py`、`cli/agent_service.py`、`channels/weixin.py`、`channels/manager.py`、`config/schema.py`、`mira_server/app.py`、`mira_server/engines.py`、`mira_server/usage.py`
- **清单项**：
  - `channels/weixin.py:675,737`：接入语音转录能力，并在无转录配置时安全降级为投递音频附件（不吞异常丢消息）。
  - `cli/commands.py:1532-1551`：修复 cron `evaluate_response(..., provider=provider, ...)` 参数名并真正落实返回门控（保留工具已发送去重与异常时默认通知兜底）。
  - `cli/commands.py:1810-2628`：`serve`、`agent`、`research` 基于实际选中的 `--config` 初始化 `outbound`/`egress`/`vault`；`serve` 注册 `on_cleanup` 调用 `close_mcp()`；修复交互循环 `SIGTERM`/`SIGHUP` 优雅唤醒退出。
  - `config/schema.py:164,179` & `channels/manager.py:42-121`：补齐 `DiscordConfig` / `MochatConfig` 正式字段默认值与嵌套映射；向 `MatrixChannel` 传递 `workspace` / `restrict_to_workspace`。
  - `cli/onboard.py:185,1198` & `commands.py:971`：支持 `typing.Union`/`Optional`；查看摘要后等待按键再清屏；用户确认保留自定义模型后不再强制覆写；统一 `is_local` 本地模型判断。
  - `cli/agent_service.py:438-455,539-639,1717-1774`：`SystemdUserServiceManager` 补 `systemctl` 超时、unit 传入 `HOME`/`MIRA_HOME`/`MIRA_CONFIG_PATH`、`start` 增加有界健康等待；`doctor()` 改为查询 `"mira-engine"` 与真实可写性检查；协调活跃日志轮转与网关 FD。
  - `mira_server/app.py:510-561`：复用 Engine 名称解析以支持团队 `custom_<id>` 的模型拉取与连通性测试。
  - `mira_server/engines.py:133-311`：引入 `STOPPING` 状态与 handle/代际比对，消除 `stop()` 期间的流量误路由（保持 `identity is None` 时不猜 PID 杀进程）。
  - `mira_server/usage.py:120-125`：超长 SSE 行丢弃后置位 `skipping_long_line` 直至遇到 `\n` 再恢复。
  - `agent/tools/hub.py:82-126`：`HubSearchTool` 补齐 `outbound_request()` 声明（准确描述仅拉取目录索引、搜索词本地匹配）。

#### PR-15｜[Engine] Provider 全局污染隔离与错误重试口径收敛
- **涉及**：`providers/litellm_provider.py`、`providers/openai_compat_provider.py`、`providers/azure_openai_provider.py`、`providers/base.py`、`providers/nvidia_provider.py`
- **清单项**：
  - 停止向模块全局 `litellm.api_base` 及进程 `os.environ` 写账号级配置，改为逐请求/逐客户端传参。
  - `LiteLLMProvider` 与 `AzureOpenAIProvider` 统一填充 `error_status_code` / `error_retry_after_s`（接入或清理死方法 `_handle_error`）。
  - `LLMProvider._is_transient_response()` 对非 429 的 4xx 短路返回 `False`，避免裸数字子串误重试；区分配额耗尽 429 与临时限流。
  - `NvidiaProvider`：修复 `_secure_temp_file` 双关 FD 与 Windows `os.fchmod`，消除 `_curl_json_post` 配置注入（长期迁回 `httpx` 并保留 TLS EOF/HTTP2 兼容），取消内外层嵌套重试放大。
  - `OpenAICompatProvider:589,649`：将空 `content` 回填 `reasoning` 仅限定于明确需要兼容的厂商（如 StepFun）。

#### PR-16｜[UI] Store 与核心页面状态 Bug、导出技能路径与局部错误边界
- **涉及**：`stores/agentStore.ts`、`hooks/useWebSocket.ts`、`stores/settingsStore.ts`、`stores/projectStore.ts`、`stores/skillPluginsStore.ts`、`stores/organizationStore.ts`、`hooks/useUpdateCheck.ts`、`services/feedback/index.ts`、`lib/exportRequests.ts`、`components/agent/AgentPanel.tsx`、`components/stages/PlanView.tsx`、`components/mcp/McpPage.tsx`、`components/team/TeamUsagePage.tsx`、`components/knowledge/KnowledgePage.tsx`、`components/feedback/FeedbackDialog.tsx`、`components/layout/AppLayout.tsx`
- **清单项**：
  - `agentStore`：打通 turn→run 映射修复 `stop_ack` 清理；断线与错误收尾时清理对应 3s 轮询与计时器；`clearLogs(projectId)` 一并清理 `${projectId}:run:*`；`stream_reset` 按当前流气泡 ID 而非仅查最后一条；弱化仅靠正文的软去重以防误吞同文连发。
  - `useWebSocket.ts`：`syncOnConnect` 补端点代际校验，区分首次本地迁移与常规重连（避免每次重连无条件 `POST /organization/chats/import` 复活已删目录项）。
  - `settingsStore.ts`：`persist()` 增加 `try/catch` 并在存储失败时提示用户；桌面端手动远端网关 token 迁往受保护存储（Electron `safeStorage`）；修复 `isStaleLocalhost` 不误删用户手配回环端口。
  - `projectStore.ts`：`duplicateTask` 要么接入真实后端创建 API（明确文件/历史语义）、要么先下线菜单项，不再造重连即消失的假项目；`setAgentProfile`/`setMode`/`setContractVersion` 补 `.catch()` 与按项回滚；`parseResearch` 保留 `Reference.source` 与 `doi`（修复 `ResearchView` 文献来源与 DOI 链接）。
  - `skillPluginsStore.ts`：`load()` 改用抛错 helper，失败时保留上次数据并呈现错误；`organizationStore.ts` 失败回滚改为按项撤销或重新加载。
  - `AgentPanel.tsx`：`enqueue` 补 `.catch()`；切项目时重置 `wasStreaming` 避免误刷目标项目；`handleSkillFallback` 传 `conversationId ?? sessionId`；`handleResend` 复用 `handleSend` 公共逻辑。
  - `PlanView` / `TeamUsagePage` / `KnowledgePage` / `McpPage`：修复提交失败 `busy` 卡死、并发切换乱序覆盖、2s 轮询重叠、关弹窗未 `discardMcpBundle`（不中断已开始安装的后台作业）。
  - `useUpdateCheck.ts` 修复 `<StrictMode>` 下跳过首次自动检查；`FeedbackDialog` & `feedback/index.ts` 移除假 `PLACEHOLDER` 飞书链接，仅在实际持久化入队后返回 `queued: true`。
  - `exportRequests.ts`（跨仓契约）：改为依据目标引擎已启用技能列表/ID 解析导出推荐技能（修正 4 个失效路径，并核对 `mira-slides` `.mira.html` 输出格式要求）。
  - 预览区（`ArtifactPreview`/`DeliverablePreview`/`ExperimentDetail`）与主要弹窗外包裹局部 `ErrorBoundary`，提供重试按钮不拖垮整个工作区。

#### PR-17｜[UI — 随 `lan-mesh-v1` 合入前必带] Mesh 输入与轮询修复（P1）
- **涉及**：`src/components/settings/LanMeshSection.tsx:39-65,380-384`、`src/components/layout/MeshPeersChip.tsx:32-60,84`
- **改法**：
  1. `LanMeshSection` 将远端 `status.hub_url` 与用户编辑草稿分离，仅首次加载或切换引擎时初始化草稿，从 `load` 依赖中移除 `joinHubUrl`。
  2. `MeshPeersChip` 在当前端点明确返回 404（不支持）时停止 10s 轮询（切端点或重连后重置探测；网络超时/401 不误记为不支持）。
- **验收**：逐字输入发 0 请求、清空后不弹回；不支持 Mesh 的引擎仅探一次即静默，切到支持 Mesh 的引擎后恢复轮询。

---

### Wave 3：实测导向的性能优化（P1/P2）

> 目标：优先消除可感知的慢请求、主线程/事件循环卡顿与高内存占用；优化前后保留基准对照。

#### PR-18｜[Engine & Server] 热路径阻塞 I/O、缓存与查询优化
- **核心改动**：
  1. **事件循环异步化**：`ui.py` `_handle_delete_project` 改 `asyncio.to_thread`；`knowledge/ingest/code.py` 与 `mcp_hub/bundle.py` 的 `shutil.rmtree` / `git rev-parse` 移出事件循环；`ui.py` 复用 `SessionManager` 并在 `_handle_status` 单请求内合并 `config.json` 读取。
  2. **Guardrails & Workflows**：`guardrails.py` 单次 `os.walk` 建索引、给 git 恢复加超时、合并两次写盘（**不盲目跳过有 `results` 的实验**，以保留新产物与严格契约校验）；`workflows/repository.py` 复用单次 `list_runs`、无变更跳过 `fsync` 写盘、维护命令幂等轻量索引。
  3. **技能与流式热点**：`skill_plugins.py` 内置清单改模块级不可变缓存、只读内部调用免深拷贝，并在安装/卸载/启停时调用 `invalidate_skill_caches()`；`base_loop.py` 增量过滤 `<think>`（保留跨 chunk 标签与 `stream_reset`），`ui.py` 改 `list[str]` 缓冲；`ListDirTool` 与 `MiraCompleter` 遍历剪枝（同时补 `ListDirTool` 非递归模式私密目录过滤）。
  4. **按需导入**：`channels/manager.py` 按已启用渠道懒加载；`providers/factory.py` 仅命中 LiteLLM 分支时导入 `litellm`。
  5. **Server & 资源**：`mira_server` `on_cleanup` 关闭 `Store`、`handle_admin_usage` 消除 N+1 查询、给 `audit_events` 加分页（WAL 与审计保留期先核部署文件系统与合规策略再启用）；`handle_llm` 用 `bytearray` 降低双倍拷贝并将大 JSON 的顶层 `"model"` 解析移至线程池（不用正则误匹配消息体）；`launcher.py` 关闭多余 `devnull` fd（保留 holder 进程机制）；`web.py`/`codex`/`pubmed` 复用或有界限制 HTTP 响应。

#### PR-19｜[UI & Electron] 渲染减负、PPTX 单次管线与桌面主线程解堵
- **核心改动**：
  1. **细粒度 Store 订阅**：将 11 处真实裸 `use*Store()`（7 文件）替换为精准 selector / `useShallow`（Modal 不急于条件卸载，先避免丢失草稿与焦点状态）；`TopBar` 拆独立 `UptimeClock` 子组件消除整栏 1Hz 重渲染；`WorkflowWorkspace` 将 `activityByRun` 订阅下沉到展开态的 `WorkflowDebugPanel`。
  2. **PPTX 管线重构**：`PptxBody` 合并三次 `JSZip` 读写为单次加载 + 顺序 patch + 仅变更时生成一次；修复 `pptxXml.ts:72` `.rels` 属性顺序依赖（改 DOM/顺序无关匹配）；`fixSlideTextContrast` 缓存加 LRU 上限（避免短哈希碰撞）、外提 `effectiveBackgroundLuminance` 避免按 `<span>` 重算、清理 400ms timer。
  3. **刷新收敛**：`workflowStore` 对同项目并发 `loadProject` 做在途合并与尾随刷新；按端点能力与 `projectSequence` 协调 Workflow WS 与旧 Plan 轮询（**保留旧引擎与直接编辑 `task_plan.json` 的兜底**）；重连 `refreshAll` 加并发上限。
  4. **拖拽与诊断主线程解堵**：`uiStore` 改在拖拽结束（`onEnd`）写 `localStorage`；`bootstrapPoll` 加防重入；`electron/diagnostics.ts` 改为异步串行写队列（仅初始化建文件时 `chmod`，崩溃前关键错误保留受控刷盘）；`manager.readLogTail` 改用尾部 seek 读最后 N 字节。
  5. **按需虚拟化与有界状态**：对 `ExperimentDetail` 签名、`ProjectQueue` 分组加 `useMemo`；按长会话实测决定 `AgentPanel` 与文件树的虚拟化优先级；按会话/项目生命周期清理 `_lastApplied`、`activityByRun` 等残留键（不随意淘汰用户仍需要的 KB/隐私选择）。

---

### Wave 4：临时补丁清理、代码去重与跨仓契约统一（P2/P3）

> 目标：消除已引发行为漂移的复制粘贴、历史补丁和文档/代码脱节。

#### PR-20｜[Engine] Hotfix 与高价值去重清理
- **删除测试驱动的生产探针**：删除 `agent/tools/shell.py:665-677` 的 `true`/`ver` 探针，同步修改 `tests/test_tools_shell.py:92`（改为 mock `_spawn` / `create_subprocess_exec`）并移除 `tests/tools/test_exec_platform.py:361,383` 的多余 patch。
- **循环与日志统一**：先统一 `ResearchAgentLoop` 与 `BaseAgentLoop` 的日志脱敏（消除 `research_loop.py:1265,1814` 打出原始对话正文）、`chat_dir`/`audit_context` 透传、4 处重复 UI restore 块与 `_run_agent_loop` 内两份重复流式闭包；暂不一次性将 `BaseAgentLoop` 整体替换为 `AgentRunner`，待补齐行为对照测试后再推进。
- **去重纯函数与常量**：合并 `RoutedProviderManager` 候选循环、tool-pair 清洗（统一孤立 tool 处理）、`registry`/`runner` 重复错误提示、技能 frontmatter 解析、三个 MCP wrapper 异常处理、`shell`/`bg` 进程树清理、CLI 3 处 `AgentLoop` 构造；`ui_runtime.py` 改为“单次校验 → 投影到内存与原始 dict”并补 `not isinstance(v, bool)`；收敛分散的默认 API base 与常量。
- **明确死代码与静态整洁**：清理 `base_loop.py:568` `return` 后死代码；评估移除 `guardrails.py:730-800,1029` 不可达分支（**切勿反转条件让它伪造严格契约字段**）；修复 `telegram.py:814` 缺 `Any`（`F821`）、`observability.py:33` 改 `default=None`（`B039`）；对 `AnthropicProvider` / `CustomProvider` / `agent/shell.py` / `agent/filesystem.py` / `_migrate_cron_store` / `_restore_runtime_checkpoint` 先核对外公开导出与迁移承诺，再决定弃用、转发或删除。
- **其余中优补丁**：`feishu.py` 隔离 WS event loop（消除模块全局 monkey-patch）；`launcher.py:300` 改 `ast.literal_eval` + 类型校验；`skills.py` / `guardrails.py` 领域别名与指标键平滑下沉到配置/profile（用真实旧计划回归对比）。

#### PR-21｜[UI & 跨仓契约] 漂移逻辑合并、诊断白名单对齐与 UI 基础收口
- **修复已漂移的重复 UI 逻辑**：
  1. 合并 `WorkflowWorkspace` 与 `ModuleStageControls` 的模块启动弹窗（先对齐停止条件继承规则，修复输出数显示与实际提交产物不一致）。
  2. 统一 `DeliverablePreview` 与 `ArtifactPreview` 的输入/错误/受保护 URL 契约，验证 notebook/晚到文件/下载能力等价后，淘汰冗余 PPTX 库（保留单一渲染栈）。
- **跨仓契约对齐**：
  1. `electron/remoteSsh.ts:357` 的 `DEFAULT_INSTALL_SPEC` 与 `mira-ui/compatibility.json`（`min_agent_for_ui: 0.5.0rc2`）同步推导，消除安装出不兼容旧版的风险。
  2. 更新 `src/lib/diagnosticPrivacy.ts`：修正 `workflows → workflow`、补齐 `mcp`/`knowledge`/`mesh`/`vault`/`sandbox`/`fs`/`send-log`/`private-memory`/`chats`/`turns`/`usage`/`journals` 静态路径段及 SSH 诊断允许字段；`electron/main.ts:58,72` 对失败事件按 `WARNING`/`ERROR` 分级记录而非全记 `INFO`。
  3. `electron/engine/manager.ts:405` Windows 端口占用改用语言无关的 `Get-NetTCPConnection` / 精确本地端口解析，兼容中文 Windows 且消除端口前缀误匹配。
- **公共组件与工具收口**：抽取统一 `inputClass`、`Switch`/`ToggleRow`、StatusBar Popover 壳（outside-click + Escape）、Toast、session-run 复合键工具、`isRecord`、`safeLocalStorage`、`isLoopbackHost`；把 `isRememberablePath` 从 `remoteSsh.ts` 拆到轻量模块解除 `appState.ts` 重依赖；逐步替换 `projectStore.ts:130-343` 的 214 行 `any` 块。
- **审慎清理死代码与 i18n**：确认无外部依赖后清理 `mockData.ts`、`DeleteConfirmDialog`、`JobMonitor`、`resourcePanelWidth`、`setApiUrl`/`setWsUrl`、`serverErrorCode`、`reinstallBundledEngineService` 不可达空值分支与 `main.ts` 重复 `path` 导入；`WorkflowDebugPanel` 经产品确认后再决定保留（按需挂载）或移除；对 74–85 个候选死 i18n key 逐项核对动态引用后再删，并分模块将 ~281 处 `lang === 'zh'` 收回 `src/i18n/index.ts`。

---

### Wave 5：巨型模块拆分、仓库卫生与 CI 门禁（持续演进）

> 目标：降低长期演进熵增，把本次踩过的坑固化为自动门禁。

1. **巨型文件按职责拆解**（严格行为等价，配套回归测试）：
   - Engine：`channels/ui.py`（5,078 行）拆分为 `ws.py` / `routes_projects.py` / `routes_sessions.py` / `routes_config.py` / `routes_files.py` / `routes_plugins.py`；`cli/commands.py`（3,354 行）按子命令拆分；`workflows/service.py:_transition`（Ruff C901=93）在建立完整状态转换矩阵测试后拆表驱动 handler；`agent/base_loop.py` 渐进复用 `AgentRunner` 纯组件。
   - UI：`ProvidersPage.tsx`、`SettingsModal.tsx`、`WorkflowWorkspace.tsx`、`AgentPanel.tsx`、`services/api.ts` 按子领域拆分；`electron/engine/manager.ts` 拆分为可执行探测/配置/诊断/生命周期子模块，`electron/remoteSsh.ts` 拆分为命令构建/解析/脚本/状态机子模块；打破 `projectStore` ↔ `workflowStore` 循环依赖，合并 `diagnostics` 与 `engineAuth` 两层 `window.fetch` 拦截器（带请求关联 ID 记录重试最终态）。
2. **CI 门禁渐进收紧**：
   - Engine（`.github/workflows/tests.yml`）：在现有 `ruff check mira_engine mira_server --select F401,F841` 基础上，随 Wave 2/4 清理逐步加入 `F821`、`B039` 及核心 `B` / `ASYNC` 规则。
   - UI（`.github/workflows/test.yml`）：保留现有 `tsc` + Vitest 覆盖率，补充 i18n `en`/`zh` 键一致与占位符检查、真实 `Response` 非 JSON 错误体单测、WS 迟到关闭/错误帧竞态回归单测。
3. **根目录卫生核查**：
   - 核实 `/Users/cwang/Code/mira/~/`（内含 `.mira/`）与 `.medpilot/` 的创建来源与是否含有效数据，先定位未展开 `~` 的脚本/测试根因，再安全归档或清理。

---

## 3. 执行跟踪总表

- **Wave 0（安全 & 配置止血 — 已完成）**：[x] PR-01 Codex TLS ｜ [x] PR-02 钉钉/飞书附件路径 ｜ [x] PR-03 SSRF/Egress 隔离 ｜ [x] PR-04 Electron 外链 & IPC 鉴权 ｜ [x] PR-05 升级参数 & Windows askpass ｜ [x] PR-06 `config.json` 原子锁与开关回归
- **Wave 1（并发 & 阻塞止血 — 已完成）**：[x] PR-07 流式隔离 & 运行时热换 ｜ [x] PR-08 ReadFile 分页 & UI ZIP 限额 ｜ [x] PR-09 `/api/plan` 异步 git 恢复 ｜ [x] PR-10 Fetch 单读 & 双 WS 代际 ｜ [x] PR-11 Electron 状态/Team/askpass/更新 ｜ [x] PR-12 Engine 管理器 & Remote-SSH 取消/超时
- **Wave 2（功能 Bug 收敛 — 已完成）**：[x] PR-13 Engine Agent/Memory/Session/Tools ｜ [x] PR-14 Engine CLI/Channels/Server ｜ [x] PR-15 Provider 隔离 & 重试 ｜ [x] PR-16 UI Store/组件/导出路径/ErrorBoundary ｜ [x] PR-17 Mesh 输入与轮询（合入 `lan-mesh-v1` 前）
- **Wave 3（实测性能优化 — 已完成）**：[x] PR-18 Engine 热路径 & I/O ｜ [x] PR-19 UI 渲染 & PPTX & 主线程诊断
- **Wave 4（去重 & 补丁 & 契约 — 已完成）**：[x] PR-20 Engine 去重 & Hotfix 清理 ｜ [x] PR-21 UI 去重 & 跨仓契约 & i18n
- **Wave 5（架构拆分 & CI）**：[ ] 巨型文件拆分（待 WIP 合并后按单文件独立 PR 渐进推进） ｜ [x] CI 门禁升级 ｜ [x] 根目录 `~/` & `.medpilot/` 溯源清理
