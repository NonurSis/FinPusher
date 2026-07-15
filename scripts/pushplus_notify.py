# encoding: utf-8
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import requests

PUSHPLUS_API = "https://www.pushplus.plus/send"
YAHOO_CHART_API = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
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
    },
    {
        "name": "BTC",
        "symbol": "BTC-USD",
        "unit": "USD",
        "source": "yahoo",
    },
    {
        "name": "ETH",
        "symbol": "ETH-USD",
        "unit": "USD",
        "source": "yahoo",
    },
    {
        "name": "纳斯达克 QQQ",
        "symbol": "QQQ",
        "unit": "USD",
        "source": "yahoo",
    },
    {
        "name": "KOID ETF",
        "symbol": "KOID",
        "unit": "USD",
        "source": "yahoo",
    },
)


def send_notification(token, title, content, template="markdown"):
    response = requests.post(
        PUSHPLUS_API,
        json={
            "token": token,
            "title": title,
            "content": content,
            "template": template,
        },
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


def fetch_yahoo_quote(asset, now_timestamp=None):
    response = requests.get(
        YAHOO_CHART_API.format(symbol=asset["symbol"]),
        params={"interval": "1m", "range": "1d", "includePrePost": "true"},
        headers=REQUEST_HEADERS,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    chart = response.json().get("chart", {})

    if chart.get("error"):
        raise RuntimeError(chart["error"].get("description", "Yahoo Finance 行情错误"))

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


def build_content(quotes, errors, now):
    rows = []
    failed_assets = []

    for asset in ASSETS:
        quote = quotes.get(asset["symbol"])
        if not quote or quote.get("price") is None:
            failed_assets.append(asset)
            rows.append(
                f"| {asset['name']} | {asset['symbol']} | **获取失败** | "
                f"{asset['unit']} | -- |"
            )
            continue

        rows.append(
            f"| {asset['name']} | {asset['symbol']} | {format_price(quote['price'])} | "
            f"{asset['unit']} | {_format_quote_status(quote)} |"
        )

    status = ""
    if len(failed_assets) == len(ASSETS):
        status = "\n\n**本次所有行情均获取失败，请检查行情源或网络状态。**"

    failure_details = []
    for asset in failed_assets:
        reason = _format_error(errors.get(asset["symbol"], "未返回有效价格"))
        failure_details.append(f"- {asset['name']}（{asset['symbol']}）：{reason}")
    if failure_details:
        status += "\n\n### 获取失败详情\n\n" + "\n".join(failure_details)

    return f"""## 3小时行情通知

**推送时间**：{now.astimezone(BEIJING_TZ).strftime('%Y-%m-%d %H:%M:%S')}（北京时间）

| 资产 | 代码 | 最新价格 | 计价货币/单位 | 状态/行情时间 |
| --- | --- | ---: | --- | --- |
{chr(10).join(rows)}

> 数据源：黄金由 Swissquote XAU/USD 中间价及 Yahoo Finance USD/CNY 汇率换算；其余为 Yahoo Finance 最新可用行情。{status}
"""


def main():
    token = os.environ.get("PUSHPLUS_TOKEN")
    if not token:
        print("错误: 未设置 PUSHPLUS_TOKEN", file=sys.stderr)
        return 1

    now = datetime.now(BEIJING_TZ)
    title = f"3小时行情通知 - {now.strftime('%m月%d日 %H:%M')}"
    quotes, errors = fetch_market_quotes()
    content = build_content(quotes, errors, now)

    try:
        send_notification(token, title, content)
    except (requests.RequestException, RuntimeError) as exc:
        print(f"推送失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
