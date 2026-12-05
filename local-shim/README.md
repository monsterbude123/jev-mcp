# local-shim — jev 本地判断栈工具链

让本仓库的 jev-mcp（12 个判断工具）运行在任意 OpenAI 兼容后端上的外挂层。
官方 jev-mcp 本体零改动；`JEV_PROVIDER=compatible` 说的是 TypeSafe 私有 System One
协议而非 OpenAI 兼容协议，本目录的 shim 负责两者之间的翻译。

## 组件

| 文件 | 作用 |
| --- | --- |
| `jev-shim.mjs` | HTTP 适配器（:8917）：System One `{model,state,questions}` ↔ OpenAI `chat/completions`；按题型拆分调用（noul 必须单发）；答案规范化保证过 jev-mcp 校验；响应带 `shim_meta.fallback_defaults` 兜底计数 |
| `jev-local-launcher.mjs` | MCP stdio 入口：shim 不在则拉起，再启动 jev-mcp（入口按运行中的 node 解析，可用 `JEV_MCP_ENTRY` 覆盖） |
| `jev-probe.py` | MCP 全链路冒烟测试（env 取自 config；12 工具各有内置样例；保持 stdin 打开——裸管道 EOF 会让 server 静默退出） |
| `jev-bench.py` | 13 题冒烟（verify/noul/compare/classify）：默认打实验端口 8920，并发 ≤2，连续 2 题失败自动中止 |
| `jev-ds200.py` | 200 题纯数据集 choice 基准（题目与金标取自 13 个公开数据集） |
| `jev-exp-shim.py` | 在实验端口（8920–8929）起 / 停实验 shim；env 复制自 config，key 不上命令行 |
| `jev-freeze-check.py` | 生产面一致性与健康门禁（config ↔ 运行态 ↔ 驻留；显存溢出、代码未生效、实验端口残留都会拦） |
| `jev-shim-selftest.py` | shim 零 GPU 自测（假上游回放固定答案） |
| `hooks/pre-commit-scan.py` | 入库扫描：本机路径 / 用户名 / 主机名 / 私有 token；激活方式见文件头 |

## 快速用

```bash
# 起 shim（env 四项指向上游；key 走本地文件，不写在命令行里）
JEV_SHIM_UPSTREAM="<OpenAI 兼容的 chat/completions URL>" \
JEV_SHIM_TOKEN_FILE="<本地 key 文件>" JEV_SHIM_TOKEN_VAR="key" \
JEV_SHIM_MODEL="<模型名>" node jev-shim.mjs

# MCP 注册（ZCode config.json → mcp.servers）
# command: node, args: [<本目录>/jev-local-launcher.mjs],
# env: JEV_PROVIDER=compatible, JEV_API_BASE_URL=http://127.0.0.1:8917/,
#      JEV_API_KEY=local-shim, JEV_MCP_MODEL=<模型名>, 同款 JEV_SHIM_* 四项

# 验收（生产冒烟必须显式给生产端口；改了 shim 代码先跑自测）
python jev-freeze-check.py
python jev-shim-selftest.py
python jev-probe.py
python jev-bench.py --endpoint http://127.0.0.1:8917/ --allow-production-port --label <后端名>
```

详细契约、坑案、运维手册：见使用方机器上的 `~/.agents/skills/jev-local-stack/`。
本目录不含任何密钥；key 走本地文件（shim 支持 KEY=VALUE 的 .env）。
