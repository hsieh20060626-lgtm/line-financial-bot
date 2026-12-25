"""End-to-end market analysis orchestration and LINE Flex report formatting."""
from __future__ import annotations

import os
import math
import threading
from datetime import datetime, timezone

from indicators import analyze_technical_indicators, compute_swing_plan
from market_data import fetch_daily_history, fetch_benchmarks
from fundamental import fetch_fundamentals
from chips_analysis import fetch_stock_chips
from news import fetch_symbol_news, fetch_macro_news
from market_score import calculate_market_score
from ai_analysis import explain_analysis

_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 300
_CACHE_MAX_ITEMS = 200


def run_market_analysis(user_symbol: str) -> dict:
    cache_key = user_symbol.strip().upper()
    now = datetime.now(timezone.utc)
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached and (now - cached["cached_at"]).total_seconds() < _CACHE_TTL:
            return cached["payload"]

    market_data = fetch_daily_history(user_symbol, period="2y")
    ticker, market = market_data["symbol"], market_data["market"]
    history = market_data["history"]
    technical = analyze_technical_indicators(history)
    fundamental = fetch_fundamentals(ticker, market)

    if market == "TW":
        chips = fetch_stock_chips(user_symbol, os.getenv("FINMIND_TOKEN", ""))
        if chips.get("available"):
            chips["volume"] = float(history["Volume"].iloc[-1] or 0)
            chips["market"] = "TW"
    else:
        # US equities do not have a directly comparable, daily public feed for
        # Taiwan-style three-institution net trading. Use a clearly labelled
        # OHLCV price/volume proxy; never describe it as institutional flow.
        daily = technical.get("daily", {})
        volume_ratio = daily.get("volume_ratio")
        try:
            last_close = float(history["Close"].iloc[-1])
            prior_close = float(history["Close"].iloc[-2])
            price_change_pct = (last_close / prior_close - 1) * 100 if prior_close else None
        except (IndexError, TypeError, ValueError, ZeroDivisionError):
            price_change_pct = None
        chips = {
            "available": volume_ratio is not None and price_change_pct is not None,
            "market": "US",
            "method": "volume_price_proxy",
            "volume_ratio": volume_ratio,
            "price_change_pct": price_change_pct,
            "date": market_data["as_of"],
            "source": "Yahoo Finance OHLCV",
            "reason": "美股無台股式每日三大法人買賣超公開資料；本版改用價格與成交量代理指標，並非機構持倉資料",
        }

    benchmarks = fetch_benchmarks(market)
    news_items = fetch_symbol_news(user_symbol, market=market) + fetch_macro_news()
    score = calculate_market_score(technical, fundamental, chips, benchmarks, news_items, market_type=market)
    payload = {
        "symbol": user_symbol.upper(), "resolved_symbol": ticker, "market": market,
        "as_of": market_data["as_of"], "source": market_data["source"],
        "stale": market_data["stale"], "generated_at": datetime.now(timezone.utc).isoformat(),
        "technical": technical, "fundamental": fundamental, "chips": chips,
        "benchmarks": benchmarks, "news": news_items, "score": score,
    }
    payload["ai"] = explain_analysis(payload)
    payload["score"] = calculate_market_score(
        technical, fundamental, chips, benchmarks, news_items,
        news_score=payload["ai"].get("news_score"), market_type=market
    )
    stored_at = datetime.now(timezone.utc)
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX_ITEMS:
            expired = [
                k for k, entry in _CACHE.items()
                if (stored_at - entry["cached_at"]).total_seconds() >= _CACHE_TTL
            ]
            for old_key in expired:
                _CACHE.pop(old_key, None)
            while len(_CACHE) >= _CACHE_MAX_ITEMS:
                oldest = min(_CACHE, key=lambda k: _CACHE[k]["cached_at"])
                _CACHE.pop(oldest, None)
        _CACHE[cache_key] = {"cached_at": stored_at, "payload": payload}
    return payload


