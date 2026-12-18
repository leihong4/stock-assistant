# 短线助手 · A 股短线研究工作台

> 把「盘中看到了什么、怎么判断、后来对不对」变成可回查的数据。

一个自用的 A 股短线研究系统：**数据入库 → 候选扫描 → 盘中状态机 → 次日复盘**。
它不是荐股工具，也不自动交易；核心目标是让每一次判断都可回查、可统计、可修正。

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![DuckDB](https://img.shields.io/badge/Storage-DuckDB-FFF000?logo=duckdb&logoColor=black)
![License](https://img.shields.io/badge/License-MIT-green)

![短线助手首页](docs/images/app-home.png)

> 截图来自合成演示数据（`scripts/demo_seed.py`，2026-12-18）；页面上的标的为示例，不代表真实行情。

## 解决什么问题

短线研究真正的瓶颈通常不是「找不到票」，而是这三件事：

| 问题 | 表现 | 系统的回答 |
|---|---|---|
| **记不住** | 盘中的判断几小时后模糊，一周后只剩结论没有依据 | 判断、候选、触发条件全部落库 |
| **对不上** | 「我觉得今天情绪不错」没有可核对的数字 | 每日市场情绪、涨停结构、板块强度自动生成 |
| **管不过来** | 全市场 5,600+ 只、每天上百条涨停，人脑无法同时盯结构、资金、消息 | 收盘流水线 + 盘中 30 秒状态机 + 本地 Web 看板 |

## 功能一览

| 模块 | 能力 |
|---|---|
| **数据层** | 约 573 万行 A 股日线（2026-12-17 实测）、全市场快照、涨跌停推导、龙虎榜、涨停原因、题材归属；DuckDB 单文件本地库 |
| **选股层** | A–I 九类模式扫描（连板接力 / 二次起爆 / 起爆前期 / 弧形爬坡 / 超跌反弹 / 二波启动 / 趋势加速 / 趋势套利 / 连阳慢涨），每日输出候选并写入 `signals` |
| **盘中层** | 30 秒状态机（`WATCH / NEAR / BUY / ZT / WEAK / FAIL / TP / SL`），按三个时段分配候选名额，定时全市场补扫 |
| **复盘层** | T+1 / T+3 / T+5 自动判定、触发条件、收益与回撤、是否涨停/止盈止损；规则调整有样本门槛与版本留痕 |
| **展示层** | 本地 Web 看板：候选 / 盘中 / 跟踪 / 规则。Python 标准库 HTTP 服务 + 原生 JS + TradingView Lightweight Charts，无前端构建；顶部有**数据状态条**（数据截至、日K/涨停/信号是否对齐、未接入模块、最近体检时间）与**「复盘提问」**（离线生成当日摘要，一键复制到任意 AI 对话框） |
| **质量层** | 数据健康闸门（覆盖率 / 涨停推导 / 行业归属不合格就不出结论）、冒烟体检、变更日志 |

## 系统架构

![系统架构](docs/images/architecture.svg)

```text
公开行情接口（腾讯 / 新浪 / 东财 / 同花顺）
        │
        ▼
scripts/feed.py          统一数据层：限流、重试、多源切换、缓存
        │
        ▼
DuckDB（db/market.duckdb）  行情 / 涨跌停 / 龙虎榜 / 题材 / 特征 / 信号
        │
        ├── scripts/daily.py          收盘流水线（ETL → 推导 → 特征 → 健康闸门 → A–I 扫描 → 复盘）
        ├── scripts/signal_engine.py  盘中状态机（30 秒一轮）
        └── app/server.py             本地 Web 看板（候选 / 盘中 / 跟踪 / 规则）
```

更多细节见 [架构与运行](docs/架构与运行.md)。

## 快速开始

> 仓库**不包含行情数据库和个人配置**。首次运行需要联网抓取公开行情数据，可能受数据源限流影响；完整初始化步骤见 [架构与运行](docs/架构与运行.md)。

```powershell
# 1. 安装依赖（Python 3.10+；作者本机：Python 3.13.9 / Windows）
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# 2. 准备自选分组
copy config\groups.example.yaml config\groups.yaml

# 3. 环境自检（依赖检查 + 建空库；加 --fetch 可抓最小数据，可能被限流）
python scripts/bootstrap.py

# 4. 首次：建立全市场行业基准，然后跑一次收盘流水线（需在交易日收盘后）
python scripts/industry_map.py
python scripts/daily.py --date YYYY-MM-DD

# 5. 体检
python scripts/smoke.py

# 6. 启动看板
python app/server.py --port 8800
# 浏览器打开 http://127.0.0.1:8800
```

macOS / Linux 将 `copy` 换为 `cp`；`.vbs` 启动脚本仅适用于 Windows。也可以直接 `python app/launcher.py` 启动桌面窗口（需要 `pywebview`，缺失时自动回退到系统浏览器）。

## 演示模式（不用联网、不用真实行情）

```powershell
python scripts/demo_seed.py
$env:SA_DB_PATH="db/demo.duckdb"
python app/server.py --port 8800
```

合成数据（60 只 × 130 个交易日，固定种子），**仅用于展示页面与流程，不代表任何真实标的**；只写 `db/demo.duckdb`，不碰真实库。

## 设计取舍

**1. 为什么用 DuckDB，而不是 SQLite？**
列存 + 向量化，全市场聚合从分钟级降到秒级。代价也清楚：DuckDB 跨进程做不到「一写多读」，而看板、盘中引擎、批处理是三方并发——当前靠连接重试兜底，长期方案是迁移 SQLite WAL。取舍本身有记录，知道它何时会坏、为什么暂时不修。

**2. 为什么不做自动交易？**
券商客户端没有公开下单接口，所有「自动下单」方案都要读取客户端登录态。系统不碰账户、不碰密码——这是产品边界，不是技术限制。执行交回给券商的条件单，系统只负责「提醒 + 记录」。

**3. 为什么复盘对话不塞进 Web 页面？**
页面是盘中 10 秒刷新的看板；复盘是需要多轮推理的深聊。硬塞进去等于重写会话、流式与工具调用，是用劣势打自己的优势。两边用文件单向握手：页面只读，判断沉淀在文本里。

**4. 为什么是「规则 + 本地数据」，而不是让模型直接看 K 线？**
重计算（SQL 聚合、涨跌停推导、回测）都在本地完成，结论可复现、可回测；模型只在外部复盘对话里辅助阅读结论表。这一原则同时控制了成本与可验证性。

## 已知局限

- A–I 九类模式中，回测覆盖仍不完整：目前只有部分模式做过系统性对照，其余仍在验证。
- 数据来自公开行情接口，存在限流、改版与历史深度限制；历史回补依赖本地库。
- 当前主要面向 Windows（计划任务、`.vbs`、桌面窗口）；核心 Python 脚本可跨平台运行，但需要自行调整调度。
- DuckDB 单写者限制仍在：看板、盘中引擎、批处理并发时靠重试兜底。
- 题材/概念数据仍在完善，异动原因存在错标，需要人工复核。
- 产品内目前**不包含在线 LLM 推理功能**；AI 主要用于项目开发协作与外部复盘对话（见 [AI 协作开发说明](docs/AI协作开发.md)）。

## 项目结构

```text
scripts/      数据源、ETL、特征、扫描、盘中引擎、复盘、工具脚本
app/          本地 Web 看板（server.py / index.html / chart.py / launcher.py）
config/       groups.example.yaml（示例自选分组）
docs/         产品说明、架构与运行、数据源清单、AI 协作说明、项目陈述素材
docs/images/  界面截图与架构图
```

核心脚本：

| 脚本 | 职责 |
|---|---|
| `scripts/feed.py` | 公开行情接口统一封装：限流、重试、多源切换、缓存 |
| `scripts/store.py` | DuckDB 连接、建表、幂等写入、Parquet 导出 |
| `scripts/etl.py` / `etl_snap.py` | 收盘数据入库与全市场快照 |
| `scripts/derive_zt.py` | 由日线推导涨跌停与连板（不依赖池子） |
| `scripts/features.py` | 个股 / 板块日频特征表 |
| `scripts/daily.py` | 收盘流水线 + 数据健康闸门 |
| `scripts/scan.py` | A–I 类候选扫描 |
| `scripts/signal_engine.py` | 盘中 30 秒状态机 |
| `scripts/review.py` | T+1 / T+3 / T+5 复盘与规则调整检查 |
| `app/server.py` | 本地 Web 看板服务 |

完整的模块与运行说明见 [架构与运行](docs/架构与运行.md)。

## 开发方式

这是一个 **AI 辅助开发（vibe coding）** 的个人项目：作者负责产品定义、规则设计、数据口径与验收，AI 编程助手负责大量代码实现、排障与文档起草。项目保留了产品说明、架构文档与 changelog，所有关键取舍都可以回到具体原因和验证方式。

- 想了解开发过程与分工：[AI 协作开发说明](docs/AI协作开发.md)
- 想了解产品思考与面试讲法：[产品说明](docs/产品说明.md)、[项目陈述与面试要点](docs/项目陈述与面试要点.md)
- 数据源实测记录：[数据源与能力清单](docs/数据源与能力清单.md)

## 路线图

- [ ] 补齐 A–I 模式的历史回测与分环境验证
- [ ] 完善题材归属 / 龙头比较视图
- [ ] 评估 SQLite WAL 或读写分离，解决 DuckDB 单写者限制
- [ ] 增加 AI 能力：公告/研报摘要、可配置 API key 的复盘问答（当前已提供离线摘要 + 复制提问）
- [ ] 跨平台打包与更简单的首次初始化流程

## 免责声明

本项目仅用于个人研究与复盘，**不构成投资建议**，不承诺任何收益。所有数据来自公开行情接口；系统不读取、不存储任何交易账户信息。使用本项目产生的任何后果由使用者自行承担。

## 第三方组件

- 图表：TradingView Lightweight Charts™ v4.2.0（Apache-2.0），文件位于 `app/static/lightweight-charts.js`，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## License

MIT © 2026 Hong Lei。详见 [LICENSE](LICENSE)。
