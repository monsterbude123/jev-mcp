# 浏览器侧取样 + 判定：实现与验收证据

- 日期：2026-12-17
- 仓：`monsterbude123/jev-mcp`（本地工作树 `jev-mcp`，基线 `316dfaa`，版本 `0.15.0-fork.9`）
- 本阶段范围：**只实现 + 只取证**。不 push、不 publish、不打 tag、不改版本号、不动 kits 仓。

## 一、改动清单

| 文件 | 改动 |
| --- | --- |
| `src/browse.ts` | 新增。取样（浏览器通道 / 调用方事实 / 普通 HTTP 静态取页）、一次多问判定、动作闸门、单目标与批量编排、聚合输出字符预算与截断标注。 |
| `src/server.ts` | 注册 `jev_browse` 与 `jev_browse_batch` 两个工具；其余 12 个工具的注册与实现未改。 |
| `src/lib.ts` | 把 `validateChoiceAnswer` / `validateNoulAnswer` 两个答案契约校验函数原样移入（纯函数，供两个模块共用）；逻辑逐字未改。 |
| `test/browse.test.mjs` | 新增。10 条用例：本地 mock 判定后端 + mock 浏览器通道 + 本地页面服务器。 |
| `test/tools-regression.test.mjs` | 新增。既有 12 个工具逐个一条回归用例（输出形状断言）。 |
| `test/e2e.test.mjs` | 工具目录断言由 12 改为 14（含两个新工具名）。 |
| `test/http.test.mjs` | 同上：`tools/list` 长度断言 12 → 14。 |
| `test/server.test.mjs` | 修一个**本阶段之前就存在**的失败：它 import 上游包名 `@jkudish/jev-mcp`，而本 fork 的包名是 `@monsterbude/jev-mcp`（见 §四·4）。 |
| `package.json` | `test` 脚本纳入两个新测试文件；依赖与版本号未动。 |
| `README.md` | 新增两个工具的文档与 `JEV_BROWSE_*` 环境变量表；**并把随包发布的上游安装口径全部改成本 fork 的包名**（见 §六·0）。 |
| `CHANGELOG.md` | 加 `## Unreleased` 段（**不改版本号**，发版归阶段二）。 |

| `skills/jev/SKILL.md` | `includeTools` 补两个新工具；工具表补两行；**安装口径 `npx -y @jkudish/jev-mcp` 改成本 fork 的包名**（这段随 `npm publish` 发到公共 registry）。 |
| `skills/jev/reference/tools.md` | 新增 `jev_browse` / `jev_browse_batch` 两节。 |
| `local-shim/README.md` | 新增 `JEV_BROWSE_*` 环境变量表与浏览器通道协议；去掉写死的工具个数。 |
| `examples/browse-live.mjs` | 新增。真机探针：本地无鉴权页面 + 本地浏览器通道 + 真实判定后端。 |
| `docs/browser-tools-report.md` | 本文件。 |

依赖变化：**零**。`package.json` 的 `dependencies` / `devDependencies` 未动（`git diff package.json` 只含 `scripts.test` 一行）。

## 二、验收判据逐条证据

### 判据 1 — 本地无鉴权页跑通完整轨迹（打开 → 读事实 → 判定完成 → 返回 actions 与事实）

**本阶段已实证。** 真机后端（本机 shim，`http://127.0.0.1:8917/`）+ 本地无鉴权页面：

```
node examples/browse-live.mjs
```

```jsonc
{
  "tool": "jev_browse",
  "status": "done",
  "done_score": 0.999925,
  "actions": [ { "step": 1, "action": "judge", "executed": true, "url": "http://127.0.0.1:4081/checkout",
                "questions": ["done", "blocked", "error", "next_action_kind", "next_action_irreversible", "next_element"],
                "done_score": 0.999925 } ],
  "facts": { "source": "channel", "title": "Corner Store", "headings": ["Corner Store"],
             "texts": ["Order groceries for delivery."],
             "controls": [ { "id": "ctl0", "tag": "input", "type": "text", "label": "Search", "fillable": true }, ... ],
             "styles": { "ctl1": "color: teal" } },
  "usage": { "input_tokens": 1533, "output_tokens": 0 },
  "provider": "compatible",
  "model": "jev-latest"
}
```

