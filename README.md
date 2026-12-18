# 短线助手

一个跑在本机的 A 股短线复盘工具：收盘后把数据收进来、按自己的规则扫候选、盘中盯状态、第二天回头核对。前后四段，用 Python + DuckDB 接在一起。

它不是荐股软件，也不自动下单。它解决的是我自己的一个问题：每天盘中的判断，过几个小时就模糊了；第二天想复盘“昨天为什么这么看”，已经没有东西可以核对。

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![DuckDB](https://img.shields.io/badge/Storage-DuckDB-FFF000?logo=duckdb&logoColor=black)
![License](https://img.shields.io/badge/License-MIT-green)

![短线助手首页](docs/images/app-home.png)

> 截图用的是合成演示数据（`scripts/demo_seed.py`），页面上的标的都是随机生成的示例，不是真实行情。

## 为什么做它

我做短线，持仓一般 1–3 天。每天面对 5,600 多只股票、上百条涨停、轮动很快的板块。笔记写过，表格也记过，但都对不上行情——“今天情绪不错”这种话，最后只剩一句感觉，过一个月根本不知道当时准不准。

所以把流程固定成四段：

1. 收盘后把全市场日线、涨跌停、龙虎榜、涨停原因收进本地库；
2. 用几套写好的规则跑出第二天的候选（A–I 九类，条件不一样）；
3. 盘中每 30 秒看一眼候选的状态有没有变化；
4. 第二天自动核对：触发了没有、T+1 / T+3 / T+5 表现怎么样。

这套东西不预测涨跌，也不自动交易。我把它当记录本和核对表用。

## 现在能做什么

- **数据**：5,600 多只 A 股的日线，约 573 万行（DuckDB 单文件），另有全市场快照、涨跌停推导、龙虎榜、涨停原因、题材归属。数据来自腾讯 / 新浪 / 东财的公开接口，限流比较烦，所以做了重试、多源切换和缓存。
- **候选**：A–I 九类模式扫描（连板接力、二次起爆、起爆前期、弧形爬坡、超跌反弹、二波启动、趋势加速、趋势套利、连阳慢涨），结果写进 `signals`。
- **盘中**：30 秒一轮的状态机（`WATCH / NEAR / BUY / ZT / WEAK / FAIL / TP / SL`），按 09:25–09:40、09:40–11:20、14:30–14:50 三个时段分配候选名额，定时补扫全市场异动。
- **复盘**：T+1 / T+3 / T+5 自动判定是否触发、收益与最大回撤、是否涨停、是否触及止盈止损；规则改动要过样本门槛。
- **页面**：本地 Web 看板四页（候选 / 盘中 / 跟踪 / 规则），顶部有数据状态条和“复盘提问”（离线生成当日摘要，复制去问任意 AI）。
- **质量**：数据健康闸门（覆盖率不足、涨停推导对不上就不出结论）、冒烟体检、`CHANGELOG.md` 全程留痕。

## 系统结构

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

细节见 [架构与运行](docs/架构与运行.md)。

## 快速开始

> 仓库不含行情数据库和个人配置。第一次运行要联网抓公开行情，可能被限流；完整步骤见 [架构与运行](docs/架构与运行.md)。

```powershell
# 1. 依赖（Python 3.10+；我本机是 3.13.9 / Windows）
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# 2. 自选分组
copy config\groups.example.yaml config\groups.yaml

# 3. 环境自检（建空库；加 --fetch 可以抓最小数据）
python scripts/bootstrap.py

# 4. 首次：建行业基准，再跑一次收盘流水线（需在交易日收盘后）
python scripts/industry_map.py
python scripts/daily.py --date YYYY-MM-DD

# 5. 体检
python scripts/smoke.py

# 6. 启动看板
python app/server.py --port 8800
# 浏览器打开 http://127.0.0.1:8800
```

macOS / Linux 把 `copy` 换成 `cp`；`.vbs` 只适用于 Windows。也可以 `python app/launcher.py` 开桌面窗口（需要 `pywebview`，没装会自动回退到浏览器）。

## 演示模式（不用联网，也不用真实行情）

```powershell
python scripts/demo_seed.py
$env:SA_DB_PATH="db/demo.duckdb"
python app/server.py --port 8800
```

合成数据（60 只 × 130 个交易日，固定种子），**只用来展示页面和流程**；只写 `db/demo.duckdb`，不碰真实库。

## 几个当时纠结的点

**为什么是 DuckDB，不是 SQLite。** 列存、全市场聚合快，单文件不用装服务。代价我踩到过：它跨进程做不到“一写多读”，而我的看板、盘中引擎、批处理是三方并发——现在靠连接重试顶着，长期要么迁 SQLite WAL，要么读写分离。选它的时候就知道这个坑，当时觉得值得。

**为什么不做自动交易。** 券商客户端没有公开的下单接口，市面上所谓“自动下单”基本都要读客户端登录态。我不碰账户、不碰密码——执行交回给券商的条件单，系统只做提醒和记录。

**为什么复盘对话不放进页面。** 页面是盘中 10 秒刷新的看板，复盘是坐下来慢慢聊的。塞进去等于重写会话、流式、工具调用，不划算。现在页面只读，判断和规则沉淀在本地文件里，复盘另开会话聊。

**为什么不让模型直接看 K 线。** SQL 聚合、涨跌停推导、回测这些重活都在本地做，结果可复现；模型只在外部对话里读结论表。省 token，也不容易编数字。

## 已知的问题

- A–I 九类只做过部分回测，大部分规则还在验证，别把它当“稳定盈利”的东西；
- 数据来自公开接口，有限流、改版和历史深度的问题；
- 主要跑在 Windows（计划任务、`.vbs`），核心脚本能跨平台，但调度要自己配；
- DuckDB 单写者的限制还在；
- 产品里没有在线 LLM 推理，AI 主要用在开发协作上。

## 怎么开发出来的

这是个 AI 辅助开发的项目：需求、规则、数据口径、验收是我定的；代码、脚本、文档大量由 AI 编程助手起草。项目里保留了全部 changelog、设计取舍，还有一次真实故障的排查——连续三个交易日没有新数据，页面却一切正常，根子是父子进程抢 DuckDB 的写锁、异常又被 `pythonw` 吞了。

- [AI 协作开发说明](docs/AI协作开发.md)
- [产品说明](docs/产品说明.md)
- [数据源与能力清单](docs/数据源与能力清单.md)

## 路线图

- [ ] A–I 回测补全，分环境验证
- [ ] 题材归属 / 龙头比较视图
- [ ] DuckDB 单写者：迁 SQLite WAL 或读写分离
- [ ] 公告 / 研报摘要、可配置 API key 的复盘问答（现在只有离线摘要 + 复制提问）
- [ ] 跨平台打包、首次初始化再简单一点

## 免责声明

个人研究用，**不构成投资建议**，不承诺收益。数据来自公开行情接口；系统不读取、不存储任何交易账户信息。用它的后果自己承担。

## 第三方组件

- 图表：TradingView Lightweight Charts™ v4.2.0（Apache-2.0），文件在 `app/static/lightweight-charts.js`，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## License

MIT © 2026 Hong Lei。详见 [LICENSE](LICENSE)。
