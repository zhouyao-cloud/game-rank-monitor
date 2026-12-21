import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

import rank_monitor as monitor


def chart_html(market="Taiwan", kind="Grossing", count=3, include_heading=True):
    heading = (
        f"<h1>Google Play Ranking: The Top {kind} Games in {market}</h1>"
        if include_heading else ""
    )
    rows = "".join(
        f'<tr><td>{rank}</td><td>=</td><td><a href="/app/game/com.test.game{rank}">'
        f'<img/></a></td><td><a href="/app/game/com.test.game{rank}">'
        f'{"Funny Videos" if rank == 2 else f"Game {rank}"}</a></td></tr>'
        for rank in range(1, count + 1)
    )
    return (
        f'{heading}<a href="/app/other/com.test.outside">Outside table</a>'
        '<table><thead><tr><th>Rank</th><th>App</th></tr></thead>'
        f'<tbody>{rows}</tbody></table><h1>Download charts</h1>'
    )


def chart_response(html):
    response = Mock()
    response.text = html
    return response


def rank_row(platform, chart, rank, name, app_id, date=None, verified=False):
    row = {
        "date": date or monitor.TODAY, "platform": platform, "region": "tw",
        "region_name": "台湾", "chart_type": chart, "rank": rank,
        "app_name": name, "app_id": app_id, "developer": "", "url": "",
    }
    if verified:
        row["android_chart_verification"] = monitor.ANDROID_CHART_VERIFICATION
    return row


class AndroidChartValidationTests(unittest.TestCase):
    def test_rejects_us_chart_even_with_tw_request_and_100_rows(self):
        with patch.object(monitor.requests, "get", return_value=chart_response(
            chart_html("the United States", count=100)
        )) as get:
            self.assertEqual(monitor.fetch_android_chart("tw", "grossing"), [])
        self.assertTrue(get.call_args.args[0].endswith("/tw"))

    def test_rejects_unknown_market_wrong_chart_or_unranked_markup(self):
        for html in (
            chart_html(include_heading=False),
            chart_html(kind="Free"),
            chart_html().replace("Games in", "Apps in"),
            chart_html().replace("<td>1</td>", "<td>not a rank</td>"),
            chart_html() + "<h1>Google Play Ranking: The Top Grossing Games in the United States</h1>",
        ):
            with self.subTest(html=html[:75]), patch.object(
                monitor.requests, "get", return_value=chart_response(html)
            ):
                self.assertEqual(monitor.fetch_android_chart("tw", "grossing"), [])

    def test_taiwan_chart_preserves_rank_and_ignores_external_app_links(self):
        with patch.object(monitor.requests, "get", return_value=chart_response(chart_html())):
            rows = monitor.fetch_android_chart("tw", "grossing")
        self.assertEqual([(r["rank"], r["app_id"]) for r in rows], [
            (1, "com.test.game1"), (3, "com.test.game3"),
        ])
        self.assertTrue(all(
            r["android_chart_verification"] == monitor.ANDROID_CHART_VERIFICATION
            and r["region"] == "tw" for r in rows
        ))

    def test_taiwan_free_chart_validates_independently(self):
        with patch.object(monitor.requests, "get", return_value=chart_response(
            chart_html(kind="Free")
        )):
            rows = monitor.fetch_android_chart("tw", "free")
        self.assertEqual([r["chart_type"] for r in rows], ["free", "free"])

    def test_first_verified_snapshot_shows_baseline_not_old_rank_or_new_entry_alert(self):
        legacy = rank_row("android", "grossing", 40, "Game 1", "com.test.game1", "2026-01-01")
        ios = rank_row("ios", "top-grossing", 7, "iOS test", "1234", "2026-01-01")
        valid = rank_row("android", "grossing", 1, "Game 1", "com.test.game1", verified=True)
        history = pd.DataFrame([legacy, ios, valid])
        with patch.object(monitor, "load_history", return_value=history), patch.object(
            monitor, "load_pre_registration_history", return_value=pd.DataFrame()
        ), patch.object(monitor, "generate_trend_charts", return_value=[]) as trends:
            report = monitor.build_report([valid], [])
        self.assertIn("1. Game 1 建立基准", report)
        self.assertIn("地区或榜单类型未核验", report)
        self.assertNotIn("↑39", report)
        self.assertNotIn("新进榜TOP", report)
        android_history = trends.call_args.args[0].query("platform == 'android'")
        self.assertEqual(android_history["rank"].tolist(), [1])

    def test_same_day_verified_write_preserves_legacy_row(self):
        legacy = rank_row("android", "grossing", 40, "Legacy", "com.test.game1")
        valid = rank_row("android", "grossing", 1, "Verified", "com.test.game1", verified=True)
        with tempfile.TemporaryDirectory() as folder, patch.object(
            monitor, "HISTORY_FILE", str(Path(folder) / "ranks.csv")
        ):
            pd.DataFrame([legacy]).to_csv(monitor.HISTORY_FILE, index=False)
            monitor.save_rows([valid])
            raw = monitor.load_history()
        self.assertCountEqual(raw["app_name"], ["Legacy", "Verified"])
        self.assertEqual(monitor.usable_rank_data(raw)["app_name"].tolist(), ["Verified"])

    def test_main_keeps_ios_and_preregistration_when_android_unavailable(self):
        legacy = rank_row("android", "grossing", 11, "Wrong Market", "com.test.wrong", "2026-01-01")
        stale = rank_row("android", "grossing", 6, "Stale Android", "com.test.stale",
                         "2026-01-02", verified=True)
        ios = rank_row("ios", "top-grossing", 12, "iOS test", "1234")
        with tempfile.TemporaryDirectory() as folder, patch.multiple(
            monitor, DATA_DIR=folder, HISTORY_FILE=str(Path(folder) / "ranks.csv"),
            PRE_REGISTRATION_HISTORY_FILE=str(Path(folder) / "pre.csv"),
        ), patch.object(monitor, "fetch_ios_chart", side_effect=lambda _, kind: (
            [ios] if kind == "top-grossing" else []
        )), patch.object(monitor, "fetch_pre_registration_games", return_value=[]) as prereg, patch.object(
            monitor.requests, "get", return_value=chart_response(chart_html("the United States"))
        ), patch.object(monitor, "generate_trend_charts", return_value=[]) as trends, patch.object(
            monitor, "send_feishu_text"
        ) as captured:
            pd.DataFrame([legacy, stale]).to_csv(monitor.HISTORY_FILE, index=False)
            monitor.main()
            report = Path(os.path.join(folder, f"daily_report_{monitor.TODAY}.txt")).read_text("utf-8")
            self.assertCountEqual(monitor.load_history()["app_name"], [
                "Wrong Market", "Stale Android", "iOS test",
            ])
        self.assertIn("iOS test", report)
        self.assertIn(monitor.ANDROID_UNAVAILABLE, report)
        self.assertIn("新游预注册监控", report)
        self.assertNotIn("Wrong Market", report)
        self.assertNotIn("Stale Android", report)
        self.assertEqual(set(trends.call_args.args[0]["platform"]), {"ios"})
        prereg.assert_called_once_with()
        captured.assert_called_once_with(report)


if __name__ == "__main__":
    unittest.main()