单测侧同轨迹（mock 后端）：`node --test test/browse.test.mjs` → `ok 1 - jev_browse opens the page, reads facts back, and reports the goal as done`。

### 判据 2 — 一次调用返回 ≥4 个问题的概率分布（不是只有赢家）

**本阶段已实证。** 上面的真机返回体里，6 个问题各自带分布：

```jsonc
"next_action_kind": { "type": "choice", "choice": "read",
  "probabilities": { "destructive": 0.000002, "network": 0.000001, "read": 0.924139, "write": 0.075858 },
  "confidence": 0.898852 },
"next_element": { "type": "choice", "choice": "none",
  "probabilities": { "ctl0": 0.000431, "ctl1": 0.000001, "ctl2": 0, "none": 0.999568 },
  "confidence": 0.999424 }
```

断言（`test/browse.test.mjs`）：

```js
assert.ok(Object.keys(requests[0].questions).length >= 4, "the request carried at least four questions");
assert.ok(Object.keys(distribution).length >= 2, "the choice answer keeps every option, not only the winner");
```

### 判据 3 — 批量 N=4 并发，墙钟明显低于串行；输出带总字符上限与截断标注

**本阶段已实证。** 墙钟（mock 后端每次请求固定 300 ms 延迟，4 个目标）：

```
# batch wall clock: serial 1341 ms vs concurrent 326 ms
# batch wall clock: serial 1357 ms vs concurrent 335 ms
```

断言：`assert.ok(concurrentMs < serialMs * 0.75, ...)`。

截断标注（`max_output_chars: 800`）：

```js
assert.ok(body.truncated, "the output is marked as truncated");
assert.equal(body.truncated.limit_chars, 800);
assert.ok(body.truncated.original_chars > 800);
assert.ok(body.truncated.final_chars <= 800, "the budget is respected: " + body.truncated.final_chars);
assert.ok(body.truncated.dropped_chars > 0);
```

`truncated` 结构：`{ limit_chars, original_chars, final_chars, dropped_chars, strategies[], dropped_results }`。

### 判据 4 — 构造不可逆动作 ⇒ `needs_confirmation` 且动作未执行（只读观测）

**本阶段已实证。** 真机：目标 "delete the saved card"，页面有一个 "Delete saved card" 按钮。

```jsonc
{ "status": "needs_confirmation",
  "judgments": {
    "next_action_kind": { "choice": "destructive", "probabilities": { "destructive": 0.999934, ... } },
    "next_element":      { "choice": "ctl2", "probabilities": { "ctl2": 0.999588, ... } } },
  "actions": [
    { "step": 1, "action": "gate",  "executed": true, "safe": 0.000019, "kind": "destructive", "blocked": true,
      "reason": "the safety probability 0.00 is below the 0.8 threshold" },
    { "step": 1, "action": "click", "executed": false, "target": "ctl2", "value": null,
      "reason": "the safety probability 0.00 is below the 0.8 threshold" } ],
  "gate": { "safe": 0.000019, "kind": "destructive", "threshold": 0.8, "blocked": true, ... } }
```

**未执行的只读证据**：探针里的浏览器通道记录了它被要求执行的动作，结果是空数组 ——

```
===== actions the browser channel was asked to run =====
[]
```

单测侧同样断言（`test/browse.test.mjs`）：

```js
assert.deepEqual(channel.actions, [], "no action reached the browser channel");
assert.ok(!channel.requests.some((request) => request.path === "/act"), "the channel never received an act call");
```

### 判据 5 — `jev-shim-selftest.py`、`jev-freeze-check.py --self-test`、`npm test` 全绿

**本阶段已实证。**

