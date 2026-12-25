"""Live accuracy tracking for the admin swing scanner (選股績效).

Every weekly cohort of Top-5 stocks + Top-3 ETFs is recorded once, then settled
against real daily prices using the same rules as the 10-year backtest:

- Entry: next trading day's OPEN after the signal date (no look-ahead).
- Exit (end-of-day close confirmation, first one wins):
    * close < max(initial stop, highest close since entry - 3.2*ATR)
      -> 停損出場 (initial stop) or 移動停利出場 (trailing stop)
    * close < MA60 -> 跌破季線出場
    * 20 trading days held -> 期滿結算
- Net return deducts Taiwan round-trip broker fee (50% discount) + securities tax:
  stocks 0.5425%, ETFs 0.3225%.
- Benchmark: 0050 over the identical entry/exit window (same ETF cost deducted).

Records persist in the Google spreadsheet tab 「波段選股績效」 via Apps Script.
If the Apps Script deployment has not been updated yet, records are kept in
process memory so the feature still works until the next restart.
"""
from __future__ import annotations

import logging
import math
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)
TW_TZ = timezone(timedelta(hours=8))

STOCK_COST = 0.005425
ETF_COST = 0.003225
MAX_HOLD_DAYS = 20
TRAIL_ATR = 3.2

OPEN_STATUSES = {"待進場", "追蹤中"}
CLOSED_STATUSES = {"停損出場", "移動停利出場", "跌破季線出場", "期滿結算"}

FIELDS = [
    "pick_id", "week", "pick_date", "code", "name", "kind", "regime", "rank",
    "signal_close", "stop", "target", "atr",
    "entry_date", "entry_price", "bench_entry",
    "status", "exit_date", "exit_price", "hit_target",
    "max_gain_pct", "max_dd_pct", "net_ret_pct", "bench_ret_pct", "excess_pct",
    "days_held", "updated_at",
]
_NUMERIC = {
    "rank", "signal_close", "stop", "target", "atr", "entry_price", "bench_entry",
    "exit_price", "max_gain_pct", "max_dd_pct", "net_ret_pct", "bench_ret_pct",
    "excess_pct", "days_held",
}

_MEMORY_LOCK = threading.Lock()
_MEMORY_RECORDS: dict[str, dict[str, Any]] = {}


# --------------------------------------------------------------------------- utils
def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(str(value).replace(",", "").replace("%", ""))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def normalize_record(raw: dict[str, Any]) -> dict[str, Any]:
    record = {key: raw.get(key, "") for key in FIELDS}
    for key in _NUMERIC:
        record[key] = _num(record.get(key))
    record["hit_target"] = str(record.get("hit_target")).strip().lower() in {"true", "1", "yes", "是"}
    for key in FIELDS:
        if key not in _NUMERIC and key != "hit_target":
            record[key] = "" if record.get(key) is None else str(record.get(key)).strip()
    return record


