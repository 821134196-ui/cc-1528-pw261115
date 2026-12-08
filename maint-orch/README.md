# maint-orch · 小型维护编排工具

一个**可执行**的服务滚动维护编排演示/工具：从健康模拟器的真实 HTTP 接口读取各服务
**真实实例数量与负载** → 做依赖环检测与容量闸门排序 → **真实调用维护端点**逐实例滚动
升级 → 遇到脚本注入的健康变化时**基于最新快照重算剩余动作** → 对"禁止任何降级"与
"启用临时只读破环"两种策略做对照，并为**每一次放行留下依据与受影响功能**的证据链。

- 纯 Python 3.11 标准库实现（`http.server` / `urllib` / `argparse` / `unittest`），**无需 pip 安装任何第三方包**。
- 所有 HTTP 调用都是真实的：模拟器是独立子进程里的 `ThreadingHTTPServer`，编排器通过 `urllib` 发请求；测试也走真实 HTTP（服务跑在后台线程 + 随机端口）。
- 一键演示约 2 秒跑完，自带 14 个单元/端到端测试与 12 项演示断言。

```bash
./run_demo.sh                 # 一键：死锁构造 + 四组真实运行对照 + 生成报告
python3 -m unittest discover -s tests -v   # 14 个测试
```

最近一次全量验证（2026-12-08）：**测试 14/14 OK；演示 12/12 PASS，退出码 0**。

---

## 1. 一分钟快速体验

```bash
cd /workspace/maint-orch

# 方式 A：一键完整对照（自动拉起/关闭模拟器子进程，产物在 runs/）
./run_demo.sh

# 方式 B：手动分步（开两个终端）
./maintctl serve --scenario cycle --port 8765     # 终端 1：健康模拟器
./maintctl health                                  # 终端 2：读真实实例数/负载/事件
./maintctl run --spec specs/cycle.json --policy degrade --selector plan \
    --label my-cycle-degrade                       # 终端 2：执行编排
```

`./maintctl` 是可执行 Python 入口（等价于 `python3 -m maint.cli`）。中文与 emoji 输出在
子进程中已强制 `PYTHONIOENCODING=utf-8`；若你的终端仍乱码，可先 `export PYTHONIOENCODING=utf-8`。

### 命令一览

| 命令 | 作用 | 关键参数 |
|---|---|---|
| `./run_demo.sh` | 跑完整对照演示并生成 `runs/demo_report.md` | 透传参数给 `demo` |
| `./maintctl demo` | 同上（Python 入口） | — |
| `./maintctl puzzle` | 打印"贪心最空闲优先死锁"的确定性推导 | `--json <path>` 同时写轨迹 JSON |
| `./maintctl serve` | 启动健康模拟器 HTTP 服务 | `--scenario {puzzle,cycle}`（默认 cycle）`--host --port`（默认 8765） |
| `./maintctl health` | 直接读取模拟器上报的真实实例数/负载/最近事件 | `--base-url`（默认 `http://127.0.0.1:8765`）`--json` |
| `./maintctl run` | 按规格对模拟器执行一次真实编排 | `--spec specs/cycle.json`（必填，文件路径）<br>`--policy {strict,degrade}`（默认 degrade）<br>`--selector {plan,greedy}`（默认 plan）<br>`--label`（默认 run）`--out`（默认 `runs/<label>`）<br>`--wait-sec`（暂不可行时的有界等待，默认 12） |

`run` 的退出码即结果状态，便于脚本/CI 判定：

| 退出码 | 状态 | 含义 |
|---:|---|---|
| 0 | `success` | 所有目标实例维护完成且最终健康版本符合目标 |
| 1 | `error` | 连接失败、规格错误、异常等 |
| 2 | `blocked` | 骨架阶段即被依赖环/策略挡住（strict 遇到环），或重算后仍无可行序列 |
| 3 | `stuck` | `greedy` 选择器在容量闸门下硬死锁（无备选顺序策略） |

---

## 2. 项目结构

