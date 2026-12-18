# 短线助手

一个跑在本机的 A 股短线复盘工具：收盘拉数据、按自己的规则扫候选、盘中盯状态、第二天回头核对。整个流程用 Python + DuckDB 串起来。

它不荐股，也不自动下单。做这个是因为我自己的一个老毛病：盘中当时的判断过几小时就模糊了，第二天想复盘“昨天为什么这么看”，根本没东西可对。

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![DuckDB](https://img.shields.io/badge/Storage-DuckDB-FFF000?logo=duckdb&logoColor=black)
![License](https://img.shields.io/badge/License-MIT-green)

![短线助手首页](docs/images/app-home.png)

> 截图用的是合成演示数据（`scripts/demo_seed.py`），页面上的标的都是随机生成的示例，不是真实行情。

## 为什么做它

平时做短线，持仓一般 1–3 天。每天面对 5,600 多只股票、上百条涨停和来回轮动的板块，笔记和表格都记过，但很难和行情严丝合缝地对上。像“今天情绪不错”这种话，过一个月只剩一句空话，根本不知道当时到底准不准。

后来干脆把每天的流程固定成四步：收盘把全市场日线、涨跌停、龙虎榜和涨停原因收进本地库；用写好的 A–I 九类规则扫出第二天的候选；盘中每 30 秒看一眼候选状态有没有变；第二天自动核对有没有触发，以及 T+1 / T+3 / T+5 表现怎么样。

这套东西不预测涨跌，也不碰交易，对我来说就是个记录本加核对表。

## 现在能做什么

- 数据层面：本地存了 5,600 多只 A 股的日线，约 573 万行（DuckDB 单文件），还有全市场快照、涨跌停推导、龙虎榜、涨停原因和题材归属。数据走的是腾讯、新浪、东财的公开接口，限流比较烦，所以加了重试、多源切换和缓存。
- 候选扫描：跑 A–I 九类模式（连板接力、二次起爆、起爆前期、弧形爬坡、超跌反弹、二波启动、趋势加速、趋势套利、连阳慢涨），结果写进 `signals`。
- 盘中监控：每 30 秒跑一轮状态机（`WATCH / NEAR / BUY / ZT / WEAK / FAIL / TP / SL`），按 09:25–09:40、09:40–11:20、14:30–14:50 三个时段分配候选名额，期间还会定时补扫全市场异动。
- 自动复盘：按 T+1 / T+3 / T+5 核对是否触发、收益和最大回撤、是否涨停、有没有碰止盈止损；改规则的话要过样本门槛。
- 本地看板：Web 端分候选、盘中、跟踪、规则四页，顶部带数据状态条和“复盘提问”（离线生成当日摘要，方便复制去问 AI）。
- 质量兜底：设了数据健康闸门（覆盖率不够、涨停推导对不上就不出结论），外加冒烟体检和全程留痕的 `CHANGELOG.md`。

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

> 仓库不含行情数据库和个人配置。第一次运行要联网抓公开行情，可能会被限流；完整步骤见 [架构与运行](docs/架构与运行.md)。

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

macOS / Linux 把 `copy` 换成 `cp` 就行，`.vbs` 只有 Windows 能用。也可以用 `python app/launcher.py` 开桌面窗口（需要 `pywebview`，没装会自动回退到浏览器）。

## 演示模式（不用联网，也不用真实行情）

```powershell
python scripts/demo_seed.py
$env:SA_DB_PATH="db/demo.duckdb"
python app/server.py --port 8800
```

这会生成一份固定种子的合成数据（60 只 × 130 个交易日），只写 `db/demo.duckdb`，不碰真实库，纯粹用来看页面和流程。

## 几个当时纠结的点

**为什么用 DuckDB 没用 SQLite**

列存做全市场聚合确实快，而且单文件不用起服务。代价我也踩到了：跨进程做不到“一写多读”，看板、盘中引擎和批处理三方并发时容易打架。现在先靠连接重试顶着，长期打算迁 SQLite WAL 或者做读写分离。选它之前就知道有这个坑，当时权衡下来觉得还是值。

**为什么不做自动交易**

券商客户端没有公开的下单接口，市面上的“自动下单”基本都要读客户端登录态。我不想碰账户和密码，实际执行还是交给券商条件单，这套系统只管提醒和记录。

**为什么不把复盘对话塞进页面里**

看板是盘中每 10 秒刷新的监控页，复盘是坐下来慢慢聊的事。强行塞进去等于要重写会话、流式输出和工具调用，不太划算。现在保持页面只读，判断和规则留在本地文件里，复盘另外开会话聊。

**为什么不让模型直接看 K 线**

SQL 聚合、涨跌停推导、回测这些重活都在本地跑，结果可复现；模型只在外部对话里看算好的结论表。这样既省 token，也不容易出现模型编数字的情况。

## 已知的问题

- A–I 九类目前只做过部分回测，大部分规则还在验证中，别当成什么“稳定盈利”的东西；
- 公开行情接口会有限流、改版和历史深度不足的问题；
- 我主要在 Windows 上用（计划任务 + `.vbs`），核心脚本能跨平台，但定时调度得自己配；
- DuckDB 单写者的限制还没彻底解决；
- 系统里没有接在线 LLM 推理，AI 主要用在平时写代码和开发协作上。

## 怎么开发出来的

这是个 AI 辅助开发的项目。需求、规则、数据口径和验收都是我自己定的，代码、脚本和文档有很大一部分是 AI 编程助手起草的。仓库里留了完整的 changelog 和设计取舍，还记录过一次挺典型的故障排查：连续三个交易日没拉到新数据，页面却看着一切正常，最后查出来是父子进程抢 DuckDB 的写锁，异常又被 `pythonw` 给吞了。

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

个人研究用，不构成投资建议，不承诺收益。数据来自公开行情接口；系统不读取、不存储任何交易账户信息。用它的后果自己承担。

## 第三方组件

图表：TradingView Lightweight Charts™ v4.2.0（Apache-2.0），文件在 `app/static/lightweight-charts.js`，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## License

MIT © 2026 Hong Lei。详见 [LICENSE](LICENSE)。
