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

from monitor import action_map, jev_questions, report_writer, session_guard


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


def _dt(y, m, d, hh, mm):
    from datetime import datetime, timezone, timedelta
    return datetime(y, m, d, hh, mm,
                    tzinfo=timezone(timedelta(hours=8)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