```
maint-orch/
├── maint/
│   ├── model.py          # 领域模型 + 容量/负载数学（模拟器与规划器共用同一纯函数）
│   ├── worlds.py         # 两个"真实世界"：实例负载矩阵 + 脚本化健康事件时间线
│   ├── planner.py        # 依赖环检测、策略骨架、闸门、贪心/前瞻排序、死锁轨迹
│   ├── simulator.py     # 健康模拟器 HTTP 服务（状态机、模式守卫、维护转移、事件脚本）
│   ├── client.py         # 标准库 urllib HTTP 客户端
│   ├── orchestrator.py  # 编排执行循环：读快照→重算→放行决策→真实调用→证据落盘
│   └── cli.py            # demo / puzzle / serve / health / run 子命令 + 演示编排与报告
├── specs/
│   ├── puzzle.json       # 死锁夹具规格：单服务 catalog，5 实例矩阵
│   └── cycle.json        # 端到端环场景：4 服务、两组依赖、闸门、功能清单、破环策略
├── tests/test_core.py    # 14 个测试：闸门数学 / 死锁夹具 / 图与骨架 / 409 守卫 / 5 个端到端
├── run_demo.sh           # 一键演示
├── maintctl              # 可执行入口包装
└── runs/                 # 运行产物（git 忽略）：report.json、decision_log.jsonl、console.log、demo_report.md
```

设计要点：**规格（`specs/*.json`）是模拟器与编排器的唯一共同输入**——依赖图、分组、
闸门阈值、功能清单只定义一次；`worlds.py` 只定义模拟器一侧的运行时事实（每实例真实
工作量、重回基线、脚本事件）。规划器推演用的 `projected_loads / evaluate_gate /
advance_state` 与模拟器维护时实际施加的负载转移是同一份代码，因此"计划里算得过"
和"真实端点执行后状态"严格一致。

---

## 3. 容量闸门与负载模型

- 每个实例容量归一化为 **100 个工作单位**，利用率 = `work / 100`。
- 维护实例 `x` 时它被摘除，其当前工作量**平均分摊**给其余健康实例：
  `share = work[x] / (n-1)`，`projected[i] = work[i] + share`。
- 放行闸门 `evaluate_gate()` 同时要求：
  1. 摘除后健康实例数 `remaining_count >= min_ready`；
  2. 所有幸存者的**预测峰值利用率** `max(projected) / 100 <= max_projected_util`
     （两个规格均为 **85%**）。
- 维护完成后实例以目标版本 `v2` 重新加入，负载取场景给定的 `rejoin_work`（新版本预热
  基线）；**分摊给幸存者的负载保留**，形成滚动窗口压力——这正是死锁与重排的来源。
- 切只读时模拟器按 `read_fraction`（catalog=0.55）缩放在途负载与重回基线；恢复 RW 时
  按 `1/read_fraction` 还原。

每次放行决策的 `basis` 都包含这次闸门的完整算术：读取的快照 revision、真实健康实例
`n/m`、被摘实例工作量、每份分摊额、每个幸存者的预测利用率与峰值、阈值、通过/拒绝原因。

---

## 4. 构造的死锁例子：逐个选最空闲实例必然卡死

场景 `puzzle`（`specs/puzzle.json` + `worlds.PUZZLE_CATALOG`）是一个**数学上确定的
硬死锁矩阵**，不是口头举例：

| 实例 | 初始 work | rejoin_work | 初始利用率 |
|---|---:|---:|---:|
| catalog-0 | 30 | 6 | 30% |
| catalog-1 | **61** | 10 | 61% |
| catalog-2 | **20** | 10 | 20%（最空闲） |
| catalog-3 | **58** | 12 | 58% |
| catalog-4 | **21** | 6 | 21% |

闸门：阈值 85%，`min_ready=2`。贪心规则 `greedy_next` 每步选 `(work, id)` 最小者
（最空闲），且只接受闸门通过的候选。确定性轨迹（`./maintctl puzzle` 可看全文）：

