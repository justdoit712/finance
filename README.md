# 02-crypto — 币安永续量化投研与看盘系统

[![Branch: 02-crypto](https://img.shields.io/badge/branch-02--crypto-orange.svg)](https://github.com/justdoit712/finance/tree/02-crypto)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

专用于币安 U 本位加密永续与 TradFi 永续合约的实时看盘、选币扫描与单标的量化策略投研系统。

---

## 一、 覆盖标的与数据源

| 类别 | 标的示例 | 数据接口与涵盖维度 |
|:---|:---|:---|
| **加密 U 本位永续** (`PERPETUAL`) | `BTCUSDT`、`ETHUSDT`、`TAUSDT`、`SOLUSDT` | 实时 WebSocket 逐笔成交 / DOM 盘口 / 热力图；历史 K 线、8h 资金费率、持仓量（OI） |
| **TradFi U 本位永续** (`TRADIFI_PERPETUAL`) | `NIOUSDT`、`TSLAUSDT`、`NVDAUSDT`、`XAUUSDT` | 同套 U 本位永续行情与历史数据，含美盘/全天候时段活跃度特征建模 |

---

## 二、 目录结构与核心模块

```text
.
├── flowsurface/                 # 原生 Rust/GPU 实时看盘终端源码（iced + wgpu）
├── launch_client.bat            # Windows 客户端一键启动入口
├── skills/
│   ├── flowsurface/             # 客户端代理/时区同步、多开隔离与源码编译启动器
│   ├── ticker-strategy/         # 双层单标的量化与主力行为分析工厂（一标一策）
│   └── tradingview/             # 加密与永续合约选币扫描器（免 API Key）
└── strategies/                  # 底层基石配置与按标的沉淀的策略包
    ├── _base_policies.yaml      # 第一层：资产大类底层交易基石
    ├── ETHUSDT/
    └── TAUSDT/
```

- **[flowsurface](./skills/flowsurface/SKILL.md)**：直连币安 U 本位永续（含加密与 TradFi 永续），提供 Candlestick / Footprint、TPO、Volume Profile、盘口热力图、DOM 深度梯子、逐笔成交、收藏夹快捷切换与自定义 `.ind` 指标渲染；启动器自动注入本机系统代理与本地时区，支持 `--profile` 多开。
- **[ticker-strategy](./skills/ticker-strategy/SKILL.md)**：围绕“底层交易基石 + 单标的主力行为摸排”双层架构，继承 `_base_policies.yaml` 资产大类风控底座，拉取 K 线、资金费率与持仓量完成主力六维技术拆解（插针扫损 / 突破诚实度 / 均线记忆 / 吸筹点火 / 北京时间作息 / 禁忌标签）、5 大主力战术剧本海选、Walk-Forward 样本外验证与参数高原检测，在 `strategies/<SYMBOL>/` 下输出 `profile.json`、`notes.md`（持久化盯盘笔记）、`config.yaml`、`strategy.py`、`report.md` 及 Flowsurface `.ind` 指标。
- **[tradingview](./skills/tradingview/SKILL.md)**：免 Key 调 TradingView 公开扫描接口，支持按 24 小时成交额、涨跌幅、RSI、ADX、日内波动率与技术综合评级批量筛选币安 U 本位永续及全网加密品种。

---

## 三、 实战工作流（选币 → 建模 → 看盘）

1. **全市场选币扫描**：通过 `tradingview` 按成交额、涨跌幅或超买超卖条件筛选目标币安永续合约。
2. **一标一策建模与验证**：通过 `ticker-strategy` 为筛选出的标的完成主力行为体检、沉淀人工盯盘笔记，并生成多战术剧本样本外回测报告、`strategy.py` 与 `.ind` 指标文件，后续按该标的脾气或底层基石微调后复跑验证。
3. **实时盯盘与订单流确认**：在 `flowsurface` 桌面端加载生成的 `.ind` 策略信号，结合盘口深度梯子、热力图与 Footprint 观察实时微观结构。

---

## 四、 快速上手

```bash
# 1. 启动原生看盘桌面端（或从源码重新编译并启动）
python skills/flowsurface/scripts/launch_flowsurface.py
python skills/flowsurface/scripts/launch_flowsurface.py --build

# 2. 扫描币安 U 本位永续 24h 涨幅榜（成交额 >= 2000 万 USDT）
python skills/tradingview/scripts/fetch_tradingview.py perps --sort change:desc --min-vol 20000000 --limit 15 -q

# 3. 单标的主力行为体检、记录盯盘笔记并生成策略包（同步安装 .ind 到客户端）
python skills/ticker-strategy/scripts/build_strategy.py profile --symbol TAUSDT --timeframes 15m,1h,4h --days 180
python skills/ticker-strategy/scripts/build_strategy.py note --symbol TAUSDT --add "美盘开盘前后常先下插前低再拉起" --tag "插针"
python skills/ticker-strategy/scripts/build_strategy.py build --symbol TAUSDT --timeframes 15m,1h,4h --days 180 --install-ind

# 4. 修改 strategies/<SYMBOL>/strategy.py 或 _base_policies.yaml 后一键复跑验证
python skills/ticker-strategy/scripts/build_strategy.py rerun --symbol TAUSDT
```