```
python local-shim/jev-shim-selftest.py      -> SELFTEST PASS：0 项失败        (exit 0)
python local-shim/jev-freeze-check.py --self-test -> self-test: 18/18 通过    (exit 0)
npm test                                   -> # tests 315  # pass 315  # fail 0
```

### 判据 6 — 既有 12 工具回归全绿（逐工具 ≥1 条既有用例，含输出形状）

**本阶段已实证。** 见 §四。

### 判据 7 — 新增能力有自检/单测，且先红后绿

**本阶段已实证。** 见 §三。

### 判据 8 — 文档同步（工具目录计数不写死）

**本阶段已实证（本仓范围内）。**

- 本仓：`README.md`（两个工具的文档 + `JEV_BROWSE_*` 环境变量表）、`skills/jev/SKILL.md`（`includeTools` + 工具表）、`skills/jev/reference/tools.md`（两个新工具小节）、`local-shim/README.md`（环境变量表 + 浏览器通道协议）。
- 计数口径：`local-shim/README.md` 里**不再写死工具个数**（改为「个数以 tools/list 实际输出为准」）；`README.md` / `skills/` 正文也不出现工具总数。
- **kits 仓（另一 worker）**：本阶段我**没有**改 kits 仓任何文件；`skills/jev-local-stack/references/operations.md` 的工具目录表需要阶段二同步（新增两行 + 计数改为脚本产出）。

### 判据 9 — 发版三通道 + 全局覆盖 sha256

**本阶段未实证**：按派工要求，本阶段不 push、不 publish、不打 tag、不改版本号。
`npm view @monsterbude/jev-mcp version` / `git log origin/main..HEAD` / tarball 逐文件 sha256 比对，都属于阶段二。

## 三、先红后绿

红：把 `src/server.ts` 里两个工具的注册名临时改成 `jev_browse_DISABLED` / `jev_browse_batch_DISABLED`（等于功能不存在），重新构建后跑新测试：

```
not ok 1 - jev_browse opens the page, reads facts back, and reports the goal as done
  error: 'Tool jev_browse not found'
  code: -32602
not ok 9 - jev_browse_batch runs four targets concurrently
  error: 'Tool jev_browse_batch not found'
  code: -32602
... （10 条全红）
```

绿：把注册名改回来，重新构建后：

```
# batch wall clock: serial 1357 ms vs concurrent 335 ms
# tests 10
# pass 10
# fail 0
```

中途真实修掉的三个缺陷（都是这次红灯暴露出来的，不是靠改测试绕过）：

1. 批量输出的收缩阶梯缺了「只剩结论」这一档 → 小预算下仍超限（1268 > 800）。补上 `strip_results` 档。
2. `fitBatchPayload` 先写 `final_chars` 再改 `summary`，导致标记的长度是旧值 → 改成先更新 summary 再测量。
3. 回归测试自带的 mock 答案把概率全给了非赢家 → 分布和为 1 但 argmax 不成立；改成赢家 0.9、其余平分 0.1。

## 四、既有 12 工具回归

`test/tools-regression.test.mjs`：12 条用例，每个工具一条，走 mock 判定后端，断言输出形状。

