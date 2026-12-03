"""DAILY 2% 전략 계산 — 기술 명세 10절의 인수 테스트(T01~T14, T18, T22)와
지표·달력·부트스트랩·승인 게이트."""

import datetime as dt
import unittest

from autotrader import daily2 as d2


def rising(n=60, start=100.0, step=1.0):
    return [start + step * i for i in range(n)]


def features(z=1, **override):
    base = {k: {"trends": [z, z, z, z], "gap": z, "vw": z}
            for k in d2.FEATURE_TICKERS}
    base.update(override)
    return base


def etf(close=50.0, vwap=49.5, rsi=60.0, atr=0.3):
    return {"close": close, "vwap": vwap, "rsi": rsi, "atr": atr}


class RegimeTest(unittest.TestCase):
    def test_t01_bullish_alignment_with_positive_slope(self):
        self.assertEqual(d2.regime(rising()), 1)

    def test_t02_bearish_alignment_with_negative_slope(self):
        self.assertEqual(d2.regime(rising(step=-1.0, start=200.0)), -1)

    def test_t03_flat_or_too_few_days_means_no_trade(self):
        self.assertEqual(d2.regime([100.0] * 60), 0)          # MA 동률
        self.assertEqual(d2.regime(rising(54)), 0)            # 54일
        self.assertEqual(d2.regime(rising(55)), 1)

    def test_mixed_alignment_is_sideways(self):
        closes = rising(55) + [120.0] * 5                     # 최근 급락
        self.assertEqual(d2.regime(closes), 0)


class SignalTest(unittest.TestCase):
    def test_t06_all_conditions_met(self):
        self.assertEqual(d2.signal(1, features(1), etf()), "SOXL")
        self.assertEqual(d2.signal(-1, features(-1), etf()), "SOXS")

    def test_sideways_or_missing_data_gives_nothing(self):
        self.assertIsNone(d2.signal(0, features(1), etf()))
        self.assertIsNone(d2.signal(1, features(1, AMD=None), etf()))
        self.assertIsNone(d2.signal(1, features(1), None))

    def test_t04_one_soxx_timeframe_disagrees(self):
        f = features(1, SOXX={"trends": [1, 1, -1, 1], "gap": 1, "vw": 1})
        self.assertIsNone(d2.signal(1, f, etf()))

    def test_t05_only_two_of_five_agree(self):
        off = {"trends": [-1, 1, 1, 1], "gap": 1, "vw": 1}
        f = features(1, NVDA=off, AMD=off, AVGO=off)          # SOXX·QQQ만 동조
        self.assertIsNone(d2.signal(1, f, etf()))
        f = features(1, AMD=off, AVGO=off)                    # 3개 동조
        self.assertEqual(d2.signal(1, f, etf()), "SOXL")

    def test_gap_and_vwap_of_soxx_and_qqq_must_agree(self):
        for field in ("gap", "vw"):
            bad = {"trends": [1, 1, 1, 1], "gap": 1, "vw": 1, field: -1}
            self.assertIsNone(d2.signal(1, features(1, QQQ=bad), etf()))
            self.assertEqual(d2.signal(1, features(1, NVDA=bad), etf()), "SOXL")

    def test_t07_rsi_bounds_are_inclusive(self):
        self.assertEqual(d2.signal(1, features(1), etf(rsi=50.0)), "SOXL")
        self.assertEqual(d2.signal(1, features(1), etf(rsi=70.0)), "SOXL")

    def test_t08_rsi_just_outside_is_rejected(self):
        self.assertIsNone(d2.signal(1, features(1), etf(rsi=49.99)))
        self.assertIsNone(d2.signal(1, features(1), etf(rsi=70.01)))

    def test_t09_close_equal_to_vwap_is_rejected(self):
        self.assertIsNone(d2.signal(1, features(1), etf(close=50.0, vwap=50.0)))

    def test_explain_marks_each_condition(self):
        states = {c["name"]: c["state"]
                  for c in d2.explain(1, features(1), etf(rsi=75.0))}
        self.assertEqual(states["SOXX 국면"], d2.PASS)
        self.assertEqual(states["ETF RSI 50~70"], d2.FAIL)
        self.assertEqual(states["ETF 종가 > VWAP"], d2.PASS)
        missing = d2.explain(1, features(1, AVGO=None), etf())
        self.assertEqual(missing[1]["state"], d2.UNKNOWN)
        self.assertIn("AVGO", missing[1]["detail"])
        self.assertEqual(d2.explain(0, {}, None)[0]["state"], d2.FAIL)