| 步骤 | 贪心选择 | 选择时 work | 摘除后预测峰值 | 结果 |
|---:|---|---:|---:|---|
| 1 | catalog-2 | 20 | 66.0% | 放行 |
| 2 | catalog-4 | 21（分摊后 16.4 已变轻） | 72.5% | 放行 |
| 3 | catalog-0 | 30（分摊后 6.0 已重回？见下注） | 82.88% | 放行 |
| 4 | 规定选 catalog-3 | 79.88 | **102.84%**（catalog-1 被压到 102.84） | **拒绝** |

> 注：表中 step3 的 work 是该步决策时快照值；前三次放行后 catalog-0 已以 rejoin=6
> 重回，而 catalog-1 / catalog-3 经三次等量分摊累积到 **82.88 / 79.88**。

此时剩余候选只剩 `catalog-1`、`catalog-3`，`all_candidate_gates` 显示**两个都不过闸**：

- 摘 catalog-3：catalog-1 预测 **102.84% > 85%**；
- 摘 catalog-1：catalog-3 预测 **100.59% > 85%**。

→ 硬死锁。真实 HTTP 端到端复现：`puzzle-greedy` 运行退出码 **3 (stuck)**，恰好发出
**3 次**维护调用（catalog-2/4/0），被拒的 catalog-1/3 从未收到维护请求
（测试 `test_puzzle_greedy_live_stuck` 断言）。

**机理**：贪心不断先摘最轻的实例，等于把压力源一次次均摊进包含两个热实例的存活池；
轻实例摘完后，两个热实例各自 80%+，而摘任一个热实例都会把自身约 20 个单位的负载
1/4 压到另一个热实例上，必然冲破 85%。

**前瞻解**：`plan_instance_order` 用 DFS + 记忆化（状态=各实例 round 后的 work +
已完成集合，候选按热度优先尝试、死路回退，上限 20000 状态）搜索同一转移数学，得到
顺序：

```
catalog-1 → catalog-0 → catalog-3 → catalog-4 → catalog-2
```

每步预测峰值依次为 **73.25% / 84.56% / 68.70% / 84.88% / 80.85%**，全部 ≤ 85%，
5 个实例真实维护全部 200（`puzzle-plan` 退出 0）。关键直觉：**先摘最热的
catalog-1（61），先把最大压力源移出存活池**，而不是伺候最空闲的实例。

---

## 5. 依赖环、两组服务与两种策略对照

`specs/cycle.json` 定义 4 个服务，依赖约定 `depends_on[svc]=[deps]` 表示 **deps 先维护**
（Kahn 边 `dep → svc`）：

```
notify   （无依赖，叶子；always_writable；3 实例）
order    depends_on=[inventory]；always_writable；4 实例
inventory depends_on=[catalog]；always_writable；4 实例
catalog  depends_on=[order]；ro_breakable；5 实例（复用第 4 节死锁矩阵）
```

依赖图中存在有向环：

```
order → inventory → catalog → order
```

（环检测输出按字典序最小节点规范化为 `["catalog","order","inventory","catalog"]`。）

### 两组的不同约束

- **`ro_breakable`（可临时只读组）= catalog**：拥有读功能（商品浏览、关键词搜索、
  商品详情、价格与库存只读展示）与写功能（商品上架/改价、SKU 与目录编辑、批量导入、
  销量投影写入——后者消费订单事件，正是环的耦合边 `catalog → order` 的来源）。
  允许在受控窗口内切 `ro`，窗口内只保读流量（`read_fraction=0.55`），写请求被降级。
  `cycle_break` 配置要求优先选该组、只读上限 10 分钟、服务完成后恢复 RW。
- **`always_writable`（必须始终可写组）= notify / inventory / order**：编排器的策略
  骨架**永远不会**对它们生成模式动作；模拟器端点还有第二道防线——对这三个服务的
  `/mode` 发 `ro` 一律返回 **HTTP 409**（`SimulatorGuardTests` 实测 order/inventory
  均 409；demo 全过程 mode 目标集合恰为 `{catalog}`，仅 2 次调用：RO 进入 + RW 恢复）。