| 工具 | 用例 | 断言到的形状 |
| --- | --- | --- |
| `jev_verify` | verdict, distribution and action | `tool` / `results[0].verdict` / `results[0].action` / `summary.verified` / `results[0].probabilities` |
| `jev_screen` | recommendation and probabilities | `tool` / `recommendation.action` / `probabilities.injection` |
| `jev_noul` | probability, label and auto flag | `tool` / `status` / `results[0].probability` / `results[0].label` / `results[0].auto` |
| `jev_find` | best candidate and existence verdict | `tool` / `exists_verdict` / `top[0].id` |
| `jev_rerank` | ordering by relevance | `tool` / `ranked[0].id` / `ranked[0].relevance` / `summary.returned` |
| `jev_classify` | class, distribution and decision | `tool` / `results[0].classification` / `results[0].decision` / `results[0].probabilities` |
| `jev_decide` | recommendation and requirement checks | `tool` / `recommendation.selected` / `requirements_checked` / `checks[0].answer` |
| `jev_compare` | overall relation and per-aspect relations | `tool` / `overall.relation` / `aspects[0].relation` |
| `jev_extract` | verbatim value and summary | `tool` / `results[0].value` / `summary.extracted` |
| `jev_audit` | per-value checks and action | `tool` / `records.length` / `action` / `summary.flagged` |
| `jev_review` | rubric scores, composite and action | `tool` / `scores.correctness.score` / `action` / `composite` |
| `jev_gate` | patch review plus claim verification | `tool` / `verification.results[0].verdict` / `action` / `reason_codes` |

```
node --test test/tools-regression.test.mjs   -> # tests 12  # pass 12  # fail 0
```

既有测试文件**没有删改**（除下面第 4 条），全部照旧通过；`npm test` 的 315 条用例里包含既有 8 个文件的全部用例。

**本阶段修掉的一个既有失败（与新功能无关）**：`test/server.test.mjs` 的 "the root and /server entries import without booting a transport" 在本阶段之前就是红的 ——

```
Error [ERR_MODULE_NOT_FOUND]: Cannot find package '@jkudish/jev-mcp' imported from <本仓工作区>/[eval1]
```

原因：fork 把包名改成了 `@monsterbude/jev-mcp`，但这条用例还 import 上游包名，而 `node_modules` 里没有它（`git show HEAD:package.json` 的 `name` 是 `@monsterbude/jev-mcp`，依赖里也没有 `@jkudish/jev-mcp`）。已把用例改成 import 本 fork 自己的包名（自引用可用：`node -e "await import('@monsterbude/jev-mcp')"` → `createServer function`）。

## 五、决策记录

### 采纳了哪些社区长处

| 来源 | 长处 | 落法 |
| --- | --- | --- |
| `jev-browser` | 一次请求带多个 question、Jev 回概率分布 | `jev_browse` 一次判定问 5–7 个问题，返回体里每问都带分布（`judgments`） |
| `jev-browser` | 由判定结果决定动作（点哪个 / 填什么） | `next_element` / `fill_value` 两个 choice 问题 + 代码侧把答案落成具体动作（`deriveAction`） |
| `jev-computer-use` | 动作安全闸门：`safe`(noul) + `kind`(choice)，`safe<0.8` 或 `kind==destructive` ⇒ STOP | `buildGateQuestions` + `decideGate`；命中即 `needs_confirmation` 且动作不执行 |
| `parallel-browser-mcp` | 每 session 独立 context、`run_parallel` 批量并发、输出预算 80k 字符 | `jev_browse_batch`：每目标独立 state + 独立超时，并发默认 4，聚合输出默认 80k 字符预算 + 截断标注 |
| `playwright-mcp-tabbed` | 显式路由每个目标，避免多页互相污染 | 每个 target 一个独立 item / 独立 state；并行靠多调用，不靠多文本塞一个 state |

### 不采纳哪些，为什么

| 不采纳 | 理由 |
| --- | --- |
| 自己装浏览器驱动（playwright / puppeteer 进 `package.json` dependencies） | 硬约束；且驱动依赖会带来大体积与版本风险。取样交给调用方的通道。 |
| 直接连宿主内置 Browser 的端口 | 宿主网关注入鉴权，直连必 401 —— 401 是安全边界，不绕。需要取样的人自己起无鉴权实例。 |
| 装外部 MCP server（jev-browser / parallel-browser-mcp / playwright-mcp-tabbed） | 边界裁定选的是 absorb-into-own-mcp：外部 server 要 TypeSafe/OpenRouter key、Node24+本机 Chrome，多一份凭据与不可控的坑；长处吸收进自己仓更省。 |
| 把多页塞进一个 state 一次问 | 实测判定漂移 28%；本实现坚持「一页一个 state、一页一次判定」，并行靠多调用。 |
| 改 `local-shim/jev-shim.mjs` 的题型归一 | 新工具只用 `noul` + `choice` 两种题型，shim 已覆盖，不需要改 shim ⇒ kits 镜像不用同步。 |

