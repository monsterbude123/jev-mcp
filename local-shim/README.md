# local-shim — jev 本地判断栈工具链

让本仓库的 jev-mcp（12 个判断工具）运行在任意 OpenAI 兼容后端上的外挂层。
官方 jev-mcp 本体零改动；`JEV_PROVIDER=compatible` 说的是 TypeSafe 私有 System One
协议而非 OpenAI 兼容协议，本目录的 shim 负责两者之间的翻译。

## 组件

| 文件 | 作用 |
| --- | --- |
| `jev-shim.mjs` | HTTP 适配器（:8917）：System One `{model,state,questions}` ↔ OpenAI `chat/completions`；按题型拆分调用（noul 必须单发）；答案规范化保证过 jev-mcp 校验；响应带 `shim_meta.fallback_defaults` 兜底计数 |
| `jev-local-launcher.mjs` | MCP stdio 入口：shim 不在则拉起，再启动 jev-mcp |
| `jev-probe.py` | MCP 全链路冒烟测试（保持 stdin 打开——裸管道 EOF 会让 server 静默退出） |
| `jev-bench.py` | 13 题固定质量基准（verify/noul/compare/classify），换后端跑同一套出 A/B 对比 |

## 快速用

```bash
# 起 shim（env 三项指向上游）
JEV_SHIM_UPSTREAM="http://127.0.0.1:33000/v1/chat/completions" \
JEV_SHIM_TOKEN_FILE="C:\path\to\.env" JEV_SHIM_TOKEN_VAR="key" \
JEV_SHIM_MODEL="glm-5" node jev-shim.mjs

# MCP 注册（ZCode config.json → mcp.servers）
# command: node, args: [<本目录>/jev-local-launcher.mjs],
# env: JEV_PROVIDER=compatible, JEV_API_BASE_URL=http://127.0.0.1:8917/,
#      JEV_API_KEY=local-shim, JEV_MCP_MODEL=<模型名>, 同款 JEV_SHIM_* 三项

# 验收
python jev-probe.py
python jev-bench.py --label <后端名>
```

详细契约、坑案、运维手册：见使用方机器上的 `~/.agents/skills/jev-local-stack/`。
本目录不含任何密钥；key 走本地文件（shim 支持 KEY=VALUE 的 .env）。
