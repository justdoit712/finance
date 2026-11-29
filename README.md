# 03-a-share 分支 — 中国 A 股量化投研系统 (A-Share Quant System)

[![Branch: 03-a-share](https://img.shields.io/badge/branch-03--a--share-red.svg)](https://github.com/justdoit712/finance/tree/03-a-share)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

专用于中国 A 股市场（沪深京交易所及场内 ETF）的量化投研、本地数据湖、回测、组合优化与 K 线可视化（纯免费零 Token 路线）。

---

## 一、 标的资产池与数据映射 (A-Share Universe)

| 类别 | 标的名称 | 代表代码 | 核心用途与投研价值 |
|:---|:---|:---|:---|
| **宽基核心指数** | 上证指数 / 沪深 300 / 中证 500 / 创业板指 | `000001.SH`, `000300.SH`, `000905.SH`, `399006.SZ` | 大盘基准、市场 Beta 择时、风格强弱对比 |
| **核心蓝筹与龙头** | 贵州茅台 / 宁德时代 / 招商银行 / 中国平安 | `600519.SH`, `300750.SZ`, `600036.SH`, `601318.SH` | 消费 / 新能源 / 金融核心权重股与基本面研究 |
| **高股息红利资产** | 长江电力 / 中国神华 / 工商银行 | `600900.SH`, `601088.SH`, `601398.SH` | 防御性红利策略、低波高股息组合配置 |
| **场内宽基与行业 ETF** | 沪深300ETF / 科创50ETF / 红利ETF / 半导体ETF | `510300.SH`, `588000.SH`, `510880.SH`, `512480.SH` | 赛道轮动与组合配置，规避个股黑天鹅 |
| **ETF 期权标的** | 上证 50ETF / 沪深 300ETF | `510050.SH`, `510300.SH` | 欧式 ETF 期权定价、隐含波动率与对冲研究 |
| **海外流动性** | 美联储利率 / 美元指数 / 10 年期美债 | FRED: `FEDFUNDS`, `DTWEXBGS`, `DGS10` | 外资风险偏好、人民币汇率与 A 股估值的外部驱动 |

---

## 二、 核心技能与功能模块 (Core Skills, 共 9 个)

全部技能遵循 [SKILL.md](https://skills.sh) 规范，MIT 协议纯净，无重型后端或闭源客户端绑定。

```text
skills/
├── [A 股数据总线与行情可视化]
│   ├── cn-data/            # 免费 A 股统一数据引擎（TDX TCP + 仿射复权 + 东财/腾讯/新浪/巨潮 + Parquet/DuckDB）
│   ├── kline-chart/        # A 股交互式 K 线看板（默认东财源 + 红涨绿跌，支持 tdx: 与 local: 离线 Parquet）
│   └── tradingview/        # 盘后选股扫描与预计算技术指标（SSE / SZSE，免费数据延迟约 15 分钟）
├── [行情备份、基本面与海外宏观]
│   ├── yahoo-finance/      # A 股日线备用源与交叉核对（600519.SS / 000858.SZ，免 Key）
│   ├── simplywallst/       # 基本面估值评分、分红历史（覆盖沪深 7,000+ 只股票）
│   └── fred-macro/         # 美国宏观与全球流动性（需免费 FRED_API_KEY）
└── [量化回测、组合优化与衍生品]
    ├── [backtesting](./skills/backtesting/)        # 5 阶段量化回测框架（已接入 akquant A 股 T+1、分板块涨跌停、印花税与整手规则）
    ├── portfolio/          # 组合优化（Markowitz、Black-Litterman、HRP / HERC / NCO）
    └── option-pricing/     # 期权定价与 Greeks（适用于 50ETF / 300ETF 欧式期权）
```

| 技能 | 定位 | 当前状态 |
|:---|:---|:---|
| [cn-data](./skills/cn-data/) | A 股免费数据主力 & Parquet 数据湖 | **已打通**（纯 Python TDX 直连 + 仿射复权 + 东财/腾讯/新浪/巨潮 + DuckDB） |
| [kline-chart](./skills/kline-chart/) | A 股交互式 K 线看盘 | **已适配 A 股**（默认 `eastmoney:600519`、`red_up` 红涨绿跌，支持 `tdx:`、`local:` 与回测买卖点叠加） |
| [tradingview](./skills/tradingview/) | 盘后选股扫描 | 可用；后续可按需裁剪为中国市场专用 |
| [yahoo-finance](./skills/yahoo-finance/) | 日线备份 / 交叉核对 | 可用，无需改动 |
| [simplywallst](./skills/simplywallst/) | 基本面估值参考 | 可用，无需改动 |
| [fred-macro](./skills/fred-macro/) | 海外宏观流动性 | 可用；需设置 `FRED_API_KEY` |
| [backtesting](./skills/backtesting/) | A 股规则回测引擎 | **已适配 A 股**（接入 `akquant` Rust 内核，保留全部 30+ 指标/Copula 前向模拟/基本面评分） |
| [portfolio](./skills/portfolio/) | 组合优化 | 可用；可直接消费 `ashare` 回测导出的收益矩阵 |
| [option-pricing](./skills/option-pricing/) | 期权定价 | 可用；A 股期权数据后续补充 |

---

## 三、 后续建设规划 (Roadmap)

1. ✅ **第一期：A 股免费数据底座与看盘打通**（已完成）
   - 构建 `cn-data` 统一引擎与 `data/parquet/` 增量数据湖，已与东方财富/腾讯完成多源前复权交叉核验。
   - 完成 `kline-chart` A 股默认配置与本地 Parquet / TDX 适配器接入。
2. ✅ **第二期：A 股交易规则回测适配**（已完成）
   - 在 `backtesting` 中接入 `akquant`（`ashare_engine.py`）：原生执行 **T+1**、**分板块涨跌停**（±10% / ±20% / ±30% / ±5%）、**100 股整手**、**佣金 + 卖出印花税 0.05%（ETF 免税）+ 过户费** 与 **停牌跳过**。
   - 打通 `cn-data`（Parquet）→ `backtesting`（`ashare`）→ `portfolio`（HRP/Markowitz 收益矩阵）与 `kline-chart`（真实回测买卖点叠加）。
3. **第三期（按需扩展）**：A 股短线情绪复盘工作流、国内宏观指标（CPI/PMI/M2/社融/LPR）与 50ETF/300ETF 期权行情。

> [!NOTE]
> 自 2024-08-19 起交易所不再披露北向资金每日净买入，本分支不包含任何已失效的日度北向净流入因子。

---

## 四、 快速上手 (Quick Start)

### 1. 增量同步 A 股数据到本地 Parquet 数据湖 (`cn-data`)
```bash
# 一键同步预设核心指数、蓝筹股与宽基/行业 ETF
python skills/cn-data/scripts/cn_data.py sync --preset

# 指定股票增量同步，并用 DuckDB 执行跨标的 SQL 查询
python skills/cn-data/scripts/cn_data.py sync --symbols 600519,300750,510300 --count 1500
python skills/cn-data/scripts/cn_data.py query --sql "SELECT ts_code, count(*) AS bars, max(date) AS last_dt FROM daily_qfq GROUP BY ts_code"

# 查看指数实时、板块排行、龙虎榜席位与巨潮公告
python skills/cn-data/scripts/cn_data.py indices
python skills/cn-data/scripts/cn_data.py sectors --kind industry --limit 10
python skills/cn-data/scripts/cn_data.py dragon-tiger --summary
python skills/cn-data/scripts/cn_data.py announcements --symbol 600519 --keyword 年报
```

### 2. 启动 A 股交互式 K 线看板 (`kline-chart`)
```bash
# 按 A 股默认配置启动（东方财富 600519 日线 + 红涨绿跌）
python skills/kline-chart/scripts/kline_chart.py serve

# 使用纯 Python 通达信 TCP 直连源或本地 Parquet 离线看盘
python skills/kline-chart/scripts/kline_chart.py serve --symbol tdx:300750 --interval 1d
python skills/kline-chart/scripts/kline_chart.py serve --symbol local:600519 --interval 1d

# 导出单文件离线交互 K 线 HTML
python skills/kline-chart/scripts/kline_chart.py export --symbol local:510300 -o hs300etf.html
```

### 3. 组合优化、回测与期权定价
```bash
python skills/portfolio/scripts/cli.py hrp
python skills/backtesting/scripts/backtesting.py run --prices skills/backtesting/assets/sp500_returns.csv
python skills/option-pricing/scripts/option_pricing.py binomial --S 3.0 --K 3.0 --T 0.25 --r 0.02 --sigma 0.20 --style european
```