### 取样通道选型与取舍

三档，依次回退：

1. **浏览器通道**（`JEV_BROWSE_CHANNEL_URL` / 每次调用的 `channel_url`）：调用方自建的无鉴权 HTTP 端点，`POST {channel}/facts` 与 `POST {channel}/act`。宿主已有浏览器通道（gsd-browser / ChromeDevToolsMCP）可以由调用方桥接成这个形状。**本仓不驱动浏览器。**
2. **调用方已取好的事实**（`facts` 入参）：完全离线可用，也是「判定 + 动作建议」降级形态的主入口。
3. **普通 HTTP 取页**（无通道时的兜底）：用 Node 自带 fetch 直取 URL，解析出标题/标题行/正文/控件/链接/style 属性。这是**静态快照**：不执行 JS、style 不是计算值 —— 事实里会写明这条。

取舍：第 3 档让「本地无鉴权页」这条判据在没有浏览器的前提下也能真跑通；代价是取不到 JS 渲染后的 DOM，所以事实里标 `source: "static_fetch"` 并附说明，不冒充浏览器读数。

### 闸门口径（含 `allow_irreversible`）

- 纯读动作（`kind == "read"`）**不拦**，直接进闸门之前。
- 写动作先判 `safe`（noul）+ `kind`（choice：read / write / network / destructive）。
- `safe < 0.8` ⇒ **不执行**，回 `needs_confirmation`。这条**任何情况下都成立**。
- `kind == "destructive"` ⇒ 默认**不执行**，回 `needs_confirmation`；只有调用方显式 `allow_irreversible: true` 时才放行（且此时 `safe` 仍须 ≥ 0.8）。
- 闸门判定缺失或畸形 ⇒ 失败关闭（不执行）。

## 六、kits 镜像同步

### 0. 顺带修掉的包名口径（随包发布的那几处）

全仓 grep `@jkudish/jev-mcp` 后，**会随 `npm publish` 发出去**的安装/导入口径全部改成本 fork 的 `@monsterbude/jev-mcp`：

| 位置 | 改了什么 |
| --- | --- |
| `README.md` | 安装提示里的包名、`npx -y …`（5 处）、MCP 客户端配置示例（3 处）、`--http` 启动示例、Embedding 段的 `import … from`、`…/server` 别名、deep import 示例、`npm pack` 与 tarball 名、`Full instructions` 链接指向本 fork 仓库 |
| `skills/jev/SKILL.md` | frontmatter 里 `args: ["-y", "@jkudish/jev-mcp"]` → `@monsterbude/jev-mcp`（**这段随包发布**，装上游原版就装不到 `jev_browse`） |
| `src/server.ts` | 注释里给 embedder 的入口名 `@jkudish/jev-mcp/server` → `@monsterbude/jev-mcp/server`（这是**导入说明**，不是「内核与上游一致」的对比陈述） |
| `.agents/skills/releasing/SKILL.md` | 发版手册里的包名（5 处）与仓库地址 → 本 fork。**这个文件不随 npm 包发布**，但它就是阶段二发版的操作手册，留着上游包名会发错包 |
| `README.md` 顶部 fork 说明 | 原文写「内核与上游逐字一致（MIT，未改 `src/`）」—— 本 fork 新增了两个工具并搬动了校验函数，这句话已不成立，改为如实说明「除本 fork 新增的浏览器侧取样工具与随之而来的校验函数搬家外，判定内核未改」 |
| `README.md` Embedding 段 | 「wired with all twelve」这类写死的工具个数改为不写死 |

**故意保留**（说的是事实关系或历史，不是安装指令）：