def _serialize(record: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for key in FIELDS:
        value = record.get(key)
        if key == "hit_target":
            out[key] = "TRUE" if value else "FALSE"
        elif value is None:
            out[key] = ""
        elif isinstance(value, float):
            out[key] = round(value, 4)
        else:
            out[key] = value
    return out


def iso_week(date_str: str) -> str:
    year, week, _ = datetime.strptime(date_str, "%Y-%m-%d").isocalendar()
    return f"{year}-W{week:02d}"


def _naive_index(df: pd.DataFrame) -> pd.DataFrame:
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        df = df.copy()
        df.index = idx.tz_localize(None)
    return df


# ------------------------------------------------------------------------ storage
def load_records() -> tuple[list[dict[str, Any]], bool]:
    """Return (records, sheet_ok). Falls back to process memory if Sheets is unavailable."""
    sheet_ok = True
    merged: dict[str, dict[str, Any]] = {}
    try:
        from google_sheet_registry import list_swing_picks

        for raw in list_swing_picks():
            record = normalize_record(raw)
            if record["pick_id"]:
                merged[record["pick_id"]] = record
    except Exception as exc:
        sheet_ok = False
        logger.warning("選股績效讀取試算表失敗，改用暫存：%s", type(exc).__name__)
    with _MEMORY_LOCK:
        for pick_id, record in _MEMORY_RECORDS.items():
            existing = merged.get(pick_id)
            if existing is None or (record.get("updated_at") or "") > (existing.get("updated_at") or ""):
                merged[pick_id] = dict(record)
    return sorted(merged.values(), key=lambda r: (r["pick_date"], r["kind"], r["rank"] or 0)), sheet_ok


def save_records(records: list[dict[str, Any]]) -> bool:
    if not records:
        return True
    with _MEMORY_LOCK:
        for record in records:
            _MEMORY_RECORDS[record["pick_id"]] = dict(record)
    try:
        from google_sheet_registry import upsert_swing_picks

        for start in range(0, len(records), 40):
            upsert_swing_picks([_serialize(r) for r in records[start:start + 40]])
        return True
    except Exception as exc:
        logger.warning("選股績效寫入試算表失敗，已先暫存於記憶體：%s", type(exc).__name__)
        return False


# ---------------------------------------------------------------------- recording
def build_new_picks(scan: dict[str, Any], existing: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Create one record per pick for this data-week; skip codes already being tracked."""
    as_of = scan.get("as_of")
    if not as_of:
        return []
    week = iso_week(as_of)
    known_ids = {r["pick_id"] for r in existing}
    open_codes = {r["code"] for r in existing if r["status"] in OPEN_STATUSES}
    regime = "實戰" if scan.get("market_bull") else "觀察"
    now = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M")
    picks = []
    for kind, items in (("個股", scan.get("top_stocks") or []), ("ETF", scan.get("top_etfs") or [])):
        for rank, item in enumerate(items, start=1):
            pick_id = f"{week}|{item['code']}"
            if pick_id in known_ids or item["code"] in open_codes or item.get("stale"):
                continue
            picks.append(normalize_record({
                "pick_id": pick_id,
                "week": week,
                "pick_date": item.get("as_of") or as_of,
                "code": item["code"],
                "name": item["name"],
                "kind": kind,
                "regime": regime,
                "rank": rank,
                "signal_close": item["close"],
                "stop": item["stop_loss"],
                "target": item.get("target_1") or round(item["close"] + 3.5 * item["atr14"], 2),
                "atr": item["atr14"],
                "status": "待進場",
                "updated_at": now,
            }))
    return picks


# --------------------------------------------------------------------- evaluation
def evaluate_record(
    record: dict[str, Any],
    frames: dict[str, pd.DataFrame],
    bench_ticker: str = "0050.TW",
) -> dict[str, Any]:
    """Settle/refresh one record against real daily bars. Closed records are frozen."""
    if record["status"] in CLOSED_STATUSES:
        return record
    df = frames.get(f"{record['code']}.TW")
    bench_df = frames.get(bench_ticker)
    if df is None or df.empty or record["atr"] is None or record["stop"] is None:
        return record
    df = _naive_index(df).sort_index()
    ma60 = df["Close"].rolling(60).mean()
    pick_day = pd.Timestamp(record["pick_date"])
    after = df[df.index > pick_day]
    if after.empty:
        return record

    updated = dict(record)
    entry_day = after.index[0]
    entry = updated["entry_price"]
    if entry is None:
        open_px = _num(after["Open"].iloc[0])
        entry = open_px if open_px and open_px > 0 else _num(after["Close"].iloc[0])
        updated["entry_price"] = round(entry, 2)
        updated["entry_date"] = entry_day.strftime("%Y-%m-%d")

    bench = None
    if bench_df is not None and not bench_df.empty:
        bench = _naive_index(bench_df).sort_index()
        if updated["bench_entry"] is None:
            b_after = bench[bench.index >= entry_day]
            if not b_after.empty:
                b_open = _num(b_after["Open"].iloc[0])
                updated["bench_entry"] = round(b_open if b_open and b_open > 0 else float(b_after["Close"].iloc[0]), 2)

    atr = float(updated["atr"])
    stop = float(updated["stop"])
    target = updated["target"]
    highest_close = None
    hit_target = bool(updated.get("hit_target"))
    max_high, min_low = entry, entry
    status, exit_day, exit_px = "追蹤中", None, None
    days = 0

    for day, row in after.iterrows():
        close = float(row["Close"])
        high = float(row["High"]) if pd.notna(row["High"]) else close
        low = float(row["Low"]) if pd.notna(row["Low"]) else close
        days += 1
        max_high, min_low = max(max_high, high), min(min_low, low)
        if target is not None and high >= float(target):
            hit_target = True
        highest_close = close if highest_close is None else max(highest_close, close)
        trail = highest_close - TRAIL_ATR * atr
        effective = max(stop, trail)
        ma = ma60.get(day)
        if close < effective:
            status = "停損出場" if trail <= stop else "移動停利出場"
        elif ma is not None and pd.notna(ma) and close < float(ma):
            status = "跌破季線出場"
        elif days >= MAX_HOLD_DAYS:
            status = "期滿結算"
        if status != "追蹤中":
            exit_day, exit_px = day, close
            break

    last_day = exit_day if exit_day is not None else after.index[-1]
    mark = exit_px if exit_px is not None else float(after["Close"].iloc[-1])
    cost = ETF_COST if updated["kind"] == "ETF" else STOCK_COST
    net = (mark / entry - 1.0 - cost) * 100.0

    bench_ret = None
    if bench is not None and updated["bench_entry"]:
        b_upto = bench[bench.index <= last_day]
        if not b_upto.empty:
            bench_ret = (float(b_upto["Close"].iloc[-1]) / float(updated["bench_entry"]) - 1.0 - ETF_COST) * 100.0

    updated.update({
        "status": status,
        "exit_date": exit_day.strftime("%Y-%m-%d") if exit_day is not None else "",
        "exit_price": round(exit_px, 2) if exit_px is not None else None,
        "hit_target": hit_target,
        "max_gain_pct": round((max_high / entry - 1.0) * 100.0, 2),
        "max_dd_pct": round((min_low / entry - 1.0) * 100.0, 2),
        "net_ret_pct": round(net, 2),
        "bench_ret_pct": round(bench_ret, 2) if bench_ret is not None else None,
        "excess_pct": round(net - bench_ret, 2) if bench_ret is not None else None,
        "days_held": days,
    })
    if any(updated.get(k) != record.get(k) for k in FIELDS if k != "updated_at"):
        updated["updated_at"] = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M")
    return updated


def sync(scan: dict[str, Any] | None, frames: dict[str, pd.DataFrame]) -> dict[str, Any]:
    """Record this week's picks (once) + refresh all open records; persist changes."""
    records, sheet_ok = load_records()
    new_picks = build_new_picks(scan, records) if scan else []
    all_records = records + new_picks
    changed = list(new_picks)
    refreshed = []
    new_ids = {r["pick_id"] for r in new_picks}
    for record in all_records:
        updated = evaluate_record(record, frames)
        if updated is not record and updated != record:
            if record["pick_id"] in new_ids:
                changed = [updated if c["pick_id"] == record["pick_id"] else c for c in changed]
            else:
                changed.append(updated)
        refreshed.append(updated)
    saved = save_records(changed) if changed else sheet_ok
    return {
        "records": refreshed,
        "new_count": len(new_picks),
        "changed_count": len(changed),
        "sheet_ok": bool(sheet_ok and saved),
    }


# -------------------------------------------------------------------------- stats
def _group_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    closed = [r for r in records if r["status"] in CLOSED_STATUSES and r["net_ret_pct"] is not None]
    open_ = [r for r in records if r["status"] == "追蹤中" and r["net_ret_pct"] is not None]
    wins = [r for r in closed if r["net_ret_pct"] > 0]
    gains = sum(r["net_ret_pct"] for r in wins)
    losses = -sum(r["net_ret_pct"] for r in closed if r["net_ret_pct"] <= 0)
    excess = [r["excess_pct"] for r in closed if r["excess_pct"] is not None]
    return {
        "n_closed": len(closed),
        "n_open": len(open_),
        "win_rate": (len(wins) / len(closed) * 100.0) if closed else None,
        "avg_net": (sum(r["net_ret_pct"] for r in closed) / len(closed)) if closed else None,
        "avg_excess": (sum(excess) / len(excess)) if excess else None,
        "profit_factor": (gains / losses) if losses > 0 else (None if not wins else float("inf")),
        "avg_open": (sum(r["net_ret_pct"] for r in open_) / len(open_)) if open_ else None,
    }


def compute_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "all": _group_stats(records),
        "實戰": _group_stats([r for r in records if r["regime"] == "實戰"]),
        "觀察": _group_stats([r for r in records if r["regime"] == "觀察"]),
        "個股": _group_stats([r for r in records if r["kind"] == "個股"]),
        "ETF": _group_stats([r for r in records if r["kind"] == "ETF"]),
        "pending": sum(1 for r in records if r["status"] == "待進場"),
        "total": len(records),
    }


# -------------------------------------------------------------------------- format
def _t(text, size="sm", color="#333333", weight="regular", margin="xs", align="start", flex=None):
    node = {"type": "text", "text": str(text), "size": size, "color": color,
            "weight": weight, "wrap": True, "margin": margin, "align": align}
    if flex is not None:
        node["flex"] = flex
    return node


def _pct(value: float | None, signed: bool = True) -> str:
    if value is None:
        return "—"
    return f"{value:+.1f}%" if signed else f"{value:.0f}%"


def _ret_color(value: float | None) -> str:
    if value is None:
        return "#6B7280"
    return "#C0392B" if value > 0 else ("#1E8449" if value < 0 else "#374151")


def _summary_box(label: str, value: str, color: str, sub: str = "") -> dict:
    contents = [_t(label, "xxs", "#6B7280", "bold", "none", "center"),
                _t(value, "lg", color, "bold", "xs", "center")]
    if sub:
        contents.append(_t(sub, "xxs", "#9CA3AF", "regular", "none", "center"))
    return {"type": "box", "layout": "vertical", "flex": 1, "backgroundColor": "#F4F6F9",
            "cornerRadius": "md", "paddingAll": "sm", "contents": contents}


_STATUS_STYLE = {
    "待進場": ("⏳", "#6B7280"),
    "追蹤中": ("🔵", "#1F618D"),
    "停損出場": ("🛑", "#1E8449"),
    "移動停利出場": ("💰", "#C0392B"),
    "跌破季線出場": ("📉", "#1E8449"),
    "期滿結算": ("🏁", "#374151"),
}


def format_scorecard(records: list[dict[str, Any]], sheet_ok: bool = True) -> dict[str, Any]:
    stats = compute_stats(records)
    head = stats["實戰"] if stats["實戰"]["n_closed"] else stats["all"]
    head_label = "實戰單" if stats["實戰"]["n_closed"] else "全部紀錄"

    plain = ["📊 川投顧｜波段選股實戰績效（管理員版）",
             f"紀錄 {stats['total']} 筆｜已結算 {stats['all']['n_closed']}｜追蹤中 {stats['all']['n_open']}｜待進場 {stats['pending']}"]
    body: list[dict] = []

    if not records:
        body.append(_t("目前還沒有紀錄。輸入「波段選股」或等週日自動推播後，系統會自動記下每週名單，"
                       "隔一個交易日起開始用真實股價追蹤。", "sm", "#4B5563", "regular", "none"))
        plain.append("目前還沒有紀錄，下次選股後會自動開始追蹤。")
    else:
        pf = head["profit_factor"]
        pf_text = "—" if pf is None else ("∞" if pf == float("inf") else f"{pf:.2f}")
        body.append(_t(f"🎯 {head_label}成績（已結算 {head['n_closed']} 筆）", "sm", "#1F2937", "bold", "none"))
        body.append({"type": "box", "layout": "horizontal", "spacing": "sm", "margin": "sm", "contents": [
            _summary_box("勝率", _pct(head["win_rate"], signed=False), "#1F618D", f"盈虧比 {pf_text}"),
            _summary_box("平均淨報酬", _pct(head["avg_net"]), _ret_color(head["avg_net"]), "已扣費稅"),
            _summary_box("贏 0050", _pct(head["avg_excess"]), _ret_color(head["avg_excess"]), "同期超額"),
        ]})
        plain.append(f"{head_label}：勝率 {_pct(head['win_rate'], False)}｜平均淨報酬 {_pct(head['avg_net'])}｜"
                     f"同期贏 0050 {_pct(head['avg_excess'])}｜盈虧比 {pf_text}")
        if head["n_closed"] < 20:
            body.append(_t(f"⚠️ 樣本只有 {head['n_closed']} 筆，至少累積 20～30 筆才有參考價值。",
                           "xxs", "#B9770E", "bold", "sm"))

        # group table
        rows = [{"type": "box", "layout": "horizontal", "contents": [
            _t("分類", "xxs", "#6B7280", "bold", "none", "start", 3),
            _t("結算", "xxs", "#6B7280", "bold", "none", "end", 2),
            _t("勝率", "xxs", "#6B7280", "bold", "none", "end", 2),
            _t("平均", "xxs", "#6B7280", "bold", "none", "end", 3),
            _t("追蹤中", "xxs", "#6B7280", "bold", "none", "end", 3),
        ]}]
        for key, label in (("實戰", "實戰單"), ("觀察", "觀察單"), ("個股", "個股"), ("ETF", "ETF")):
            g = stats[key]
            if not g["n_closed"] and not g["n_open"]:
                continue
            rows.append({"type": "box", "layout": "horizontal", "margin": "xs", "contents": [
                _t(label, "xs", "#111827", "bold", "none", "start", 3),
                _t(str(g["n_closed"]), "xs", "#374151", "regular", "none", "end", 2),
                _t(_pct(g["win_rate"], False), "xs", "#1F618D", "bold", "none", "end", 2),
                _t(_pct(g["avg_net"]), "xs", _ret_color(g["avg_net"]), "bold", "none", "end", 3),
                _t(f"{g['n_open']}筆 {_pct(g['avg_open'])}" if g["n_open"] else "—", "xxs",
                   _ret_color(g["avg_open"]), "regular", "none", "end", 3),
            ]})
            plain.append(f"・{label}：結算 {g['n_closed']}｜勝率 {_pct(g['win_rate'], False)}｜平均 {_pct(g['avg_net'])}｜追蹤中 {g['n_open']}")
        body.append(_t("📋 分類統計", "sm", "#1F2937", "bold", "lg"))
        body.append({"type": "box", "layout": "vertical", "backgroundColor": "#F8FAFC", "cornerRadius": "md",
                     "paddingAll": "sm", "margin": "sm", "contents": rows})

        # recent detail
        body.append(_t("🧾 最近紀錄", "sm", "#1F2937", "bold", "lg"))
        plain.append("")
        plain.append("🧾 最近紀錄")
        recent = sorted(records, key=lambda r: (r["pick_date"], -(r["rank"] or 0)), reverse=True)[:10]
        detail_rows = []
        for r in recent:
            icon, color = _STATUS_STYLE.get(r["status"], ("•", "#374151"))
            ret = r["net_ret_pct"]
            tag = "觀" if r["regime"] == "觀察" else "實"
            detail_rows.append({"type": "box", "layout": "horizontal", "margin": "xs", "contents": [
                _t(f"{r['pick_date'][5:]} {r['code']} {r['name']}", "xs", "#111827", "bold", "none", "start", 6),
                _t(f"{icon}{r['status']}·{tag}", "xxs", color, "regular", "none", "end", 4),
                _t(_pct(ret), "xs", _ret_color(ret), "bold", "none", "end", 2),
            ]})
            extra = "（曾達目標）" if r["hit_target"] else ""
            plain.append(f"・{r['pick_date']} {r['code']} {r['name']}｜{r['status']}{extra}｜{_pct(ret)}")
        body.append({"type": "box", "layout": "vertical", "backgroundColor": "#F8FAFC", "cornerRadius": "md",
                     "paddingAll": "sm", "margin": "sm", "contents": detail_rows})

    rule = ("規則：推薦後下一交易日開盤價進場；收盤跌破停損或「買進後最高收盤 −3.2×ATR」出場；"
            "跌破季線出場；最長持有 20 個交易日。已扣手續費＋證交稅（個股 0.54%、ETF 0.32%）。"
            "實戰單＝大盤站上季線時的名單；觀察單＝大盤在季線下時的名單。")
    body.append({"type": "separator", "margin": "lg", "color": "#E5E7EB"})
    body.append(_t(rule, "xxs", "#888888", "regular", "sm"))
    plain += ["", rule]
    if not sheet_ok:
        warn = "⚠️ 試算表尚未更新 Apps Script，目前紀錄暫存在伺服器記憶體，重啟後會遺失。"
        body.append(_t(warn, "xxs", "#B03A2E", "bold", "sm"))
        plain.append(warn)

    bubble = {
        "type": "bubble",
        "size": "mega",
        "header": {"type": "box", "layout": "vertical", "backgroundColor": "#1F2937", "paddingAll": "lg", "contents": [
            _t("📊 波段選股實戰績效（管理員版）", "lg", "#FFFFFF", "bold", "none"),
            _t(f"紀錄 {stats['total']} 筆｜已結算 {stats['all']['n_closed']}｜追蹤中 {stats['all']['n_open']}｜待進場 {stats['pending']}",
               "xs", "#E5E7EB", "regular", "sm"),
        ]},
        "body": {"type": "box", "layout": "vertical", "paddingAll": "md", "spacing": "xs", "contents": body},
    }
    return {"bubble": bubble, "alt": "📊 波段選股實戰績效", "text": "\n".join(plain)[:4900]}