class SizingTest(unittest.TestCase):
    def test_t10_v5a_weight_from_atr(self):
        self.assertEqual(d2.weight(0.5, 100.0, "STR-V5A"), 1.0)    # 0.5%
        self.assertEqual(d2.weight(1.0, 100.0, "STR-V5A"), 0.5)    # 1%
        self.assertEqual(d2.weight(1.5, 100.0, "STR-V5A"), 0.25)
        self.assertEqual(d2.weight(2.0, 100.0, "STR-V5A"), 0.25)   # 최소 25%
        self.assertEqual(d2.weight(2.0, 100.0, "STR-V4A"), 1.0)
        with self.assertRaises(ValueError):
            d2.weight(1.0, 0.0, "STR-V5A")

    def test_integer_quantity_never_exceeds_cash(self):
        qty = d2.order_qty(4900.0, 4900.0, 0.5, 54.37)
        self.assertEqual(qty, 45)
        self.assertLessEqual(qty * 54.37 * (1 + d2.FEE), 2450.0)
        self.assertEqual(d2.order_qty(100.0, 4900.0, 1.0, 54.37), 1)
        self.assertEqual(d2.order_qty(4900.0, 4900.0, 1.0, 9000.0), 0)

    def test_t11_thresholds_from_fill_price(self):
        levels = d2.thresholds(100.0, 1.0, f=.0007, s=0)
        self.assertAlmostEqual(levels["target_trigger"], 102.1429, places=4)
        self.assertAlmostEqual(levels["stop_trigger"], 98.1373, places=4)

    def test_net_return_at_the_triggers_is_plus_and_minus_two_percent(self):
        levels = d2.thresholds(54.0, 1.0)
        self.assertAlmostEqual(levels["target_trigger"] / levels["conv"] - 1, .02)
        self.assertAlmostEqual(levels["stop_trigger"] / levels["conv"] - 1, -.02)

    def test_t12_second_trade_risk_shrinks_with_the_day_loss(self):
        self.assertAlmostEqual(d2.thresholds(100.0, 1.0, .99)["risk"], 0.010101,
                               places=6)
        self.assertAlmostEqual(d2.thresholds(100.0, 0.5, .99)["risk"], 0.02)

    def test_t22_no_entry_once_the_day_hit_two_percent(self):
        for equity in (.98, .9799, 1.02, 1.05):
            self.assertIsNone(d2.thresholds(100.0, 1.0, equity))
        self.assertIsNotNone(d2.thresholds(100.0, 1.0, 1.0199))


def bar(o, h, l, c):
    return {"o": o, "h": h, "l": l, "c": c}


class ExitReplayTest(unittest.TestCase):
    TP, SL = 102.0, 98.0

    def test_target_stop_and_session_end(self):
        up = [bar(100, 101, 99.5, 100.5), bar(100.5, 102.5, 100.4, 102.2)]
        self.assertEqual(d2.simulate_exit(up, self.TP, self.SL), (102.0, "익절", 1))
        down = [bar(100, 100.2, 97.5, 98.5)]
        self.assertEqual(d2.simulate_exit(down, self.TP, self.SL), (98.0, "손절", 0))
        gap = [bar(97.0, 97.5, 96.0, 97.2)]
        self.assertEqual(d2.simulate_exit(gap, self.TP, self.SL), (97.0, "손절", 0))
        flat = [bar(100, 100.5, 99.5, 100.1), bar(100.1, 100.4, 99.8, 100.3)]
        self.assertEqual(d2.simulate_exit(flat, self.TP, self.SL),
                         (100.3, "세션 종료", 1))

    def test_t13_both_touched_in_one_bar_is_a_stop(self):
        both = [bar(100, 102.5, 97.5, 101)]
        for mode in ("LEGACY_REPLAY", "FIXED"):
            self.assertEqual(d2.simulate_exit(both, self.TP, self.SL, mode)[1],
                             "손절")

    def test_t14_gap_above_target_differs_between_modes(self):
        gap_up = [bar(103.0, 103.5, 97.5, 99.0)]       # 시가 익절가 이상, 저가 손절가 이하
        self.assertEqual(d2.simulate_exit(gap_up, self.TP, self.SL,
                                          "LEGACY_REPLAY"), (98.0, "손절", 0))
        self.assertEqual(d2.simulate_exit(gap_up, self.TP, self.SL, "FIXED"),
                         (102.0, "익절", 0))


class IndicatorTest(unittest.TestCase):
    def test_wilder_rsi(self):
        self.assertIsNone(d2.wilder_rsi([1.0] * 14))              # 14봉은 부족
        self.assertEqual(d2.wilder_rsi([1.0] * 15), 50.0)         # 변화 없음
        self.assertEqual(d2.wilder_rsi([float(i) for i in range(15)]), 100.0)
        closes = [100.0]
        for i in range(14):
            closes.append(closes[-1] + (0.3 if i % 2 else -0.2))
        self.assertAlmostEqual(d2.wilder_rsi(closes), 60.0)       # 이익 0.15 / 손실 0.10

    def test_wilder_atr_skips_the_first_bars_own_range(self):
        bars = [{"h": 10.5, "l": 9.5, "c": 10.0}] * 15
        self.assertAlmostEqual(d2.wilder_atr(bars), 1.0)
        self.assertIsNone(d2.wilder_atr(bars[:14]))
        wide_first = [{"h": 50.0, "l": 1.0, "c": 10.0}] + bars[1:]
        self.assertAlmostEqual(d2.wilder_atr(wide_first), 1.0)    # 첫 봉 폭은 안 센다

    def test_vwap_uses_bar_vwap_or_typical_price(self):
        bars = [{"h": 11, "l": 9, "c": 10, "v": 100}, {"h": 21, "l": 19, "c": 20, "v": 300}]
        self.assertAlmostEqual(d2.vwap(bars), (10 * 100 + 20 * 300) / 400)
        self.assertAlmostEqual(d2.vwap([dict(bars[0], vw=10.5)]), 10.5)
        self.assertIsNone(d2.vwap([dict(bars[0], v=0)]))

    def test_trends_need_the_exact_bars(self):
        bars = [{"m": m, "c": 100 + m / 100} for m in range(480, 645, 5)]
        self.assertEqual(d2.trends(bars, 645), [1, 1, 1, 1])
        holed = [b for b in bars if b["m"] != 610]                # 30분 전 봉 없음
        self.assertIsNone(d2.trends(holed, 645))
        self.assertIsNone(d2.trends(bars, 650))                   # 직전 봉 없음


