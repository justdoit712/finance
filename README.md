# 04-forex 分支 — 全球外汇与美元指数专属量化投研系统 (Forex Quant System)

[![Branch: 04-forex](https://img.shields.io/badge/branch-04--forex-blue.svg)](https://github.com/justdoit712/finance/tree/04-forex)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

专用于宏观汇率观察与全球外汇投研：核心聚焦 **人民币/美元汇率 (`USDCNH` / `USDCNY`)**、**美元/日元汇率 (`USDJPY`)** 与 **美元强弱评估 (`DXY` 美元指数 + 均线/分位状态卡)**，同时完整兼容 G10 主流直盘/交叉盘、宏观利差因子与回测框架（全免费零付费订阅路线）。

---

## 一、 四层免费外汇数据源选型架构 (4-Layer Data Stack)

| 层级与用途 | 数据源 | 认证 / 限额 | 核心字段与优势 | 阶段 |
| :--- | :--- | :--- | :--- | :--- |
| **L1 实时报价 (`/api/tick`)** | **Swissquote BBO**（主源） | 免 Key，无硬限 | 真实 **Bid / Ask / 点差 (pips)**，毫秒级银行间盘口 | ✅ Phase 1 |
| **L1/L2 实时 & K 线兜底** | **东方财富 `push2` / `push2his`** | 免 Key，国内直连 | 补齐 `DXY` (`100.UDI`) 与 `USDCNH` (`133.USDCNH`) 实时与历史，免代理直连 | ✅ Phase 1 |
| **L2 看盘历史 K 线（底座）** | **Yahoo Finance**（零配置主源） | 免 Key | 覆盖 G7 + `DXY` + `USDCNH`，10 分钟长缓存，支持 `1h` 自动聚合 `4h` | ✅ Phase 1 |
| **L2 看盘历史 K 线（备源）** | **Twelve Data**（可选高精度备源） | 免费 Key：800 次/天、8 次/分 | 全周期干净 K 线（1m~1d），内置 600s 缓存防限流 | ✅ Phase 1 |
| **L3 回测历史库** | **Dukascopy Bank** | 免 Key，免费下载 | **20 年+ 真实 Bid/Ask 逐笔 Tick 与点差**，直接转 Parquet 存 DuckDB | 🔜 Phase 2 (`fx-data`) |
| **L4 宏观、利差与持仓因子** | **FRED** + **AkShare** + **CFTC COT** | FRED 免费 Key；后两者免 Key | 美债曲线/央行利率/中美利差/CFETS 报价/CME 机构净持仓 | 🔜 Phase 2 (`fx-data`) |

---

## 二、 核心标的池与 Symbol 映射表 (FX Universe)

| 内部标准码 | 中文名称 | Swissquote BBO | Yahoo Finance | 东方财富 `secid` | Twelve Data | Dukascopy (Phase 2) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `USDCNH` | 美元/离岸人民币 | *走东财 `push2`* | `CNH=X`（备 `USDCNH=X`） | `133.USDCNH` | `USD/CNH` | `USD/CNH` |
| `USDCNY` | 美元/在岸人民币 | — | `CNY=X`（备 `USDCNY=X`） | — | `USD/CNY` | — |
| `USDJPY` | 美元/日元 | `USD/JPY` | `USDJPY=X` | `119.USDJPY` | `USD/JPY` | `USD/JPY` |
| `DXY` | 美元指数 | *走东财 `push2` / Yahoo* | `DX-Y.NYB` | `100.UDI` | `DXY` | `DOLLARIDXUSD` |
| `EURUSD` | 欧元/美元 | `EUR/USD` | `EURUSD=X` | `119.EURUSD` | `EUR/USD` | `EUR/USD` |
| `GBPUSD` | 英镑/美元 | `GBP/USD` | `GBPUSD=X` | `119.GBPUSD` | `GBP/USD` | `GBP/USD` |
| `AUDUSD` | 澳元/美元 | `AUD/USD` | `AUDUSD=X` | `119.AUDUSD` | `AUD/USD` | `AUD/USD` |
| `USDCAD` | 美元/加元 | `USD/CAD` | `USDCAD=X` | `119.USDCAD` | `USD/CAD` | `USD/CAD` |
| `USDCHF` | 美元/瑞郎 | `USD/CHF` | `USDCHF=X` | `119.USDCHF` | `USD/CHF` | `USD/CHF` |
| `AUDJPY` | 澳元/日元 | `AUD/JPY` | `AUDJPY=X` | `119.AUDJPY` | `AUD/JPY` | `AUD/JPY` |
| `USDTCNH` | USDT 理论折算人民币 | *场外 BN C2C / OKX C2C* | `USDCNH × USDT-USD` | — | — | — |

> 顶部状态栏内置 **USDT/CNY 场外溢价监控**（`/api/usdt-cny`）：实时抓取 Binance C2C（备源 OKX C2C）清洗 `maxAmount >= 5000` 前 5 档中位数，计算相对 `USDCNH` 的场外溢价率，点击卡片一键切换至 `USDTCNH` 理论折算 K 线。

---

## 三、 核心技能与功能模块 (Core Skills, 共 7 个)

全部技能遵循 [SKILL.md](https://skills.sh) 规范，代码高度轻量化，无重型第三方金融包依赖。

```text
skills/
├── [外汇看盘、多源行情与宏观利差]
│   ├── kline-chart/        # 外汇交互式 K 线看板（Yahoo 历史长缓存 + Swissquote BBO/东财实时跳动）
│   ├── yahoo-finance/      # G7 / DXY / USDCNH 多周期 OHLCV 历史与报价直连
│   ├── tradingview/        # Forex 市场扫描与 ~300 列预计算技术指标/评级
│   └── fred-macro/         # 美元指数 (DTWEXBGS)、联邦基金利率 (DFF)、2Y/10Y 美债、ECB/BOJ 利率
└── [量化回测、组合优化与衍生品定价]
    ├── backtesting/        # 5 阶段量化回测、30+ 绩效比、Copula 前向模拟与 Walk-Forward 验证
    ├── portfolio/          # 多货币/多策略组合优化（Markowitz、Black-Litterman、HRP / HERC / NCO）
    └── option-pricing/     # 纯 NumPy 极速期权定价（支持含外币无风险利率 q 的 Garman-Kohlhagen/BS）
```

| 技能 | 定位 | 当前状态 |
| :--- | :--- | :--- |
| [kline-chart](./skills/kline-chart/) | 外汇实时 K 线看盘 & 离线导出 | **已适配外汇**（动静分离 10m 缓存 + 10s BBO 实时点差、精确小数位、`4h` 自动聚合） |
| [yahoo-finance](./skills/yahoo-finance/) | G7 / DXY / USDCNH 历史底座 | 可用，无需改动 |
| [tradingview](./skills/tradingview/) | 外汇盘面扫描与技术指标 | 可用（支持 `market=forex`） |
| [fred-macro](./skills/fred-macro/) | 美联储与全球利差宏观时序 | 可用；需设置免费 `FRED_API_KEY` |
| [backtesting](./skills/backtesting/) | 学术级全流程量化回测引擎 | 可用；Phase 2 将接入 Dukascopy 点差/隔夜利息规则 |
| [portfolio](./skills/portfolio/) | 多策略/多币种风险平价配置 | 可用 |
| [option-pricing](./skills/option-pricing/) | 外汇期权定价与波动率 Greeks | 可用 |

---

## 四、 建设路线图 (Roadmap)

1. ✅ **Phase 1：外汇实时看盘与 L1/L2 多源打通**（已完成）
   - 保留 7 个外汇核心技能，裁剪股票专属冗余技能。
   - 完成 `kline-chart` 外汇改造：接通 **Swissquote BBO**（`/api/tick` 真实 Bid/Ask/点差）、**Yahoo Finance**（L2 历史主源 + `1h->4h` 聚合）、**东方财富 `push2`/`push2his`**（`DXY` / `USDCNH` 补齐与直连兜底）与 **Twelve Data** 备源。
2. 🔜 **Phase 2：`fx-data` 本地数据湖与回测级扩展**（待启动）
   - 封装独立 `fx-data` 技能：接入 **Dukascopy**（`dukascopy-python` / `.bi5` 逐笔 Tick 与点差）写入 Parquet + DuckDB。
   - 接入 **FRED** + **AkShare**（`bond_zh_us_rate`、`fx_spot_quote`）+ **CFTC COT** 宏观与持仓因子，并支持回测点差/滑点/隔夜利息（Swap）。

---

## 五、 快速上手 (Quick Start)

### 1. 启动外汇交互式实时看板 (`kline-chart`)

```bash
# 默认启动：EURUSD 1 小时线，每 10 秒轮询 Swissquote BBO 实时报价与点差
python skills/kline-chart/scripts/kline_chart.py serve

# 切换 USDJPY / USDCNH / DXY
python skills/kline-chart/scripts/kline_chart.py serve --symbol USDJPY --interval 15m --refresh 10
python skills/kline-chart/scripts/kline_chart.py serve --symbol DXY --interval 1h
python skills/kline-chart/scripts/kline_chart.py serve --symbol USDCNH --interval 1d --strategy bbands_contrarian

# 导出单文件离线交互 K 线 HTML
python skills/kline-chart/scripts/kline_chart.py export --symbol EURUSD --interval 1d --range 1y -o D:/empty/eurusd.html
```

### 2. 命令行行情与量化工具

```bash
# TradingView 外汇全市场扫描
python skills/tradingview/scripts/fetch_tradingview.py quote FX:EURUSD

# 组合优化与期权定价（外汇 Garman-Kohlhagen 等价于传入外币无风险利率 --q）
python skills/portfolio/scripts/cli.py hrp
python skills/option-pricing/scripts/option_pricing.py bs --S 1.0830 --K 1.0850 --T 0.25 --r 0.045 --q 0.030 --sigma 0.08
```