def _text_component(text: str, size: str = "sm", color: str = "#333333",
                    weight: str = "regular", flex: int | None = None,
                    align: str = "start") -> dict:
    component = {
        "type": "text", "text": str(text), "size": size, "color": color,
        "weight": weight, "wrap": True, "align": align,
    }
    if flex is not None:
        component["flex"] = flex
    return component


def _table_row(item: str, score: str, explanation: str, header: bool = False) -> dict:
    """每個分析面向一列，固定由左至右：項目、分數、分析結果。"""
    if header:
        color, size, weight = "#EAF0F6", "xs", "bold"
        item, score, explanation = "分析項目", "分數", "分析結果"
    else:
        color, size, weight = "#FFFFFF", "sm", "regular"
    return {
        "type": "box",
        "layout": "horizontal",
        "spacing": "sm",
        "paddingAll": "sm",
        "backgroundColor": color,
        "contents": [
            _text_component(item, size, "#34495E" if header else "#333333",
                            "bold" if header else weight, 3),
            _text_component(score, size, "#34495E" if header else "#1F618D",
                            "bold", 2, "center"),
            _text_component(explanation, size, "#34495E" if header else "#333333",
                            weight, 7),
        ],
    }


def _recommendation_score_component(scores: dict) -> dict:
    """將三種操作方向的相對支持度並排顯示。"""
    columns = []
    for name, value in scores.items():
        columns.append({
            "type": "box", "layout": "vertical", "flex": 1,
            "backgroundColor": "#F3F6F8", "cornerRadius": "md",
            "paddingAll": "sm", "spacing": "xs",
            "contents": [
                _text_component(name, "xs", "#566573", "bold", align="center"),
                _text_component(f"{value} 分", "md", "#1F618D", "bold", align="center"),
            ],
        })
    return {
        "type": "box", "layout": "horizontal", "spacing": "sm",
        "contents": columns,
    }


def _section_title(text: str) -> dict:
    return {
        "type": "text", "text": text, "size": "md", "weight": "bold",
        "color": "#2C3E50", "margin": "lg", "wrap": True,
    }


def recommendation_for_position(score: dict, position: str) -> dict:
    """以市場分數為證據基礎，輸出相對支持度；絕非獲利機率。"""
    total = score.get("score")
    completeness = float(score.get("data_completeness") or 0)
    if total is None or completeness < 50:
        return {
            "position": position, "action": "資料不足，暫不提供操作方向",
            "scores": {}, "reason": "有效資料覆蓋率低於 50%，避免依不足資料給出操作方向",
        }

    total = max(0.0, min(100.0, float(total)))
    dimensions = score.get("dimensions") or {}
    technical = (dimensions.get("technical") or (None, []))[0]
    market = (dimensions.get("market") or (None, []))[0]
    chips = (dimensions.get("chips") or (None, []))[0]
    news = (dimensions.get("news") or (None, []))[0]
    adjusted = total
    if technical is not None and technical < 40:
        adjusted -= min(10.0, (40.0 - technical) * 0.35)
    if market is not None and market < 35:
        adjusted -= min(6.0, (35.0 - market) * 0.25)
    if chips is not None and chips < 30:
        adjusted -= 3.0
    if news is not None and news < 30:
        adjusted -= 2.0
    adjusted = max(0.0, min(100.0, adjusted))

    # Softmax of distances from action-specific evidence anchors. Not probabilities.
    centers = (70.0, 52.0, 32.0)
    names = (("加碼／買進", "持有", "減碼／賣出") if position == "held"
             else ("買進", "等待觀望", "暫不買進"))
    temperature = 11.0
    logits = [-(adjusted - center) ** 2 / (2 * temperature ** 2) for center in centers]
    peak = max(logits)
    exp_values = [math.exp(value - peak) for value in logits]
    denominator = sum(exp_values)
    values = [round(value / denominator * 100) for value in exp_values]
    values[values.index(max(values))] += 100 - sum(values)

    # The displayed primary judgment must follow the highest relative-support
    # score above. Do not apply a second, unrelated set of absolute score bands.
    # A narrow lead is deliberately described as a neutral/weak lean.
    ranked = sorted(zip(values, names), reverse=True)
    lead = ranked[0][0] - ranked[1][0]
    winning_name = ranked[0][1]
    if position == "held":
        direction_labels = {
            "加碼／買進": "加碼／買進",
            "持有": "持有",
            "減碼／賣出": "減碼／賣出",
        }
    else:
        direction_labels = {
            "買進": "買進",
            "等待觀望": "等待觀望",
            "暫不買進": "暫不買進",
        }
    direction = direction_labels[winning_name]
    if lead < 8:
        action = f"中性偏向{direction}"
        strength = "方向接近"
    elif lead < 20:
        action = f"偏向{direction}"
        strength = "方向略有優勢"
    else:
        action = f"較明確偏向{direction}"
        strength = "方向優勢較明顯"

    reasons = [
        f"原始市場總分 {total:.1f}，風險調整後 {adjusted:.1f}",
        f"最高支持方向為「{direction}」，領先第二名 {lead} 分（{strength}）",
    ]
    if technical is not None and technical < 40:
        reasons.append("技術面偏弱，已降低積極操作支持度")
    if market is not None and market < 35:
        reasons.append("市場環境偏弱，已降低積極操作支持度")
    if completeness < 70:
        reasons.append("資料完整度未達 70%，建議降低部位與操作信心")
    return {
        "position": position, "action": action,
        "scores": dict(zip(names, values)),
        "adjusted_score": round(adjusted, 1),
        "reason": "；".join(reasons) + "。三項分數為相對支持度，不代表獲利機率或保證報酬",
    }


