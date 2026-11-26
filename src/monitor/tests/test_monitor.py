#!/usr/bin/env python3
"""src/monitor 单元测试（离线，不触发真实 JEV / 真实网络）。

运行：
    python3 src/monitor/tests/test_monitor.py

覆盖：
  - JEV 重试/退避（429 / bridge_error / 非重试错误）
  - error_code 归一化（http_status 429 -> rate_limit）
  - 动作映射（JEV 方向性优先、margin 阈值、价格分档兜底）
  - 交易时段守卫
"""
import os
import sys
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.dirname(os.path.dirname(_HERE))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from monitor import (action_map, jev_questions, market, market_social, price_call,
                     report_writer, runtime_audit, session_guard)
from data_provider import social_fund_allmarket


def _ok(choice="no", yes=0.4, no=0.6):
    return {
        "ok": True,
        "model": "Clef",
        "answers": {
            "answer": {
                "type": "choice",
                "choice": choice,
                "confidence": abs(yes - no),
                "probabilities": {"yes": yes, "no": no},
            }
        },
    }


def _rate_limited():
    return {
        "ok": False,
        "http_status": 429,
        "detail": '{"error":{"code":"global_concurrency_rate_limit_exceeded"}}',
    }


class TestSocialFundState(unittest.TestCase):
    """社保持仓字段注入 JEV state 的三种状态。"""

    QUOTE = {"code": "sh600276", "name": "恒瑞医药", "price": 100.0,
             "prev_close": 99.0, "change_pct": 1.01, "anchor": 120.0,
             "deviation": -16.67, "status": "below", "pe": 30.0,
             "timestamp": "2026-11-13T10:00:00"}
    NEWS = {"items": [], "status": "ok"}
    MARKET = {"verdict": "mixed", "summary": "指数微跌"}

    def test_held_social_fund_appears_in_state(self):
        sf = {"held": True, "funds_count": 2, "total_shares": 5000000,
              "latest_change": "new", "quarter": "2026Q3"}
        state = jev_questions.build_state(self.QUOTE, self.NEWS, self.MARKET, social_fund=sf)
        self.assertTrue(state["social_fund"]["held"])
        self.assertEqual(state["social_fund"]["funds_count"], 2)
        self.assertEqual(state["social_fund"]["total_shares"], 5000000)
        self.assertEqual(state["social_fund"]["latest_change"], "new")
        self.assertEqual(state["social_fund"]["quarter"], "2026Q3")

    def test_no_social_fund_defaults_to_not_held(self):
        state = jev_questions.build_state(self.QUOTE, self.NEWS, self.MARKET)
        self.assertFalse(state["social_fund"]["held"])
        self.assertEqual(state["social_fund"]["funds_count"], 0)
        self.assertEqual(state["social_fund"]["latest_change"], "none")

    def test_question_text_includes_social_fund_line_when_held(self):
        sf = {"held": True, "funds_count": 1, "total_shares": 9154328,
              "latest_change": "unchanged", "quarter": "2026Q3"}
        q = jev_questions._question_text("entry", self.QUOTE, self.NEWS, self.MARKET, social_fund=sf)
        self.assertIn("共 1 家组合进入十大流通股东", q)
        self.assertIn("2026Q3", q)

    def test_question_text_no_holding_shows_absent(self):
        q = jev_questions._question_text("entry", self.QUOTE, self.NEWS, self.MARKET)
        self.assertIn("十大流通股东中未见社保组合", q)
        self.assertIn("不等于未持有", q)

    def test_no_text_entry_mentions_no_signal(self):
        nt = jev_questions._no_text("entry", self.QUOTE)
        self.assertIn("社保基金观察信号", nt)


class TestSocialFundText(unittest.TestCase):
    """社保一句话事实描述：四种口径必须互斥，不能都写成「未持有」。"""

    def test_not_applicable_for_etf(self):
        txt = jev_questions.social_fund_text(
            {"status": "not_applicable", "coverage": "not_applicable", "held": False})
        self.assertIn("ETF", txt)
        self.assertIn("不适用", txt)

    def test_unavailable_is_not_treated_as_no_holding(self):
        txt = jev_questions.social_fund_text(
            {"status": "unavailable", "held": False, "error": "timeout"})
        self.assertIn("不可用", txt)
        self.assertIn("不能据此推断未持有", txt)

    def test_held_lists_combo_detail_and_change(self):
        txt = jev_questions.social_fund_text({
            "status": "ok", "coverage": "top10_free_float", "held": True,
            "funds_count": 2, "total_shares": 50540351, "change_shares": 6810108,
            "latest_change": "increase", "quarter": "2026-09-30", "as_of": "2026-09-30",
            "holders": [{"fund_name": "全国社保基金一一三组合", "shares": 34130318,
                         "change_type": "increase"}],
        })
        self.assertIn("2 家组合", txt)
        self.assertIn("增持", txt)
        self.assertIn("全国社保基金一一三组合", txt)

    def test_exit_period_not_reported_as_clean_exit(self):
        txt = jev_questions.social_fund_text(
            {"status": "ok", "held": False, "as_of": "2026-09-30",
             "exit_period": "2026-06-30"})
        self.assertIn("上一持有期为 2026-06-30", txt)
        self.assertIn("不等于清仓", txt)

    def test_degraded_snapshot_is_labelled(self):
        txt = jev_questions.social_fund_text(
            {"status": "degraded", "coverage": "stale_snapshot", "held": False})
        self.assertIn("快照", txt)
        self.assertIn("残缺", txt)


