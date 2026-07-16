# encoding: utf-8
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path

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
DEFAULT_BASELINE_DIR = ".cache/finpusher-baselines"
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
        "icon": "Au",
        "price_prefix": "¥",
        "price_suffix": "/克",
    },
    {
        "name": "BTC",
        "symbol": "BTC-USD",
        "unit": "USD",
        "source": "yahoo",
        "accent": "#E77817",
        "icon": "₿",
        "price_prefix": "$",
        "price_suffix": "USD",
    },
    {
        "name": "ETH",
        "symbol": "ETH-USD",
        "unit": "USD",
        "source": "yahoo",
        "accent": "#5576C5",
        "icon": "Ξ",
        "price_prefix": "$",
        "price_suffix": "USD",
    },
    {
        "name": "纳斯达克 QQQ",
        "symbol": "QQQ",
        "unit": "USD",
        "source": "yahoo",
        "accent": "#245B8A",
        "icon": "Q",
        "price_prefix": "$",
        "price_suffix": "USD",
    },
    {
        "name": "KOID ETF",
        "symbol": "KOID",
        "unit": "USD",
        "source": "yahoo",
        "accent": "#16857A",
        "icon": "K",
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


def _baseline_path(date_value, baseline_dir=None):
    directory = Path(
        baseline_dir or os.environ.get("FINPUSHER_BASELINE_DIR", DEFAULT_BASELINE_DIR)
    )
    return directory / f"{date_value.isoformat()}.json"


def load_previous_baseline(now, baseline_dir=None):
    previous_date = now.astimezone(BEIJING_TZ).date() - timedelta(days=1)
    path = _baseline_path(previous_date, baseline_dir)

    try:
        with path.open(encoding="utf-8") as baseline_file:
            payload = json.load(baseline_file)
    except FileNotFoundError:
        print(f"昨日行情基准不存在: {path}")
        return {}
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"昨日行情基准读取失败 [{path}]: {exc}")
        return {}

    if not isinstance(payload, dict) or payload.get("date") != previous_date.isoformat():
        print(f"昨日行情基准格式异常: {path}")
        return {}

    prices = payload.get("prices")
    if not isinstance(prices, dict):
        print(f"昨日行情基准缺少价格数据: {path}")
        return {}

    baseline = {}
    for symbol, value in prices.items():
        try:
            price = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if price.is_finite() and price > 0:
            baseline[symbol] = price

    print(f"已加载昨日行情基准: {path}（{len(baseline)} 项）")
    return baseline