def format_market_analysis(
    data: dict, position: str | None = None, show_trade_plan: bool = False
) -> dict:
    """回傳 LINE Flex Message 卡片；五大面向固定使用同一張三欄橫向表格。"""
    score = data["score"]
    symbol = data["symbol"]
    market_name = "台股" if data["market"] == "TW" else "美股"
    signal = score.get("signal") or "資料不足"
    total = "資料不足" if score.get("score") is None else f'{score["score"]:.1f}/100'
    completeness = f'{score["data_completeness"]:.0f}%'
    applicable_weight = f'{score.get("applicable_weight", 100):.0f}%'
    recommendation = recommendation_for_position(score, position) if position in ("held", "unheld") else None
    stale = bool(data.get("stale"))

    labels = {
        "technical": "技術面",
        "fundamental": "ETF品質" if data["fundamental"].get("is_etf") else "基本面",
        "chips": "籌碼面",
        "market": "市場環境",
        "news": "消息面",
    }
    weights = {"technical": "30%", "fundamental": "20%", "chips": "20%",
               "market": "15%", "news": "15%"}

    rows = []
    for key, label in labels.items():
        value, reasons = score["dimensions"][key]
        score_text = "不適用" if key in score.get("not_applicable_dimensions", []) else (
            "未評分" if value is None else f"{value:.1f}"
        )
        explanation = "；".join(reasons[:2]) if reasons else "目前沒有可用的分析依據"
        rows.append(_table_row(f"{label} {weights[key]}", score_text, explanation))

    daily = data["technical"]["daily"]
    weekly = data["technical"]["weekly"]
    fundamental = data["fundamental"]
    chips = data["chips"]
    news = data.get("news", [])[:4]
    ai_text = (data.get("ai") or {}).get("text") or "AI 解讀暫時不可用，請以原始資料為準。"
    swing_plan = compute_swing_plan(daily, position) if (show_trade_plan and position in ("held", "unheld")) else None

    trade_plan_components = []
    trade_plan_plain = []
    if swing_plan:
        trade_plan_components.append(_section_title("🎯 波段價位與風控參考（管理員測試版）"))
        trade_plan_plain.append("🎯 波段價位與風控參考（管理員測試版）")

        def _metric_box(label: str, value: str, value_color: str = "#1F618D", sub: str = "") -> dict:
            box_contents = [
                _text_component(label, "xxs", "#566573", "bold", align="center"),
                _text_component(value, "sm", value_color, "bold", align="center"),
            ]
            if sub:
                box_contents.append(_text_component(sub, "xxs", "#7F8C8D", align="center"))
            return {
                "type": "box",
                "layout": "vertical",
                "flex": 1,
                "backgroundColor": "#F4F6F9",
                "cornerRadius": "md",
                "paddingAll": "sm",
                "spacing": "xs",
                "contents": box_contents,
            }

        if swing_plan["position"] == "unheld":
            entry_range = f"{swing_plan['entry_low']:,.2f}~{swing_plan['entry_high']:,.2f}"
            trade_plan_components.append({
                "type": "box",
                "layout": "horizontal",
                "spacing": "sm",
                "margin": "sm",
                "contents": [
                    _metric_box("建議進場區間", entry_range, "#1F618D", "MA5~MA10"),
                    _metric_box("收盤初始止損", f"{swing_plan['stop_loss']:,.2f}", "#1E8449", "-2.8×ATR"),
                    _metric_box("第一目標參考", f"{swing_plan['target_1']:,.2f}", "#C0392B", "+3.5×ATR"),
                ],
            })
            if swing_plan["below_ma60"]:
                note = f"⚠️ 目前低於季線 MA60（{swing_plan['ma60']:,.2f}），建議等站回季線再進場"
                note_bg, note_color = "#FDEDEC", "#B03A2E"
            else:
                ma60_str = f"｜季線 {swing_plan['ma60']:,.2f}" if swing_plan["ma60"] is not None else ""
                note = f"📌 達目標價後不急著全賣，改用「買進後最高收盤 −3.2×ATR」移動停利保護獲利（ATR14={swing_plan['atr14']:.2f}{ma60_str}）"
                note_bg, note_color = "#EBF5FB", "#2C3E50"
            trade_plan_components.append({
                "type": "box",
                "layout": "vertical",
                "backgroundColor": note_bg,
                "cornerRadius": "md",
                "paddingAll": "sm",
                "margin": "sm",
                "contents": [_text_component(note, "xs", note_color, "bold" if swing_plan["below_ma60"] else "regular")],
            })
            trade_plan_plain += [
                f"建議進場波段：{entry_range}",
                f"收盤初始止損：{swing_plan['stop_loss']:,.2f}（-2.8×ATR，ATR14={swing_plan['atr14']:.2f}）",
                f"第一目標參考：{swing_plan['target_1']:,.2f}（+3.5×ATR）",
                note,
            ]
        else:
            is_breach = bool(swing_plan["breached_trailing"] or swing_plan["breached_ma60"])
            status_bg = "#FDEDEC" if is_breach else "#EAFAF1"
            status_color = "#B03A2E" if is_breach else "#1E8449"
            trade_plan_components.append({
                "type": "box",
                "layout": "vertical",
                "backgroundColor": status_bg,
                "cornerRadius": "md",
                "paddingAll": "sm",
                "margin": "sm",
                "contents": [_text_component(swing_plan["defense_status"], "sm", status_color, "bold")],
            })
            ma60_text = f"{swing_plan['ma60']:,.2f}" if swing_plan["ma60"] is not None else "無資料"
            trade_plan_components.append({
                "type": "box",
                "layout": "horizontal",
                "spacing": "sm",
                "margin": "sm",
                "contents": [
                    _metric_box("移動防守線", f"{swing_plan['trailing_stop']:,.2f}", "#1E8449", "跌破就出場"),
                    _metric_box("季線 MA60", ma60_text, "#1F618D", "趨勢生命線"),
                    _metric_box("日波動 ATR14", f"{swing_plan['atr14']:.2f}", "#566573", f"20日高 {swing_plan['anchor_high']:,.1f}"),
                ],
            })
            trade_plan_plain += [
                swing_plan["defense_status"],
                f"移動防守線（跌破就出場）：{swing_plan['trailing_stop']:,.2f}（近20日高 {swing_plan['anchor_high']:,.2f} − 3.2×ATR）",
                f"季線生命線 MA60：{ma60_text}｜ATR14：{swing_plan['atr14']:.2f}",
            ]

    body = [
        _text_component(f"總分：{total}　訊號：{signal}", "lg", "#C0392B" if signal in ("偏空", "強勢偏空") else "#2C3E50", "bold"),
        *(
            [
                _section_title("操作建議評分｜已經持有"),
                _text_component("主要判斷： " + recommendation["action"], "md", "#2C3E50", "bold"),
                _recommendation_score_component(recommendation["scores"]),
                _text_component(recommendation["reason"], "xs", "#777777"),
            ] if recommendation and recommendation["position"] == "held" and recommendation["scores"] else
            [
                _section_title("操作建議評分｜尚未持有"),
                _text_component("主要判斷： " + recommendation["action"], "md", "#2C3E50", "bold"),
                _recommendation_score_component(recommendation["scores"]),
                _text_component(recommendation["reason"], "xs", "#777777"),
            ] if recommendation and recommendation["scores"] else
            ([
                _section_title("操作建議評分"),
                _text_component(recommendation["action"] + "：" + recommendation["reason"], "sm", "#B9770E"),
            ] if recommendation else [])
        ),
        *trade_plan_components,
        _text_component(
            f"資料覆蓋率：{completeness}（排除不適用項目；適用權重 {applicable_weight}）",
            "xs", "#777777"
        ),
        {"type": "separator", "margin": "md"},
        _table_row("", "", "", header=True),
        *rows,
        {"type": "separator", "margin": "md"},
        _section_title("日 K／週 K"),
        _text_component(f'日 K：{daily.get("trend", "未提供")}　｜　週 K：{weekly.get("trend", "未提供")}（週 K 最新一根可能尚未收完）', "sm"),
    ]

    if fundamental.get("not_applicable") or fundamental.get("is_etf"):
        body += [
            _section_title("ETF 品質資料"),
            _text_component(fundamental.get("reason", "此 ETF 不適用一般公司基本面指標。"), "sm"),
        ]
    else:
        eps = f'{fundamental["eps_ttm"]:.2f}' if fundamental.get("eps_ttm") is not None else "缺失"
        pe = f'{fundamental["trailing_pe"]:.2f}' if fundamental.get("trailing_pe") is not None else "缺失"
        revenue = f'{fundamental["revenue_growth"] * 100:.1f}%' if fundamental.get("revenue_growth") is not None else "缺失"
        earnings = f'{fundamental["earnings_growth"] * 100:.1f}%' if fundamental.get("earnings_growth") is not None else "缺失"
        body += [
            _section_title("基本面明細"),
            _text_component(f"EPS：{eps}　｜　本益比：{pe}", "sm"),
            _text_component(f"營收年增：{revenue}　｜　獲利年增：{earnings}", "sm"),
            _text_component(f'來源：{fundamental.get("source", "未提供")}　｜　資料日期：{fundamental.get("as_of") or "未提供"}', "xs", "#777777"),
        ]
        if fundamental.get("missing_fields"):
            body.append(_text_component("缺失欄位：" + "、".join(fundamental["missing_fields"]), "xs", "#B9770E"))
        for warning in fundamental.get("fetch_warnings", [])[:2]:
            body.append(_text_component("取得警告：" + warning, "xs", "#B9770E"))

    body.append(_section_title("籌碼／量價資料"))
    if market_name == "美股":
        body.append(_text_component(
            chips.get("reason", "美股使用量價代理指標，不代表機構持倉或法人買賣超。"),
            "sm"
        ))
        if chips.get("available"):
            body.append(_text_component(
                f'資料日期：{chips.get("date")}｜漲跌：{chips.get("price_change_pct"):+.2f}%｜成交量／20 日均量：{chips.get("volume_ratio"):.2f} 倍',
                "sm"
            ))
    elif chips.get("available"):
        body.append(_text_component(f'資料日期：{chips.get("date")}（單位：股）', "sm"))
    else:
        body.append(_text_component(chips.get("reason", "目前無可用資料"), "sm"))

    body.append(_section_title("近期新聞"))
    if news:
        for item in news:
            body.append(_text_component(
                f'・{item.get("title", "未提供標題")[:100]}（{item.get("published", "時間未提供")}｜{item.get("source", "來源未提供")}）',
                "xs", "#444444"
            ))
    else:
        body.append(_text_component("目前無可驗證新聞", "xs", "#777777"))

    body += [
        _section_title("AI 綜合解讀"),
        _text_component(ai_text[:1800], "sm"),
        {"type": "separator", "margin": "lg"},
        _text_component("資料來源：" + str(data.get("source", "未提供")), "xs", "#777777"),
        _text_component("分析時間：" + str(data.get("generated_at", "未提供")), "xs", "#777777"),
    ]
    if stale:
        body.append(_text_component("⚠️ 行情資料可能過期，請勿視為即時報價。", "xs", "#B9770E"))
    body.append(_text_component(
        "※ 本分析為規則化研究輔助，不構成投資建議；評分未經歷史回測，不代表未來報酬。",
        "xs", "#888888"
    ))

    bubble = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#263B53",
            "paddingAll": "lg",
            "contents": [
                _text_component(f"📊 川投顧市場訊號分析｜{symbol}", "lg", "#FFFFFF", "bold"),
                _text_component(f"{market_name}｜資料日期：{data.get('as_of', '未提供')}", "xs", "#FFFFFF"),
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "md",
            "spacing": "xs",
            "contents": body,
        },
    }

    plain_lines = [
        f"📊 川投顧市場訊號分析｜{symbol}",
        f"市場：{market_name}｜資料日期：{data.get('as_of', '未提供')}",
        f"總分：{total}｜訊號：{signal}",
        *(
            [f"操作建議（已經持有）：{recommendation['action']}"] +
            ["｜".join(f"{name}：{value} 分" for name, value in recommendation["scores"].items())] +
            [recommendation["reason"]]
            if recommendation and recommendation["position"] == "held" else
            [f"操作建議（尚未持有）：{recommendation['action']}"] +
            ["｜".join(f"{name}：{value} 分" for name, value in recommendation["scores"].items())] +
            [recommendation["reason"]]
            if recommendation else []
        ),
        *trade_plan_plain,
        f"資料覆蓋率：{completeness}（排除不適用項目；適用權重 {applicable_weight}）",
        "分析項目｜分數｜分析結果",
    ]
    for key, label in labels.items():
        value, reasons = score["dimensions"][key]
        score_text = "不適用" if key in score.get("not_applicable_dimensions", []) else (
            "未評分" if value is None else f"{value:.1f}"
        )
        display_label = "ETF品質" if key == "fundamental" and fundamental.get("is_etf") else label
        plain_lines.append(f"{display_label} {weights[key]}｜{score_text}｜{'；'.join(reasons[:2]) if reasons else '目前沒有可用的分析依據'}")
    plain_lines += [
        f'日週線：日 K {daily.get("trend", "未提供")}；週 K {weekly.get("trend", "未提供")}',
        "AI 解讀：" + ai_text,
    ]
    if data["market"] != "TW":
        plain_lines.append("※ 美股籌碼面使用量價代理指標，不代表機構持倉或即時法人買賣超。")
    plain_lines.append("※ 本分析為規則化研究輔助，不構成投資建議；評分未經歷史回測，不代表未來報酬。")
    return {
        "bubble": bubble,
        "alt": f"川投顧市場訊號分析 {symbol}，總分 {total}，訊號 {signal}",
        "text": "\n".join(plain_lines)[:4900],
    }