class TestSocialFundExtraction(unittest.TestCase):
    """东财十大流通股东 -> 社保信号（纯函数，不走网络）。"""

    def setUp(self):
        from data_provider import social_fund_live
        self.m = social_fund_live

    def _row(self, date, name, hold, change, rank=5):
        return {"END_DATE": date + " 00:00:00", "HOLDER_NAME": name,
                "HOLD_NUM": hold, "HOLD_NUM_CHANGE": change,
                "HOLDER_MARKET_CAP": hold * 10.0, "HOLDER_RANK": rank}

    def test_etf_detection(self):
        self.assertTrue(self.m.is_etf("sh512400"))
        self.assertFalse(self.m.is_etf("sh600276"))
        self.assertFalse(self.m.is_etf("sz000963"))

    def test_secucode_mapping(self):
        self.assertEqual(self.m._secucode("sh600276"), "600276.SH")
        self.assertEqual(self.m._secucode("sz000963"), "000963.SZ")
        self.assertEqual(self.m._secucode("512400"), "512400.SH")

    def test_two_social_funds_with_increase(self):
        rows = [
            self._row("2026-09-30", "全国社保基金一一三组合", 34130318, 6600108, 2),
            self._row("2026-09-30", "全国社保基金四一三组合", 16410033, 210000, 5),
            self._row("2026-09-30", "徐州恩华投资有限公司", 320096321, "不变", 1),
        ]
        sig = self.m.extract_social_signals(rows)
        self.assertTrue(sig["held"])
        self.assertEqual(sig["funds_count"], 2)
        self.assertEqual(sig["total_shares"], 50540351)
        self.assertEqual(sig["change_shares"], 6810108)
        self.assertEqual(sig["latest_change"], "increase")
        self.assertEqual(sig["as_of"], "2026-09-30")

    def test_new_position(self):
        rows = [self._row("2026-09-30", "全国社保基金一零一组合", 5000000, "新进", 9)]
        sig = self.m.extract_social_signals(rows)
        self.assertTrue(sig["held"])
        self.assertEqual(sig["latest_change"], "new")
        self.assertEqual(sig["change_shares"], 5000000)
        self.assertEqual(sig["holders"][0]["change_type"], "new")

    def test_no_social_holder_marks_top10_absence(self):
        rows = [self._row("2026-09-30", "某某投资有限公司", 1000000, "不变", 1)]
        sig = self.m.extract_social_signals(rows)
        self.assertFalse(sig["held"])
        self.assertEqual(sig["coverage"], "top10_free_float")
        self.assertEqual(sig["latest_change"], "none")

    def test_exit_period_recorded_when_latest_quarter_absent(self):
        rows = [
            self._row("2026-09-30", "某某投资有限公司", 1000000, "不变", 1),
            self._row("2026-06-30", "全国社保基金四零一组合", 3000000, "新进", 8),
        ]
        sig = self.m.extract_social_signals(rows)
        self.assertFalse(sig["held"])
        self.assertEqual(sig["exit_period"], "2026-06-30")
        self.assertEqual(sig["latest_change"], "exit")

    def test_non_quarter_end_dates_are_ignored(self):
        rows = [self._row("2026-06-09", "全国社保基金一零一组合", 5000000, "新进", 9)]
        sig = self.m.extract_social_signals(rows)
        self.assertFalse(sig["held"])
        self.assertIsNone(sig["exit_period"])

    def test_stale_historical_holding_is_not_an_exit_signal(self):
        rows = [
            self._row("2026-09-30", "某某投资有限公司", 1000000, "不变", 1),
            self._row("2026-06-30", "某某投资有限公司", 1000000, "不变", 1),
            self._row("2018-12-31", "全国社保基金一一三组合", 1264200, "新进", 5),
        ]
        sig = self.m.extract_social_signals(rows)
        self.assertFalse(sig["held"])
        self.assertIsNone(sig["exit_period"])
        self.assertEqual(sig["latest_change"], "none")

    def test_hold_num_change_text_variants(self):
        classify = self.m._classify
        self.assertEqual(classify("加仓", 1), "increase")
        self.assertEqual(classify("-1265000", 1), "decrease")
        self.assertEqual(classify("不变", 1), "unchanged")
        self.assertEqual(classify("新进", 1), "new")


class TestSocialFundFacade(unittest.TestCase):
    """门面层：ETF 不适用；实时失败才回退快照。"""

    def _facade(self, live_signal=None):
        from data_provider.adapters import SocialFundDataSource

        class Live:
            def get_stock_signal(self, code):
                return live_signal

            def provider_config(self):
                return {}

            def health_check(self):
                from data_provider.base import SourceHealth
                return SourceHealth(name="live", available=live_signal is not None
                                    and live_signal.get("status") != "unavailable")

        class Snap:
            def get_stock_signal(self, code):
                return {"held": True, "funds_count": 1, "total_shares": 100,
                        "latest_change": "unchanged", "quarter": "2026Q3",
                        "status": "degraded", "coverage": "stale_snapshot"}

            def provider_config(self):
                return {"data_dir": "x"}

            def health_check(self):
                from data_provider.base import SourceHealth
                return SourceHealth(name="snap", available=True)

        return SocialFundDataSource(live=Live(), snapshot=Snap())

    def test_etf_returns_not_applicable_without_calling_live(self):
        facade = self._facade(live_signal={"status": "ok", "held": True})
        sig = facade.get_stock_signal("sh512400")
        self.assertEqual(sig["status"], "not_applicable")
        self.assertFalse(sig["held"])

    def test_live_signal_passes_through(self):
        live = {"status": "ok", "coverage": "top10_free_float", "held": True,
                "funds_count": 2, "total_shares": 50540351,
                "latest_change": "increase", "as_of": "2026-09-30"}
        sig = self._facade(live_signal=live).get_stock_signal("sz002262")
        self.assertEqual(sig["coverage"], "top10_free_float")
        self.assertEqual(sig["funds_count"], 2)

    def test_live_failure_falls_back_to_snapshot_once(self):
        facade = self._facade(live_signal={"status": "unavailable", "held": False,
                                           "error": "timeout"})
        sig = facade.get_stock_signal("sh600276")
        self.assertEqual(sig["coverage"], "stale_snapshot")
        self.assertTrue(facade._live_failed)


class TestSocialSourceCaching(unittest.TestCase):
    """decide 层数据源只构建一次（实时源故障时不重复超时）。"""

    def test_source_built_once_across_stocks(self):
        from monitor import decide

        calls = []
        fake = mock.Mock()
        fake.get_stock_signal.return_value = {"held": False, "status": "ok",
                                              "coverage": "top10_free_float"}

        def fake_get_source(name):
            calls.append(name)
            return fake

        original = decide._SOCIAL_SOURCE
        decide._SOCIAL_SOURCE = None
        try:
            with mock.patch("data_provider.get_source", side_effect=fake_get_source):
                decide._get_social_fund_state("sh600276")
                decide._get_social_fund_state("sz000963")
                decide._get_social_fund_state("sh688506")
        finally:
            decide._SOCIAL_SOURCE = original
        self.assertEqual(calls, ["social_security_fund"])


class TestSocialFundReport(unittest.TestCase):
    """报告渲染：社保列与逐股段落必须出现。"""

    def _result(self, sf):
        return {
            "generated_at": "2026-11-25 16:00:00",
            "report_date": "2026-11-25",
            "quote_timestamp": "2026-11-25T15:00:00",
            "market": {"indices": [], "pool_up": 0, "pool_down": 1},
            "stocks": [{
                "code": "sz002262", "name": "恩华药业",
                "quote": {"code": "sz002262", "price": 20.0, "change_pct": 1.0,
                          "anchor": 22.0, "deviation": -9.09, "status": "买入区间",
                          "pe": 18.0},
                "news": {"items": [], "status": "empty"},
                "jev": {"entry": {"ok": False, "error_code": "rate_limit"},
                        "add": {"ok": False, "error_code": "rate_limit"},
                        "reduce": {"ok": False, "error_code": "rate_limit"}},
                "action": "INSUFFICIENT_EVIDENCE", "action_reason": "JEV 不可用",
                "action_basis": "jev_unavailable", "highlight": False,
                "social_fund": sf,
            }],
        }

    def test_held_position_renders_column_and_section(self):
        sf = {"status": "ok", "coverage": "top10_free_float", "held": True,
              "funds_count": 2, "total_shares": 50540351, "change_shares": 6810108,
              "latest_change": "increase", "quarter": "2026-09-30",
              "as_of": "2026-09-30", "exit_period": None,
              "holders": [{"fund_name": "全国社保基金一一三组合",
                           "shares": 34130318, "change_type": "increase"}],
              "history": []}
        md = report_writer.render(self._result(sf))
        self.assertIn("社保（最新期）", md)
        self.assertIn("2 家 / 增持", md)
        self.assertIn("社保基金观察（东财十大流通股东口径）", md)
        self.assertIn("全国社保基金一一三组合", md)
        self.assertIn("不在名单 ≠ 未持有", md)

    def test_etf_renders_not_applicable(self):
        md = report_writer.render(self._result(
            {"status": "not_applicable", "coverage": "not_applicable", "held": False}))
        self.assertIn("不适用(ETF)", md)

    def test_missing_social_field_does_not_crash(self):
        result = self._result({})
        del result["stocks"][0]["social_fund"]
        md = report_writer.render(result)
        self.assertIn("恩华药业", md)


