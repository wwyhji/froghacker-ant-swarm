# FrogHacker Ant Swarm 🐜

<div align="center">

**去中心化蚁群协作核心（开源版）** — 信息素调度 · CAS 抢占 · Worker P2P

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.9%2B-blue.svg)](./pyproject.toml)
[![零依赖](https://img.shields.io/badge/依赖-纯标准库-important.svg)]()

响应时代号召，开源蛙客网络安全分析自动化平台 CCM 协作引擎的**蚁群协作核心**。

</div>

## 这是什么

蛙客（FrogHacker）的 CCM（Claude Collaboration Manager）协作引擎采用**蚁群模型**做多 Agent 任务分配。本仓库开源其中的核心模块：

> **多 Agent 任务分配不需要中心调度器。** 所有 Worker 读写同一块 SQLite 黑板，靠信息素做局部决策、自组织认领任务 —— 与蚁群觅食同构。

| 模块 | 角色 |
|------|------|
| `pheromone.py` | 信息素层：四种信息素 + CAS 抢占 + **方向位**（通/不通） |
| `protocol.py` | Worker 生命周期状态机 + 消息类型 |
| `worker_p2p.py` | Worker 直连：点对点消息 / 求助广播 / 任务交接 |
| `quality.py` | 跨 Worker 质量验证：交叉验证 / 冲突解决 / 答案完整性 |
| `context.py` | 执行上下文交接：ContextPacket 跨会话打包/解包 |
| `journal.py` | 事件日志 + 快照：EventJournal 追加式日志 / 自动快照 / 轮转 |

对比中心化编排（AutoGen GroupChatManager / CrewAI Manager）：无单点故障、天然并发、CAS 防重。

## 🗺️ 蛙客开源仓库导航

蛙客平台按能力拆为五个独立仓库，本仓库是其中的**蚁群协作调度底座**：

| 仓库 | 定位 |
|------|------|
| [froghacker-defense](https://github.com/wwyhji/froghacker-defense) | 防御端（蓝队）：检测规则 / 蜜罐 / IDS / 防火墙 / 加固 |
| [froghacker-reveng](https://github.com/wwyhji/froghacker-reveng) | 逆向关联追踪引擎：APK 逆向找 key |
| **[froghacker-ant-swarm](https://github.com/wwyhji/froghacker-ant-swarm)** | 蚁群协作调度底座：多 Agent 任务分配（本仓库） |
| [froghacker-antihallucination](https://github.com/wwyhji/froghacker-antihallucination) | 算法抗幻觉：确定性验证 + 事实断言裁决 |
| [froghacker-audit](https://github.com/wwyhji/froghacker-audit) | 代码静态安全审计：regex + AST 污点 |

## ✨ 特性

- **四种信息素** — trail（我解过）/ alarm（卡住了）/ recruit（急招人）/ territory（我正在做）+ case（不过期的案件轨迹）
- **CAS 原子抢占** — `BEGIN IMMEDIATE` 事务串行化，同一任务恰好一人认领
- **信息素方向位** — `outcome ∈ {dead_end/failed/blocked}` 记 -1，避免「此路不通」被当正反馈；死路的键直接退出候选
- **首尾重赏** — 同一 key 的第一条成功 trail（先登）与闭环时的最后一条（殿后）额外加权，中间跟随常规
- **幻觉降权** — trail 可带 `hallucination_rate`/`trust` 标注，低可信轨迹被剔除、不占首尾名额（与 antihallucination 仓库对接）
- **游标工作面** — `MacroScope` 限定蚂蚁只在游标范围内打分，往外走偏向未走过的新键、往里收偏向已有可信轨迹的键
- **role 感知打分** — role 提示的 recruit 只对匹配 role 的 Worker 开放（避免帮倒忙）
- **Worker P2P** — 点对点消息 / 求助广播 / 任务交接，基于同一块信息素黑板，无需独立消息中间件
- **跨 Worker 质量验证** — 双 Worker 交叉验证（summary 一致→verified，不一致→disputed 需第三 Worker 裁定），用冗余去幻觉
- **上下文交接** — ContextPacket 跨会话打包/解包，一个 Claude 打包、另一个解包续做
- **事件日志** — EventJournal 追加式日志 + 自动快照 + 轮转，三层兜底（在线/离线/过期）
- **零依赖** — 纯 Python 标准库（sqlite3 + threading + enum）

## 🚀 快速上手

```python
from ant_swarm import PheromoneDB, pick_best_task

# Commander 投放任务（recruit 信息素）
db = PheromoneDB(".ant_swarm/pheromone.db")
db.connect()
db.deposit("recruit", "issue:42", "pm", {"deadline_hours": 8})

# 每个 Worker 进程里（各开各的 connection 指向同一文件）：
db = PheromoneDB(".ant_swarm/pheromone.db")
db.connect()
while True:
    best = pick_best_task(db.scan(), worker_id, role="web_pentester")  # 本地打分
    if best is None:
        break
    if db.claim(best, worker_id):          # CAS 抢占
        do_work(best)
        db.deposit("trail", best, worker_id, {"outcome": "success"})
        db.release(best, worker_id)        # 释放地盘
```

### Worker P2P 直连

```python
from ant_swarm import WorkerP2P

p2p = WorkerP2P("worker_memory_01")
p2p.broadcast_help("vol3 can't parse this profile, anyone?")       # 求助广播
p2p.send_to("worker_binary_03", {"task_id": "T1", "result": {...}}) # 点对点结果

# 其他 Worker 轮询求助：
msgs = p2p.poll_help_requests(my_roles=["memory_analyst"])
```

## 🏗️ 架构

```
                  ┌─────────────────────────────────┐
                  │   SQLite WAL 共享黑板（信息素）  │
                  └─────────────────────────────────┘
        deposit trail/alarm/recruit/territory   ▲  scan + score + CAS claim
                              │                  │
        ┌──────────────┐      │     ┌───────────────────────────┐
        │  Commander   │──────┴────▶│  Worker A / B / C（自选任务）│
        └──────────────┘            └───────────────────────────┘
                                             │ P2P 直连
                                             ▼
                                    点对点 / 求助广播 / 任务交接
```

## 📁 目录结构

```
froghacker-ant-swarm/
├── LICENSE               Apache-2.0
├── NOTICE                专利保留声明
├── MANIFEST.md           文件清单与剥离说明
├── pyproject.toml        打包配置
├── ant_swarm/            蚁群协作核心包
│   ├── __init__.py
│   ├── pheromone.py      信息素层
│   ├── protocol.py       Worker 状态机
│   ├── worker_p2p.py     P2P 直连
│   ├── quality.py
│   ├── context.py
│   └── journal.py
└── tests/                单元测试 + 压力测试
```

## 🛡️ 专利保护与开源边界

本仓库开源的蚁群协作调度**不引用任何数学引擎**，与专利04「知识库结构自检」（同调/FCA/因果/范畴/NCD/KL 等）零交集。但为明确起见，专利保留声明见 [NOTICE](./NOTICE)（申请日 2026-10-13）。

## 📄 许可证

Apache License 2.0，© 2026 FrogHacker (wwyhji)。专利保留声明见 [NOTICE](./NOTICE)。
