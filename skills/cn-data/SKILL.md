---
name: cn-data
description: "免费中国 A 股多源数据采集与本地 Parquet + DuckDB 数据湖技能（通达信 TCP 直连 + 仿射复权 + 东方财富 + 腾讯 + 新浪 + 巨潮资讯），支持行情、除权除息、板块、龙虎榜、机构调研与公告检索。"
license: MIT
---

# CN-Data — 免费 A 股统一数据引擎

走**纯免费零 Token 路线**（MIT 协议，无闭源客户端依赖），将多源免费接口与本地持久化整合为统一数据层：

- **通达信 TCP 主力（纯 Python `tdx_client.py`）**：直连 7709 行情主站，抗网页 WAF 封 IP；拉取不复权 K 线（支持 >800 条自动翻页）、除权除息 `xdxr`、沪深京全市场证券代码表与最新财务简表。
- **仿射复权引擎（`adjust.py`）**：移植自 `injoyai/tdx` 算法（`price_adj = A * raw + B`），支持现金分红与送配复合、停牌缺口多事件合成、自动忽略未来未生效除权日、逢五进一舍入到分/厘。
- **东方财富 / 腾讯 / 新浪 / 巨潮 HTTP**：提供前复权备用与交叉核对、新浪实时快照、东财行业/概念板块、龙虎榜席位拆分、机构调研、巨潮资讯公告 PDF 直链与新浪财经快讯。
- **本地数据湖（`store.py`）**：增量写入 `data/parquet/`，支持用 `DuckDB` 直接执行 SQL 查询。

> ⚠️ **边界说明**：免费数据源不包含已退市全集、历史指数逐日成分或失效的每日北向资金净买入数据，详见 [references/API_SOURCES.md](./references/API_SOURCES.md)。

---

## 目录结构

```text
skills/cn-data/
├── SKILL.md
├── assets/
│   ├── defaults.json            # TDX 节点列表、数据目录、限流延时配置
│   └── universe_preset.json     # 常用 A 股核心指数、蓝筹与 ETF 预设池
├── references/
│   ├── API_SOURCES.md           # 各免费数据源分工、限制与避坑说明
│   └── ADJUSTMENT_QFQ.md        # 通达信口径仿射前/后复权算法详解
├── scripts/
│   ├── __init__.py
│   ├── adjust.py                # 仿射复权引擎
│   ├── tdx_client.py            # 纯 Python 通达信 TCP 协议客户端
│   ├── sources.py               # 多源统一采集层 (TDX/东财/腾讯/新浪/巨潮)
│   ├── store.py                 # Parquet 分区增量存储 + DuckDB 查询总线
│   └── cn_data.py               # 统一 CLI 入口
└── tests/
    └── test_cn_data.py          # 单元测试与复权边界校验
```

---

## 快速上手 (Quick Start)

### 1. 增量同步数据到本地 Parquet 数据湖

```bash
# 同步预设的核心指数、蓝筹股与行业/宽基 ETF
python skills/cn-data/scripts/cn_data.py sync --preset

# 指定股票与天数增量同步（自动同时生成 raw / qfq / hfq）
python skills/cn-data/scripts/cn_data.py sync --symbols 600519,300750,510300 --count 1500

# 同步沪深京全市场代码表到 data/parquet/universe.parquet
python skills/cn-data/scripts/cn_data.py universe --refresh --stocks-only
```

### 2. 查询 K 线、DuckDB SQL 与缓存状态

```bash
# 在线获取前复权日线（优先 TDX，失败自动切东财/腾讯）
python skills/cn-data/scripts/cn_data.py kline --symbol 600519 --interval 1d --adjust qfq --count 30

# 直接读取本地 Parquet 缓存（完全离线）
python skills/cn-data/scripts/cn_data.py kline --symbol 600519 --local-only --count 60

# 使用 DuckDB 对本地 Parquet 跨标的 SQL 查询
python skills/cn-data/scripts/cn_data.py query --sql "SELECT ts_code, count(*) AS n, min(date) AS first_dt, max(date) AS last_dt FROM daily_qfq GROUP BY ts_code"

# 查看本地缓存概览
python skills/cn-data/scripts/cn_data.py status
```

### 3. 盘中快照、板块、龙虎榜与公告

```bash
# 主要指数与个股实时快照（新浪）
python skills/cn-data/scripts/cn_data.py indices
python skills/cn-data/scripts/cn_data.py spot --symbols 600519,300750,510300

# 行业/概念板块涨跌与成分股
python skills/cn-data/scripts/cn_data.py sectors --kind industry --limit 15
python skills/cn-data/scripts/cn_data.py sectors --board BK1036 --limit 20

# 龙虎榜与机构/游资/拉萨席位汇总（自动 T+1 回退）
python skills/cn-data/scripts/cn_data.py dragon-tiger --summary
python skills/cn-data/scripts/cn_data.py dragon-tiger --seats --size 30

# 机构调研与巨潮权威公告（带 PDF 直链）
python skills/cn-data/scripts/cn_data.py visits --symbol 600519 --days 60
python skills/cn-data/scripts/cn_data.py announcements --symbol 600519 --keyword 年报
python skills/cn-data/scripts/cn_data.py news --keyword 半导体
```

### 4. 多源前复权一致性校验

```bash
# 对茅台、格力、宁德时代交叉校验 TDX 仿射前复权 vs 东方财富 vs 腾讯
python skills/cn-data/scripts/cn_data.py validate
```

---

## 依赖说明

- 核心运行仅需 Python 3.10+、`pandas`、`requests`
- 推荐安装 `duckdb` 与 `pyarrow` 以启用高性能 Parquet 分区存储与 SQL 查询：
  ```bash
  pip install duckdb pyarrow
  ```
