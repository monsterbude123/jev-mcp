# INSTALL — jev-local 判断栈一键装配指南

给人类用户与安装 agent 的完整装配清单。按顺序执行，全部完成约 10 分钟。
前置：Node ≥22、ZCode、可访问的 OpenAI 兼容判断后端（云端网关或 LM Studio）。

## 套件总览（装什么）

| 组件 | 落点 | 作用 |
| --- | --- | --- |
| jev-shim.mjs + launcher | `local-shim/`（本目录，即运行位） | System One 契约 → OpenAI 翻译层 + MCP 入口 |
| ZCode MCP 注册 | `~/.zcode/cli/config.json` | `jev-local` server（12 个 jev_* 工具） |
| `skills/jev-usage` | `~/.agents/skills/` | 调用规约（何时调哪个工具）——**没有它 agent 不会主动触发** |
| `skills/jev-local-stack` | `~/.agents/skills/` | 运维手册（切换/基准/排障） |
| WebFetch 安检 hook | `~/.agents/hooks/` + config.json | PostToolUse 拦截 WebFetch 自动过注入安检 |
| 日志监控 | `~/.zcode/jev-logs/` | JSONL 结构化日志 + errors.jsonl + /diag 端点（shim 自动产出） |

## 方式 A：自动安装（Windows，推荐）

```powershell
cd <本仓库>
powershell -ExecutionPolicy Bypass -File local-shim\install.ps1 -BackendUrl "http://127.0.0.1:33000/v1/chat/completions" -Model "glm-5" -TokenFile "C:\path\to\.env" -TokenVar "key" -Auto
```

`-Auto` 会：复制技能到 `~/.agents/skills/`、安装 hook 脚本、备份并改写 `config.json`（MCP + hook 注册）。不加 `-Auto` 则只打印将执行的改动。
安装后**重开 ZCode 会话**使 MCP 与 hook 生效。

## 方式 B：手动安装

1. **MCP 注册**：在 `~/.zcode/cli/config.json` 的 `mcp.servers` 加入：
```json
"jev-local": {
  "type": "stdio",
  "command": "node",
  "args": ["<本目录>\\local-shim\\jev-local-launcher.mjs"],
  "env": {
    "JEV_PROVIDER": "compatible",
    "JEV_API_BASE_URL": "http://127.0.0.1:8917/",
    "JEV_API_KEY": "local-shim",
    "JEV_MCP_MODEL": "<模型名>",
    "JEV_MCP_REQUEST_TIMEOUT_MS": "300000",
    "JEV_SHIM_UPSTREAM": "<完整 chat/completions URL>",
    "JEV_SHIM_MODEL": "<模型名>",
    "JEV_SHIM_TOKEN_FILE": "<key 文件路径>",
    "JEV_SHIM_TOKEN_VAR": "key"
  },
  "protocolVersion": "legacy",
  "timeoutMs": 360000
}
```
注意：`JEV_API_BASE_URL` 指 shim（端口默认 8917）；`JEV_SHIM_UPSTREAM` 指判断后端；改 shim 端口两处同步。

2. **技能**：`Copy-Item local-shim\skills\jev-usage C:\Users\<你>\.agents\skills\ -Recurse`（jev-local-stack 同理，若尚未安装）。

3. **hook（可选但推荐）**：复制 `local-shim\hooks\jev-webfetch-screen.mjs` 到 `~/.agents/hooks/`，并在 config.json `hooks.events.PostToolUse` 追加：
```json
{"matcher": "WebFetch", "hooks": [{"type": "command", "command": "node \"C:\\Users\\<你>\\.agents\\hooks\\jev-webfetch-screen.mjs\"", "enabled": true, "timeout": 120}]}
```

4. **验证**：`python local-shim\jev-probe.py` → `python local-shim\jev-bench.py --label 安装验收`（13/13 为过）。

## 密钥规范

key 不进会话、不进仓库。放独立文件（`.env` 格式或单行裸 key），路径填入 `JEV_SHIM_TOKEN_FILE`。提交前 `grep -rE "sk-|Bearer sk" .` 自查。

## 诊断与上报

- 运行日志：`~/.zcode/jev-logs/shim.jsonl`（结构化 JSONL，业务错误码 JEVS-xxxx）、`errors.jsonl`（仅错误）
- 实时诊断：`curl http://127.0.0.1:8917/diag`（计数器/最近 10 条错误/运行时长）
- 出问题要报 issue：`python local-shim\jev-diag.py --gh <issue 标题>` 自动汇总最近错误 + 环境信息生成 issue（脱敏：不含 key、不含 state 原文）