class TestPriceCall(unittest.TestCase):
    """直接结论与参考单价：价位必须围绕现价，不能落在现价之上。"""

    def _row(self, action, price, anchor, dev, basis="jev_entry"):
        return {"code": "sz002422", "name": "科伦药业", "action": action,
                "action_basis": basis,
                "quote": {"code": "sz002422", "price": price, "anchor": anchor,
                          "deviation": dev}}

    def test_entry_band_centred_on_spot(self):
        head, ref, basis = price_call._verdict_core(
            self._row("CONSIDER_ENTRY", 43.42, 42.0, 3.38))
        self.assertIn("建仓", head)
        self.assertIn("参考单价", ref)
        self.assertEqual(basis, "JEV 建仓")
        lo, hi = [float(x) for x in ref.split("参考单价 ")[1].split(" 元")[0].split(" ~ ")]
        self.assertLess(lo, 43.42)
        self.assertGreater(hi, 43.42)
        # 必须以现价为中心，不能因为锚价偏低而系统性上移
        self.assertLess(hi, 43.42 * 1.05)

    def test_deep_discount_does_not_price_above_spot(self):
        """荣昌场景：现价 85.51 远低于锚价 114，参考价不得高于现价。"""
        head, ref, _ = price_call._verdict_core(
            self._row("CONSIDER_ENTRY", 85.51, 114.0, -24.99))
        lo, hi = [float(x) for x in ref.split("参考单价 ")[1].split(" 元")[0].split(" ~ ")]
        self.assertLess(hi, 85.51 * 1.05)
        self.assertIn("锚价", ref)
        self.assertIn("人工复核", ref)

    def test_reduce_band_centred_on_spot(self):
        head, ref, _ = price_call._verdict_core(
            self._row("CONSIDER_REDUCE", 24.28, 27.0, -10.07))
        self.assertIn("减仓", head)
        lo, hi = [float(x) for x in ref.split("参考单价 ")[1].split(" 元")[0].split(" ~ ")]
        self.assertLess(lo, 24.28)
        self.assertGreater(hi, 24.28)

    def test_no_anchor_explicit(self):
        head, ref, basis = price_call._verdict_core(
            self._row("INSUFFICIENT_EVIDENCE", 1.24, None, None,
                      basis="no_anchor"))
        self.assertEqual(basis, "无锚价")
        self.assertIn("N/A", ref)

    def test_price_band_basis_is_not_labelled_jev(self):
        """价格分档触发的建仓，不能标成 JEV 触发。"""
        _, _, basis = price_call._verdict_core(
            self._row("CONSIDER_ENTRY", 43.42, 50.0, -13.16, basis="price_band"))
        self.assertEqual(basis, "价格分档")

    def test_missing_basis_is_not_assumed_jev(self):
        row = self._row("CONSIDER_ENTRY", 43.42, 42.0, 3.38)
        row.pop("action_basis")
        _, _, basis = price_call._verdict_core(row)
        self.assertEqual(basis, "未知触发")

    def test_section_renders_table(self):
        lines = []
        price_call.render_price_calls(
            lines, [self._row("CONSIDER_ENTRY", 43.42, 42.0, 3.38)])
        md = "\n".join(lines)
        self.assertIn("直接结论与参考单价", md)
        self.assertIn("科伦药业", md)
        self.assertIn("不是实盘指令", md)

    def test_b0_table_carries_social_column(self):
        """B0 是最先被读到的表，社保持仓必须在这里可见。"""
        row = self._row("CONSIDER_ENTRY", 43.42, 42.0, 3.38)
        row["social_fund"] = {"status": "ok", "held": True, "funds_count": 1,
                              "latest_change": "new", "coverage": "top10_free_float"}
        lines = []
        price_call.render_price_calls(lines, [row])
        md = "\n".join(lines)
        self.assertIn("社保（最新期）", md)
        self.assertIn("1 家 / 新进", md)

    def test_b0_reads_social_from_state_fallback(self):
        """引擎结果把社保放在 state 里时也要显示。"""
        row = self._row("CONSIDER_ENTRY", 43.42, 42.0, 3.38)
        row["state"] = {"social_fund": {"status": "ok", "held": True,
                                        "funds_count": 2,
                                        "latest_change": "increase"}}
        lines = []
        price_call.render_price_calls(lines, [row])
        self.assertIn("2 家 / 增持", "\n".join(lines))


class TestSocialChanges(unittest.TestCase):
    """B1 社保动向：只列变动，且不得把未进前十说成未持有。"""

    def _row(self, name, code, sf):
        return {"name": name, "code": code, "social_fund": sf,
                "quote": {"price": 10.0}}

    def test_lists_held_change(self):
        rows = [self._row("华东医药", "sz000963", {
            "status": "ok", "held": True, "funds_count": 1, "total_shares": 9154328,
            "latest_change": "decrease", "as_of": "2026-09-30",
            "coverage": "top10_free_float"})]
        lines = []
        price_call.render_social_changes(lines, rows)
        md = "\n".join(lines)
        self.assertIn("社保基金动向", md)
        self.assertIn("减持", md)
        self.assertIn("9,154,328", md)

    def test_absent_from_top10_not_reported_as_not_held(self):
        rows = [self._row("恒瑞医药", "sh600276", {
            "status": "ok", "held": False, "as_of": "2026-09-30"})]
        lines = []
        price_call.render_social_changes(lines, rows)
        md = "\n".join(lines)
        self.assertIn("不在前十 ≠ 未持有", md)
        self.assertNotIn("未持有：恒瑞医药", md)
        self.assertNotIn("或未持有：恒瑞医药", md)
        self.assertIn("不代表未持有", md)

    def test_etf_not_listed_as_absent_from_top10(self):
        rows = [self._row("有色金属ETF南方", "sh512400", {
            "status": "not_applicable", "coverage": "not_applicable"})]
        lines = []
        price_call.render_social_changes(lines, rows)
        md = "\n".join(lines)
        self.assertIn("ETF 不适用十大流通股东口径", md)
        self.assertNotIn("未进前十", md)

    def test_unavailable_is_not_silently_neutral(self):
        rows = [self._row("药明康德", "sh603259", {
            "status": "unavailable", "error": "timeout"})]
        lines = []
        price_call.render_social_changes(lines, rows)
        md = "\n".join(lines)
        self.assertIn("数据不可用", md)
        self.assertIn("不能据此推断未持有", md)


