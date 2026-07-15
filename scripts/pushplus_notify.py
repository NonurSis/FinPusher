# encoding: utf-8
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape

import requests

PUSHPLUS_API = "https://www.pushplus.plus/send"
YAHOO_CHART_APIS = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
    "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}",
)
SWISSQUOTE_GOLD_API = (
    "https://forex-data-feed.swissquote.com/public-quotes/"
    "bboquotes/instrument/XAU/USD"
)
BEIJING_TZ = timezone(timedelta(hours=8))
REQUEST_TIMEOUT_SECONDS = 15
QUOTE_FRESHNESS_SECONDS = 30 * 60
TROY_OUNCE_GRAMS = Decimal("31.1034768")
USD_CNY_ASSET = {"symbol": "CNY=X", "unit": "CNY"}
MARKET_STATUS_LABELS = {
    "pre": "盘前",
    "regular": "交易中",
    "post": "盘后",
    "closed": "闭市（最近收盘）",
    "unknown": "最新可用",
}
REQUEST_HEADERS = {
    "User-Agent": "FinPusher/1.0 (GitHub Actions; market price notification)",
    "Accept": "application/json",
}

ASSETS = (
    {
        "name": "黄金",
        "symbol": "XAU/CNY",
        "unit": "人民币/克",
        "source": "swissquote",
        "accent": "#D99A20",
        "price_prefix": "¥",
        "price_suffix": "/克",
    },
    {
        "name": "BTC",
        "symbol": "BTC-USD",
        "unit": "USD",
        "source": "yahoo",
        "accent": "#E77817",
        "price_prefix": "$",
        "price_suffix": "USD",
    },
    {
        "name": "ETH",
        "symbol": "ETH-USD",
        "unit": "USD",
        "source": "yahoo",
        "accent": "#5576C5",
        "price_prefix": "$",
        "price_suffix": "USD",
    },
    {
        "name": "纳斯达克 QQQ",
        "symbol": "QQQ",
        "unit": "USD",
        "source": "yahoo",
        "accent": "#245B8A",
        "price_prefix": "$",
        "price_suffix": "USD",
    },
    {
        "name": "KOID ETF",
        "symbol": "KOID",
        "unit": "USD",
        "source": "yahoo",
        "accent": "#16857A",
        "price_prefix": "$",
        "price_suffix": "USD",
    },
)


