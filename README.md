# Infra Sentinel

**中文** · [English](#english)

当前源码版本为 **2.6.0**。各平台的已发布安装包见下方链接。

macOS 稳定版 [2.6.0](https://github.com/glenzli/infra-sentinel/releases/tag/v2.6.0) · Windows 预览版 [2.2.0-beta.1](https://github.com/glenzli/infra-sentinel/releases/tag/v2.2.0-beta.1) · [更新日志](CHANGELOG.md)

Infra Sentinel 是一个本地桌面监控工具，用于查看网络流量、AI 客户端用量、本机资源、远端主机和服务状态。各类数据按来源和单位分别展示。

Windows 原生日常预览版提供 x64 安装包：支持桌面与托盘、AI 用量、基础系统资源、上游状态、SSH 远端监控和 Infra Protocol Named Pipe 消费端。下载、构建、验证与接入条件见 [Windows 日常版](docs/windows.md)。Linux 桌面发布排在 Windows 之后。

![Infra Sentinel 中文概览](assets/overview-zh.png)

> 截图使用匿名演示数据，不含真实主机名、IP、账户、路径或项目内容。

## 支持范围

- **本机网络**：Mihomo / Clash Meta 兼容内核的连接、域名和代理路径归因。
- **AI 用量**：Codex 桌面端与 CLI、OpenCode Desktop、DSH（DeepSeek Harness）、Antigravity、Antigravity IDE / CLI，以及已接入的 Infer Runtime。
- **本机资源**：CPU、内存压力、Swap、磁盘吞吐、IOPS、容量、温度压力，以及尽力而为的 App 磁盘 I/O 归因。macOS 自动探测已安装的 `smartctl`，有可读 NVMe SMART 数据时补充 SSD 温度、寿命已用比例和累计读写量；每 10 分钟读取，不自动安装或提权。
- **远端主机**：通过本机 `~/.ssh/config` Host 别名读取 Linux 网卡统计；可选接入 Xray 用户逻辑流量。
- **上游状态**：OpenAI、Claude、DeepSeek、Kimi / Moonshot 和 Cursor 的公开官方状态页。DeepSeek 按 FlashDuty 的状态数据结构读取，兼容分段响应。
- **本地设施**：通过 [Infra Protocol](https://github.com/glenzli/infra-protocol) 发现 Infer Runtime 和兼容旧版状态协议的 PCP Runtime。

## 使用方式

启动 App 后，应用会管理本地采样进程；关闭主窗口后继续驻留菜单栏。首次启动会创建：

```text
~/Library/Application Support/Infra Sentinel/config.toml
```

概览右上角的 Memory 快捷入口可直接打开本机 Memory Console（`http://127.0.0.1:4318/`）。

Mihomo 自动发现 Clash Verge 当前用户的 Unix 控制套接字和旧版套接字路径。远端 VPS 在设置中填写已存在于 `~/.ssh/config` 的 Host 别名。App 只记录别名。

```sshconfig
Host edge-a
  HostName vps.example.com
  User root
  IdentityFile ~/.ssh/id_ed25519
```

Xray 用户统计为可选功能。每个客户端需要独立的 `email` 标签，StatsService 应只监听远端回环地址。

## AI 用量统计

Codex 用量从本机 rollout JSONL 中读取每次请求的 `last_token_usage` 增量，不使用 `threads.tokens_used` 计算。统计会排除 fork 回放和跨文件重复记录。持久化数据只包含聚合用量、解析状态和去重标记，不包含任务内容。AI 用量总览按会话的 `originator` 与隔离回执中的调用方名称合并统计 Codex Token，支持今日、近 7 天、近 30 天和全部历史。缺少调用方信息的历史用量列为未标明。

不落常规会话或使用临时状态目录的 Codex / AGY CLI 调用，以及尚未被其他来源统计的 Claude Code 调用，可由外层运行器提交[最小数字用量回执](docs/cli-usage-receipts.md)。回执独立记账，按稳定尝试编号去重，重启后保留，并保存模型、完成时间、计数、哈希编号及可选的 Codex 调用方名称。Claude Code 提供新会话终态的逐模型计数转换，包含缓存读取与写入，保留原生模型名，并使用独立的 API 参考价；缓存写入缺少有效期费率时保留未估价。此入口需要运行器显式接入，不自动发现调用，也不要重复提交已有来源记录的调用；不依赖遥测，不推算速度。

外部 Codex app-server 客户端可以通过 `initialize.clientInfo.name` 声明稳定的调用方名称。普通会话自动读取其创建来源，运行器也可以接入 `infra-sentinel-codex-app-server --isolated`，在独立的 stdio 调用完成每个可核验轮次时自动提交回执。[调用方识别与接入方式](docs/cli-usage-receipts.md#codex-app-server-callers)。

隔离的 Codex app-server 和 AGY 运行可在结束时调用[原生回执入口](docs/cli-usage-receipts.md#post-run-callbacks-for-codex-app-server-and-agy)。运行器传入原始完成时间和稳定尝试编号。排队后可按命令编号查询入账、重复或身份冲突结果，命令回执过期后仍可按尝试编号查询账本。

内置 API 参考价目录涵盖 11 家主要厂商的 130 个型号与别名，保留按日期、请求长度和服务价档划分的 274 个价格区间。估价依赖已知型号和适用条件；缺少请求长度、峰谷时段或缓存费率的部分保留未估价。流速诊断不展示不足两个输出 Token 或不足 250 ms 的客户端交付窗口；首 Token 延迟与用量计数独立保留。

回执采用共用的适用日期价格目录。AGY 的已知推理强度后缀会匹配基础模型参考价，例如 `gemini-3.8-flash-high` 对应 `gemini-3.8-flash`；精确变体价目优先，原始模型名保留。缺少必要缓存细分的用量不估价，输出中的推理 Token 不重复相加。

DSH（DeepSeek Harness）从 `~/.dsh/sessions`（或 `$DSH_HOME/sessions`）只读解析 v4 JSONL / Zstd 会话中的供应商用量，每分钟检查一次。统计包含输入、输出、缓存和按模型、自然日、小时的历史；同次调用的流式与最终报告只计一次，重试单独计数，明确的继承前缀不重复计入。旧会话按事件时间归档，不按文件修改时间计入今日。不会读取凭据或保留对话正文，也不推测模型价格别名。压缩日志在 Python 3.14+ 上直接支持；较早 Python 可安装 `.[dsh]`。

AI 用量页按模型显示流速与首 Token 延迟；不展示轮次平均或请求平均。Codex 日志提供有效计时时可单独显示首输出等待，沿用约 20 秒采集间隔；缺少流式计时的样本不显示速度。已有账本无需重建，可读取的旧日志会分批补齐各模型计时，不重复累计 Token。

可选启用 [Codex 本机请求遥测](docs/codex-telemetry.md)，显示扣除同一次请求首 Token 等待的“估算流速”，以及该请求的“首 Token 延迟”。估算明确标注，计时缺失、非法或剩余不足 250 ms 时不显示，不视为服务端解码速度。接收器仅监听经认证的回环端点，按同会话、精确模型的成功发送与完成事件配对；只保留受限数值样本，原始遥测正文不落盘。无法可靠配对时不推算速度，用量账本继续使用原有 rollout 来源。

DSH 与 Antigravity 有有效流式计时时显示客户端流速，并配对同一次请求的首 Token 延迟；缓冲可能影响数值，不能当作服务端纯解码速度。OpenCode 或其他只有轮次计时的来源，只显示来源记录的首输出等待，不用整轮均值推测流速。缺少可靠起止时保持缺失，不改动 Token 用量账本。

每个客户端按精确模型名独立保留最新有效样本；切换模型不会覆盖其他模型的速度。用量总览和模型分析只显示所选时段内的速度样本。悬停或聚焦可查看来源、模型和记录时间；计算口径集中在「口径与估算」。尚未完成的轮次不替换已有记录。

图表显示本机记录到的原始 Token，不是 Codex 账户额度或账单。API 参考价值按模型的输入、缓存输入、缓存写入和输出价格换算。价格目录来自独立的 [api-price](https://github.com/glenzli/api-price) Release：Agent 每日检查一次，遇到没有精确价格的模型时至多每六小时补查一次，也可在设置中手动检查。下载内容会校验大小、结构和 SHA-256；失败时继续使用最后一个有效版本或 App 内置目录。检查请求不包含本机模型 ID 或用量。Antigravity 精确模型价优先；有限后缀可采用标明的本体参考估算，保留原始模型名。`-trial`/`-trail` 标为“试用”，`-free` 标为“免费版”，与 `-n` 等“疑似灰度”分开提示与计数；这些提示和模型计数仅包含所选时间范围内该来源实际有用量的模型；选择“全部”时显示累计历史。名称中的试用或免费不代表 API 参考价值为零，实际扣费以供应商为准。未知本体、未支持后缀以及不适用日期仍保持未计价。

“Agent 活动”默认每个来源一行摘要，展开后以双列排列指标，并保留当前选择的展开状态。长说明通过 ⓘ 悬停或键盘聚焦查看；浮层支持方向键滚动和 Esc 关闭。

所有资源页共用紧凑页头，将统计周期、状态和操作合在一起。概览将异常与恢复入口并入健康卡；AI 所选时段总量并入图表标题，网络账单与观测链路合为一张卡。Tab 使用单行标题，时间范围与显示方式相邻，窄窗口自动换行。告警标题直接可见，证据按需展开；严重告警默认展开，刷新保留展开选择。

当日用量按小时展示。有时间戳的来源按事件时间归桶；只提供累计值的来源按采样差分归桶。无法定位的起始余额归入统计开始所在小时，并标记为估算。跨日后按自然日汇总。

![Infra Sentinel AI 用量](assets/ai-usage-zh.png)

*按 Codex 调用方统计、当日 Token 小时桶与本地 API 参考价值，图中为匿名演示数据。*

从旧版本升级时，Agent 会先备份旧 SQLite 和 Codex 检查点，重建当前仍可见的 Codex 历史，再替换旧的 Codex 指标。已记入聚合账本的历史不受后续删除任务影响；其他机器和升级前已删除的任务无法补录。

已有 Codex JSON 账本会导入增量 SQLite 检查点，保留日期、用量、文件偏移与去重标记。原 JSON 留作迁移快照。后续采集只提交本轮变化。

如需核对本机仍可见的 Codex JSONL，可从源码运行只读审计：

```sh
PYTHONPATH=src python3 -m infra_sentinel.cli.codex_usage_audit \
  --from 2026-08-22 --to 2026-08-23 --timezone Asia/Shanghai
```

## 诊断历史

概览中的诊断入口汇总采集来源、网络、本机资源、本地设施和上游状态的异常。历史页按时间和类别查看首次发现、级别变化与确认恢复。距最后一次有效观测满 7 天后，异常会从「待确认异常」移到「长期未观测」。只有新的有效观测才能确认恢复。重复采样和 App 重启沿用同一条异常记录。

诊断历史从启用后开始记录，最多保留 30 天和 10,000 条事件。记录仅包含固定原因、级别、来源标识和观测时间，不保存原始错误、任务内容或请求参数，也不自动判定跨资源因果关系。

诊断页汇总所选时间范围内反复出现的上游状态页读取失败。Dev Mesh Observer 的实时采集已退役，留存的历史事件仍可查询。容量紧张时，优先保留严重事件及其他诊断记录。

其他 Agent 可通过只读 JSON 查询获得同一份记录：

```sh
PYTHONPATH=src python3 -m infra_sentinel.cli.diagnostics --hours 24 --limit 50
```

打包后的 `infra-agent --diagnostics` 也可查询已有状态；查询不启动采集、不创建缺失的历史库。过滤参数、覆盖范围和时间语义见 [诊断接口](docs/diagnostics.md)。

## 安装与构建

Windows x64 用户可从 [2.2.0-beta.1 预发布版](https://github.com/glenzli/infra-sentinel/releases/tag/v2.2.0-beta.1) 下载安装程序和 SHA-256 校验文件。安装包未签名，包含 Agent 和 WebView2 引导程序；无需另装 Python、Node.js 或 Rust。已知限制见 [Windows 日常版](docs/windows.md)。

在 GitHub 下载 macOS 2.6.0 的 Apple Silicon App ZIP 和 SHA-256 校验文件。升级时退出旧 App，替换 App 后重新打开。配置和历史保存在应用数据目录。[GitHub 2.6.0](https://github.com/glenzli/infra-sentinel/releases/tag/v2.6.0) · [GitLab 2.5.0 存档](https://gitlab.com/glenzli/infra-sentinel/-/releases/v2.5.0)

当前桌面包支持 macOS 13+。预编译 App 使用 ad-hoc 签名，未经 Apple 公证；首次启动如被 macOS 拦截，可右键选择“打开”，或在“系统设置 → 隐私与安全性”中确认。

从 Traffic Sentinel 1.0.0 升级时，macOS 会把 Infra Sentinel 识别为独立 App。首次启动仅在新版配置不存在时复制旧的 `Traffic Sentinel/config.toml`；旧目录不会被删除，v1 的历史采样也不会导入新版指标库。

从源码构建需要 Xcode Command Line Tools、Rust、Node.js LTS、Python 3.11+ 与 PyInstaller：

```sh
git clone git@github.com:glenzli/infra-sentinel.git
cd infra-sentinel
python3 -m pip install . pyinstaller
./bin/build-desktop-app.sh
open "ui/src-tauri/target/release/bundle/macos/Infra Sentinel.app"
```

## 数据与隐私

采集为只读操作：不抓包，不采集或保存提示词、响应、项目文件和凭据，也不修改代理或远端服务配置。上游状态检查只访问供应商的公开状态页。

本地状态保存在：

```text
~/Library/Application Support/Infra Sentinel/state/
```

状态数据可能包含聚合域名、模型名、Xray 客户端标签和用户设置的显示名。默认情况下，采集、存储和分析均在本机完成。

实现与架构说明见 [docs](docs/)、[ROADMAP.md](ROADMAP.md) 和 [设施发现说明](docs/facility-discovery.md)。

## 开发验证

```sh
python3 -m unittest discover -s tests -v
cd ui && npm run build
cd src-tauri && cargo test --offline
```

---

## English

[中文](#infra-sentinel)

The current source version is **2.6.0**. The links below point to the published installers for each platform.

macOS stable [2.6.0](https://github.com/glenzli/infra-sentinel/releases/tag/v2.6.0) · Windows preview [2.2.0-beta.1](https://github.com/glenzli/infra-sentinel/releases/tag/v2.2.0-beta.1) · [Changelog](CHANGELOG.md)

Infra Sentinel is a local desktop monitor for network traffic, local AI-client usage, host resources, remote hosts, and service status. Each source keeps its own units and accounting method.

A native Windows daily-use preview is available as an x64 installer, covering the desktop/tray, AI usage, basic host resources, provider status, SSH monitoring and an Infra Protocol Named Pipe consumer. See the [Windows download and capability notes](docs/windows.md). Windows takes priority over the Linux desktop release.

![Infra Sentinel overview](assets/overview-en.png)

### Supported sources

- **Local network**: connection, domain, and proxy-route attribution from Mihomo / Clash Meta-compatible cores.
- **AI usage**: Codex desktop and CLI, OpenCode Desktop, DSH (DeepSeek Harness), Antigravity, Antigravity IDE / CLI, and connected Infer Runtime instances.
- **Host resources**: CPU, memory pressure, swap, disk throughput, IOPS, capacity, thermal pressure, and best-effort per-app disk I/O attribution on macOS.
- **Remote hosts**: Linux interface counters through an existing SSH Host alias, with optional Xray per-user logical traffic.
- **Provider status**: public status pages for OpenAI, Claude, DeepSeek, Kimi / Moonshot, and Cursor. The DeepSeek parser identifies FlashDuty status records by structure and handles split responses.
- **Local facilities**: Discover Infer Runtime and PCP Runtime's legacy status service through [Infra Protocol](https://github.com/glenzli/infra-protocol).

### Running the app

The app manages the local sampling process and remains in the menu bar after its main window closes. On first launch it creates:

```text
~/Library/Application Support/Infra Sentinel/config.toml
```

The Memory shortcut in the overview opens the local Memory Console at `http://127.0.0.1:4318/`.

The app discovers the current user's Clash Verge Unix control socket and legacy Mihomo socket paths automatically. Configure remote hosts with an existing `~/.ssh/config` Host alias. Infra Sentinel stores only the alias. Xray user statistics are optional and require a separate `email` label for each client. StatsService should listen only on the remote loopback interface.

### AI usage accounting

Codex usage is calculated from per-request `last_token_usage` increments in local rollout JSONL. `threads.tokens_used` is not used. Fork replay and duplicate records across files are removed. The persistent ledger contains aggregate usage, parser state, and deduplication markers, but no task content. The AI usage overview combines session originators and isolated Codex receipt caller names across the selected calendar range. History without caller metadata remains unlabelled.

Codex/AGY CLI runs without persistent sessions or using temporary state, and otherwise uncollected Claude Code runs, can submit [minimal numeric usage receipts](docs/cli-usage-receipts.md) through their outer runner. A separate ledger deduplicates stable attempt identities across retries and restarts, retaining model, completion time, counters, hashed identity and an optional Codex caller name. The Claude Code adapter converts fresh-session terminal counts per native model, including cache reads and writes, with dedicated dated API references. Cache writes without a known TTL tariff remain unpriced. This requires explicit runner integration; calls are not auto-discovered. Do not resubmit calls already counted by another source. Receipts need no telemetry and do not infer speed.

External Codex app-server clients can declare stable names through `initialize.clientInfo.name`. Ordinary rollouts expose their recorded thread origin. Runners can launch independent stdio calls through `infra-sentinel-codex-app-server --isolated` to queue receipts automatically for each reconciled terminal turn. [Caller attribution and integration](docs/cli-usage-receipts.md#codex-app-server-callers).

Outer runners can invoke [native post-run callbacks](docs/cli-usage-receipts.md#post-run-callbacks-for-codex-app-server-and-agy) for isolated Codex app-server and AGY runs. Use the command ID to check queued delivery and its result. The original attempt ID looks up the durable receipt after the command reply expires.

The bundled API reference catalog covers 130 model IDs and aliases across 11 major providers, with 274 dated or qualified price periods. Estimates require the applicable model, request length and service band; missing context, peak/off-peak or cache tariffs remain unpriced. Stream diagnostics omit client delivery windows below 250 ms or with fewer than two output tokens, independently of first-token latency and token accounting.

Receipts use the shared dated price catalog. Known AGY effort suffixes use a base-model reference when no exact variant price exists: `gemini-3.8-flash-high` maps to `gemini-3.8-flash` while preserving the original name. Missing required cache breakdowns remain unpriced, and reasoning already included in output is not added again.

Optional [local Codex telemetry](docs/codex-telemetry.md) shows an explicitly estimated stream rate excluding first-token waiting, paired with the same request's first-token delay. Estimates are omitted for missing/invalid timing or residual windows below 250 ms; they are not server decoding speed. The authenticated loopback receiver retains bounded numerical samples, discards raw telemetry, and leaves usage accounting independent. Missing or ambiguous send/completion pairs never produce a speed.

DSH (DeepSeek Harness) reads provider usage from local v4 JSONL / Zstd sessions under `~/.dsh/sessions` (or `$DSH_HOME/sessions`), checked once a minute. It includes input, output, cache, model, daily and hourly history. Final usage replaces streaming reports for the same attempt; retries count separately and explicit inherited prefixes are excluded. Historical usage follows event timestamps, not file modification time. Credentials and transcript content are not retained, and model-price aliases are not inferred. Compressed logs work with Python 3.14+; earlier Python versions can install `.[dsh]`.

When Codex logs provide usable timing metadata, AI usage can show each model's latest recorded first-output delay. Completed samples update on the existing roughly 20-second collection interval. Samples without stream timing do not show a speed; no turn average is used as a fallback. Existing ledgers backfill optional timing without rebuilding or replaying Token increments.

AI views show stream rate and first-token delay, without turn or request averages. DSH and Antigravity pair client stream rate with first-output delay from the same request. Buffering can inflate stream rates; they are not server decoding speed. OpenCode or other sources with only turn timing show the reported first-output wait without inferring a stream rate. Missing timing stays absent and never changes Token accounting.

Each client keeps the latest usable sample independently for each exact model ID. Switching models preserves the other models' rates. Usage overview and model analysis only show performance samples recorded in the selected time range. Hover or focus reveals the source, model and recording time; calculation notes live in Methods & estimates. Unfinished turns do not replace completed samples.

Charts show raw Tokens recorded on this machine, not Codex account quota or billing. API reference value is calculated from model-specific input, cached-input, cache-write, and output prices. The price catalog comes from independent [api-price](https://github.com/glenzli/api-price) Releases. The Agent checks daily, checks at most every six hours when an exact model price is missing, and also offers a manual check in Settings. Downloads are validated for size, structure, and SHA-256; failures retain the last valid or bundled catalog. Update requests contain no local model IDs or usage. Antigravity exact prices take priority; bounded suffixes may use labeled base-model estimates while preserving raw IDs. `-trial`/`-trail` are labeled Trial and `-free` Free tier, separately from suspected rollouts such as `-n`. Annotations and model counts include only models with usage from that provider in the selected range; All uses cumulative history. These name markers do not imply zero API reference value or establish actual charges. Unknown bases, unsupported suffixes and unavailable usage dates remain unpriced.

Agent activity starts with one summary row per provider. Expanded metrics use two compact columns and retain the current expansion choices. Hover or focus ⓘ to read explanations; arrow keys scroll long hints and Esc closes them.

Resource pages share a compact header for session, status and actions. The overview places diagnostic history in the health card; AI range totals appear in chart headings, and network billing shares a card with the observation path. Single-line tabs and adjacent range/measure controls wrap in narrow windows. Attention titles stay visible, with evidence available on demand; critical evidence starts open and refreshes retain disclosure choices.

The current day is displayed in hourly buckets. Timestamped sources use event time; cumulative-only sources use sampled deltas. An opening balance that cannot be located is assigned to the statistics-start hour and marked as estimated. Older data is summarized by calendar day.

![Infra Sentinel AI usage](assets/ai-usage-en.png)

*Codex caller totals, hourly Token buckets and local API reference value for the current day, using anonymous demo data.*

When upgrading from the legacy accounting format, the Agent backs up the old SQLite store and Codex checkpoints, rebuilds the Codex history still visible on this machine, and replaces the old Codex metrics. History already captured in the aggregate ledger remains after a task is deleted. Data from other machines and tasks deleted before the upgrade cannot be recovered.

The Agent imports existing Codex JSON ledgers into an incremental SQLite checkpoint, preserving aggregates, file offsets, and exact deduplication. The JSON is retained as a migration snapshot while sampling commits changed records.

To audit the Codex JSONL still visible on this machine:

```sh
PYTHONPATH=src python3 -m infra_sentinel.cli.codex_usage_audit \
  --from 2026-08-22 --to 2026-08-23 --timezone Asia/Shanghai
```

### Diagnostic history

The overview links to a unified history of collection, network, host, facility, and upstream conditions. Filter first observations, severity changes, and confirmed recoveries by time and category. After seven days without a confirming observation, a condition moves from the pending list to **Long observation gaps**. A fresh observation is required to confirm recovery. Repeated samples and app restarts preserve the identity of an unresolved condition.

History starts when collection is enabled and retains up to 30 days and 10,000 events. Records contain fixed reasons, severity, source identity, and observation time; they exclude raw errors, task content, and request parameters. Concurrent events do not establish causality.

The desktop groups repeated failures to read upstream status pages in the selected range. Dev Mesh Observer live monitoring has retired, and its retained events remain available in diagnostic history. Retention prioritizes critical transitions and other diagnostic events under row pressure.

Local agents can query the same records as read-only JSON:

```sh
PYTHONPATH=src python3 -m infra_sentinel.cli.diagnostics --hours 24 --limit 50
```

The packaged `infra-agent --diagnostics` also reads existing state without starting collection or creating a missing journal. See [the diagnostic interface](docs/diagnostics.md) for filters, coverage, and time semantics.

### Build

Windows x64 users can download the unsigned installer and SHA-256 checksum from the [2.2.0-beta.1 pre-release](https://github.com/glenzli/infra-sentinel/releases/tag/v2.2.0-beta.1). It bundles the Agent and WebView2 bootstrapper; Python, Node.js and Rust are not required. See the [Windows notes](docs/windows.md) for preview limits.

Download the macOS 2.6.0 ZIP and SHA-256 checksum for Apple Silicon from GitHub. To upgrade, quit the running app, replace the app bundle and reopen it. Configuration and history live in the application data directory. [GitHub 2.6.0](https://github.com/glenzli/infra-sentinel/releases/tag/v2.6.0) · [GitLab 2.5.0 archive](https://gitlab.com/glenzli/infra-sentinel/-/releases/v2.5.0)

The desktop package supports macOS 13+. Prebuilt apps use ad-hoc signing and are not notarized by Apple. Building from source requires Xcode Command Line Tools, Rust, Node.js LTS, Python 3.11+, and PyInstaller:

When upgrading from Traffic Sentinel 1.0.0, macOS treats Infra Sentinel as a separate app. On first launch it copies the old `Traffic Sentinel/config.toml` only when no Infra Sentinel configuration exists. The legacy directory is retained, and v1 sample history is not imported into the new metric store.

```sh
git clone git@github.com:glenzli/infra-sentinel.git
cd infra-sentinel
python3 -m pip install . pyinstaller
./bin/build-desktop-app.sh
open "ui/src-tauri/target/release/bundle/macos/Infra Sentinel.app"
```

### Data and privacy

Collection is read-only. Infra Sentinel does not capture packets or retain prompts, responses, project files, or credentials. It does not change proxy or remote-service configuration. Provider-status checks access only public status pages.

Local state is stored under:

```text
~/Library/Application Support/Infra Sentinel/state/
```

It may include aggregated domains, model names, Xray client labels, and user-defined display names. Collection, storage, and analysis run locally by default.

Implementation and architecture notes are under [docs](docs/), [ROADMAP.md](ROADMAP.md), and [facility discovery](docs/facility-discovery.md).

### Development checks

```sh
python3 -m unittest discover -s tests -v
cd ui && npm run build
cd src-tauri && cargo test --offline
```
