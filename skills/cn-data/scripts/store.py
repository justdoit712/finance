"""
store.py — 基于 Parquet 分区 + DuckDB 的本地 A 股数据湖与增量缓存总线。

存储布局 (<repo_root>/data/parquet/):
├── daily_raw/{ts_code}.parquet        # 原始不复权日线（含 volume, amount）
├── daily_qfq/{ts_code}.parquet        # 通达信口径仿射前复权日线
├── daily_hfq/{ts_code}.parquet        # 通达信口径仿射后复权日线
├── intraday/{interval}/{ts_code}.parquet  # 分钟线 / 小时线缓存
├── xdxr/{ts_code}.parquet             # 除权除息事件表 (gbbq category=1)
└── universe.parquet                   # 全市场代码名称表
"""
from __future__ import annotations

import json
import random
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

try:
    import duckdb
except ImportError:
    duckdb = None  # type: ignore[assignment]

try:
    from .adjust import XDXREvent, apply_adjustment
    from .sources import fetch_kline
    from .tdx_client import TdxClient, parse_ashare_code
except (ImportError, ValueError):
    from adjust import XDXREvent, apply_adjustment
    from sources import fetch_kline
    from tdx_client import TdxClient, parse_ashare_code

SKILL_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = SKILL_DIR.parent.parent
DEFAULTS_PATH = SKILL_DIR / "assets" / "defaults.json"
PRESET_PATH = SKILL_DIR / "assets" / "universe_preset.json"