class TestMarketSocial(unittest.TestCase):
    """全市场社保动向：不能只覆盖监控池，且必须标出快照残缺口径。"""

    def _write(self, tmpdir, quarter, rows):
        import json
        path = os.path.join(tmpdir, "holdings_%s.json" % quarter)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rows, f)

    def _row(self, fund, code, name, mv, signal, shares=100):
        return {"fund_code": fund, "fund_name": fund, "stock_code": code,
                "stock_name": name, "quarter": "2026Q3", "market_value": mv,
                "shares": shares, "change_type_qoq": signal,
                "change_type": signal}

    def test_covers_stocks_outside_monitor_pool(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            self._write(td, "2026Q3", [
                self._row("70010101", "sh601899", "紫金矿业", 25.56e8, "new"),
                self._row("70010102", "sz000963", "华东医药", 2.53e8, "decrease")])
            self._write(td, "2026Q2", [
                self._row("70010102", "sz000963", "华东医药", 3.0e8, "unchanged")])
            data = market_social.build_market_social(
                data_dir=td, pool_codes=["sz000963"])
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["total_stocks"], 2)
        names = [v["name"] for v in data["groups"]["new"]]
        self.assertIn("紫金矿业", names)   # 池外标的必须出现
        self.assertEqual([v["name"] for v in data["overlap"]], ["华东医药"])

    def test_multi_fund_aggregates_into_one_row(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            self._write(td, "2026Q3", [
                self._row("70010101", "sz002311", "海大集团", 10e8, "increase"),
                self._row("70010102", "sz002311", "海大集团", 8.73e8, "increase"),
                self._row("70010103", "sz002311", "海大集团", 1e8, "unchanged")])
            data = market_social.build_market_social(data_dir=td)
        row = data["groups"]["increase"][0]
        self.assertEqual(row["funds_count"], 3)
        self.assertEqual(row["signal"], "increase")
        self.assertAlmostEqual(row["market_value_yi"], 19.73, places=2)

    def test_exits_are_reported_from_prev_quarter(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            self._write(td, "2026Q3", [
                self._row("70010101", "sh601899", "紫金矿业", 25.56e8, "new")])
            self._write(td, "2026Q2", [
                self._row("70010101", "sh600176", "中国巨石", 27.06e8, "unchanged")])
            data = market_social.build_market_social(data_dir=td)
        self.assertEqual([v["name"] for v in data["exited"]], ["中国巨石"])
        self.assertEqual(data["exited"][0]["funds_count"], 1)

    def test_render_marks_snapshot_as_lower_bound(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            self._write(td, "2026Q3", [
                self._row("70010101", "sh601899", "紫金矿业", 25.56e8, "new")])
            data = market_social.build_market_social(data_dir=td)
        lines = []
        market_social.render_market_social(lines, data)
        md = "\n".join(lines)
        self.assertIn("全市场社保动向", md)
        self.assertIn("下限口径", md)
        self.assertIn("紫金矿业", md)

    def test_full_combination_source_is_not_labelled_lower_bound(self):
        """全量组合口径不能被说成「已知残缺下限口径」，否则用户会低估覆盖。"""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            row = self._row("70010110", "sh601899", "紫金矿业", 25.56e8, "new")
            row["source"] = "eastmoney_rpt_f10_allmarket"
            self._write(td, "2026Q3", [row])
            data = market_social.build_market_social(data_dir=td)
        self.assertEqual(data["coverage"], "full_combination_enum")
        lines = []
        market_social.render_market_social(lines, data)
        md = "\n".join(lines)
        self.assertIn("按社保组合号枚举", md)
        self.assertNotIn("这是下限口径", md)
        self.assertNotIn("旧版首页快照", md)

    def test_mixed_snapshot_rows_fall_back_to_lower_bound_label(self):
        """新旧行混在一起时必须保守标注，不能声称已全量覆盖。"""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            new_row = self._row("70010110", "sh601899", "紫金矿业", 1e8, "new")
            new_row["source"] = "eastmoney_rpt_f10_allmarket"
            old_row = self._row("70010101", "sz000963", "华东医药", 2e8, "decrease")
            self._write(td, "2026Q3", [new_row, old_row])
            data = market_social.build_market_social(data_dir=td)
        self.assertEqual(data["coverage"], "stale_snapshot")
        lines = []
        market_social.render_market_social(lines, data)
        self.assertIn("这是下限口径", "\n".join(lines))

    def test_staleness_warning_only_past_120_days(self):
        """披露滞后一个季度是常态：57 天不该报警，超 120 天才提示刷新。"""
        from datetime import date
        self.assertEqual(
            market_social.staleness_days("2026Q3", date(2026, 11, 26)), 57)
        self.assertIsNone(market_social.staleness_days("", date(2026, 11, 26)))
        fresh = {"status": "ok", "coverage": "full_combination_enum",
                 "coverage_note": market_social.COVERAGE_NOTE_FULL,
                 "latest": "2026Q3", "prev": "2026Q2", "staleness_days": 57,
                 "total_stocks": 0, "total_funds": 0, "total_mv_yi": 0.0,
                 "groups": {}, "exited": [], "overlap": []}
        lines = []
        market_social.render_market_social(lines, fresh)
        self.assertNotIn("未更新", "\n".join(lines))
        stale = dict(fresh, latest="2026Q1", staleness_days=239)
        lines = []
        market_social.render_market_social(lines, stale)
        self.assertIn("快照已 239 天未更新", "\n".join(lines))

    def test_unavailable_data_does_not_render_empty_tables(self):
        data = {"status": "unavailable", "reason": "无季度数据文件",
                "data_dir": "/nonexistent"}
        lines = []
        market_social.render_market_social(lines, data)
        md = "\n".join(lines)
        self.assertIn("数据不可用", md)
        self.assertNotIn("| 名称 | 代码 |", md)

    def test_report_includes_market_social_section(self):
        result = {"generated_at": "2026-11-26 16:00:00", "report_date": "2026-11-26",
                  "market": {"indices": []}, "stocks": [],
                  "market_social": {"status": "unavailable", "reason": "test",
                                    "data_dir": "/x"}}
        md = report_writer.render(result)
        self.assertIn("全市场社保动向", md)


class TestSnapshotMarker(unittest.TestCase):
    """盘中快照必须在报告顶部显式标注，避免被当成收盘价。"""

    def _result(self, phase, note):
        return {"generated_at": "2026-11-25 11:50:00", "report_date": "2026-11-25",
                "quote_timestamp": "20261125115005", "session_phase": phase,
                "session_note": note, "market": {"indices": []}, "stocks": []}

    def test_lunch_break_marked_as_snapshot(self):
        md = report_writer.render(self._result("lunch_break", "午休 11:30-13:00"))
        self.assertIn("盘中快照", md)
        self.assertIn("不是当日收盘价", md)

    def test_post_close_not_marked(self):
        md = report_writer.render(self._result("post_close", "收盘后 15:00 之后"))
        self.assertNotIn("盘中快照", md)


class TestRateProfile(unittest.TestCase):
    """限速只有一个旋钮：RPM 5 -> 12s/次，防止改模型后静默提速吃 429。"""

    def test_default_profile_is_rpm5_serial(self):
        self.assertEqual(jev_questions.JEV_RPM, 5.0)
        self.assertEqual(jev_questions.JEV_INTER_CALL_DELAY_S, 12.0)
        self.assertAlmostEqual(jev_questions._JEV_BUCKET_RATE, 5.0 / 60.0)

    def test_24_calls_take_about_5_minutes(self):
        # 8 只 × 3 问 = 24 次；RPM 5 串行 => 约 4.6 分钟
        minutes = 24 * jev_questions.JEV_INTER_CALL_DELAY_S / 60.0
        self.assertLess(minutes, 6)

    def test_env_file_is_loaded_for_rate_config(self):
        """.env 里的 MONITOR_JEV_RPM 必须真的生效，而不是写了没人读。"""
        from monitor import jev_rate
        self.assertTrue(os.path.isfile(jev_rate._REPO_ROOT + "/.env"))
        self.assertEqual(jev_rate._MIN_INTERVAL_S, 60.0 / max(jev_rate.RPM, 1e-6))

    def test_gate_state_survives_across_processes(self):
        """跨进程共享预算：B 进程必须等 A 进程占用的那个间隔。"""
        import json
        import tempfile
        import time as _time
        from monitor import jev_rate

        with tempfile.TemporaryDirectory() as tmp:
            gate = os.path.join(tmp, "gate.json")
            with mock.patch.object(jev_rate, "GATE_PATH", gate), \
                    mock.patch.object(jev_rate, "INTERVAL_S", 0.4), \
                    mock.patch.object(jev_rate, "_BUCKET_RATE", 1.0):
                self.assertTrue(jev_rate._acquire_token(timeout_s=5))
                with open(gate, encoding="utf-8") as f:
                    self.assertIn("next_allowed", json.load(f))
                started = _time.monotonic()
                self.assertTrue(jev_rate._acquire_token(timeout_s=5))
                self.assertGreaterEqual(_time.monotonic() - started, 0.35)

    def test_gate_recovers_from_far_future_timestamp(self):
        """脏状态留下很远的未来时刻时不能把整条链路卡死。"""
        import json
        import tempfile
        import time as _time
        from monitor import jev_rate

        with tempfile.TemporaryDirectory() as tmp:
            gate = os.path.join(tmp, "gate.json")
            with open(gate, "w", encoding="utf-8") as f:
                json.dump({"next_allowed": _time.time() + 3600}, f)
            with mock.patch.object(jev_rate, "GATE_PATH", gate), \
                    mock.patch.object(jev_rate, "INTERVAL_S", 0.0), \
                    mock.patch.object(jev_rate, "_BUCKET_RATE", 1e6):
                started = _time.monotonic()
                self.assertTrue(jev_rate._acquire_token(timeout_s=5))
                self.assertLess(_time.monotonic() - started, 1.0)


class TestRuntimeAudit(unittest.TestCase):
    """模型与速率口径：报告写实测，不拿配置值冒充实测值。"""

    def _stock(self, served="Clef", attempts=1, rate_limited=0, ok=True,
               mode="real", offsets=None):
        rows = {}
        for idx, kind in enumerate(("entry", "add", "reduce")):
            rows[kind] = {"ok": ok, "served_model": served, "attempts": attempts,
                          "rate_limited": rate_limited, "mode": mode}
            if offsets:
                rows[kind]["at_s"] = offsets[idx]
        return {"code": "sh600276", "jev": rows}

    def test_summarize_counts_calls_retries_and_rpm(self):
        stocks = [self._stock(served="Clef", attempts=2, rate_limited=1,
                              offsets=[0.0, 12.0, 24.0]),
                  self._stock(served="d3-flash",
                              offsets=[36.0, 48.0, 60.0])]
        rt = runtime_audit.summarize_runtime(stocks, "Clef", 5.0, 12.0, 90.0)
        self.assertEqual(rt["calls"], 6)
        self.assertEqual(rt["attempts"], 9)
        self.assertEqual(rt["retries"], 3)
        self.assertEqual(rt["rate_limited"], 3)
        self.assertEqual(rt["served_models"], {"Clef": 3, "d3-flash": 3})
        # 6 次调用跨 60s，间隔 12s => 首尾口径 5.00 RPM
        self.assertEqual(rt["effective_rpm"], 5.0)
        self.assertEqual(rt["span_s"], 60.0)
        self.assertGreater(rt["gross_rpm"], 0)
        self.assertEqual(rt["configured_rpm"], 5.0)
        self.assertTrue(rt["serial"])
        self.assertEqual(rt["mode"], "real")

    def test_without_offsets_falls_back_to_gross_rpm(self):
        """旧 JSON 没有 at_s 时不能编造稳态速率，只能给整段均值。"""
        stocks = [self._stock() for _ in range(2)]
        rt = runtime_audit.summarize_runtime(stocks, "Clef", 5.0, 12.0, 60.0)
        self.assertIsNone(rt["span_s"])
        self.assertEqual(rt["effective_rpm"], rt["gross_rpm"])

    def test_mock_mode_is_labelled(self):
        rt = runtime_audit.summarize_runtime(
            [self._stock(served="mock", mode="mock")], "Clef", 5.0, 12.0, 0.0)
        self.assertEqual(rt["mode"], "mock")
        self.assertIsNone(rt["effective_rpm"])

    def test_report_header_shows_requested_and_served(self):
        rt = runtime_audit.summarize_runtime(
            [self._stock(attempts=2, rate_limited=1, offsets=[0.0, 12.0, 24.0])],
            "Clef", 5.0, 12.0, 600.0)
        lines = []
        report_writer._render_model_facts(lines, {
            "jev_model": "Clef", "jev_rpm": 5.0, "jev_runtime": rt})
        md = "\n".join(lines)
        self.assertIn("请求 Clef", md)
        self.assertIn("供应商回显 Clef×3", md)
        self.assertIn("12.0s/次", md)
        self.assertIn("RPM", md)
        self.assertIn("重试 3 次", md)
        self.assertIn("命中 429 3 次", md)

    def test_per_stock_section_uses_runtime_model_label(self):
        """逐股段不能写死 Clef：mock / 回显混合都要如实标。"""
        result = {
            "generated_at": "2026-11-25 15:40:00",
            "report_date": "2026-11-25",
            "session_phase": "post_close",
            "jev_model": "Clef",
            "jev_runtime": {"mode": "mock", "requested_model": "Clef"},
            "market": {"verdict": "mixed", "summary": "x"},
            "stocks": [{
                "code": "sh600276", "name": "恒瑞医药",
                "quote": {"price": 47.6, "anchor": 50.0, "deviation": -4.8},
                "news": {"items": [], "status": "skipped"},
                "jev": {"entry": {"ok": True, "answer": "no", "mode": "mock"}},
                "action": "HOLD",
            }],
        }
        md = report_writer.render(result)
        self.assertIn("JEV 决策（mock 决策模型", md)

        result["jev_runtime"] = {"mode": "real", "requested_model": "Clef",
                                 "served_models": {"Clef": 3}}
        self.assertIn("JEV 决策（Clef 决策模型", report_writer.render(result))

        result["jev_runtime"] = {"mode": "real", "requested_model": "Clef",
                                 "served_models": {"d3-flash": 3}}
        md = report_writer.render(result)
        self.assertIn("d3-flash 决策模型（请求 Clef）", md)

    def test_report_header_admits_missing_model_echo(self):
        stocks = [{"code": "sh600276", "jev": {"entry": {
            "ok": True, "served_model": None, "attempts": 1, "mode": "real"}}}]
        rt = runtime_audit.summarize_runtime(stocks, "d3", 5.0, 12.0, 60.0)
        lines = []
        report_writer._render_model_facts(lines, {
            "jev_model": "d3", "jev_runtime": rt})
        md = "\n".join(lines)
        self.assertIn("未回显", md)
        self.assertIn("1 次成功但无模型名", md)

    def test_mock_report_header_says_mock(self):
        rt = runtime_audit.summarize_runtime(
            [self._stock(served="mock", mode="mock")], "Clef", 5.0, 12.0, 1.0)
        lines = []
        report_writer._render_model_facts(lines, {
            "jev_model": "Clef", "jev_runtime": rt})
        md = "\n".join(lines)
        self.assertIn("mock（未调用真实模型）", md)

    def test_effective_rpm_above_config_is_visible(self):
        """实测速率 > 配置时，报告头必须写出来，便于发现闸门失效/并行进程。"""
        stocks = [self._stock(offsets=[i * 3.0, i * 3.0 + 1, i * 3.0 + 2])
                  for i in range(8)]
        rt = runtime_audit.summarize_runtime(stocks, "Clef", 5.0, 12.0, 30.0)
        # 相邻仅隔 1s => 60 RPM，明显高于配置 5 RPM
        self.assertGreater(rt["effective_rpm"], rt["configured_rpm"])
        lines = []
        report_writer._render_model_facts(lines, {
            "jev_model": "Clef", "jev_runtime": rt})
        md = "\n".join(lines)
        self.assertIn("实测首尾间隔", md)

    def test_run_jev_records_served_model_and_attempts(self):
        quote = {"code": "sh600276", "name": "恒瑞医药", "price": 46.0,
                 "anchor": 47, "deviation": -2.13, "status": "偏低估",
                 "change_pct": -2.91}
        state = jev_questions.build_state(quote, {"items": []}, {"summary": "x"})
        with mock.patch.object(jev_questions, "_jev_acquire_token", return_value=True):
            with mock.patch.object(jev_questions.jev_adapter, "jev_yes_no",
                                   return_value=_ok()):
                out = jev_questions.run_jev(
                    state, "entry", quote, {"items": []}, {"summary": "x"})
        self.assertEqual(out["requested_model"], "Clef")
        self.assertEqual(out["served_model"], "Clef")
        self.assertEqual(out["attempts"], 1)
        self.assertEqual(out["rate_limited"], 0)
        self.assertEqual(out["mode"], "real")
        self.assertIsNotNone(out["elapsed_s"])


class TestIndexTurnover(unittest.TestCase):
    """成交额口径：单指数展示，成分重叠不可加总。"""

    RAW = (
        'v_sh000001="1~上证指数~000001~3501.93~3548.37~3522.59~249603981~0~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~~20261125140000~-46.44~-1.31~3526.34~3508.39~3501.93/249603981/377240184855~249603981~37724018~0.51~16.08";\n'
    )

    def test_parses_turnover_per_index(self):
        rows = market.parse_index_raw(self.RAW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["turnover_yi"], 3772.4)
        self.assertEqual(rows[0]["change_pct"], -1.31)

    def test_limitations_refuse_aggregation(self):
        lims = market._monitor_limitations(has_index=True)
        joined = "；".join(lims)
        self.assertIn("不可加总", joined)
        self.assertIn("涨跌家数", joined)
        self.assertNotIn("无成交额", joined)

    def test_market_lines_show_turnover(self):
        lines = []
        report_writer._render_market(lines, {"indices": [
            {"name": "上证指数", "code": "sh000001", "price": 3501.93,
             "change_pct": -1.31, "turnover_yi": 3772.4}]})
        md = "\n".join(lines)
        self.assertIn("成交额 3772 亿", md)


class TestJevRetry(unittest.TestCase):
    """T-MR: JEV 重试与退避。"""

    def setUp(self):
        # 限速闸门单独测（test_rate_gate_runs_before_api_call），
        # 其他用例隔离掉，避免每个用例真实等待数秒。
        self._bucket = mock.patch.object(
            jev_questions, "_jev_acquire_token", return_value=True)
        self._bucket.start()
        self.addCleanup(self._bucket.stop)
        self.quote = {"code": "sh600276", "name": "恒瑞医药", "price": 46.0,
                      "anchor": 47, "deviation": -2.13, "status": "偏低估",
                      "change_pct": -2.91, "pe": 36.0}
        self.news = {"items": [{"title": "回购公告"}]}
        self.market = {"verdict": "中性", "summary": "四大指数普跌"}
        self.state = jev_questions.build_state(self.quote, self.news, self.market)

    def test_rate_limit_then_success(self):
        """T-MR01: 首次 429，重试后成功 -> 返回 ok 结果。"""
        with mock.patch.object(jev_questions.time, "sleep") as sleeper:
            with mock.patch.object(
                jev_questions.jev_adapter, "jev_yes_no",
                side_effect=[_rate_limited(), _ok()],
            ) as call:
                out = jev_questions.run_jev(
                    self.state, "entry", self.quote, self.news, self.market)
        self.assertTrue(out["ok"])
        self.assertEqual(out["answer"], "no")
        self.assertEqual(call.call_count, 2)
        # 重试退避 4s
        slept = [c.args[0] for c in sleeper.call_args_list]
        self.assertIn(4.0, slept)

    def test_rate_gate_runs_before_api_call(self):
        """T-MR08: 闸门先于请求执行，否则限不住本次突发。"""
        order = []
        with mock.patch.object(
            jev_questions, "_jev_acquire_token",
            side_effect=lambda **kw: order.append("acquire") or True,
        ):
            with mock.patch.object(
                jev_questions.jev_adapter, "jev_yes_no",
                side_effect=lambda **kw: order.append("call") or _ok(),
            ):
                jev_questions.run_jev(
                    self.state, "entry", self.quote, self.news, self.market)
        self.assertEqual(order, ["acquire", "call"])

    def test_bucket_timeout_skips_api_call(self):
        """T-MR09: 闸门超时不发请求，显式失败而不是静默放过。"""
        with mock.patch.object(
            jev_questions, "_jev_acquire_token", return_value=False
        ):
            with mock.patch.object(
                jev_questions.jev_adapter, "jev_yes_no") as call:
                out = jev_questions.run_jev(
                    self.state, "entry", self.quote, self.news, self.market)
        call.assert_not_called()
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "rate_gate_timeout")

    def test_exhausted_retries_returns_rate_limit(self):
        """T-MR02: 连续 429 直到耗尽重试 -> error_code=rate_limit（非 unknown）。"""
        with mock.patch.object(jev_questions.time, "sleep"):
            with mock.patch.object(
                jev_questions.jev_adapter, "jev_yes_no",
                return_value=_rate_limited(),
            ) as call:
                out = jev_questions.run_jev(
                    self.state, "entry", self.quote, self.news, self.market)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "rate_limit")
        self.assertEqual(call.call_count, jev_questions.JEV_MAX_RETRIES)

    def test_non_retryable_error_not_retried(self):
        """T-MR03: 不可重试错误（如 no_key）不重试，直接返回。"""
        err = {"ok": False, "error_code": "no_key", "error_message": "no key"}
        with mock.patch.object(jev_questions.time, "sleep"):
            with mock.patch.object(
                jev_questions.jev_adapter, "jev_yes_no", return_value=err
            ) as call:
                out = jev_questions.run_jev(
                    self.state, "entry", self.quote, self.news, self.market)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "no_key")
        self.assertEqual(call.call_count, 1)

    def test_bridge_error_is_retryable(self):
        """T-MR04: bridge_error 属瞬时错误，纳入重试。"""
        err = {"ok": False, "error_code": "bridge_error",
               "error_message": "ExceptionGroup: boom"}
        with mock.patch.object(jev_questions.time, "sleep"):
            with mock.patch.object(
                jev_questions.jev_adapter, "jev_yes_no",
                side_effect=[err, _ok(choice="yes", yes=0.8, no=0.2)],
            ) as call:
                out = jev_questions.run_jev(
                    self.state, "entry", self.quote, self.news, self.market)
        self.assertTrue(out["ok"])
        self.assertEqual(call.call_count, 2)

    def test_classify_429_without_error_code(self):
        """T-MR05: MCP bridge 透传的 429（无 error_code）归一化为 rate_limit。"""
        code = jev_questions._classify_result_error(_rate_limited())
        self.assertEqual(code, "rate_limit")

    def test_classify_preserves_existing_code(self):
        """T-MR06: 已有 error_code 时不被覆盖。"""
        code = jev_questions._classify_result_error(
            {"ok": False, "error_code": "timeout", "http_status": 429})
        self.assertEqual(code, "timeout")

    def test_mock_mode_skips_sleep(self):
        """T-MR07: mock 模式不做调用间隔（保持测试快速）。"""
        with mock.patch.object(jev_questions.time, "sleep") as sleeper:
            out = jev_questions.run_jev(
                self.state, "entry", self.quote, self.news, self.market,
                use_mock=True)
        self.assertTrue(out["ok"])
        sleeper.assert_not_called()