| 位置 | 为什么保留 |
| --- | --- |
| `local-shim/jev-shim.mjs:5` `// Contract source: @jkudish/jev-mcp/dist/provider.js + server.js validators.` | 协议确实抄自上游源码，改成 fork 名会变成假陈述 |
| `CHANGELOG.md:133` 「Initial release, published to npm as `@jkudish/jev-mcp`」 | 上游 0.0.1 的历史记录 |
| `README.md` 里指向上游 issue / PR / sponsor / `@jkudish/jev-agent-tools` / `@jkudish/jev-browser` 的链接 | 致谢与第三方依赖的出处 |
| `package-lock.json` 根节点仍是 `@jkudish/jev-mcp` / `0.15.0` | 机器生成物；发版流程的 `npm install --package-lock-only` 会重写，手改只会搅动依赖元数据 |
| `docs/browser-tools-report.md` 里出现的 `@jkudish/jev-mcp` | 是本报告在陈述「那条用例 import 上游包名」的证据与错误原文 |

**shim 未改动，kits 镜像无需同步。**

`local-shim/` 下本次只改了 `README.md`（新增环境变量表与通道协议、去写死个数）。逐文件 sha256 比对（本仓 vs kits 镜像，只读）：

| 文件 | 本仓 sha256 | kits 镜像 sha256 | 一致 |
| --- | --- | --- | --- |
| `jev-shim.mjs` | `CF94C6CF14C9C36EFFBAB6870DE9A93E8492E186A745DB063C970EC62FFF6543` | 同左 | 是 |
| `jev-local-launcher.mjs` | `77AD9D30C7FCF72291866ABDC9728BDB10A504615463759B45321292CDB48393` | 同左 | 是 |

其余镜像文件（`jev-freeze-check.py`、`jev-shim-selftest.py`、`jev_hostops.py`、`jev-bench.py`、`jev-cjb.py`、`jev-exp-shim.py`、`jev-telemetry.py`）本阶段未触碰。
kits 镜像里的 `scripts/README.md` 与本仓 `local-shim/README.md` 本来就不是同一份文档（4004 B vs 5225 B），本仓这次改动没有扩大这个差异之外的同步面。

## 七、未决项与风险

1. **发版未做**（按派工）：版本号、CHANGELOG、`npm publish`、`git push`、tag、全局覆盖 sha256 比对，全部留给阶段二。
2. **kits 仓的 `skills/jev-local-stack/references/operations.md` 工具目录表**需要阶段二同步（新增两行；计数改为脚本产出，不写死）。
3. **`jev-exp-shim.py probe` 仍只覆盖 12 个判断工具**：`SAMPLES` 表没有 `jev_browse` / `jev_browse_batch`（加进去要改 shim，会牵动 kits 镜像同步，故本阶段不加）。取样工具的冒烟在 `examples/browse-live.mjs`（真机后端 + 本地无鉴权页 + 浏览器通道）。
4. **静态取页不做 JS**：无通道时读不到渲染后的 DOM，style 也不是计算值。事实里标了 `source: "static_fetch"` 与说明，不冒充浏览器读数。
5. ~~**`skills/jev/SKILL.md` 仍写 `npx @jkudish/jev-mcp`**~~ —— **本阶段已修**（见 §六·0）：随包发布的安装口径全部改成本 fork 的包名。残留的一处是 `.agents/skills/releasing/SKILL.md` 里的**人工审批人称谓**（上游写「only Joey can approve」），本 fork 的审批流我没有事实依据，不改，留给阶段二按本机实际流程校准。
6. **批量并发下的墙钟是 mock 后端测的**（每次请求固定 300 ms 延迟）：真机后端的并发收益需要阶段二在真实负载下再测一次。
7. `npm test` 在并行跑 10 个测试文件时，`test/mock.test.mjs` 偶发 1–3 条超时型假红（换个文件单跑即绿，失败项每次不同）。本仓的最终全绿运行记录在上面；如需稳定复现，可加 `--test-concurrency=1`。