def get_parquet_root(base_dir: str | Path | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    if DEFAULTS_PATH.exists():
        try:
            cfg = json.loads(DEFAULTS_PATH.read_text(encoding="utf-8"))
            rel = cfg.get("parquet_dir", "data/parquet")
            p = Path(rel)
            return p if p.is_absolute() else (REPO_ROOT / p)
        except Exception:
            pass
    return REPO_ROOT / "data" / "parquet"


def _write_table(df: pd.DataFrame, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        df.to_parquet(path, index=False)
        return path
    except Exception:
        csv_path = path.with_suffix(".csv")
        df.to_csv(csv_path, index=False)
        return csv_path


def _read_table(path: Path) -> pd.DataFrame:
    if path.exists():
        return pd.read_parquet(path)
    csv_path = path.with_suffix(".csv")
    if csv_path.exists():
        return pd.read_csv(csv_path)
    return pd.DataFrame()


def _kline_path(root: Path, ts_code: str, interval: str, adjust: str) -> Path:
    if interval == "1d":
        bucket = {"none": "daily_raw", "qfq": "daily_qfq", "hfq": "daily_hfq"}[adjust]
        return root / bucket / f"{ts_code}.parquet"
    return root / "intraday" / f"{interval}_{adjust}" / f"{ts_code}.parquet"


def load_local_kline(
    symbol: str,
    interval: str = "1d",
    adjust: str = "qfq",
    data_dir: str | Path | None = None,
) -> pd.DataFrame:
    sym = parse_ashare_code(symbol)
    root = get_parquet_root(data_dir)
    return _read_table(_kline_path(root, sym.ts_code, interval, adjust))


def sync_symbol(
    symbol: str,
    interval: str = "1d",
    count: int = 1200,
    source: str = "auto",
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    增量同步单只标的到本地 Parquet：
    - 日线模式：优先拉取不复权 `daily_raw` + `xdxr` 除权除息表，再本地用仿射引擎同时生成 `daily_qfq` 与 `daily_hfq`；
      若走东财/腾讯回退（无独立 xdxr 时），同步对应复权结果并落盘。
    - 非日线模式：直接拉取并缓存对应周期前复权与不复权数据。
    """
    sym = parse_ashare_code(symbol)
    root = get_parquet_root(data_dir)

    if interval != "1d":
        df_qfq, meta = fetch_kline(sym.ts_code, interval=interval, count=count, adjust="qfq", source=source)
        existing = _read_table(_kline_path(root, sym.ts_code, interval, "qfq"))
        if not existing.empty:
            df_qfq = (
                pd.concat([existing, df_qfq], ignore_index=True)
                .drop_duplicates(subset=["date"], keep="last")
                .sort_values("date")
                .reset_index(drop=True)
            )
        out_path = _write_table(df_qfq, _kline_path(root, sym.ts_code, interval, "qfq"))
        return {
            "ts_code": sym.ts_code,
            "interval": interval,
            "rows": len(df_qfq),
            "last_date": str(df_qfq["date"].iloc[-1]) if not df_qfq.empty else "",
            "source": meta.get("source", source),
            "path": str(out_path),
        }

    # 日线增量逻辑
    raw_path = _kline_path(root, sym.ts_code, "1d", "none")
    existing_raw = _read_table(raw_path)
    fetch_cnt = int(count)
    if not existing_raw.empty:
        last_dt_str = str(existing_raw["date"].iloc[-1])[:10]
        try:
            gap_days = (datetime.now() - datetime.strptime(last_dt_str, "%Y-%m-%d")).days
            # 只拉增量天数（留 15 天重叠窗口），不足则至少拉 60 条保证最新日期覆写
            fetch_cnt = max(30, min(int(count), int(gap_days * 0.78) + 20))
        except ValueError:
            pass

    new_raw, meta = fetch_kline(sym.ts_code, interval="1d", count=fetch_cnt, adjust="none", source=source)
    if not existing_raw.empty and not new_raw.empty:
        raw_df = (
            pd.concat([existing_raw, new_raw], ignore_index=True)
            .drop_duplicates(subset=["date"], keep="last")
            .sort_values("date")
            .reset_index(drop=True)
        )
    else:
        raw_df = new_raw

    _write_table(raw_df, raw_path)

    # 拉取 xdxr 并本地计算精准仿射 qfq / hfq
    xdxr_events: list[XDXREvent] = []
    if not sym.is_index and source in ("auto", "tdx"):
        try:
            with TdxClient() as cli:
                xdxr_events = cli.get_xdxr(sym.ts_code)
            if xdxr_events:
                xdxr_df = pd.DataFrame([asdict(e) for e in xdxr_events])
                _write_table(xdxr_df, root / "xdxr" / f"{sym.ts_code}.parquet")
        except Exception:
            cached_xdxr = _read_table(root / "xdxr" / f"{sym.ts_code}.parquet")
            if not cached_xdxr.empty:
                xdxr_events = [XDXREvent(**r) for r in cached_xdxr.to_dict(orient="records")]

    decimals = 3 if sym.is_etf else 2
    if sym.is_index:
        qfq_df = raw_df
        hfq_df = raw_df
    elif xdxr_events or source in ("auto", "tdx"):
        qfq_df = apply_adjustment(raw_df, xdxr_events, adjust="qfq", decimals=decimals)
        hfq_df = apply_adjustment(raw_df, xdxr_events, adjust="hfq", decimals=decimals)
    else:
        qfq_df, _ = fetch_kline(sym.ts_code, interval="1d", count=len(raw_df), adjust="qfq", source=source)
        hfq_df, _ = fetch_kline(sym.ts_code, interval="1d", count=len(raw_df), adjust="hfq", source=source)

    qfq_path = _write_table(qfq_df, _kline_path(root, sym.ts_code, "1d", "qfq"))
    _write_table(hfq_df, _kline_path(root, sym.ts_code, "1d", "hfq"))

    return {
        "ts_code": sym.ts_code,
        "interval": "1d",
        "rows": len(qfq_df),
        "xdxr_events": len(xdxr_events),
        "first_date": str(qfq_df["date"].iloc[0]) if not qfq_df.empty else "",
        "last_date": str(qfq_df["date"].iloc[-1]) if not qfq_df.empty else "",
        "source": meta.get("source", source),
        "path": str(qfq_path),
    }


def sync_batch(
    symbols: list[str],
    interval: str = "1d",
    count: int = 1200,
    source: str = "auto",
    data_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for idx, sym in enumerate(symbols):
        if idx > 0:
            time.sleep(random.uniform(0.1, 0.3))
        try:
            results.append(sync_symbol(sym, interval=interval, count=count, source=source, data_dir=data_dir))
        except Exception as exc:
            results.append({"ts_code": sym, "error": str(exc)})
    return results


def sync_universe(stocks_only: bool = False, data_dir: str | Path | None = None) -> pd.DataFrame:
    """从 TDX 主站同步沪深京全市场代码与名称表到 data/parquet/universe.parquet。"""
    root = get_parquet_root(data_dir)
    frames: list[pd.DataFrame] = []
    with TdxClient() as cli:
        for mkt in ("sh", "sz", "bj"):
            df = cli.get_security_list(mkt, stocks_only=stocks_only)
            if not df.empty:
                frames.append(df)
    out = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    if not out.empty:
        out = out.drop_duplicates(subset=["ts_code"]).sort_values("ts_code").reset_index(drop=True)
        _write_table(out, root / "universe.parquet")
    return out


def load_preset_symbols() -> list[str]:
    if not PRESET_PATH.exists():
        return ["000001.SH", "000300.SH", "600519.SH", "300750.SZ", "510300.SH", "588000.SH"]
    data = json.loads(PRESET_PATH.read_text(encoding="utf-8"))
    codes: list[str] = []
    for key in ("indices", "core_stocks", "core_etfs"):
        for item in data.get(key, []):
            if item.get("symbol"):
                codes.append(item["symbol"])
    return codes


def query_duckdb(sql: str, data_dir: str | Path | None = None) -> pd.DataFrame:
    """使用 DuckDB 直接对本地 Parquet 分区执行 SQL 查询（自动注册常用视图）。"""
    if duckdb is None:
        raise RuntimeError("未安装 duckdb，请先执行: pip install duckdb pyarrow")
    root = get_parquet_root(data_dir)
    con = duckdb.connect(":memory:")
    try:
        for view_name, subpath in (
            ("daily_qfq", "daily_qfq/*.parquet"),
            ("daily_hfq", "daily_hfq/*.parquet"),
            ("daily_raw", "daily_raw/*.parquet"),
            ("xdxr", "xdxr/*.parquet"),
        ):
            files = list((root / subpath.split("/")[0]).glob("*.parquet"))
            if files:
                glob_str = str((root / subpath)).replace("\\", "/")
                con.execute(
                    f"CREATE OR REPLACE VIEW {view_name} AS "
                    f"SELECT *, regexp_extract(filename, '([^/\\\\]+)\\.parquet$', 1) AS ts_code "
                    f"FROM read_parquet('{glob_str}', filename=true)"
                )
        uni = root / "universe.parquet"
        if uni.exists():
            uni_str = str(uni).replace("\\", "/")
            con.execute(f"CREATE OR REPLACE VIEW universe AS SELECT * FROM read_parquet('{uni_str}')")
        return con.execute(sql).df()
    finally:
        con.close()


def cache_status(data_dir: str | Path | None = None) -> dict[str, Any]:
    root = get_parquet_root(data_dir)
    info: dict[str, Any] = {"parquet_root": str(root), "exists": root.exists(), "buckets": {}}
    if not root.exists():
        return info
    for bucket in ("daily_raw", "daily_qfq", "daily_hfq", "xdxr"):
        p = root / bucket
        files = sorted(p.glob("*.parquet")) if p.exists() else []
        info["buckets"][bucket] = {
            "count": len(files),
            "sample": [f.stem for f in files[:10]],
        }
    uni = root / "universe.parquet"
    if uni.exists():
        df_u = pd.read_parquet(uni)
        info["universe_rows"] = len(df_u)
    return info
