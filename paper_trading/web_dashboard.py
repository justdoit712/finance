"""Embedded localhost web dashboard (stdlib ThreadingHTTPServer) for TAUSDT paper trading."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from typing import Any

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>TAUSDT 模拟盘控制台</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0b111b;
      --card: #121a27;
      --card-2: #162030;
      --border: #233044;
      --fg: #e2e8f0;
      --muted: #8b9bb4;
      --green: #22c55e;
      --red: #ef4444;
      --amber: #f59e0b;
      --cyan: #38bdf8;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 16px;
      background: var(--bg);
      color: var(--fg);
      font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
      font-size: 13px;
      line-height: 1.45;
    }
    .mono { font-variant-numeric: tabular-nums; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
    .container { max-width: 1260px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
    .topbar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
      background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 12px 16px;
    }
    .badge {
      display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px;
      border: 1px solid var(--border); background: var(--card-2);
    }
    .btn {
      cursor: pointer; border: 1px solid var(--border); background: var(--card-2); color: var(--fg);
      padding: 6px 12px; border-radius: 6px; font-size: 12px; font-weight: 500;
    }
    .btn:hover { border-color: var(--cyan); }
    .btn-danger { border-color: rgba(239, 68, 68, 0.5); color: #fca5a5; }
    .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px; }
    .grid-4 { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 10px; }
    .card {
      background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px;
    }
    .card-title { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 8px; }
    .kpi { font-size: 22px; font-weight: 700; }
    .up { color: var(--green); }
    .dn { color: var(--red); }
    .warn { color: var(--amber); }
    .cyan { color: var(--cyan); }
    table { width: 100%; border-collapse: collapse; font-size: 12px; }
    th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--border); white-space: nowrap; }
    th { color: var(--muted); font-weight: 600; }
    .scroll-x { overflow-x: auto; }
    .logs {
      background: #080d15; border: 1px solid var(--border); border-radius: 8px; padding: 10px;
      max-height: 220px; overflow-y: auto; font-size: 11px; color: #cbd5e1; white-space: pre-wrap;
    }
  </style>
</head>
<body>
  <div class="container">
    <div class="topbar">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
        <strong style="font-size:16px;">TA_USDT 本地模拟盘控制台</strong>
        <span id="livePriceBadge" class="badge mono">--</span>
        <span id="regBadge" class="badge mono">4H锁=--</span>
        <span id="sentBadge" class="badge mono">情绪=--</span>
        <span id="updateTime" class="mono" style="color:var(--muted);font-size:12px;">更新中...</span>
      </div>
      <div style="display:flex;align-items:center;gap:8px;">
        <button class="btn" onclick="sendControl('poll_now')">立即巡检</button>
        <button class="btn" onclick="refreshAll()">刷新界面</button>
      </div>
    </div>

    <div id="kpiGrid" class="grid-4"></div>
    <div id="poolsGrid" class="grid-2"></div>

    <div class="card">
      <div class="card-title" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
        <span>分池净值曲线 (USDT)</span>
        <span id="equityLegend" class="mono" style="font-size:11px;display:flex;gap:12px;flex-wrap:wrap;"></span>
      </div>
      <div id="equitySvgWrap" style="width:100%;height:180px;"></div>
    </div>

    <div class="card">
      <div class="card-title">已平仓成交记录 (最新 30 笔)</div>
      <div class="scroll-x">
        <table>
          <thead>
            <tr>
              <th>#</th><th>策略池</th><th>方向/信号</th><th>开仓时间</th><th>平仓时间</th>
              <th>开仓价</th><th>平仓价</th><th>杠杆</th><th>保证金</th><th>净盈亏(U)</th><th>ROE%</th><th>原因</th>
            </tr>
          </thead>
          <tbody id="tradesBody"></tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="card-title">运行日志 (最近 40 条)</div>
      <div id="logBox" class="logs mono"></div>
    </div>
  </div>

  <script>
    function fPrice(v) { return v == null || Number.isNaN(Number(v)) ? "--" : Number(v).toFixed(5); }
    function fMoney(v) { return v == null || Number.isNaN(Number(v)) ? "--" : Number(v).toFixed(2); }
    function fPct(v) {
      if (v == null || Number.isNaN(Number(v))) return "--";
      const n = Number(v);
      return (n >= 0 ? "+" : "") + n.toFixed(2) + "%";
    }

    async function sendControl(action, pool = null) {
      const res = await fetch("/api/control", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({action, pool})
      });
      const data = await res.json();
      if (!data.ok) alert(data.error || "操作失败");
      await refreshAll();
    }

    function renderEquitySvg(series) {
      const wrap = document.getElementById("equitySvgWrap");
      if (!series || series.length < 2) {
        wrap.innerHTML = '<div style="color:var(--muted);padding:60px 0;text-align:center;">等待更多收线样本生成净值曲线...</div>';
        return;
      }
      const pools = {};
      series.forEach(r => {
        if (!pools[r.pool]) pools[r.pool] = [];
        pools[r.pool].push(Number(r.total_value));
      });
      const keys = Object.keys(pools);
      let minV = Infinity, maxV = -Infinity;
      keys.forEach(k => pools[k].forEach(v => { minV = Math.min(minV, v); maxV = Math.max(maxV, v); }));
      if (!Number.isFinite(minV) || !Number.isFinite(maxV)) return;
      if (Math.abs(maxV - minV) < 1e-6) { minV -= 5; maxV += 5; }
      const pad = (maxV - minV) * 0.1;
      minV -= pad; maxV += pad;

      const w = 1000, h = 170, pl = 52, pr = 16, pt = 14, pb = 22;
      const pw = w - pl - pr, ph = h - pt - pb;
      const colors = { p3a_cons: "#22c55e", p3b_agg: "#a855f7", m3_1h: "#38bdf8", t2_15m_short: "#f59e0b" };
      let paths = "";
      keys.forEach((k, idx) => {
        const arr = pools[k];
        if (arr.length < 2) return;
        const pts = arr.map((v, i) => {
          const x = pl + (i / (arr.length - 1)) * pw;
          const y = pt + ((maxV - v) / (maxV - minV)) * ph;
          return `${x.toFixed(1)},${y.toFixed(1)}`;
        }).join(" ");
        const col = colors[k] || (idx === 0 ? "#38bdf8" : "#22c55e");
        paths += `<polyline fill="none" stroke="${col}" stroke-width="2" points="${pts}" />`;
      });
      const yTop = fMoney(maxV), yMid = fMoney((maxV + minV) / 2), yBot = fMoney(minV);
      wrap.innerHTML = `
        <svg viewBox="0 0 ${w} ${h}" style="width:100%;height:100%;display:block;">
          <line x1="${pl}" y1="${pt}" x2="${w - pr}" y2="${pt}" stroke="#233044" stroke-dasharray="3,3" />
          <line x1="${pl}" y1="${pt + ph / 2}" x2="${w - pr}" y2="${pt + ph / 2}" stroke="#233044" stroke-dasharray="3,3" />
          <line x1="${pl}" y1="${pt + ph}" x2="${w - pr}" y2="${pt + ph}" stroke="#233044" />
          <text x="4" y="${pt + 4}" fill="#8b9bb4" font-size="11">${yTop}</text>
          <text x="4" y="${pt + ph / 2 + 4}" fill="#8b9bb4" font-size="11">${yMid}</text>
          <text x="4" y="${pt + ph + 4}" fill="#8b9bb4" font-size="11">${yBot}</text>
          ${paths}
        </svg>`;
    }

    async function refreshAll() {
      const res = await fetch("/api/status");
      const data = await res.json();
      const t = data.ticker || {};
      const d = data.diagnostics || {};
      const pf = data.portfolio || {};

      const lpEl = document.getElementById("livePriceBadge");
      lpEl.textContent = `TA_USDT ${fPrice(t.last)} (${fPct(t.change_percentage)})`;
      lpEl.className = `badge mono ${Number(t.change_percentage || 0) >= 0 ? "up" : "dn"}`;

      const reg = d.reg_4h != null ? d.reg_4h : "--";
      const regEl = document.getElementById("regBadge");
      regEl.textContent = `4H象限锁 = ${reg === 1 ? "+1 多" : reg === -1 ? "-1 空" : reg === 0 ? "0 禁开" : "--"}`;
      regEl.className = `badge mono ${reg === 1 ? "up" : reg === -1 ? "dn" : "warn"}`;

      const sent = d.sent_state;
      const sentEl = document.getElementById("sentBadge");
      const atrPct = d.atr_med24_pct != null ? Number(d.atr_med24_pct).toFixed(2) + "%" : "--";
      const erVal = d.er48 != null ? Number(d.er48).toFixed(3) : "--";
      const sentMap = {
        "9": { label: "极端高波休眠", cls: "warn" },
        "1": { label: "稳牛加速(+1)", cls: "up" },
        "2": { label: "狂野多头(+2)", cls: "up" },
        "-1": { label: "活跃空头(-1)", cls: "dn" },
        "0": { label: "枯水休眠(0)", cls: "warn" },
      };
      const sm = sent != null ? sentMap[String(sent)] : null;
      sentEl.textContent = sm ? `情绪=${sm.label} · ATR24=${atrPct} · ER=${erVal}` : `情绪=--`;
      sentEl.className = `badge mono ${sm ? sm.cls : ""}`;

      document.getElementById("updateTime").textContent = `最近刷新 ${data.state.updated_at_bj || "--"}`;

      const choch = d.choch_1h;
      const chochText = choch
        ? `${fPrice(choch.neck)} (${fPrice(choch.zone_lo)}~${fPrice(choch.zone_hi)} · 剩${choch.bars_left}H)`
        : "暂无有效CHoCH";

      const atr1hPct = d.atr1h_pct != null ? Number(d.atr1h_pct).toFixed(2) + "%" : "--";
      const kpi4 = d.m15_ema20 != null
        ? `<div class="card">
             <div class="card-title">15m T2 监控</div>
             <div class="mono" style="font-size:13px;">EMA20: <b class="warn">${fPrice(d.m15_ema20)}</b></div>
             <div class="mono" style="font-size:11px;color:var(--muted);">EMA55:${fPrice(d.m15_ema55)} · RSI14:${d.m15_rsi14 ?? "--"}</div>
           </div>`
        : `<div class="card">
             <div class="card-title">5态情绪与效率 (1H)</div>
             <div class="mono" style="font-size:13px;">ATR24中位: <b class="warn">${atrPct}</b></div>
             <div class="mono" style="font-size:11px;color:var(--muted);">ER48效率:${erVal} · 当前1H ATR:${atr1hPct}</div>
           </div>`;

      document.getElementById("kpiGrid").innerHTML = `
        <div class="card">
          <div class="card-title">模拟总权益 (含浮盈亏)</div>
          <div class="kpi mono">${fMoney(pf.total_value)} <span style="font-size:12px;color:var(--muted)">USDT</span></div>
          <div class="mono ${pf.total_return_pct >= 0 ? "up" : "dn"}" style="font-size:12px;">累计 ${fPct(pf.total_return_pct)} (已实现 ${fMoney(pf.realized_pnl)} U)</div>
        </div>
        <div class="card">
          <div class="card-title">1H CHoCH 破位颈线</div>
          <div class="mono warn" style="font-size:14px;font-weight:700;">${chochText}</div>
          <div class="mono" style="font-size:11px;color:var(--muted);">16H支撑 ${fPrice(d.sup16)} · 24H箱顶 ${fPrice(d.box24_hi)}</div>
        </div>
        <div class="card">
          <div class="card-title">4H / 1H 均线坐标</div>
          <div class="mono" style="font-size:13px;">4H EMA55: <b class="cyan">${fPrice(d.htf_ema55)}</b></div>
          <div class="mono" style="font-size:11px;color:var(--muted);">1H E20:${fPrice(d.h1_ema20)} / E55:${fPrice(d.h1_ema55)}</div>
        </div>
        ${kpi4}`;

      const legColors = { p3a_cons: "#22c55e", p3b_agg: "#a855f7", m3_1h: "#38bdf8", t2_15m_short: "#f59e0b" };
      const legNames = { p3a_cons: "P3A稳健", p3b_agg: "P3B进攻", m3_1h: "M3原版", t2_15m_short: "T2_15m空" };
      document.getElementById("equityLegend").innerHTML = Object.keys(data.pools || {}).map((k, idx) => {
        const col = legColors[k] || (idx === 0 ? "#22c55e" : "#a855f7");
        const nm = legNames[k] || k;
        return `<span><i style="display:inline-block;width:10px;height:3px;background:${col};vertical-align:middle;margin-right:4px;"></i>${nm}</span>`;
      }).join("");

      const poolsHtml = Object.entries(data.pools || {}).map(([name, p]) => {
        const pos = p.position;
        const addPos = p.add_position;
        const st = p.stats || {};
        const wr = st.trades > 0 ? ((st.wins / st.trades) * 100).toFixed(1) + "%" : "--";
        const addHtml = addPos ? `
            <div class="mono" style="font-size:11px;color:#38bdf8;margin-top:6px;padding-top:6px;border-top:1px dashed var(--border);">
              + 保本滚仓半仓 (${addPos.signal_type} · ${addPos.leverage}X) | 开仓:${fPrice(addPos.entry_price)} | 共享止损:${fPrice(addPos.sl)} | 保证金:${fMoney(addPos.margin_u)} U | 名义:${fMoney(addPos.notional_u)} U
            </div>` : "";
        const posHtml = pos ? `
          <div style="margin-top:10px;padding:10px;border-radius:8px;background:var(--card-2);border:1px solid var(--border);">
            <div style="display:flex;justify-content:space-between;align-items:center;">
              <strong class="${pos.side === "LONG" ? "up" : "dn"}">${pos.side} · ${pos.signal_type} · ${pos.leverage}X</strong>
              <span class="mono ${p.unrealized_pnl >= 0 ? "up" : "dn"}"><b>${p.unrealized_pnl >= 0 ? "+" : ""}${fMoney(p.unrealized_pnl)} U (${fPct(p.unrealized_roe_pct)})</b></span>
            </div>
            <div class="mono" style="font-size:11px;color:var(--muted);margin-top:6px;">
              开仓:${fPrice(pos.entry_price)} | 现止损:${fPrice(pos.sl)} ${pos.trail_armed ? '<span class="cyan">[12H移动止盈已激活]</span>' : ''} | 强平:${fPrice(pos.liq_price)}<br/>
              保证金:${fMoney(pos.margin_u)} U | 名义:${fMoney(pos.notional_u)} U | 开仓于:${pos.entry_time_bj}
            </div>${addHtml}
            <div style="margin-top:8px;">
              <button class="btn btn-danger" onclick="sendControl('close_position','${name}')">市价手动平仓</button>
            </div>
          </div>` : `<div class="mono" style="font-size:12px;margin-top:10px;padding:10px;border-radius:8px;background:var(--card-2);color:var(--muted);">当前空仓 · ${d[name + "_status"] || "等待信号"}</div>`;
        const poolBadge = name.startsWith("p3")
          ? '<span class="badge mono">动态仓+10X/5X+滚仓</span>'
          : `<span class="badge mono">${p.dd_throttle_5x ? "H4降档5X" : "正常5X/10X"}</span>`;

        return `
          <div class="card">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
              <div>
                <strong>${p.label || name}</strong>
                ${poolBadge}
                ${p.paused ? '<span class="badge warn">已暂停</span>' : ""}
              </div>
              <button class="btn" onclick="sendControl('toggle_pause','${name}')">${p.paused ? "恢复开仓" : "暂停开仓"}</button>
            </div>
            <div style="display:flex;gap:18px;margin-top:8px;flex-wrap:wrap;" class="mono">
              <span>余额: <b>${fMoney(p.equity)} U</b></span>
              <span>总值: <b>${fMoney(p.total_value)} U</b></span>
              <span>最大回撤: <b class="dn">${Number(p.max_drawdown_pct || 0).toFixed(2)}%</b></span>
              <span>战绩: ${st.trades || 0}笔 (胜率 ${wr} / 强平 ${st.liqs || 0})</span>
            </div>
            ${posHtml}
          </div>`;
      }).join("");
      document.getElementById("poolsGrid").innerHTML = poolsHtml;

      renderEquitySvg(data.equity_series || []);

      const trades = (data.trades || []).slice(0, 30);
      document.getElementById("tradesBody").innerHTML = trades.length ? trades.map(tr => `
        <tr class="mono">
          <td>${tr.trade_id}</td>
          <td>${tr.pool}</td>
          <td class="${tr.side === "LONG" ? "up" : "dn"}">${tr.side} · ${tr.signal_type}</td>
          <td>${tr.entry_time_bj}</td>
          <td>${tr.exit_time_bj}</td>
          <td>${fPrice(tr.entry_price)}</td>
          <td>${fPrice(tr.exit_price)}</td>
          <td>${tr.leverage}X</td>
          <td>${fMoney(tr.margin_u)}</td>
          <td class="${Number(tr.pnl_u) >= 0 ? "up" : "dn"}">${Number(tr.pnl_u) >= 0 ? "+" : ""}${fMoney(tr.pnl_u)}</td>
          <td class="${Number(tr.roe_pct) >= 0 ? "up" : "dn"}">${fPct(tr.roe_pct)}</td>
          <td>${tr.reason}</td>
        </tr>`).join("") : '<tr><td colspan="12" style="text-align:center;color:var(--muted);">暂无平仓记录</td></tr>';

      const logs = data.logs || [];
      const logBox = document.getElementById("logBox");
      logBox.textContent = logs.join("\n");
      logBox.scrollTop = logBox.scrollHeight;
    }

    refreshAll();
    setInterval(refreshAll, 10000);
  </script>
</body>
</html>
"""