### 策略一：`strict`（禁止任何降级）

`build_skeleton(spec, "strict")` 跑 Kahn：环上节点全部无法入拓扑序，于是只输出环外
无环前缀 `notify` 的滚动阶段，并生成一个 `blocked` 骨架，`block_reason` 中给出具体
破环提案（对 catalog 临时 RO、挂起环边 `(catalog, order)`、预计影响的写功能清单）。

真实运行 `cycle-strict`：先**真实完成 notify 的 3 个实例**滚动（3 次维护调用、
HTTP 全 200），随后在环前阻塞，状态 `blocked`、退出码 **2**、0 次模式调用。
证据：`runs/cycle-strict/report.json`（含 `cycle`、`blocked_reason`、6 条决策）。

### 策略二：`degrade`（启用临时只读破环）

骨架把环边 `catalog → order`（即 catalog 对 order 的写耦合）在 RO 窗口内挂起，
得到缩减拓扑序并把 catalog 阶段包裹成三段：

```
notify(滚动)
  → catalog: POST /mode ro            （破环窗口开始，记录降级依据+受影响写功能）
  → catalog: 5 实例按前瞻顺序滚动      （RO 负载下重新 DFS 排序）
  → catalog: POST /mode rw            （窗口结束，写功能恢复）
  → inventory(滚动，中途负载突变→重算)
  → order(滚动，中途掉线/恢复→两次重算)
```

真实运行 `cycle-degrade`：**success，退出 0，16 次维护调用 + 2 次模式调用 + 4 次
重算**，最终 16 个原始 v1 实例全部为 v2（另有脚本扩容的 catalog-5 以 v2 出生，
本身无需维护，但其 26 单位真实负载进入闸门推演）。

| 运行（均为真实 HTTP 子进程） | 策略/选择器 | 结果 | 维护调用 | 模式调用 | 重算 | 退出码 |
|---|---|---|---:|---:|---:|---:|
| puzzle-greedy | strict / greedy | **stuck**（硬死锁） | 3 | 0 | 0 | 3 |
| puzzle-plan | strict / plan | **success** | 5 | 0 | 0 | 0 |
| cycle-strict | strict / plan | **blocked**（环不可破，前缀已执行） | 3 | 0 | 0 | 2 |
| cycle-degrade | degrade / plan | **success**（四类健康事件全程重算） | 16 | 2 | 4 | 0 |

复现这张表：`./run_demo.sh`（结果同时写入 `runs/demo_report.md` 第 3 节）。

---

## 6. 健康变化 → 重算剩余动作（闭环）

`cycle` 场景的脚本时间线由模拟器在真实维护调用计数上触发（`worlds.py`），事件经
`GET /api/v1/health` 的 `events` 与单调 `revision` 暴露；编排器在每个实例放行前都会
重读快照，用已见事件 ID 去重，发现新事件即：追加 `health_changes` → 写一条
`ReplanningRecord`（前后队列）→ 写一条 `replan` 决策（含触发事件与影响说明）→
基于最新 `works_map` 对**剩余队列**重新跑 DFS。

本次 demo 的 4 次重算（数值取自 `runs/cycle-degrade/report.json`）：

| # | 事件 | 触发时机 | 服务 | 剩余队列 before → after | 重算效果 |
|---:|---|---|---|---|---|
| 1 | `instance_added`：catalog-5 上线（v2，work=26） | catalog 第 2 次维护后 | catalog | `[catalog-0, catalog-4, catalog-2]` → 同序 | 真实实例 5→6，新容量与新负载入模；重算确认剩余顺序在 6 实例池下仍可行 |
| 2 | `load_spike`：inventory-2 负载 18→**52** | inventory 第 1 次维护后 | inventory | `[inventory-3, inventory-0, inventory-2]` → **`[inventory-2, inventory-3, inventory-0]`** | 最热门的突增实例被提升为下一个放行对象（热实例先行原则），后续峰值全部过闸 |
| 3 | `instance_unhealthy`：order-2 健康检查失败、负载再分摊 | order 第 2 次维护后 | order | `[order-0, order-2]` → `[order-0]` | 不健康实例移出工作映射，按 3 健康实例重算；order-0 放行时真实快照为 3/4 |
| 4 | `instance_healthy`：order-2 恢复，以 work=22 重回 | order 第 3 次维护后 | order | `[]` → `['order-2']` | 恢复实例重新入池并成为最后一个动作，全部完成 |