class TestActionMap(unittest.TestCase):
    """T-MA: JEV 结论 -> 动作映射。"""

    def test_high_margin_yes_triggers_entry(self):
        """T-MA01: entry=yes 且 margin 达标 -> CONSIDER_ENTRY。"""
        jev = {
            "entry": {"ok": True, "answer": "yes", "margin": 0.5,
                      "yes_prob": 0.75, "no_prob": 0.25},
            "add": {"ok": True, "answer": "no", "margin": 0.4},
            "reduce": {"ok": True, "answer": "no", "margin": 0.6},
        }
        quote = {"deviation": -2.0}
        out = action_map.map_action(jev, quote)
        self.assertEqual(out["action"], action_map.ACTION_ENTRY)
        self.assertEqual(out["basis"], "jev_entry")

    def test_low_margin_yes_falls_back_to_price_band(self):
        """T-MA02: entry=yes 但 margin 不足 -> 回落到价格分档。"""
        jev = {
            "entry": {"ok": True, "answer": "yes", "margin": 0.06,
                      "yes_prob": 0.53, "no_prob": 0.47},
            "add": {"ok": True, "answer": "no", "margin": 0.3},
            "reduce": {"ok": True, "answer": "no", "margin": 0.3},
        }
        quote = {"deviation": -2.54}
        out = action_map.map_action(jev, quote)
        self.assertEqual(out["action"], action_map.ACTION_WAIT)
        self.assertEqual(out["basis"], "price_band")
        self.assertIn("margin", out["reason"])

    def test_jev_unavailable_is_insufficient_not_neutral(self):
        """T-MA03: JEV 不可用 -> INSUFFICIENT_EVIDENCE，不静默降级为 HOLD。"""
        jev = {
            "entry": {"ok": False, "error_code": "rate_limit"},
            "add": {"ok": False, "error_code": "rate_limit"},
            "reduce": {"ok": False, "error_code": "rate_limit"},
        }
        quote = {"deviation": -15.09}
        out = action_map.map_action(jev, quote)
        self.assertEqual(out["action"], action_map.ACTION_INSUFFICIENT)
        self.assertEqual(out["basis"], "jev_unavailable")

    def test_price_band_entry(self):
        """T-MA04: 无方向性结论 + 偏离 <-5% -> CONSIDER_ENTRY。"""
        jev = {
            "entry": {"ok": True, "answer": "no", "margin": 0.3},
            "add": {"ok": True, "answer": "no", "margin": 0.3},
            "reduce": {"ok": True, "answer": "no", "margin": 0.3},
        }
        out = action_map.map_action(jev, {"deviation": -12.76})
        self.assertEqual(out["action"], action_map.ACTION_ENTRY)

    def test_no_anchor_is_insufficient(self):
        """T-MA05: 无锚价（ETF）-> INSUFFICIENT_EVIDENCE。"""
        jev = {
            "entry": {"ok": True, "answer": "no", "margin": 0.3},
            "add": {"ok": True, "answer": "no", "margin": 0.3},
            "reduce": {"ok": True, "answer": "no", "margin": 0.3},
        }
        out = action_map.map_action(jev, {"deviation": None})
        self.assertEqual(out["action"], action_map.ACTION_INSUFFICIENT)
        self.assertEqual(out["basis"], "no_anchor")

    def test_reduce_yes_above_anchor_is_exit(self):
        """T-MA06: reduce=yes 且偏离 >10% -> CONSIDER_EXIT。"""
        jev = {
            "entry": {"ok": True, "answer": "no", "margin": 0.3},
            "add": {"ok": True, "answer": "no", "margin": 0.3},
            "reduce": {"ok": True, "answer": "yes", "margin": 0.5,
                       "yes_prob": 0.75, "no_prob": 0.25},
        }
        out = action_map.map_action(jev, {"deviation": 12.0})
        self.assertEqual(out["action"], action_map.ACTION_EXIT)

    def test_reduce_yes_below_anchor_notes_conflict(self):
        """T-MA07: 低于锚价却出现减仓信号 -> 保留方向但标注分歧。"""
        jev = {
            "entry": {"ok": True, "answer": "no", "margin": 0.3},
            "add": {"ok": True, "answer": "no", "margin": 0.3},
            "reduce": {"ok": True, "answer": "yes", "margin": 0.5,
                       "yes_prob": 0.75, "no_prob": 0.25},
        }
        out = action_map.map_action(jev, {"deviation": -8.0})
        self.assertEqual(out["action"], action_map.ACTION_REDUCE)
        self.assertIn("分歧", out["reason"])


