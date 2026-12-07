# TAUSDT 本地实盘行情模拟盘 (`paper_trading`)

基于 Gate `TA_USDT` 永续实时公开行情（免 API Key），本地原子化落盘模拟撮合引擎，100% 复用 [strategy.py](file:///d:/Code/trade/finance-crypto/strategies/TAUSDT/strategy.py) 策略逻辑。

## 核心特性

1. **双策略独立分账池**
   - **`m3_1h`（主力池 · 默认 1,000 U）**：4H 闭柱象限锁（`+1 / -1 / 0`）+ 1H 右侧 `L1_Breakout` / `S1_CHoCH_Retest` + `>= 1.2R` 激活 `12H` 极值尾随止损。
   - **`t2_15m_short`（高频子池 · 默认 1,000 U）**：`4H=-1` 且 `15m EMA20 < EMA55` 且主力池空仓时（`m3_flat_gate: true`），捕捉 `15m EMA20` 长上影拒绝空单。
2. **逐仓合约真实约束**
   - 双边吃单费（默认 `0.05%`）+ 滑点（`0.03%`）+ 维持保证金率（`0.8%`）强平线计算。
   - `H1` 杠杆门控：`init_sl <= 2.5%` 用 `10X`，`2.5% < init_sl <= 6.0%` 降 `5X`，`> 6.0%` 自动跳过。
   - `H4` 回撤降档：净值回撤 `<= -20%` 强制降为 `5X`，回升至 `>= -10%` 恢复正常档位。
   - 严格防回测幻觉：永不把尚未收线的形成中 K 线当成已收信号；刚开仓的当根 K 线免疫开仓前历史高低点插针误止损。

## 快速使用

在仓库根目录 `d:\Code\trade\finance-crypto` 下运行，或直接双击 [start_paper.bat](file:///d:/Code/trade/finance-crypto/paper_trading/start_paper.bat)：

```powershell
# 启动守护模拟盘 + 本地网页控制台 (http://127.0.0.1:8788)
python -m paper_trading.engine --daemon

# 仅跑一次实时拉取与扫描 (适合定时任务或快速巡检)
python -m paper_trading.engine --once

# 离线查看当前账户与持仓状态
python -m paper_trading.engine --status

# 手动市价平掉指定策略池持仓
python -m paper_trading.engine --close m3_1h

# 清空重开模拟盘账本
python -m paper_trading.engine --reset --yes
```

## 文件与 Git 规则

- 配置文件：[config.yaml](file:///d:/Code/trade/finance-crypto/paper_trading/config.yaml)（可修改初始本金、保证金占比、轮询秒数、端口等）。
- 运行时文件保存在 `paper_trading/data/`（`state.json`、`trades.csv`、`equity.csv`、`paper.log`），默认已被 `.gitignore` 忽略，防止心跳刷屏。
- 若希望用 Git 长期备份已平仓流水，可在 [.gitignore](file:///d:/Code/trade/finance-crypto/.gitignore) 的 `paper_trading/data/` 下方取消注释 `!paper_trading/data/trades.csv`。

## 电脑休眠说明

- 程序在本机运行时完全脱离 AI、不耗 Token；若电脑休眠/关机，程序会暂停盯盘。
- 唤醒恢复后会自动读取 `state.json` 续接持仓，按最新价格结算滞后止损；对错过的历史开仓信号若超时（`1H > 600s` / `15m > 300s`）会自动跳过不追单。
