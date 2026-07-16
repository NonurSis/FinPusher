import json
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import pushplus_notify as notifier


def successful_quotes():
    return {
        "XAU/CNY": {"price": Decimal("933.21"), "market_status": "交易中"},
        "BTC-USD": {"price": 120345.67, "market_status": "交易中"},
        "ETH-USD": {"price": 4567.89, "market_status": "交易中"},
        "QQQ": {
            "price": 612.34,
            "market_status": "闭市（最近收盘）",
            "timestamp": 1784059200,
        },
        "KOID": {"price": 25.67, "market_status": "闭市（最近收盘）"},
    }


class ContentTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 7, 15, 14, 30, tzinfo=notifier.BEIJING_TZ)

    def test_content_contains_every_asset_time_and_price(self):
        content = notifier.build_content(successful_quotes(), {}, self.now)

        self.assertIn("3小时行情通知", content)
        self.assertIn("2026年07月15日 14:30", content)
        for asset in notifier.ASSETS:
            self.assertIn(asset["name"], content)
            self.assertIn(asset["symbol"], content)
        self.assertIn("933.21", content)
        self.assertIn("/克", content)
        self.assertIn("闭市（最近收盘）", content)
        self.assertIn("市场速览", content)
        self.assertNotIn("<table", content)

    def test_single_failure_is_marked_without_hiding_other_assets(self):
        quotes = successful_quotes()
        quotes.pop("KOID")

        content = notifier.build_content(quotes, {"KOID": "temporary error"}, self.now)

        self.assertIn("KOID ETF", content)
        self.assertIn("获取失败", content)
        self.assertIn("120,345.67", content)
        self.assertIn("temporary error", content)
        self.assertNotIn("本次所有行情均获取失败", content)

    def test_all_failures_are_explicit(self):
        errors = {asset["symbol"]: "network unavailable" for asset in notifier.ASSETS}

        content = notifier.build_content({}, errors, self.now)

        self.assertEqual(content.count(">获取失败<"), len(notifier.ASSETS))
        self.assertIn("本次所有行情均获取失败", content)

    def test_failure_reason_is_escaped_for_html(self):
        quotes = successful_quotes()
        quotes.pop("KOID")

        content = notifier.build_content(
            quotes, {"KOID": "<script>alert('x')</script>"}, self.now
        )

        self.assertNotIn("<script>", content)
        self.assertIn("&lt;script&gt;", content)

    def test_content_displays_positive_and_negative_changes(self):
        baseline = {
            "XAU/CNY": Decimal("900.00"),
            "BTC-USD": Decimal("125000.00"),
        }

        content = notifier.build_content(successful_quotes(), {}, self.now, baseline)

        self.assertIn("+¥33.21", content)
        self.assertIn("+3.69%", content)
        self.assertIn("-$4,654.33", content)
        self.assertIn("-3.72%", content)
        self.assertIn("color:#D64545", content)
        self.assertIn("color:#00856A", content)
        self.assertNotIn("昨日 23:00", content)

    def test_content_marks_assets_without_yesterday_baseline(self):
        content = notifier.build_content(successful_quotes(), {}, self.now, {})

        self.assertEqual(content.count(">--</div>"), len(notifier.ASSETS))

    def test_zero_baseline_is_treated_as_unavailable(self):
        content = notifier.build_content(
            successful_quotes(), {}, self.now, {"BTC-USD": Decimal("0")}
        )

        self.assertIn(">--</div>", content)


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 7, 16, 14, 30, tzinfo=notifier.BEIJING_TZ)

    def test_snapshot_is_saved_for_current_beijing_date(self):
        with tempfile.TemporaryDirectory() as directory:
            path = notifier.save_daily_snapshot(successful_quotes(), self.now, directory)
            payload = json.loads(Path(path).read_text(encoding="utf-8"))

        self.assertEqual(path.name, "2026-07-16.json")
        self.assertEqual(payload["date"], "2026-07-16")
        self.assertEqual(payload["prices"]["XAU/CNY"], "933.21")
        self.assertEqual(len(payload["prices"]), len(notifier.ASSETS))

    def test_previous_day_snapshot_is_loaded_as_decimals(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "2026-07-15.json"
            path.write_text(
                json.dumps(
                    {
                        "date": "2026-07-15",
                        "captured_at": "2026-07-15T23:00:00+08:00",
                        "prices": {"BTC-USD": "120000.25", "KOID": "invalid"},
                    }
                ),
                encoding="utf-8",
            )

            baseline = notifier.load_previous_baseline(self.now, directory)

        self.assertEqual(baseline, {"BTC-USD": Decimal("120000.25")})

    def test_missing_previous_day_snapshot_returns_empty_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline = notifier.load_previous_baseline(self.now, directory)

        self.assertEqual(baseline, {})


class QuoteTests(unittest.TestCase):
    @patch.object(notifier, "fetch_asset_quote")
    def test_fetch_market_quotes_isolates_one_asset_failure(self, fetch_quote):
        def side_effect(asset):
            if asset["symbol"] == "ETH-USD":
                raise RuntimeError("provider error")
            return {"price": 1}

        fetch_quote.side_effect = side_effect
        quotes, errors = notifier.fetch_market_quotes()

        self.assertEqual(len(quotes), 4)
        self.assertEqual(errors, {"ETH-USD": "provider error"})

    @patch.object(notifier, "fetch_yahoo_quote", return_value={"price": Decimal("7.2")})
    @patch.object(notifier.requests, "get")
    def test_gold_converts_usd_per_ounce_to_cny_per_gram(self, get, fetch_yahoo):
        response = Mock()
        response.json.return_value = [
            {
                "spreadProfilePrices": [
                    {"spreadProfile": "prime", "bid": 4031.2, "ask": 4031.8}
                ],
                "ts": 1784087683592,
            }
        ]
        get.return_value = response

        quote = notifier.fetch_gold_quote(notifier.ASSETS[0])

        expected = Decimal("4031.5") * Decimal("7.2") / notifier.TROY_OUNCE_GRAMS
        self.assertEqual(quote["price"], expected)
        self.assertEqual(quote["currency"], "人民币/克")
        fetch_yahoo.assert_called_once_with(notifier.USD_CNY_ASSET)
        response.raise_for_status.assert_called_once_with()

    @patch.object(notifier.requests, "get")
    def test_yahoo_falls_back_to_latest_non_null_close(self, get):
        response = Mock()
        response.json.return_value = {
            "chart": {
                "result": [
                    {
                        "meta": {"currency": "USD"},
                        "timestamp": [1, 2, 3],
                        "indicators": {"quote": [{"close": [10.0, 11.5, None]}]},
                    }
                ],
                "error": None,
            }
        }
        get.return_value = response

        quote = notifier.fetch_yahoo_quote(notifier.ASSETS[1])

        self.assertEqual(quote["price"], 11.5)
        self.assertEqual(quote["timestamp"], 2)

    @patch.object(notifier.requests, "get")
    def test_yahoo_marks_closed_market_and_uses_regular_close(self, get):
        response = Mock()
        response.json.return_value = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "currency": "USD",
                            "regularMarketPrice": 100.0,
                            "regularMarketTime": 150,
                            "currentTradingPeriod": {
                                "pre": {"start": 200, "end": 250},
                                "regular": {"start": 250, "end": 300},
                                "post": {"start": 300, "end": 350},
                            },
                        },
                        "timestamp": [340],
                        "indicators": {"quote": [{"close": [101.0]}]},
                    }
                ],
                "error": None,
            }
        }
        get.return_value = response

        quote = notifier.fetch_yahoo_quote(notifier.ASSETS[3], now_timestamp=400)

        self.assertEqual(quote["price"], 100.0)
        self.assertEqual(quote["timestamp"], 150)
        self.assertEqual(quote["market_status"], "闭市（最近收盘）")

    @patch.object(notifier.requests, "get")
    def test_yahoo_uses_extended_hours_price_during_post_market(self, get):
        response = Mock()
        response.json.return_value = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "currency": "USD",
                            "regularMarketPrice": 100.0,
                            "regularMarketTime": 300,
                            "currentTradingPeriod": {
                                "regular": {"start": 200, "end": 300},
                                "post": {"start": 300, "end": 400},
                            },
                        },
                        "timestamp": [350],
                        "indicators": {"quote": [{"close": [101.5]}]},
                    }
                ],
                "error": None,
            }
        }
        get.return_value = response

        quote = notifier.fetch_yahoo_quote(notifier.ASSETS[3], now_timestamp=350)

        self.assertEqual(quote["price"], 101.5)
        self.assertEqual(quote["timestamp"], 350)
        self.assertEqual(quote["market_status"], "盘后")

    @patch.object(notifier.requests, "get")
    def test_yahoo_retries_alternate_endpoint_after_http_error(self, get):
        failed_response = Mock(status_code=400)
        failed_response.raise_for_status.side_effect = notifier.requests.HTTPError(
            "bad request", response=failed_response
        )
        successful_response = Mock()
        successful_response.json.return_value = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "currency": "USD",
                            "regularMarketPrice": 39.2,
                            "regularMarketTime": 350,
                        },
                        "timestamp": [350],
                        "indicators": {"quote": [{"close": [39.2]}]},
                    }
                ],
                "error": None,
            }
        }
        get.side_effect = [failed_response, successful_response]

        quote = notifier.fetch_yahoo_quote(notifier.ASSETS[4])

        self.assertEqual(quote["price"], 39.2)
        self.assertEqual(get.call_count, 2)
        self.assertIn("query1.finance.yahoo.com", get.call_args_list[0].args[0])
        self.assertIn("query2.finance.yahoo.com", get.call_args_list[1].args[0])