def save_daily_snapshot(quotes, now, baseline_dir=None):
    current_date = now.astimezone(BEIJING_TZ).date()
    path = _baseline_path(current_date, baseline_dir)
    prices = {}

    for asset in ASSETS:
        quote = quotes.get(asset["symbol"])
        if not quote or quote.get("price") is None:
            continue
        try:
            price = Decimal(str(quote["price"]))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if price.is_finite() and price > 0:
            prices[asset["symbol"]] = str(price)

    payload = {
        "date": current_date.isoformat(),
        "captured_at": now.astimezone(BEIJING_TZ).isoformat(),
        "prices": prices,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(".tmp")
    with temporary_path.open("w", encoding="utf-8") as snapshot_file:
        json.dump(payload, snapshot_file, ensure_ascii=False, indent=2)
        snapshot_file.write("\n")
    temporary_path.replace(path)
    print(f"已生成当日行情快照: {path}（{len(prices)} 项）")
    return path


def _format_error(message):
    return str(message).replace("|", "/").replace("\n", " ")[:160]


def _status_style(status):
    if status == "交易中":
        return "background:#EAF7EF;color:#18794E;"
    if status in ("盘前", "盘后"):
        return "background:#FFF4DD;color:#9A6500;"
    if status.startswith("闭市"):
        return "background:#EEF1F5;color:#5B6573;"
    return "background:#EAF2FA;color:#245B8A;"


def _format_change(asset, current_price, baseline_price):
    if baseline_price is None:
        return (
            '<div style="color:#8A96A3;font-size:12px;line-height:18px;'
            'text-align:right;white-space:nowrap;">--</div>'
        )

    try:
        current = Decimal(str(current_price))
        baseline = Decimal(str(baseline_price))
    except (InvalidOperation, TypeError, ValueError):
        return (
            '<div style="color:#8A96A3;font-size:12px;line-height:18px;'
            'text-align:right;white-space:nowrap;">--</div>'
        )

    if not current.is_finite() or not baseline.is_finite() or baseline <= 0:
        return (
            '<div style="color:#8A96A3;font-size:12px;line-height:18px;'
            'text-align:right;white-space:nowrap;">--</div>'
        )

    change = current - baseline
    percentage = change / baseline * Decimal("100")
    if change > 0:
        sign = "+"
        color = "#D64545"
    elif change < 0:
        sign = "-"
        color = "#00856A"
    else:
        sign = ""
        color = "#6B7785"

    prefix = escape(asset["price_prefix"])
    change_amount = escape(format_price(abs(change)))
    change_percentage = escape(format_price(abs(percentage)))
    return (
        f'<div style="color:{color};font-size:17px;line-height:25px;font-weight:650;'
        f'text-align:right;white-space:nowrap;"><span>{sign}{prefix}{change_amount}</span>'
        f'<span style="display:inline-block;min-width:70px;margin-left:14px;">'
        f'{sign}{change_percentage}%</span></div>'
    )


def _build_asset_card(asset, quote, baseline_price=None, error=None):
    name = escape(asset["name"])
    symbol = escape(asset["symbol"])
    accent = asset["accent"]
    icon = escape(asset["icon"])

    if not quote or quote.get("price") is None:
        reason = escape(_format_error(error or "未返回有效价格"))
        return f"""
<div style="width:100%;box-sizing:border-box;background:#F4F6FA;border:1px solid #E2E7EE;border-radius:16px;padding:15px 16px;margin:0 0 11px 0;">
  <div style="display:flex;align-items:center;">
    <div style="width:42px;height:42px;line-height:42px;border-radius:50%;background:#D95555;color:#FFFFFF;text-align:center;font-size:15px;font-weight:750;flex:0 0 42px;">{icon}</div>
    <div style="margin-left:12px;min-width:0;flex:1;">
      <div style="font-size:16px;line-height:22px;font-weight:750;color:#172B3F;">{name}</div>
      <div style="font-size:12px;line-height:18px;color:#6B7785;">{symbol}</div>
    </div>
    <span style="font-size:12px;font-weight:650;background:#FDECEC;color:#B43C3C;border-radius:999px;padding:2px 9px;">异常</span>
  </div>
  <div style="font-size:21px;line-height:30px;font-weight:750;color:#B43C3C;margin-top:12px;">获取失败</div>
  <div style="font-size:12px;line-height:19px;color:#6B7785;margin-top:8px;padding-top:8px;border-top:1px dashed #D7DDE5;">{reason}</div>
</div>"""

    status = quote.get("market_status") or "最新可用"
    status_label = escape(status)
    status_style = _status_style(status)
    price = escape(format_price(quote["price"]))
    prefix = escape(asset["price_prefix"])
    suffix = escape(asset["price_suffix"])
    change = _format_change(asset, quote["price"], baseline_price)

    return f"""
<div style="width:100%;box-sizing:border-box;background:#F4F6FA;border:1px solid #E2E7EE;border-radius:16px;padding:15px 16px 12px 16px;margin:0 0 11px 0;">
  <div style="display:flex;align-items:center;">
    <div style="width:42px;height:42px;line-height:42px;border-radius:50%;background:{accent};color:#FFFFFF;text-align:center;font-size:15px;font-weight:750;flex:0 0 42px;">{icon}</div>
    <div style="margin-left:12px;min-width:0;flex:1;">
      <div style="font-size:16px;line-height:22px;font-weight:750;color:#172B3F;">{name}</div>
      <div style="font-size:12px;line-height:18px;color:#6B7785;"><span style="display:inline-block;background:#E7ECF3;color:#39536D;border-radius:4px;padding:0 5px;margin-right:5px;">{symbol}</span>{escape(asset['unit'])}</div>
    </div>
    <span style="font-size:11px;font-weight:650;{status_style}border-radius:999px;padding:2px 8px;white-space:nowrap;">{status_label}</span>
  </div>
  <div style="display:flex;align-items:flex-end;justify-content:space-between;margin-top:13px;gap:10px;">
    <div style="font-size:25px;line-height:34px;font-weight:750;color:#101828;letter-spacing:-0.4px;white-space:nowrap;">{prefix}{price}<span style="font-size:10px;font-weight:500;color:#7B8794;letter-spacing:0;margin-left:4px;">{suffix}</span></div>
    {change}
  </div>
</div>"""


def build_content(quotes, errors, now, baseline_prices=None):
    baseline_prices = baseline_prices or {}
    cards = []
    failed_assets = []

    for asset in ASSETS:
        quote = quotes.get(asset["symbol"])
        if not quote or quote.get("price") is None:
            failed_assets.append(asset)
            cards.append(
                _build_asset_card(asset, quote, error=errors.get(asset["symbol"]))
            )
            continue

        cards.append(
            _build_asset_card(
                asset,
                quote,
                baseline_price=baseline_prices.get(asset["symbol"]),
            )
        )

    alert = ""
    if len(failed_assets) == len(ASSETS):
        alert = """
<div style="background:#FDECEC;color:#9E2F2F;border-radius:10px;padding:10px 12px;margin:0 0 10px 0;font-size:13px;line-height:20px;font-weight:600;">本次所有行情均获取失败，请检查行情源或网络状态。</div>"""

    push_time = now.astimezone(BEIJING_TZ).strftime("%Y年%m月%d日 %H:%M")
    return f"""
<div style="width:100%;max-width:560px;box-sizing:border-box;margin:0 auto;padding:4px 2px 18px 2px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;color:#172B3F;background:#F7F9FB;">
  <div style="width:100%;box-sizing:border-box;background:#102A43;border-radius:14px;padding:16px 17px;margin:0 0 12px 0;box-shadow:0 5px 16px rgba(16,42,67,0.16);">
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
    baseline_prices = load_previous_baseline(now)
    quotes, errors = fetch_market_quotes()
    content = build_content(quotes, errors, now, baseline_prices)

    try:
        send_notification(token, title, content, topic=topic)
        save_daily_snapshot(quotes, now)
    except (requests.RequestException, RuntimeError) as exc:
        print(f"推送失败: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"行情快照保存失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