若重算后短暂无可行序列（例如事件刚注入、负载尚未稳定），编排器会在 `--wait-sec`
（默认 12s）内轮询等待并反复重算；超时仍不可行则该运行以 `blocked` 收尾并在
`blocked_reason` / block 决策中给出全部候选闸门，而不是强行发维护请求。

---

## 7. 每次放行的依据与受影响功能（证据链）

每次"放行"都生成一条 `Decision` 并实时打印、最终落盘。字段：

```jsonc
{
  "seq": 3, "kind": "maintain_instance",          // plan|order|mode_ro|mode_rw|replan|maintain_instance|block
  "title": "放行维护 catalog/catalog-1 → v2",
  "allowed": true, "service": "catalog", "instance": "catalog-1",
  "basis": [                                       // 放行依据（中文，逐条）
    "健康读取 GET .../api/v1/health rev=5：catalog 真实健康实例 5/5，待维护 5 个，模式=ro。",
    "依赖满足：...（依赖图上的前置服务已完成/环边已挂起）",
    "容量闸门：摘除 catalog-1(work=33.55)，份额 8.39 分给 4 个存活实例；",
    "预测峰值 catalog-3=40.29% ≤ 阈值 85%；摘除后健康实例 4 ≥ min_ready=3。"
  ],
  "affected_features": ["商品浏览", "关键词搜索", ...],  // 受影响功能（来自 spec + 实例影响）
  "metrics": { ... 闸门完整算术 ... },
  "endpoint": "POST http://.../api/v1/maintenance/services/catalog/instances/catalog-1/maintain",
  "http_status": 200                                // 真实调用回填；失败时为错误状态码
}
```

三类证据产物（每个运行目录 `runs/<label>/`）：

- **`decision_log.jsonl`**：每行一条决策，27 条（cycle-degrade），机器可逐行解析；
- **`report.json`**：完整 `RunReport`——运行参数、骨架、全部决策、全部 HTTP 调用
  （URL/请求体/状态码/响应 revision/错误）、重算记录、健康变化、最终状态与 `counts`；
- **`console.log`**：子进程/运行的完整控制台输出（含每步闸门与端点行）。

汇总阅读入口：**`runs/demo_report.md`**——第 2 节死锁数学、第 3 节策略对照表、
第 4 节**27 条决策索引表**（每条的依据摘要与受影响功能摘要）、第 5 节 12 项检查清单、
第 6 节复现命令。`puzzle --json runs/puzzle/puzzle_trace.json` 另存完整死锁/前瞻轨迹。

受影响功能的标注规则：

- 实例维护决策：`affected_features` 至少包含该服务 spec 中**当前模式下实际受影响**的
  功能——RW 滚动时列出全部读+写功能（说明由其余实例承接、闸门保证不超限）；RO 窗口内
  的 catalog 维护只把**读功能**列为持续可用、把**写功能**列为降级受影响；
- `mode_ro` 决策：逐条列出 RO 期间被降级的写功能（上架/改价、SKU 编辑、批量导入、
  销量投影写入）并说明恢复时点；`mode_rw` 决策逐条标注解除；
- `replan` 决策：列出"剩余实例滚动节奏调整；已完成实例不受影响"。

测试 `test_cycle_degrade_live_success_and_replan` 强制断言：16 条维护决策每条
`basis >= 3` 行且 `affected_features` 非空。

---

## 8. 健康模拟器 HTTP API

所有响应为 JSON；服务启动后 `GET /api/v1/health` 即返回完整快照（revision 单调递增）。