class TestRunAssembly(unittest.TestCase):
    """run() 全流程冒烟：装配错误（缺函数、少参数）必须在这里被挡住。"""

    def test_run_with_mock_inputs_completes(self):
        from monitor import run as run_mod
        from stock_codes import ALL_POOL

        quote = {"code": ALL_POOL[0].code, "name": ALL_POOL[0].name,
                 "price": 10.0, "anchor": 11.0, "deviation": -9.09,
                 "status": "below", "has_anchor": True, "change_pct": -1.0}

        def fake_judge(q, n, m, use_mock=False):
            return {
                "code": q["code"], "name": q["name"], "quote": q, "news": n,
                "social_fund": {"status": "unavailable"},
                "jev": {k: {"ok": True, "answer": "no", "margin": 0.3,
                            "mode": "mock", "served_model": "mock",
                            "attempts": 1}
                        for k in ("entry", "add", "reduce")},
                "action": "WAIT", "action_reason": "t", "action_basis": "jev_entry",
            }

        with mock.patch.object(run_mod.data_collect, "collect_quotes",
                               return_value=[quote]), \
                mock.patch.object(run_mod.market, "build_market_context",
                                  return_value={"verdict": "mixed", "summary": "t"}), \
                mock.patch.object(run_mod.decide, "judge_stock", side_effect=fake_judge), \
                mock.patch.object(run_mod.report_writer, "save",
                                  return_value="/tmp/x.md"):
            result = run_mod.run(mock_jev=True, no_search=True,
                                 update_anchor=False,
                                 session={"phase": "post_close", "note": "n"})

        self.assertEqual(len(result["stocks"]), len(ALL_POOL))
        self.assertEqual(result["jev_runtime"]["mode"], "mock")


