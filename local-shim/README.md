# local-shim — jev 本地判断栈工具链

让本仓库的 jev-mcp（判断工具 + 浏览器侧取样工具）运行在任意 OpenAI 兼容后端上的外挂层。
官方 jev-mcp 本体零改动；`JEV_PROVIDER=compatible` 说的是 TypeSafe 私有 System One
协议而非 OpenAI 兼容协议，本目录的 shim 负责两者之间的翻译。

## 组件

| 文件 | 作用 |
| --- | --- |
| `jev-shim.mjs` | HTTP 适配器（:8917）：System One `{model,state,questions}` ↔ OpenAI `chat/completions`；按题型拆分调用（noul 必须单发）；答案规范化保证过 jev-mcp 校验；响应带 `shim_meta.fallback_defaults` 兜底计数 |
| `jev-local-launcher.mjs` | MCP stdio 入口：shim 不在则拉起，再启动 jev-mcp（入口按运行中的 node 解析，可用 `JEV_MCP_ENTRY` 覆盖） |
| `jev-freeze-check.py` | 生产面一致性与健康门禁（config ↔ 运行态 ↔ 驻留；显存溢出、代码未生效、实验端口残留都会拦）；`--restore` 按配置对齐并重启；`--gpu` 只打显存读数 |
| `jev-shim-selftest.py` | shim 零 GPU 自测（假上游回放固定答案） |
| `jev-bench.py` | `smoke` 13 题冒烟（verify/noul/compare/classify，默认打实验端口 8920，并发 ≤2）；`ds200` 200 题纯数据集 choice 基准（题目与金标取自 13 个公开数据集） |
| `jev-exp-shim.py` | `start` `stop` `status` 在实验端口（8920–8929）起 / 停实验 shim（env 复制自 config，key 不上命令行）；`probe` MCP 全链路冒烟（env 取自 config；12 个判断工具各有内置样例；保持 stdin 打开——裸管道 EOF 会让 server 静默退出） |
| `jev-telemetry.py` | `audit` 判断质量遥测与交叉复核；`diag` 运行诊断报告（可贴 issue） |
| `jev_hostops.py` | 共享模块：端口监听 / 进程名 / 结束进程 / 显存读数（Windows 与 POSIX 各一套；**不是入口脚本**） |
| `hooks/jev-webfetch-screen.mjs` | 抓取分诊 hook：外部内容进上下文前先过一道判断——注入则拦截，并回答「这页值不值得深读」；`--self-test` 纯本地断言路由分支 |
| `hooks/pre-commit` + `hooks/pre-commit-scan.py` | 入库扫描：本机路径 / 用户名 / 主机名 / 私有 token；激活方式见文件头 |

**跨平台**：`.mjs` 是运行时（Node ESM ≥ 18），`.py` 是运维与评测（Python 3.10+，只用标准库）。
Windows / macOS / Linux 都跑得起来；唯一的平台限定是「每进程显存计数器」只有 Windows 有，
别的平台该读数返回「不可核对」而不是假数。

## 装配（没有一键安装脚本）

**先装包**：本包提供全局命令 `jev-mcp`；若机器上已装过提供同名命令的其它包，npm 会以 EEXIST 拒掉，
加 `--force` 或先卸掉那个包即可。**注意**：npm 上裸名 `jev-mcp` 是**别人的包**——要用就写全作用域名
（`npx @monsterbude/jev-mcp`），别让 npx 去解析裸名。
```bash
npm i -g @monsterbude/jev-mcp --force
```

装配要改宿主配置与全局目录，按下面三步来，每步的内容都能人眼核对：

```bash
# ① MCP 注册：ZCode config.json → mcp.servers（先备份该文件）
#    command: node, args: [<本目录>/jev-local-launcher.mjs],
#    env: JEV_PROVIDER=compatible, JEV_API_BASE_URL=http://127.0.0.1:8917/,
#         JEV_API_KEY=local-shim, JEV_MCP_MODEL=<模型名>, 同款 JEV_SHIM_* 四项
# ② 抓取安检 hook：config.json → hooks.events.PostToolUse
#    matcher 是大小写敏感的真实工具名正则，command 指向 <宿主钩子目录>/jev-webfetch-screen.mjs
# ③ 重开宿主会话（配置改动会让当前会话的 MCP 连接断开，连接会自行重连）
```

## 两条自检命令（判「装没装 / 工具在不在」，不看宿主 UI）

```bash
# ① 内核装没装 + 解析到哪一份（source=package-self 表示就在本包里）
node local-shim/jev-local-launcher.mjs --print-entry
# entry=... exists=true|false source=package-self|global-own|global-upstream|env shim=running|not-running

# ② 判断工具在不在（走与宿主同一套 MCP 协议）
python local-shim/jev-exp-shim.py probe --tool tools
# tools/list returned in 0.4 s | 判断工具 + 浏览器侧取样工具（个数以 tools/list 实际输出为准）
```

**会话里看不到工具 ≠ 没装**：那是会话级原因（宿主在会话启动时连接失败，或改过配置后没重开会话）。


## 浏览器侧取样工具的环境变量（`jev_browse` / `jev_browse_batch`）

这两个工具与其它工具走**同一条**判定接线（同一个 `JEV_PROVIDER` / `JEV_API_BASE_URL` / `JEV_API_KEY`，
判定后端不变），只是多出取样与并发相关的部署参数。全部可以按调用覆盖：

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `JEV_BROWSE_CHANNEL_URL` | 无 | 浏览器通道基址（**由使用者自己起的无鉴权实例**）。取样优先走它；未配置时退化为普通 HTTP 取页（静态快照，不执行 JS）。每次调用可用 `channel_url` 覆盖。 |
| `JEV_BROWSE_CONCURRENCY` | `4` | 一次 `jev_browse_batch` 同时跑几个目标。 |
| `JEV_BROWSE_MAX_OUTPUT_CHARS` | `80000` | 批量聚合输出的总字符上限；超出时截断并在输出里标注丢了多少。 |
| `JEV_BROWSE_TIMEOUT_MS` | `60000` | 批量里每个目标的独立超时。 |
| `JEV_BROWSE_MAX_ACTIONS` | `10` | 单个 `jev_browse` 目标默认最多做几步动作。 |

浏览器通道协议（通道由使用者自建，**不得指向宿主内置 Browser 的鉴权端口**——401 是安全边界，不绕）：

```bash
POST {channel}/facts   {"url": "..."}                    -> {"facts": {...}}
POST {channel}/act     {"url": "...", "action": {...},   -> {"ok": true, "facts": {...}}
                        "goal": "..."}
```
## 快速用

```bash
# 起 shim（env 四项指向上游；key 走本地文件，不写在命令行里）
JEV_SHIM_UPSTREAM="<OpenAI 兼容的 chat/completions URL>" \
JEV_SHIM_TOKEN_FILE="<本地 key 文件>" JEV_SHIM_TOKEN_VAR="key" \
JEV_SHIM_MODEL="<模型名>" node jev-shim.mjs

# 验收（生产冒烟必须显式给生产端口；改了 shim 代码先跑自测）
python jev-freeze-check.py
python jev-shim-selftest.py
python jev-exp-shim.py probe --tool jev_screen
python jev-bench.py smoke --endpoint http://127.0.0.1:8917/ --allow-production-port --label <后端名>
```

详细契约、坑案、运维手册：见使用方机器上的 `~/.agents/skills/jev-local-stack/`
（技能本体在 https://github.com/monsterbude123/holy-agents-kits 的 `skills/jev-local-stack/`）。
本目录不含任何密钥；key 走本地文件（shim 支持 KEY=VALUE 的 .env）。