class CalendarTest(unittest.TestCase):
    def test_t18_holidays_and_early_closes(self):
        holidays_2026 = {dt.date(2026, m, d) for m, d in (
            (1, 1), (1, 19), (2, 16), (4, 3), (5, 25), (6, 19), (7, 3), (9, 7),
            (11, 26), (12, 25))}
        self.assertEqual(d2.us_holidays(2026), holidays_2026)
        self.assertFalse(d2.is_trading_day(dt.date(2026, 11, 26)))
        self.assertFalse(d2.is_trading_day(dt.date(2026, 12, 5)))      # 토요일
        self.assertTrue(d2.is_trading_day(dt.date(2026, 12, 3)))
        self.assertFalse(d2.is_trading_day(dt.date(2026, 12, 3),
                                           [dt.date(2026, 12, 3)]))    # 임시 휴장
        self.assertEqual(d2.close_minute(dt.date(2026, 11, 27)), 780)
        self.assertEqual(d2.close_minute(dt.date(2026, 7, 2)), 780)
        self.assertEqual(d2.close_minute(dt.date(2026, 12, 3)), 960)

    def test_observed_holidays(self):
        self.assertIn(dt.date(2027, 7, 5), d2.us_holidays(2027))       # 7/4 일요일
        self.assertIn(dt.date(2027, 12, 24), d2.us_holidays(2027))     # 12/25 토요일
        self.assertNotIn(dt.date(2021, 12, 31), d2.us_holidays(2021))  # 1/1 토요일
        self.assertNotIn(dt.date(2022, 1, 1), d2.us_holidays(2022))

    def test_sessions(self):
        self.assertEqual(d2.session_of(405), "pre")
        self.assertEqual(d2.session_of(569), "pre")
        self.assertEqual(d2.session_of(570), "regular")
        self.assertEqual(d2.session_of(959), "regular")
        self.assertEqual(d2.session_of(960), "")
        self.assertEqual(d2.session_of(800, close=780), "")           # 조기폐장 뒤
        self.assertEqual(d2.session_of(200), "")


class ValidationTest(unittest.TestCase):
    def test_bootstrap_is_reproducible_and_bounded(self):
        r = [0.0] * 18 + [0.02, -0.01] * 6
        a = d2.block_bootstrap(r, 5, reps=500)
        self.assertEqual(a, d2.block_bootstrap(r, 5, reps=500))
        self.assertNotEqual(a, d2.block_bootstrap(r, 5, reps=500, seed=1))
        low, mid, high = a["quantiles"]
        self.assertLessEqual(low, mid)
        self.assertLessEqual(mid, high)
        self.assertLessEqual(a["mdd_p05"], 0.0)
        self.assertTrue(0 <= a["loss_prob"] <= 1)

    def test_bootstrap_rejects_bad_samples(self):
        with self.assertRaises(ValueError):
            d2.block_bootstrap([0.01] * 4, 5)
        with self.assertRaises(ValueError):
            d2.block_bootstrap([0.01, float("nan")] * 5, 5)

    def test_all_zero_days_have_no_loss_and_no_drawdown(self):
        out = d2.block_bootstrap([0.0] * 30, 10, reps=200)
        self.assertEqual(out["quantiles"], [0.0, 0.0, 0.0])
        self.assertEqual((out["loss_prob"], out["mdd_p05"]), (0.0, 0.0))

    def test_gate_stays_unmet_without_enough_evidence(self):
        gate = {g["name"]: g["state"] for g in d2.approval_gate([], [])}
        self.assertEqual(gate["거래 30회 이상"], d2.FAIL)
        self.assertEqual(gate["독립 표본(240거래일) 검증"], d2.UNKNOWN)
        trades = [{"ret": .02, "account_ret": .01, "reason": "익절"}] * 30
        gate = {g["name"]: g["state"]
                for g in d2.approval_gate(trades, [0.01] * 30)}
        self.assertEqual(gate["거래 30회 이상"], d2.PASS)
        self.assertEqual(gate["목표 도달률 60% 이상"], d2.PASS)
        self.assertEqual(gate["블록 부트스트랩 손실 확률 10% 이하"], d2.PASS)
        # 숫자가 좋아도 독립 표본 검증은 프로그램이 대신 통과시키지 않는다
        self.assertEqual(gate["독립 표본(240거래일) 검증"], d2.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
