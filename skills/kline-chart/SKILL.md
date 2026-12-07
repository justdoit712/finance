---
name: kline-chart
description: "全球外汇与美元指数交互式 K 线看板及离线静态 HTML 导出技能（基于 TradingView Lightweight Charts v4.2.3）。默认聚焦 G10 直盘与交叉盘（EURUSD / USDJPY / GBPUSD / AUDUSD / USDCAD / USDCHF / AUDJPY）、离岸人民币（USDCNH）及美元指数（DXY），采用动静分离架构：Yahoo Finance 历史底图长缓存 + Swissquote 瑞讯银行 BBO 真实 Bid/Ask/点差实时推送（DXY 与 USDCNH 由东方财富 push2 兜底），支持 Twelve Data 备源、1h 自动重采样 4h、均线/布林带/策略买卖点叠加与离线导出。"
license: MIT
---

# K-Line Chart — 外汇与美元指数交互式 K 线看板

基于本地打包的 **TradingView Lightweight Charts v4.2.3** 构建的外汇 K 线可视化工具，零重型前端或 Python 依赖。

---

## 目录结构

```text
skills/kline-chart/
├── SKILL.md                                             ← 本说明文档
├── assets/
│   ├── defaults.json                                    ← 外汇核心标的池、周期、刷新频率与配色
│   └── lightweight-charts.standalone.production.js      ← 本地打包的 Lightweight Charts v4.2.3
└── scripts/
    ├── providers.py                                     ← 外汇多源行情适配器（动静分离）
    └── kline_chart.py                                   ← 实时看板服务 + 静态 HTML 导出 CLI
```

---

## 四层数据源与路由策略 (`provider:SYMBOL`)

> 默认路由 `fx` 采用**动静分离架构**：
> - **L2 历史底图（长缓存 10 分钟）**：主源 **Yahoo Finance**（自动将 `1h` 聚合为 `4h`），自动兜底 **东方财富 `push2his`**（免代理直连）及可选 **Twelve Data**（设置 `TWELVEDATA_API_KEY` 时启用，带 600s 缓存防限流）。
> - **L1 实时跳动（`/api/tick` 每 10 秒）**：G10 直盘与交叉盘直连 **Swissquote 瑞讯银行 BBO**（顶部状态栏同步显示实时 **Bid / Ask / 点差 pips**）；`DXY` 与 `USDCNH` 自动路由至 **东方财富 `push2`** 实时快照。

> 默认看盘定位为**宏观汇率观察**（非高频交易）：默认展示 `USDCNH` 日线与双均线，`strategy=none`（不叠加买卖点箭头，可随时开启），顶部状态栏实时显示 **美元强弱状态卡 (`DXY` + 均线位置 + 近 1 年分位)**，点击卡片直接切到美元指数走势。

| 内部标准码 | 说明 | Swissquote BBO | Yahoo Finance | 东方财富 `secid` | Twelve Data |
|---|---|---|---|---|---|
| `USDCNH` | 美元/离岸人民币（默认） | *走东财 `push2`* | `CNH=X`（备 `USDCNH=X`） | `133.USDCNH` | `USD/CNH` |
| `USDCNY` | 美元/在岸人民币 | — | `CNY=X`（备 `USDCNY=X`） | — | `USD/CNY` |
| `USDJPY` | 美元/日元 | `USD/JPY` | `USDJPY=X` | `119.USDJPY` | `USD/JPY` |
| `DXY` | 美元指数（强弱基准） | *走东财 `push2`* | `DX-Y.NYB` | `100.UDI` | `DXY` |
| `EURUSD` | 欧元/美元 | `EUR/USD` | `EURUSD=X` | `119.EURUSD` | `EUR/USD` |
| `GBPUSD` | 英镑/美元 | `GBP/USD` | `GBPUSD=X` | `119.GBPUSD` | `GBP/USD` |
| `AUDUSD` | 澳元/美元 | `AUD/USD` | `AUDUSD=X` | `119.AUDUSD` | `AUD/USD` |
| `USDTCNH` | USDT 理论折算人民币 | `BN C2C / OKX C2C` | `USDCNH × USDT-USD` | — | — |

> 顶部状态栏同步内置 **USDT/CNY 场外溢价监控卡**（`/api/usdt-cny`：Binance C2C 主源 / OKX C2C 备源，清洗 `maxAmount >= 5000` 与置顶广告后取有效前 5 档中位数，计算相对 `USDCNH` 的场外溢价率），点击卡片可一键查看 `USDTCNH` 理论折算 K 线。

> 也支持直接输入任意 6 位交叉盘（如 `EURJPY`、`EUR/GBP`、`NZDUSD`）自动推断路由，或显式指定 `yahoo:EURUSD=X`、`eastmoney:100.UDI`、`twelvedata:EUR/USD`、`--csv path/to/ohlcv.csv`。

---

## 快速上手 (Quick Start)

### 1. 启动外汇实时交互看板

```bash
# 默认启动：EURUSD 1 小时线，每 10 秒通过 /api/tick 刷新 Swissquote BBO 报价
python skills/kline-chart/scripts/kline_chart.py serve

# 看美元/日元 15 分钟线或美元指数 DXY 1 小时线
python skills/kline-chart/scripts/kline_chart.py serve --symbol USDJPY --interval 15m --refresh 10
python skills/kline-chart/scripts/kline_chart.py serve --symbol DXY --interval 1h

# 看离岸人民币 USDCNH 日线并叠加布林带反转信号
python skills/kline-chart/scripts/kline_chart.py serve --symbol USDCNH --interval 1d --strategy bbands_contrarian
```

### 2. 导出单文件离线静态 HTML

```bash
# 导出 EURUSD 近 1 年日线交互 K 线
python skills/kline-chart/scripts/kline_chart.py export --symbol EURUSD --interval 1d --range 1y -o D:/empty/eurusd_kline.html

# 从本地 OHLCV CSV 导出（完全离线）
python skills/kline-chart/scripts/kline_chart.py export --csv data/fx_ohlcv.csv -o D:/empty/fx_local.html
```

---

## 核心交互功能

- **多周期**：`1m`、`5m`、`15m`、`1h`、`4h`、`1d`、`1wk`。
- **精确外汇小数位与 BBO 点差**：JPY 货币对与 DXY 自动 3 位小数、`USDCNH` 4 位小数、非美直盘 5 位小数；状态栏实时显示 **Bid / Ask / 点差 (pips)**。
- **主图叠加与信号**：`SMA20`、`SMA60`、布林带 `(20, 2.0)`、成交量（默认关闭，按需勾选），以及 `sma_crossover`、`bbands_contrarian`、`rsi_meanrev`、`macd_crossover` 策略买卖点标记。
- **请求并发保护与无闪烁刷新**：工具栏快速切换标的/周期时自动中断在途旧请求，自动轮询保留缩放平移视口。

---

## 依赖说明

仅依赖 Python 3.10+ 标准库与 `requests`（缺少 `requests` 时自动回退 `urllib.request`），**无需 `scipy`、`matplotlib` 或 `plotly`**。