def send_notification(token, title, content, template="html", topic=None):
    payload = {
        "token": token,
        "title": title,
        "content": content,
        "template": template,
    }
    if topic:
        payload["topic"] = topic

    response = requests.post(
        PUSHPLUS_API,
        json=payload,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()

    try:
        result = response.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("PushPlus 返回了无法解析的响应") from exc

    if not isinstance(result, dict):
        raise RuntimeError("PushPlus 返回格式异常")

    if str(result.get("code")) != "200":
        raise RuntimeError(f"PushPlus 推送失败: {result.get('msg', '未知错误')}")

    print(f"推送成功: {title}")
    return result


def _latest_close(chart_result):
    indicators = chart_result.get("indicators", {}).get("quote", [])
    closes = indicators[0].get("close", []) if indicators else []
    timestamps = chart_result.get("timestamp") or []
    for index in range(len(closes) - 1, -1, -1):
        if closes[index] is not None:
            timestamp = timestamps[index] if index < len(timestamps) else None
            return closes[index], timestamp
    return None, None


def _market_session(current_period, now_timestamp=None):
    if not current_period:
        return "unknown"

    now_timestamp = time.time() if now_timestamp is None else now_timestamp
    for session in ("pre", "regular", "post"):
        period = current_period.get(session) or {}
        start = period.get("start")
        end = period.get("end")
        if start is not None and end is not None and start <= now_timestamp < end:
            return session
    return "closed"


def _fetch_yahoo_chart(symbol):
    one_minute = {"interval": "1m", "range": "1d", "includePrePost": "true"}
    five_minutes = {"interval": "5m", "range": "5d", "includePrePost": "true"}
    attempts = (
        (YAHOO_CHART_APIS[0], one_minute),
        (YAHOO_CHART_APIS[1], one_minute),
        (YAHOO_CHART_APIS[0], five_minutes),
    )
    last_error = "未返回有效行情"

    for api, params in attempts:
        try:
            response = requests.get(
                api.format(symbol=symbol),
                params=params,
                headers=REQUEST_HEADERS,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            payload = response.json()
        except requests.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            last_error = f"HTTP {status_code}" if status_code else "HTTP 请求异常"
            continue
        except requests.RequestException as exc:
            last_error = exc.__class__.__name__
            continue
        except ValueError:
            last_error = "响应格式异常"
            continue

        chart = payload.get("chart", {}) if isinstance(payload, dict) else {}
        if chart.get("error"):
            last_error = chart["error"].get("description", "行情接口返回错误")
            continue
        if chart.get("result"):
            return chart
        last_error = "未返回有效行情"

    raise RuntimeError(f"Yahoo Finance 请求失败（{last_error}）")


def fetch_yahoo_quote(asset, now_timestamp=None):
    chart = _fetch_yahoo_chart(asset["symbol"])

    results = chart.get("result") or []
    if not results:
        raise RuntimeError("Yahoo Finance 未返回行情")

    chart_result = results[0]
    meta = chart_result.get("meta", {})
    session = _market_session(meta.get("currentTradingPeriod"), now_timestamp)
    latest_price, latest_timestamp = _latest_close(chart_result)

    if session in ("pre", "post") and latest_price is not None:
        price = latest_price
        quote_timestamp = latest_timestamp
    else:
        price = meta.get("regularMarketPrice")
        quote_timestamp = meta.get("regularMarketTime")

    if price is None:
        price = latest_price
        quote_timestamp = latest_timestamp
    if price is None:
        raise RuntimeError("Yahoo Finance 未返回最新价格")

    return {
        "price": price,
        "currency": meta.get("currency") or asset["unit"],
        "timestamp": quote_timestamp,
        "market_status": MARKET_STATUS_LABELS[session],
        "source": "Yahoo Finance",
    }


def fetch_gold_quote(asset):
    response = requests.get(
        SWISSQUOTE_GOLD_API,
        headers=REQUEST_HEADERS,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    results = response.json()
    if not results:
        raise RuntimeError("Swissquote 未返回黄金行情")

    prices = results[0].get("spreadProfilePrices") or []
    profile = next((item for item in prices if item.get("spreadProfile") == "prime"), None)
    profile = profile or (prices[0] if prices else None)
    if not profile or profile.get("bid") is None or profile.get("ask") is None:
        raise RuntimeError("Swissquote 黄金报价不完整")

    gold_usd_per_ounce = (
        Decimal(str(profile["bid"])) + Decimal(str(profile["ask"]))
    ) / 2
    usd_cny_quote = fetch_yahoo_quote(USD_CNY_ASSET)
    usd_cny_rate = Decimal(str(usd_cny_quote["price"]))
    gold_timestamp = results[0].get("ts", 0) / 1000 or None
    component_timestamps = [
        timestamp
        for timestamp in (gold_timestamp, usd_cny_quote.get("timestamp"))
        if timestamp is not None
    ]
    quote_timestamp = min(component_timestamps) if component_timestamps else None
    if quote_timestamp is None:
        market_status = "最新可用"
    elif max(0, time.time() - quote_timestamp) <= QUOTE_FRESHNESS_SECONDS:
        market_status = "交易中"
    else:
        market_status = "闭市（最近报价）"

    return {
        "price": gold_usd_per_ounce * usd_cny_rate / TROY_OUNCE_GRAMS,
        "currency": asset["unit"],
        "timestamp": quote_timestamp,
        "market_status": market_status,
        "source": "Swissquote + Yahoo Finance USD/CNY",
    }


def fetch_asset_quote(asset):
    if asset["source"] == "swissquote":
        return fetch_gold_quote(asset)
    return fetch_yahoo_quote(asset)


def fetch_market_quotes(assets=ASSETS):
    quotes = {}
    errors = {}

    with ThreadPoolExecutor(max_workers=len(assets)) as executor:
        futures = {executor.submit(fetch_asset_quote, asset): asset for asset in assets}
        for future in as_completed(futures):
            asset = futures[future]
            try:
                quotes[asset["symbol"]] = future.result()
            except Exception as exc:  # Each external quote must fail independently.
                message = str(exc).strip() or exc.__class__.__name__
                errors[asset["symbol"]] = message
                print(f"行情获取失败 [{asset['name']} / {asset['symbol']}]: {message}")

    return quotes, errors


def format_price(value):
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return str(value)
    return f"{decimal_value:,.2f}"


def _format_error(message):
    return str(message).replace("|", "/").replace("\n", " ")[:160]


def _format_quote_status(quote):
    status = quote.get("market_status") or "最新可用"
    timestamp = quote.get("timestamp")
    if timestamp is None:
        return status

    try:
        quote_time = datetime.fromtimestamp(timestamp, BEIJING_TZ)
    except (OSError, OverflowError, TypeError, ValueError):
        return status
    return f"{status}；行情 {quote_time.strftime('%m-%d %H:%M')}"


def _status_style(status):
    if status == "交易中":
        return "background:#EAF7EF;color:#18794E;"
    if status in ("盘前", "盘后"):
        return "background:#FFF4DD;color:#9A6500;"
    if status.startswith("闭市"):
        return "background:#EEF1F5;color:#5B6573;"
    return "background:#EAF2FA;color:#245B8A;"


def _build_asset_card(asset, quote, error=None):
    name = escape(asset["name"])
    symbol = escape(asset["symbol"])
    accent = asset["accent"]

    if not quote or quote.get("price") is None:
        reason = escape(_format_error(error or "未返回有效价格"))
        return f"""
<div style="background:#FFFFFF;border:1px solid #E8ECF1;border-left:4px solid #D95555;border-radius:12px;padding:14px 15px;margin:0 0 10px 0;box-shadow:0 2px 8px rgba(15,39,68,0.05);">
  <div style="line-height:24px;overflow:hidden;">
    <span style="font-size:16px;font-weight:700;color:#172B3F;">{name}</span>
    <span style="float:right;font-size:12px;font-weight:600;background:#FDECEC;color:#B43C3C;border-radius:999px;padding:1px 9px;">异常</span>
  </div>
  <div style="font-size:22px;line-height:32px;font-weight:700;color:#B43C3C;margin-top:7px;">获取失败</div>
  <div style="font-size:12px;line-height:19px;color:#6B7785;margin-top:3px;">{symbol} · {reason}</div>
</div>"""

    status = quote.get("market_status") or "最新可用"
    status_label = escape(status)
    status_style = _status_style(status)
    quote_status = escape(_format_quote_status(quote))
    price = escape(format_price(quote["price"]))
    prefix = escape(asset["price_prefix"])
    suffix = escape(asset["price_suffix"])

    return f"""
<div style="background:#FFFFFF;border:1px solid #E8ECF1;border-left:4px solid {accent};border-radius:12px;padding:14px 15px;margin:0 0 10px 0;box-shadow:0 2px 8px rgba(15,39,68,0.05);">
  <div style="line-height:24px;overflow:hidden;">
    <span style="font-size:16px;font-weight:700;color:#172B3F;">{name}</span>
    <span style="float:right;font-size:12px;font-weight:600;{status_style}border-radius:999px;padding:1px 9px;">{status_label}</span>
  </div>
  <div style="font-size:27px;line-height:38px;font-weight:750;color:#102A43;letter-spacing:-0.4px;margin-top:5px;">{prefix}{price}<span style="font-size:12px;font-weight:500;color:#7B8794;letter-spacing:0;margin-left:6px;">{suffix}</span></div>
  <div style="font-size:12px;line-height:19px;color:#6B7785;margin-top:2px;">{symbol} · {quote_status}</div>
</div>"""


def build_content(quotes, errors, now):
    cards = []
    failed_assets = []

    for asset in ASSETS:
        quote = quotes.get(asset["symbol"])
        if not quote or quote.get("price") is None:
            failed_assets.append(asset)
            cards.append(_build_asset_card(asset, quote, errors.get(asset["symbol"])))
            continue

        cards.append(_build_asset_card(asset, quote))

    alert = ""
    if len(failed_assets) == len(ASSETS):
        alert = """
<div style="background:#FDECEC;color:#9E2F2F;border-radius:10px;padding:10px 12px;margin:0 0 10px 0;font-size:13px;line-height:20px;font-weight:600;">本次所有行情均获取失败，请检查行情源或网络状态。</div>"""

    push_time = now.astimezone(BEIJING_TZ).strftime("%Y年%m月%d日 %H:%M")
    return f"""
<div style="max-width:560px;margin:0 auto;padding:4px 2px 18px 2px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;color:#172B3F;background:#F7F9FB;">
  <div style="background:#102A43;border-radius:14px;padding:16px 17px;margin:0 0 12px 0;box-shadow:0 5px 16px rgba(16,42,67,0.16);">
    <div style="font-size:11px;line-height:16px;font-weight:700;letter-spacing:1.6px;color:#F2C15F;">3小时行情通知</div>
    <div style="font-size:23px;line-height:32px;font-weight:750;color:#FFFFFF;margin-top:2px;">市场速览</div>
    <div style="font-size:12px;line-height:18px;color:#CBD7E3;margin-top:4px;">{push_time} · 北京时间</div>
  </div>
  {alert}
  {''.join(cards)}
  <div style="font-size:11px;line-height:18px;color:#8A96A3;padding:5px 8px 0 8px;">黄金：Swissquote XAU/USD + Yahoo Finance USD/CNY<br>其他资产：Yahoo Finance 最新可用行情</div>
</div>"""


def main():
    token = os.environ.get("PUSHPLUS_TOKEN")
    if not token:
        print("错误: 未设置 PUSHPLUS_TOKEN", file=sys.stderr)
        return 1

    topic = os.environ.get("PUSHPLUS_TOPIC")
    now = datetime.now(BEIJING_TZ)
    title = f"3小时行情通知 - {now.strftime('%m月%d日 %H:%M')}"
    quotes, errors = fetch_market_quotes()
    content = build_content(quotes, errors, now)

    try:
        send_notification(token, title, content, topic=topic)
    except (requests.RequestException, RuntimeError) as exc:
        print(f"推送失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