class TestInstanceLock(unittest.TestCase):
    """真实运行单实例锁：第二路必须让路，不是排队把额度跑两遍。"""

    def setUp(self):
        import tempfile
        from monitor import instance_lock
        self._tmp = tempfile.TemporaryDirectory()
        self.lock_path = os.path.join(self._tmp.name, "instance.lock")
        self._patch = mock.patch.object(
            instance_lock, "INSTANCE_LOCK", self.lock_path)
        self._patch.start()
        self.mod = instance_lock

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()

    def test_second_holder_is_rejected_and_released(self):
        fd1 = self.mod.acquire()
        self.assertIsNotNone(fd1)
        try:
            self.assertIsNone(self.mod.acquire())
        finally:
            self.mod.release(fd1)
        fd2 = self.mod.acquire()
        self.assertIsNotNone(fd2)
        self.mod.release(fd2)


class TestSessionGuard(unittest.TestCase):
    """T-MS: 交易时段守卫。"""

    def test_mid_session_blocked(self):
        """T-MS01: 连续竞价时段内 -> 禁止运行。"""
        status = session_guard.session_status(_dt(2026, 10, 22, 10, 30))
        self.assertTrue(status["in_trading_session"])
        self.assertFalse(status["allow_run"])

    def test_after_close_allowed(self):
        """T-MS02: 收盘后 -> 允许运行。"""
        status = session_guard.session_status(_dt(2026, 10, 22, 15, 30))
        self.assertFalse(status["in_trading_session"])
        self.assertTrue(status["allow_run"])

    def test_lunch_break_allowed(self):
        """T-MS03: 午休非连续竞价 -> 允许运行。"""
        status = session_guard.session_status(_dt(2026, 10, 22, 12, 0))
        self.assertFalse(status["in_trading_session"])

    def test_lunch_break_phase_is_reported(self):
        """T-MS04: 午休必须能被调用方识别并跳过，不能当成收盘后。"""
        status = session_guard.session_status(_dt(2026, 10, 22, 12, 0))
        self.assertEqual(status["phase"], "lunch_break")


