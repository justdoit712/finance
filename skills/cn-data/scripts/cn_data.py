"""
cn_data.py — 免费 A 股统一投研数据 CLI 与调度入口。

常用命令:
    python skills/cn-data/scripts/cn_data.py sync --preset
    python skills/cn-data/scripts/cn_data.py sync --symbols 600519,300750,510300 --count 1500
    python skills/cn-data/scripts/cn_data.py kline --symbol 600519 --interval 1d --adjust qfq --count 30
    python skills/cn-data/scripts/cn_data.py spot --symbols 600519,300750,510300
    python skills/cn-data/scripts/cn_data.py indices
    python skills/cn-data/scripts/cn_data.py sectors --kind industry --limit 15
    python skills/cn-data/scripts/cn_data.py dragon-tiger --summary
    python skills/cn-data/scripts/cn_data.py visits --symbol 600519
    python skills/cn-data/scripts/cn_data.py announcements --symbol 600519 --keyword 年报
    python skills/cn-data/scripts/cn_data.py news --keyword 半导体
    python skills/cn-data/scripts/cn_data.py universe --refresh --stocks-only
    python skills/cn-data/scripts/cn_data.py query --sql "SELECT ts_code, count(*) AS n, max(date) AS last_dt FROM daily_qfq GROUP BY ts_code"
    python skills/cn-data/scripts/cn_data.py validate
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import pandas as pd

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

try:
    from .sources import (
        fetch_announcements,
        fetch_dragon_tiger,
        fetch_dragon_tiger_seats,
        fetch_institution_visits,
        fetch_kline,
        fetch_market_overview,
        fetch_news,
        fetch_sector_stocks,
        fetch_sectors,
        fetch_spot,
    )
    from .store import (
        cache_status,
        load_local_kline,
        load_preset_symbols,
        query_duckdb,
        sync_batch,
        sync_universe,
    )
except (ImportError, ValueError):
    from sources import (
        fetch_announcements,
        fetch_dragon_tiger,
        fetch_dragon_tiger_seats,
        fetch_institution_visits,
        fetch_kline,
        fetch_market_overview,
        fetch_news,
        fetch_sector_stocks,
        fetch_sectors,
        fetch_spot,
    )
    from store import (
        cache_status,
        load_local_kline,
        load_preset_symbols,
        query_duckdb,
        sync_batch,
        sync_universe,
    )


def _emit(data: Any, as_json: bool = False, output_path: str | None = None) -> None:
    if isinstance(data, pd.DataFrame):
        if output_path:
            out_p = Path(output_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            if out_p.suffix.lower() == ".parquet":
                data.to_parquet(out_p, index=False)
            elif out_p.suffix.lower() == ".json":
                out_p.write_text(data.to_json(orient="records", force_ascii=False, indent=2), encoding="utf-8")
            else:
                data.to_csv(out_p, index=False, encoding="utf-8-sig")
            print(f"已写入 {len(data)} 行 -> {out_p}")
            return
        if as_json:
            print(data.to_json(orient="records", force_ascii=False, indent=2))
        else:
            if data.empty:
                print("(无数据)")
            else:
                pd.set_option("display.max_columns", 20)
                pd.set_option("display.width", 160)
                print(data.to_string(index=False))
        return

    if output_path:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入 -> {out_p}")
        return
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_sync(args: argparse.Namespace) -> None:
    symbols: list[str] = []
    if args.preset:
        symbols.extend(load_preset_symbols())
    if args.symbols:
        symbols.extend([s.strip() for s in args.symbols.split(",") if s.strip()])
    if not symbols:
        raise ValueError("请指定 --symbols 或 --preset")
    res = sync_batch(symbols, interval=args.interval, count=args.count, source=args.source)
    _emit(res, as_json=True)


def cmd_kline(args: argparse.Namespace) -> None:
    if args.local_only:
        df = load_local_kline(args.symbol, interval=args.interval, adjust=args.adjust)
        if df.empty:
            raise RuntimeError(f"本地缓存不存在 {args.symbol} ({args.interval}/{args.adjust})，请先执行 sync")
        df = df.tail(args.count).reset_index(drop=True)
    else:
        df, meta = fetch_kline(args.symbol, interval=args.interval, count=args.count, adjust=args.adjust, source=args.source)
        if not args.json and not args.output:
            print(f"# {meta.get('ts_code')} | source={meta.get('source')} | interval={args.interval} | adjust={args.adjust}")
    _emit(df, as_json=args.json, output_path=args.output)


def cmd_spot(args: argparse.Namespace) -> None:
    syms = [s.strip() for s in args.symbols.split(",") if s.strip()]
    df = fetch_spot(syms)
    _emit(df, as_json=args.json, output_path=args.output)


def cmd_indices(args: argparse.Namespace) -> None:
    _emit(fetch_market_overview(), as_json=args.json, output_path=args.output)


def cmd_sectors(args: argparse.Namespace) -> None:
    if args.board:
        df = fetch_sector_stocks(args.board, limit=args.limit)
    else:
        df = fetch_sectors(kind=args.kind, limit=args.limit)
    _emit(df, as_json=args.json, output_path=args.output)


def cmd_dragon_tiger(args: argparse.Namespace) -> None:
    if args.summary:
        seats = fetch_dragon_tiger_seats(date=args.date, size=max(100, args.size))
        if seats.empty:
            _emit({"error": "未获取到龙虎榜席位数据"})
            return
        grouped = (
            seats.groupby("seat_type", as_index=False)
            .agg(buy_yi=("buy_yi", "sum"), sell_yi=("sell_yi", "sum"), seat_count=("seat_name", "count"))
        )
        grouped["net_yi"] = (grouped["buy_yi"] - grouped["sell_yi"]).round(4)
        _emit(grouped, as_json=args.json, output_path=args.output)
        return
    if args.seats:
        df = fetch_dragon_tiger_seats(date=args.date, size=args.size)
    else:
        df = fetch_dragon_tiger(date=args.date, size=args.size)
    _emit(df, as_json=args.json, output_path=args.output)


def cmd_visits(args: argparse.Namespace) -> None:
    df = fetch_institution_visits(symbol=args.symbol, days=args.days, size=args.size)
    _emit(df, as_json=args.json, output_path=args.output)


def cmd_announcements(args: argparse.Namespace) -> None:
    df = fetch_announcements(
        symbol=args.symbol,
        keyword=args.keyword,
        start_date=args.start,
        end_date=args.end,
        page_size=args.limit,
        source=args.source,
    )
    _emit(df, as_json=args.json, output_path=args.output)


def cmd_news(args: argparse.Namespace) -> None:
    df = fetch_news(keyword=args.keyword, size=args.limit)
    _emit(df, as_json=args.json, output_path=args.output)


def cmd_universe(args: argparse.Namespace) -> None:
    if args.refresh:
        df = sync_universe(stocks_only=args.stocks_only)
    else:
        df = query_duckdb("SELECT * FROM universe LIMIT 100")
    _emit(df.head(args.limit), as_json=args.json, output_path=args.output)


def cmd_query(args: argparse.Namespace) -> None:
    df = query_duckdb(args.sql)
    _emit(df, as_json=args.json, output_path=args.output)


def cmd_status(args: argparse.Namespace) -> None:
    _emit(cache_status(), as_json=True)


def cmd_validate(args: argparse.Namespace) -> None:
    """交叉验证：以贵州茅台 (600519) 与高送转代表格力电器 (000651) 对比 TDX 仿射前复权 vs 东方财富 vs 腾讯。"""
    targets = ["600519.SH", "000651.SZ", "300750.SZ"]
    report: list[dict[str, Any]] = []
    for sym in targets:
        tdx_df, tdx_meta = fetch_kline(sym, interval="1d", count=240, adjust="qfq", source="tdx")
        em_df, _ = fetch_kline(sym, interval="1d", count=240, adjust="qfq", source="eastmoney")
        tx_df, _ = fetch_kline(sym, interval="1d", count=240, adjust="qfq", source="tencent")

        m_em = tdx_df[["date", "close"]].merge(em_df[["date", "close"]], on="date", suffixes=("_tdx", "_em"))
        m_tx = tdx_df[["date", "close"]].merge(tx_df[["date", "close"]], on="date", suffixes=("_tdx", "_tx"))

        max_diff_em = float((m_em["close_tdx"] - m_em["close_em"]).abs().max()) if not m_em.empty else -1.0
        max_rel_em = (
            float(((m_em["close_tdx"] - m_em["close_em"]).abs() / m_em["close_em"].replace(0, pd.NA)).max())
            if not m_em.empty
            else -1.0
        )
        max_diff_tx = float((m_tx["close_tdx"] - m_tx["close_tx"]).abs().max()) if not m_tx.empty else -1.0
        max_rel_tx = (
            float(((m_tx["close_tdx"] - m_tx["close_tx"]).abs() / m_tx["close_tx"].replace(0, pd.NA)).max())
            if not m_tx.empty
            else -1.0
        )
        report.append(
            {
                "ts_code": sym,
                "tdx_host": tdx_meta.get("source"),
                "xdxr_events": tdx_meta.get("xdxr_events"),
                "overlap_em": len(m_em),
                "max_abs_diff_vs_eastmoney": round(max_diff_em, 4),
                "max_rel_pct_vs_eastmoney": round(max_rel_em * 100, 4),
                "overlap_tx": len(m_tx),
                "max_abs_diff_vs_tencent": round(max_diff_tx, 4),
                "max_rel_pct_vs_tencent": round(max_rel_tx * 100, 4),
                "status": "PASS" if (0 <= max_rel_em <= 0.001 and 0 <= max_rel_tx <= 0.001) else "CHECK",
            }
        )
    _emit(report, as_json=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="免费 A 股统一投研数据 CLI (TDX + 东财 + 腾讯 + 新浪 + 巨潮)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="增量同步 K 线与除权除息到本地 Parquet")
    p_sync.add_argument("--symbols", help="逗号分隔代码，如 600519,300750,510300")
    p_sync.add_argument("--preset", action="store_true", help="同步 assets/universe_preset.json 全量预设标的")
    p_sync.add_argument("--interval", default="1d", choices=["1m", "5m", "15m", "30m", "1h", "1d", "1wk", "1mo"])
    p_sync.add_argument("--count", type=int, default=1500)
    p_sync.add_argument("--source", default="auto", choices=["auto", "tdx", "eastmoney", "tencent"])
    p_sync.set_defaults(func=cmd_sync)

    p_k = sub.add_parser("kline", help="获取单只标的 K 线 (支持在线或本地缓存)")
    p_k.add_argument("--symbol", required=True)
    p_k.add_argument("--interval", default="1d", choices=["1m", "5m", "15m", "30m", "1h", "1d", "1wk", "1mo"])
    p_k.add_argument("--adjust", default="qfq", choices=["qfq", "hfq", "none"])
    p_k.add_argument("--count", type=int, default=60)
    p_k.add_argument("--source", default="auto", choices=["auto", "tdx", "eastmoney", "tencent"])
    p_k.add_argument("--local-only", action="store_true")
    p_k.add_argument("--json", action="store_true")
    p_k.add_argument("-o", "--output")
    p_k.set_defaults(func=cmd_kline)

    p_sp = sub.add_parser("spot", help="新浪实时行情快照")
    p_sp.add_argument("--symbols", required=True)
    p_sp.add_argument("--json", action="store_true")
    p_sp.add_argument("-o", "--output")
    p_sp.set_defaults(func=cmd_spot)

    p_idx = sub.add_parser("indices", help="A 股主要指数实时概览")
    p_idx.add_argument("--json", action="store_true")
    p_idx.add_argument("-o", "--output")
    p_idx.set_defaults(func=cmd_indices)

    p_sec = sub.add_parser("sectors", help="行业/概念板块涨跌与成分股")
    p_sec.add_argument("--kind", default="industry", choices=["industry", "concept"])
    p_sec.add_argument("--board", help="可选板块代码如 BK1036 (查成分股)")
    p_sec.add_argument("--limit", type=int, default=20)
    p_sec.add_argument("--json", action="store_true")
    p_sec.add_argument("-o", "--output")
    p_sec.set_defaults(func=cmd_sectors)

    p_lhb = sub.add_parser("dragon-tiger", help="龙虎榜及席位明细")
    p_lhb.add_argument("--date", default="")
    p_lhb.add_argument("--size", type=int, default=30)
    p_lhb.add_argument("--seats", action="store_true", help="查看营业部席位明细")
    p_lhb.add_argument("--summary", action="store_true", help="按机构/游资/拉萨席位汇总")
    p_lhb.add_argument("--json", action="store_true")
    p_lhb.add_argument("-o", "--output")
    p_lhb.set_defaults(func=cmd_dragon_tiger)

    p_vis = sub.add_parser("visits", help="机构调研记录")
    p_vis.add_argument("--symbol", default="")
    p_vis.add_argument("--days", type=int, default=30)
    p_vis.add_argument("--size", type=int, default=20)
    p_vis.add_argument("--json", action="store_true")
    p_vis.add_argument("-o", "--output")
    p_vis.set_defaults(func=cmd_visits)

    p_ann = sub.add_parser("announcements", help="上市公司公告检索 (巨潮资讯 + 东财)")
    p_ann.add_argument("--symbol", default="")
    p_ann.add_argument("--keyword", default="")
    p_ann.add_argument("--start", default="")
    p_ann.add_argument("--end", default="")
    p_ann.add_argument("--limit", type=int, default=15)
    p_ann.add_argument("--source", default="auto", choices=["auto", "cninfo", "eastmoney"])
    p_ann.add_argument("--json", action="store_true")
    p_ann.add_argument("-o", "--output")
    p_ann.set_defaults(func=cmd_announcements)

    p_news = sub.add_parser("news", help="新浪财经 A 股快讯")
    p_news.add_argument("--keyword", default="")
    p_news.add_argument("--limit", type=int, default=15)
    p_news.add_argument("--json", action="store_true")
    p_news.add_argument("-o", "--output")
    p_news.set_defaults(func=cmd_news)

    p_uni = sub.add_parser("universe", help="全市场证券代码表")
    p_uni.add_argument("--refresh", action="store_true", help="从通达信刷新全市场代码表并落盘")
    p_uni.add_argument("--stocks-only", action="store_true")
    p_uni.add_argument("--limit", type=int, default=30)
    p_uni.add_argument("--json", action="store_true")
    p_uni.add_argument("-o", "--output")
    p_uni.set_defaults(func=cmd_universe)

    p_q = sub.add_parser("query", help="使用 DuckDB 执行 SQL 查询本地 Parquet")
    p_q.add_argument("--sql", required=True)
    p_q.add_argument("--json", action="store_true")
    p_q.add_argument("-o", "--output")
    p_q.set_defaults(func=cmd_query)

    p_st = sub.add_parser("status", help="查看本地 Parquet 缓存状态")
    p_st.set_defaults(func=cmd_status)

    p_val = sub.add_parser("validate", help="多源前复权一致性交叉校验")
    p_val.set_defaults(func=cmd_validate)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