class NotificationTests(unittest.TestCase):
    @patch.object(notifier.requests, "post")
    def test_send_notification_posts_html_payload(self, post):
        response = Mock()
        response.json.return_value = {"code": 200, "msg": "success"}
        post.return_value = response

        result = notifier.send_notification("token", "title", "content")

        self.assertEqual(result["code"], 200)
        post.assert_called_once_with(
            notifier.PUSHPLUS_API,
            json={
                "token": "token",
                "title": "title",
                "content": "content",
                "template": "html",
            },
            timeout=notifier.REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status.assert_called_once_with()

    @patch.object(notifier.requests, "post")
    def test_send_notification_includes_topic_for_group(self, post):
        response = Mock()
        response.json.return_value = {"code": 200, "msg": "success"}
        post.return_value = response

        notifier.send_notification("token", "title", "content", topic="market-group")

        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["topic"], "market-group")

    @patch.object(notifier.requests, "post")
    def test_send_notification_raises_when_pushplus_rejects(self, post):
        response = Mock()
        response.json.return_value = {"code": 500, "msg": "invalid token"}
        post.return_value = response

        with self.assertRaisesRegex(RuntimeError, "invalid token"):
            notifier.send_notification("token", "title", "content")


class MainTests(unittest.TestCase):
    @patch.object(notifier, "save_daily_snapshot")
    @patch.object(notifier, "load_previous_baseline", return_value={})
    @patch.object(notifier, "send_notification")
    @patch.object(notifier, "fetch_market_quotes")
    def test_main_still_sends_when_all_quotes_fail(
        self, fetch_quotes, send, _load_baseline, save_snapshot
    ):
        errors = {asset["symbol"]: "offline" for asset in notifier.ASSETS}
        fetch_quotes.return_value = ({}, errors)
        send.return_value = {"code": 200}

        with patch.dict(notifier.os.environ, {"PUSHPLUS_TOKEN": "test-token"}):
            result = notifier.main()

        self.assertEqual(result, 0)
        send.assert_called_once()
        self.assertIn("本次所有行情均获取失败", send.call_args.args[2])
        save_snapshot.assert_called_once()

    @patch.object(notifier, "save_daily_snapshot")
    @patch.object(notifier, "load_previous_baseline", return_value={})
    @patch.object(notifier, "send_notification")
    @patch.object(notifier, "fetch_market_quotes", return_value=(successful_quotes(), {}))
    def test_main_passes_group_topic_from_environment(
        self, _fetch_quotes, send, _load_baseline, _save_snapshot
    ):
        with patch.dict(
            notifier.os.environ,
            {"PUSHPLUS_TOKEN": "test-token", "PUSHPLUS_TOPIC": "market-group"},
            clear=True,
        ):
            result = notifier.main()

        self.assertEqual(result, 0)
        self.assertEqual(send.call_args.kwargs["topic"], "market-group")

    @patch.object(notifier, "save_daily_snapshot")
    @patch.object(notifier, "load_previous_baseline", return_value={})
    @patch.object(notifier, "send_notification", side_effect=RuntimeError("rejected"))
    @patch.object(notifier, "fetch_market_quotes", return_value=(successful_quotes(), {}))
    def test_main_returns_failure_when_pushplus_rejects(
        self, _fetch_quotes, _send, _load_baseline, save_snapshot
    ):
        with patch.dict(notifier.os.environ, {"PUSHPLUS_TOKEN": "test-token"}):
            result = notifier.main()

        self.assertEqual(result, 1)
        save_snapshot.assert_not_called()

    def test_main_requires_pushplus_token(self):
        with patch.dict(notifier.os.environ, {}, clear=True):
            self.assertEqual(notifier.main(), 1)


class WorkflowTests(unittest.TestCase):
    def test_workflow_runs_every_three_hours_and_persists_daily_baseline(self):
        workflow_path = notifier.os.path.join(
            notifier.os.path.dirname(notifier.os.path.dirname(__file__)),
            ".github",
            "workflows",
            "notify.yml",
        )
        with open(workflow_path, encoding="utf-8") as workflow_file:
            workflow = workflow_file.read()

        self.assertIn("cron: '0 0,3,6,9,12,18,21 * * *'", workflow)
        self.assertIn("cron: '0 15 * * *'", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("python -m pip install -r requirements.txt", workflow)
        self.assertIn("python -m unittest discover -s tests -v", workflow)
        self.assertIn("PUSHPLUS_TOPIC: ${{ secrets.PUSHPLUS_TOPIC }}", workflow)
        self.assertIn("uses: actions/cache/restore@v4", workflow)
        self.assertIn("uses: actions/cache/save@v4", workflow)
        self.assertIn("outputs.yesterday }}.json", workflow)
        self.assertIn("outputs.today }}.json", workflow)
        self.assertIn("github.event.schedule == '0 15 * * *'", workflow)


if __name__ == "__main__":
    unittest.main()