def create_dashboard_server(
    engine: Any,
    host: str = "127.0.0.1",
    port: int = 8788,
) -> ThreadingHTTPServer:
    """Create embedded HTTP server wired to a PaperTradingEngine instance."""

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep console clean

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/", "/index.html"):
                body = DASHBOARD_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/status":
                self._send_json(HTTPStatus.OK, engine.get_status_payload())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/api/control":
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                req = json.loads(raw)
                action = req.get("action")
                pool = req.get("pool")

                if action == "poll_now":
                    res = engine.step(force_kline=True)
                    self._send_json(HTTPStatus.OK, {"ok": True, "result": res})
                    return
                if action == "toggle_pause":
                    if not pool:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing pool"})
                        return
                    snap = engine.ledger.get_state_snapshot()
                    cur = bool(snap["pools"][pool].get("paused", False))
                    updated = engine.ledger.set_paused(pool, not cur)
                    engine.logger.info("[CONTROL] pool=%s paused=%s", pool, updated["paused"])
                    self._send_json(HTTPStatus.OK, {"ok": True, "paused": updated["paused"]})
                    return
                if action == "close_position":
                    if not pool:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing pool"})
                        return
                    tr = engine.manual_close(pool)
                    self._send_json(HTTPStatus.OK, {"ok": True, "trade": tr})
                    return

                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Unknown action: {action}"})
            except Exception as exc:  # noqa: BLE001
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    server = ThreadingHTTPServer((host, int(port)), DashboardHandler)
    server.daemon_threads = True
    return server