def _dt(y, m, d, hh, mm):
    from datetime import datetime, timezone, timedelta
    return datetime(y, m, d, hh, mm,
                    tzinfo=timezone(timedelta(hours=8)))


class TestSocialAllMarketFetch(unittest.TestCase):
    """全市场抓取口径：组合号段枚举与空结果处理，都是曾经踩过的坑。"""

    def test_empty_result_is_not_an_error(self):
        """东财命中 0 行返回 code=9201，已停用组合必须视为空而不是失败。"""
        fake = mock.Mock()
        fake.read.return_value = b'{"result":null,"success":false,"code":9201}'
        fake.__enter__ = mock.Mock(return_value=fake)
        fake.__exit__ = mock.Mock(return_value=False)
        with mock.patch("urllib.request.urlopen", return_value=fake):
            payload = social_fund_allmarket.request({"x": 1}, timeout=1)
        self.assertTrue(payload.get("empty"))
        self.assertIsNone(payload.get("result"))

    def test_real_error_still_raises(self):
        fake = mock.Mock()
        fake.read.return_value = b'{"result":null,"success":false,"code":500,"message":"boom"}'
        fake.__enter__ = mock.Mock(return_value=fake)
        fake.__exit__ = mock.Mock(return_value=False)
        with mock.patch("urllib.request.urlopen", return_value=fake):
            with mock.patch("time.sleep"):
                with self.assertRaises(RuntimeError):
                    social_fund_allmarket.request({"x": 1}, timeout=1, retries=2)

    def test_fund_code_range_covers_110_and_410_to_418(self):
        """一一零组合与四一零~四一八组合曾因逐位中文映射被漏抓。"""
        codes = {"%s%02d" % (p, s) for p in social_fund_allmarket.FUND_CODE_PREFIXES
                 for s in social_fund_allmarket.FUND_CODE_RANGE}
        for expected in ("70010110", "70010410", "70010418"):
            self.assertIn(expected, codes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