| 方法与路径 | 说明 |
|---|---|
| `GET /api/v1/health` | `{revision, ts, services: {<svc>: {group, mode, min_ready, max_projected_util, read_fraction, features_*, healthy_count, total_count, instances:[{id,version,healthy,state,work,rejoin_work,load_pct}]}}, events:[...]}` |
| `GET /api/v1/sim/script` | 脚本事件定义与各触发器已触发状态（调试用） |
| `POST /api/v1/sim/reset` | 按当前 scenario 重建全新状态（demo 用它在同一服务器上跑对照） |
| `POST /api/v1/services/<svc>/mode` | body `{"mode":"ro"\|"rw", "reason":"..."}`；切换模式并按 `read_fraction` 缩放负载；对 `always_writable` 组请求 RO 返回 **409** |
| `POST /api/v1/maintenance/services/<svc>/instances/<inst>/maintain` | body `{"target_version":"v2", "reason":"..."}`；执行摘除→负载再分摊→版本升级→以 `rejoin_work` 重回；追加事件并触发脚本触发器；闸门在**编排器侧**把关，模拟器也维护真实转移 |

可用 `./maintctl health --json` 直接查看上述快照，或用 `curl` 调用（服务默认
127.0.0.1:8765）。

---

## 9. 如何新增一个自己的场景/规格

1. 在 `specs/` 下新建 `<name>.json`：定义 `services`（`name`、`group` ∈
   `ro_breakable|always_writable`、`depends_on`、`min_ready`、
   `max_projected_util`、`read_fraction`、`features_read/write`、实例初始矩阵或由
   world 提供）、可选 `cycle_break` 与策略开关。可直接复制 `cycle.json` 改。
2. 在 `maint/worlds.py` 的 `WORLDS` 中加入同名键：`spec_file`、每个服务的
   `instances`（`id/version/healthy/work/rejoin_work`）、`script`
   （事件用 `trigger: {type:"after_maintain_count", service, count}` 或延迟定时器，
   `mutate` 支持 `add_instance / set_work / set_healthy`）。
3. 把场景名加入 `maint/cli.py` 中 `serve` 的 `--scenario choices`（或直接用
   `python3 -m maint.cli serve --scenario <name>` 时 choices 会拦截，需同步放开）。
4. 先用 `python3 -m maint.cli puzzle` 式的纯函数轨迹/或写个小脚本调用
   `planner.plan_instance_order` 验证矩阵存在可行序列（若要演示死锁则反过来验证
   greedy 卡死、plan 可行），再跑真实 `run`。
5. 加测试：参照 `tests/test_core.py` 的 `SimThread`（后台线程 + 随机端口 + 真实
   HTTP）。

---

## 10. 验证与工程说明

```bash
python3 -m py_compile maint/*.py          # 语法检查
python3 -m unittest discover -s tests -v  # 14 个测试（约 3s，含真实 HTTP 端到端）
./run_demo.sh                             # 12 项演示断言，约 2s，退出码 0
```

测试覆盖：闸门三种算术情形（再分摊/过载拒绝/min_ready）；死锁夹具 canonical 顺序、
step3 硬阻塞、恰好 3 次放行、前瞻顺序精确为
`[catalog-1,catalog-0,catalog-3,catalog-4,catalog-2]`；两个 spec 合法；环规范化与
strict/degrade 骨架结构（挂起边 `(catalog,order)`、RO 包裹顺序、模式动作只落在
ro_breakable 组）；模拟器对受保护组 RO 返回 409；五个端到端运行
（puzzle greedy stuck / puzzle plan success / cycle strict blocked / cycle degrade
success + 四类事件 + 16 条决策证据完备）。

约束与边界：

- 仅使用 Python 标准库；不联网、不安装依赖；所有代码为本仓库自撰。
- 时间/事件均为确定性夹具（脚本由维护计数触发，无真实时钟依赖；`--wait-sec` 仅用于
  等待瞬时不可行），因此演示结果可重复。
- `runs/`、`__pycache__/` 已在 `.gitignore`；本工具不包含任何提交/推送动作。
