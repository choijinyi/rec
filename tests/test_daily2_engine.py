"""DAILY 2% 모의매매 엔진: 후보 시각 평가 → 모의 진입 → 익절·손절·세션 종료.
증권사 주문은 한 건도 내지 않는다. 데이터가 없거나 오래되면 진입하지 않는다."""

import datetime as dt
import json
import os
import tempfile
import unittest

from autotrader import daily2 as d2
from autotrader.daily2_engine import (
    Daily2Engine, StaleData, detect_clock, et_now, minute_label, to_day_bars,
)

DAY = dt.date(2026, 12, 1)            # 화요일, 겨울(ET = UTC-5, 한국 = ET+14시간)


def utc(minute, second=0, day=DAY):
    """그날 ET 분 → UTC."""
    return (dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc)
            + dt.timedelta(minutes=minute + 300, seconds=second))


def stamp(minute, day=DAY, offset=14):
    """ET 분 → 키움 분봉 시각 문자열(기본: 한국 시각)."""
    t = dt.datetime(day.year, day.month, day.day) + dt.timedelta(
        minutes=minute, hours=offset)
    return t.strftime("%Y%m%d%H%M%S")


def trend_rows(upto, base=100.0, step=0.05, start=240, offset=14, direction=1):
    """04:00부터 upto 분까지 꾸준히 오르는(내리는) 5분봉."""
    rows, close = [], base
    for minute in range(start, upto + 1, 5):
        new = close + direction * step
        rows.append({"t": stamp(minute, offset=offset), "o": close,
                     "h": max(close, new) + 0.02, "l": min(close, new) - 0.02,
                     "c": new, "v": 1000.0})
        close = new
    return rows


def etf_rows(upto, base=50.0, start=570, offset=14):
    """세션 시작부터 지그재그로 오르는 ETF 봉 (RSI 약 60, 종가 > VWAP)."""
    rows, close = [], base
    for i, minute in enumerate(range(start, upto + 1, 5)):
        new = close + (-0.2 if i % 2 else 0.3)
        rows.append({"t": stamp(minute, offset=offset), "o": close,
                     "h": max(close, new) + 0.05, "l": min(close, new) - 0.05,
                     "c": new, "v": 5000.0})
        close = new
    return rows


def daily_rows(n=60, last=100.0, step=1.0, before=DAY):
    rows, day = [], before
    while len(rows) < n:
        day -= dt.timedelta(days=1)
        if day.weekday() < 5:
            rows.append({"d": day.strftime("%Y%m%d"),
                         "c": last - step * len(rows)})
    return rows[::-1]


class FakeAPI:
    def __init__(self, minute=645, regime=1):
        self.minute = minute
        self.regime = regime
        self.price = {"SOXL": 50.6, "SOXS": 50.6}
        self.minute_calls = []
        self.daily_calls = []
        self.drop = {}                 # code -> 빼 버릴 ET 분
        self.rows = None               # 직접 넣는 분봉

    def daily_bars(self, code, count=80):
        self.daily_calls.append(code)
        # 전일 종가를 오늘 04:00 시가(100)보다 낮게(하락장은 높게) 두어 갭을 만든다
        return daily_rows(last=100.0 - 0.5 * self.regime,
                          step=1.0 * self.regime if code == "SOXX" else 0.1)

    def minute_bars(self, code, scope=1, count=90):
        self.minute_calls.append((code, scope))
        if self.rows is not None:
            return self.rows[code]
        session_start = 240 if self.minute < 570 else 570
        if code in d2.ETFS:
            rows = etf_rows(self.minute, start=session_start)
        else:
            rows = trend_rows(self.minute, direction=self.regime)
        gone = self.drop.get(code)
        return [r for r in rows if r["t"] != stamp(gone)] if gone else rows

    def current_price(self, code):
        return self.price[code]

    def send_market_order(self, *args, **kwargs):      # 모의매매는 주문하지 않는다
        raise AssertionError("DAILY 2% 모의매매가 증권사 주문을 냈다")


def make(api=None, minute=645, second=20, **kw):
    api = api or FakeAPI(minute)
    clock = {"now": utc(minute, second)}
    kw.setdefault("base_capital", 4900.0)
    engine = Daily2Engine(api=api, utc_clock=lambda: clock["now"], **kw)
    engine._clock = clock
    return engine, api


def at(engine, minute, second=20, day=DAY):
    engine._clock["now"] = utc(minute, second, day)
    engine.step()


class ClockTest(unittest.TestCase):
    def test_et_conversion_follows_daylight_saving(self):
        winter = dt.datetime(2026, 12, 1, 15, 45, tzinfo=dt.timezone.utc)
        summer = dt.datetime(2026, 7, 1, 14, 45, tzinfo=dt.timezone.utc)
        self.assertEqual(et_now(winter).strftime("%H:%M"), "10:45")
        self.assertEqual(et_now(summer).strftime("%H:%M"), "10:45")
        self.assertEqual(minute_label(645, winter), "10:45 ET (한국 00:45)")
        self.assertEqual(minute_label(645, summer), "10:45 ET (한국 23:45)")

    def test_detects_korean_or_eastern_bar_times(self):
        now = utc(645, 20)
        korea = {"QQQ": trend_rows(645)}
        eastern = {"QQQ": trend_rows(645, offset=0)}
        self.assertEqual(detect_clock(korea, now), (9, 0))
        self.assertEqual(detect_clock(eastern, now), (-5, 0))
        for rows, (offset, shift) in ((korea, (9, 0)), (eastern, (-5, 0))):
            bars = to_day_bars(rows["QQQ"], offset, shift, DAY)
            self.assertEqual((bars[0]["m"], bars[-1]["m"]), (240, 645))

    def test_detects_bars_labelled_with_their_end_time(self):
        rows = [dict(r, t=stamp(m + 5)) for r, m in
                zip(trend_rows(645), range(240, 650, 5))]
        offset, shift = detect_clock({"QQQ": rows}, utc(645, 20))
        self.assertEqual((offset, shift), (9, 5))
        self.assertEqual(to_day_bars(rows, offset, shift, DAY)[-1]["m"], 645)

    def test_old_bars_are_rejected(self):
        with self.assertRaises(StaleData):
            detect_clock({"QQQ": trend_rows(600)}, utc(645, 20))    # 45분 전이 끝
        with self.assertRaises(StaleData):
            detect_clock({"QQQ": []}, utc(645))

    def test_broken_bars_are_dropped(self):
        rows = trend_rows(260)
        rows[1] = dict(rows[1], h=rows[1]["l"] - 1)                 # 고가 < 저가
        rows[2] = dict(rows[2], t=stamp(251))                       # 5분 경계 아님
        self.assertEqual([b["m"] for b in to_day_bars(rows, 9, 0, DAY)],
                         [240, 255, 260])


class EntryTest(unittest.TestCase):
    def test_signal_opens_a_paper_position_without_any_broker_order(self):
        engine, api = make()
        engine.step()
        pos = engine.position
        self.assertEqual(pos["ticker"], "SOXL")
        self.assertAlmostEqual(pos["entry"], 50.6 * 1.001)
        self.assertEqual(pos["weight"], 0.5)                 # ATR/가격 약 0.7%
        self.assertEqual(pos["qty"], d2.order_qty(4900, 4900, 0.5, pos["entry"]))
        self.assertAlmostEqual(pos["tp"] / pos["conv"] - 1, 0.02)
        self.assertAlmostEqual(pos["sl"] / pos["conv"] - 1, -0.02)
        self.assertEqual(engine.last_eval["ticker"], "SOXL")
        self.assertTrue(all(c["state"] == d2.PASS
                            for c in engine.last_eval["checks"]))
        self.assertEqual(len(engine.last_eval["signal_id"]), 16)
        self.assertEqual(sorted({c for c, _ in api.minute_calls}),
                         sorted(d2.TICKERS))
        self.assertTrue(all(scope == 5 for _, scope in api.minute_calls))

    def test_bearish_regime_trades_the_inverse_etf(self):
        engine, api = make(FakeAPI(645, regime=-1))
        engine.step()
        self.assertEqual(engine.position["ticker"], "SOXS")

    def test_v4a_uses_full_weight(self):
        engine, api = make(version="STR-V4A")
        engine.step()
        self.assertEqual(engine.position["weight"], 1.0)
        self.assertEqual(engine.position["qty"],
                         d2.order_qty(4900, 4900, 1.0, 50.6 * 1.001))

    def test_sideways_regime_trades_nothing_but_is_still_recorded(self):
        engine, api = make(FakeAPI(645, regime=0))
        engine.step()
        self.assertIsNone(engine.position)
        self.assertEqual(engine.last_eval["checks"][0]["detail"], "횡보")
        self.assertEqual(sorted({c for c, _ in api.minute_calls}),
                         sorted(d2.TICKERS))                 # 분석용으로 7종목 모두
        self.assertEqual(len(engine.evals), 1)
        self.assertEqual(set(engine.evals[0]) - {"date", "minute", "session"},
                         {"strict", "adventure"})

    def test_waits_fifteen_seconds_for_the_last_bar(self):
        engine, api = make(second=5)
        engine.step()
        self.assertIsNone(engine.last_eval)
        at(engine, 645, 16)
        self.assertIsNotNone(engine.position)

    def test_a_candidate_is_evaluated_only_once(self):
        engine, api = make(FakeAPI(645, regime=0))
        engine.step()
        calls = len(api.daily_calls)
        at(engine, 646)
        at(engine, 647)
        self.assertEqual(len(api.daily_calls), calls)

    def test_no_evaluation_outside_the_candidate_window(self):
        engine, api = make(FakeAPI(650), minute=650)
        engine.step()
        self.assertIsNone(engine.last_eval)

    def test_ten_o_clock_has_too_few_bars_for_the_etf(self):
        engine, api = make(FakeAPI(600), minute=600)
        for second in (20, 55):
            at(engine, 600, second)
        at(engine, 601, 30)
        self.assertIsNone(engine.position)
        states = {c["name"]: c["state"] for c in engine.last_eval["checks"]}
        self.assertEqual(states["ETF 종가 > VWAP · RSI 50~70"], d2.UNKNOWN)

    def test_premarket_candidate_can_enter(self):
        engine, api = make(FakeAPI(405), minute=405)
        engine.step()
        self.assertEqual(engine.position["session"], "pre")


class DataGuardTest(unittest.TestCase):
    def test_missing_bar_blocks_the_entry_and_is_retried_three_times(self):
        api = FakeAPI(645)
        api.drop = {"NVDA": 610}                             # 30분 전 봉이 없다
        engine, _ = make(api)
        engine.step()
        self.assertIsNone(engine.position)
        self.assertIn("NVDA", engine.last_eval["checks"][1]["detail"])
        self.assertIn("다시 확인", engine.last_eval["reason"])
        first = len(api.minute_calls)
        at(engine, 645, 30)                                  # 30초가 안 지났다
        self.assertEqual(len(api.minute_calls), first)
        at(engine, 645, 55)
        at(engine, 646, 30)
        self.assertEqual(len(api.minute_calls), first * 3)
        at(engine, 647, 10)
        self.assertEqual(len(api.minute_calls), first * 3)   # 세 번 보고 접는다
        self.assertIsNone(engine.position)

    def test_retry_enters_once_the_bar_arrives(self):
        api = FakeAPI(645)
        api.drop = {"NVDA": 640}                             # 직전 봉이 아직 없다
        engine, _ = make(api)
        engine.step()
        self.assertIsNone(engine.position)
        api.drop = {}
        at(engine, 645, 55)
        self.assertEqual(engine.position["ticker"], "SOXL")

    def test_gap_needs_the_four_o_clock_bar_unless_configured(self):
        api = FakeAPI(645)
        api.drop = {"SOXX": 240}
        engine, _ = make(api)
        engine.step()
        self.assertIsNone(engine.position)
        relaxed, _ = make(api, gap_open="first")
        relaxed.step()
        self.assertEqual(relaxed.position["ticker"], "SOXL")

    def test_stale_minute_data_blocks_the_entry(self):
        api = FakeAPI(600)                                   # 봉이 10:00에서 멈췄다
        engine, _ = make(api, minute=645)
        engine.step()
        self.assertIsNone(engine.position)
        self.assertIn("시세를 믿을 수 없어", engine.last_eval["reason"])

    def test_old_daily_bars_block_the_entry(self):
        api = FakeAPI(645)
        api.daily_bars = lambda code, count=80: daily_rows(
            before=DAY - dt.timedelta(days=20))
        engine, _ = make(api)
        engine.step()
        self.assertIsNone(engine.position)
        self.assertIn("일봉이 오래됐다", engine.last_eval["reason"])

    def test_api_failure_blocks_the_entry(self):
        api = FakeAPI(645)

        def broken(code, scope=1, count=90):
            raise RuntimeError("1632")
        api.minute_bars = broken
        engine, _ = make(api)
        engine.step()
        self.assertIsNone(engine.position)
        self.assertIn("시세 조회 실패", engine.last_eval["reason"])


class ExitTest(unittest.TestCase):
    def entered(self, **kw):
        engine, api = make(**kw)
        engine.step()
        return engine, api, engine.position

    def test_target_books_two_percent_net(self):
        engine, api, pos = self.entered()
        api.price["SOXL"] = pos["tp"] - 0.01
        at(engine, 650)
        self.assertIsNotNone(engine.position)
        api.price["SOXL"] = pos["tp"] + 0.05
        at(engine, 655)
        trade = engine.trades[-1]
        self.assertIsNone(engine.position)
        self.assertEqual(trade["reason"], "익절")
        self.assertAlmostEqual(trade["ret"], 0.02)
        self.assertAlmostEqual(engine.equity, 4900 + trade["pnl"])
        self.assertAlmostEqual(trade["pnl"],
                               pos["qty"] * pos["entry"] * (1 + d2.FEE) * 0.02)

    def test_stop_uses_the_price_actually_seen(self):
        engine, api, pos = self.entered()
        api.price["SOXL"] = pos["sl"] - 0.5                  # 갭으로 더 내려갔다
        at(engine, 650)
        trade = engine.trades[-1]
        self.assertEqual(trade["reason"], "손절")
        self.assertLess(trade["ret"], -0.02)

    def test_regular_session_position_is_closed_before_the_bell(self):
        engine, api, pos = self.entered()
        at(engine, 957)
        self.assertIsNotNone(engine.position)
        at(engine, 958)                                      # 종료 2분 전
        self.assertEqual(engine.trades[-1]["reason"], "세션 종료")

    def test_premarket_position_is_closed_before_the_open(self):
        engine, api, pos = self.entered(api=FakeAPI(405), minute=405)
        at(engine, 568)
        self.assertEqual(engine.trades[-1]["reason"], "세션 종료")
        self.assertEqual(engine.trades[-1]["session"], "pre")

    def test_position_never_carries_over_to_the_next_day(self):
        engine, api, pos = self.entered()
        at(engine, 300, day=DAY + dt.timedelta(days=1))
        self.assertIsNone(engine.position)
        self.assertEqual(engine.trades[-1]["reason"], "세션 종료")

    def test_quote_failure_keeps_the_position(self):
        engine, api, pos = self.entered()

        def broken(code):
            raise RuntimeError("1632")
        api.current_price = broken
        at(engine, 650)
        self.assertIsNotNone(engine.position)
        self.assertIn("시세를 받지 못했다", engine.status)


class LimitTest(unittest.TestCase):
    def test_one_trade_per_session_and_two_per_day(self):
        api = FakeAPI(405)
        engine, _ = make(api, minute=405)
        engine.step()                                        # 프리마켓 1회
        api.price["SOXL"] = engine.position["tp"] * 0.999
        at(engine, 440)
        api.minute = 450
        at(engine, 450)                                      # 같은 세션 후보
        self.assertIsNotNone(engine.position)                # 아직 보유 중
        at(engine, 568)                                      # 세션 종료 청산
        self.assertEqual(engine.day["trades"], 1)
        api.minute = 645
        at(engine, 645)                                      # 정규장 1회
        self.assertEqual(engine.day["trades"], 2)
        at(engine, 958)
        api.minute = 690
        engine.evaluated.clear()
        at(engine, 690)
        self.assertIsNone(engine.position)
        self.assertIn("세션당 1회", engine.last_eval["reason"])

    def test_no_new_entry_after_the_day_reached_two_percent(self):
        engine, api = make()
        engine.day = {"date": DAY.isoformat(), "start_equity": 5000.0,
                      "trades": 1, "sessions": ["pre"]}       # 오늘 -2%
        engine.step()
        self.assertIsNone(engine.position)
        self.assertIn("±2%", engine.last_eval["reason"])

    def test_second_trade_tightens_the_stop(self):
        engine, api = make(version="STR-V4A")
        engine.day = {"date": DAY.isoformat(), "start_equity": 4900 / .99,
                      "trades": 1, "sessions": ["pre"]}       # 오늘 -1%
        engine.step()
        self.assertAlmostEqual(engine.position["risk"], 0.010101, places=5)

    def test_holiday_and_weekend_do_nothing(self):
        for day in (dt.date(2026, 11, 26), dt.date(2026, 12, 5)):
            engine, api = make()
            at(engine, 645, day=day)
            self.assertEqual(api.daily_calls, [])
            self.assertEqual(engine.status, "휴장일")

    def test_early_close_day_blocks_new_entries(self):
        day = dt.date(2026, 11, 27)
        api = FakeAPI(645)
        api.minute_bars = lambda code, scope=1, count=90: [
            dict(r, t=stamp(m, day)) for r, m in zip(
                etf_rows(645) if code in d2.ETFS else trend_rows(645),
                range(570 if code in d2.ETFS else 240, 650, 5))]
        api.daily_bars = lambda code, count=80: daily_rows(
            last=99.5, step=1.0 if code == "SOXX" else 0.1, before=day)
        engine, _ = make(api)
        at(engine, 645, day=day)
        self.assertIsNone(engine.position)
        self.assertIn("조기폐장", engine.last_eval["reason"])
        at(engine, 800, day=day)                             # 13:00 이후는 장외
        self.assertIn("장외", engine.status)


class ControlTest(unittest.TestCase):
    def test_halt_blocks_entries_but_keeps_protecting_the_position(self):
        engine, api = make()
        engine.step()
        engine.halt(True)
        api.price["SOXL"] = engine.position["tp"] + 0.1
        at(engine, 650)
        self.assertEqual(engine.trades[-1]["reason"], "익절")     # 보호는 계속

        halted, api2 = make()
        halted.halt(True)
        halted.step()
        self.assertIsNone(halted.position)
        self.assertIn("긴급정지", halted.last_eval["reason"])

    def test_flatten_is_a_separate_explicit_action(self):
        engine, api = make()
        engine.step()
        engine.flatten()
        at(engine, 650)
        self.assertEqual(engine.trades[-1]["reason"], "전량 청산")
        self.assertFalse(engine.halted)

    def test_live_mode_is_locked(self):
        with self.assertRaisesRegex(PermissionError, "잠겨"):
            Daily2Engine(api=FakeAPI(), mode="LIVE")
        with self.assertRaises(ValueError):
            Daily2Engine(api=FakeAPI(), base_capital=1000, version="STR-V9")
        for capital in (None, 0, -5):                   # 기준 원금은 직접 넣어야 한다
            with self.assertRaisesRegex(ValueError, "기준 원금"):
                Daily2Engine(api=FakeAPI(), base_capital=capital)
        with self.assertRaises(ValueError):
            Daily2Engine(api=FakeAPI(), base_capital=1000, profile="wild")

    def test_state_and_journal_survive_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "state.json")
            journal = os.path.join(tmp, "journal.jsonl")
            engine, api = make(state_path=state, journal_path=journal)
            engine.step()
            self.assertIsNotNone(engine.position)
            again, _ = make(api, minute=650, state_path=state,
                            journal_path=journal)
            self.assertTrue(again.restore_state())
            self.assertEqual(again.position["ticker"], "SOXL")
            api.price["SOXL"] = again.position["tp"] + 0.1
            again.step()
            self.assertEqual(again.trades[-1]["reason"], "익절")
            with open(journal, encoding="utf-8") as f:
                kinds = [json.loads(line)["kind"] for line in f]
            self.assertEqual(kinds[:3], ["signal", "entry", "exit"])
            self.assertEqual(kinds[3:], ["signal_outcome"] * 2)   # 두 조건의 신호 추적
            other, _ = make(api, version="STR-V4A", state_path=state)
            self.assertFalse(other.restore_state())              # 버전이 다르면 새로
            self.assertEqual(other.equity, 4900.0)

    def test_snapshot_reports_status_and_locked_gate(self):
        engine, api = make()
        engine.step()
        snap = engine.snapshot()
        self.assertEqual((snap["mode"], snap["version"]), ("PAPER", "STR-V5A"))
        self.assertEqual(snap["position"]["ticker"], "SOXL")
        self.assertIn("잠겨", snap["live_lock"])
        self.assertTrue(any(g["state"] == d2.UNKNOWN for g in snap["gate"]))
        self.assertEqual(snap["next"], "11:30 ET (한국 01:30)")   # 10:45는 끝났다
        gate = {g["name"]: g["state"] for g in snap["gate"]}
        self.assertEqual(gate["순수익이 양수"], d2.UNKNOWN)        # 끝난 거래일이 없다
        json.dumps(snap)                                     # 화면으로 보낼 수 있다

    def test_daily_returns_include_days_without_trades(self):
        engine, api = make(FakeAPI(645, regime=0))
        engine.step()
        at(engine, 645, day=DAY + dt.timedelta(days=1))
        at(engine, 645, day=DAY + dt.timedelta(days=2))
        self.assertEqual(engine.daily, {"2026-12-01": 0.0, "2026-12-02": 0.0})


class AdventureRuleTest(unittest.TestCase):
    """모험적 조건: 문서 기준보다 느슨하다 — 별도 버전으로 기록한다."""

    def loose(self, z=1, **override):
        base = {k: {"trends": [z, z, z, z], "gap": z, "vw": z}
                for k in d2.FEATURE_TICKERS}
        base.update(override)
        return base

    ETF = {"close": 50.0, "vwap": 49.5, "rsi": 60.0, "atr": 0.3}

    def test_regime_only_compares_ma5_with_ma20(self):
        mixed = [100.0 + i for i in range(55)] + [120.0] * 5     # 정배열은 아니다
        self.assertEqual(d2.regime(mixed), 0)
        self.assertEqual(d2.regime_adventure(mixed), -1)         # MA5 < MA20
        self.assertEqual(d2.regime_adventure([100.0 + i for i in range(30)]), 1)
        self.assertEqual(d2.regime_adventure([100.0] * 30), 0)
        self.assertEqual(d2.regime_adventure([1.0, 2.0]), 0)

    def test_all_conditions(self):
        self.assertEqual(d2.signal_adventure(1, self.loose(1), self.ETF), "SOXL")
        self.assertEqual(d2.signal_adventure(-1, self.loose(-1), self.ETF), "SOXS")
        self.assertIsNone(d2.signal_adventure(0, self.loose(1), self.ETF))

    def test_three_of_four_soxx_timeframes_with_the_shortest_required(self):
        ok = {"trends": [1, 1, -1, 1], "gap": 1, "vw": 1}
        self.assertEqual(d2.signal_adventure(1, self.loose(SOXX=ok), self.ETF),
                         "SOXL")
        self.assertIsNone(d2.signal(1, self.loose(SOXX=ok), self.ETF))  # 문서 기준은 거부
        short = {"trends": [-1, 1, 1, 1], "gap": 1, "vw": 1}
        self.assertIsNone(d2.signal_adventure(1, self.loose(SOXX=short), self.ETF))
        two = {"trends": [1, 1, None, -1], "gap": 1, "vw": 1}
        self.assertIsNone(d2.signal_adventure(1, self.loose(SOXX=two), self.ETF))

    def test_two_of_five_agreeing_is_enough_and_gap_is_ignored(self):
        off = {"trends": [-1, 1, 1, 1], "gap": -1, "vw": -1}
        f = self.loose(NVDA=off, AMD=off, AVGO=off)
        self.assertEqual(d2.signal_adventure(1, f, self.ETF), "SOXL")
        gapless = dict(self.loose()["QQQ"], gap=None)
        self.assertEqual(d2.signal_adventure(1, self.loose(QQQ=gapless), self.ETF),
                         "SOXL")
        self.assertIsNone(d2.signal_adventure(1, self.loose(QQQ=off), self.ETF))

    def test_missing_data_is_unknown_and_never_a_signal(self):
        f = self.loose(QQQ=None)
        self.assertIsNone(d2.signal_adventure(1, f, self.ETF))
        states = {c["name"]: c["state"]
                  for c in d2.explain_adventure(1, f, self.ETF)}
        self.assertEqual(states["SOXX·QQQ VWAP 방향"], d2.UNKNOWN)
        self.assertIsNone(d2.signal_adventure(1, self.loose(), None))

    def test_wider_rsi_band(self):
        for rsi, expected in ((45.0, "SOXL"), (80.0, "SOXL"), (44.9, None),
                              (80.1, None)):
            self.assertEqual(
                d2.signal_adventure(1, self.loose(), dict(self.ETF, rsi=rsi)),
                expected)

    def test_ten_o_clock_uses_premarket_bars_for_rsi(self):
        rows = etf_rows(600, start=240)                 # 04:00부터 이어진 ETF 봉
        bars = to_day_bars(rows, 9, 0, DAY)
        self.assertIsNone(d2.etf_state(bars, 600))       # 문서 기준: 정규장 6봉뿐
        state = d2.etf_state_loose(bars, 600)
        self.assertIsNotNone(state)
        self.assertTrue(0 <= state["rsi"] <= 100)
        self.assertIsNone(d2.etf_state_loose(to_day_bars(
            etf_rows(600), 9, 0, DAY), 600))            # 프리마켓 봉이 없으면 불가


class AnalysisTest(unittest.TestCase):
    """분석이 목적이다: 두 조건을 매번 함께 평가하고, 신호는 따로 따라가 적는다."""

    def gapless(self, minute=645):
        api = FakeAPI(minute)
        api.drop = {"SOXX": 240}        # 04:00 봉이 없다 → 문서 기준은 갭 미확인
        return api

    def test_adventure_profile_trades_where_the_document_rule_cannot(self):
        engine, api = make(self.gapless(), profile="adventure")
        engine.step()
        self.assertEqual(engine.position["ticker"], "SOXL")
        self.assertEqual(engine.strategy_id, "STR-V5A-ADV")
        self.assertEqual(engine.last_eval["profiles"]["strict"]["ticker"], None)
        self.assertEqual(engine.last_eval["profiles"]["adventure"]["ticker"],
                         "SOXL")

    def test_other_profiles_signal_is_tracked_without_touching_the_account(self):
        engine, api = make(self.gapless())              # 문서 기준으로 운용
        for second in (20, 55):
            at(engine, 645, second)
        at(engine, 646, 30)                             # 세 번 보고 평가를 닫는다
        self.assertIsNone(engine.position)
        self.assertEqual(engine.trades, [])
        self.assertEqual([s["profile"] for s in engine.shadows], ["adventure"])
        shadow = engine.shadows[0]
        api.price["SOXL"] = shadow["tp"] - 0.3
        at(engine, 650)
        api.price["SOXL"] = shadow["entry"] - 0.4       # 잠깐 눌림
        at(engine, 655)
        api.price["SOXL"] = shadow["tp"] + 0.1
        at(engine, 660)
        self.assertEqual(engine.shadows, [])
        done = engine.signals[-1]
        self.assertEqual((done["profile"], done["reason"]), ("adventure", "익절"))
        self.assertAlmostEqual(done["ret"], 0.02)
        self.assertGreater(done["mfe"], 0.02)           # 보유 중 최대 상승
        self.assertLess(done["mae"], 0)                 # 보유 중 최대 하락
        self.assertEqual(engine.equity, 4900.0)         # 모의 계좌는 그대로

    def test_both_profiles_are_tracked_when_both_signal(self):
        engine, api = make()
        engine.step()
        self.assertEqual(sorted(s["profile"] for s in engine.shadows),
                         ["adventure", "strict"])
        self.assertIsNotNone(engine.position)
        api.price["SOXL"] = engine.position["sl"] - 0.2
        at(engine, 650)
        self.assertEqual([s["reason"] for s in engine.signals], ["손절", "손절"])
        self.assertEqual(engine.trades[-1]["reason"], "손절")
        self.assertLess(engine.trades[-1]["mae"], -0.02)

    def test_tracking_ends_with_the_session(self):
        engine, api = make(self.gapless())
        for second in (20, 55):
            at(engine, 645, second)
        at(engine, 646, 30)
        at(engine, 958)
        self.assertEqual(engine.signals[-1]["reason"], "세션 종료")

    def test_evaluation_continues_while_holding(self):
        api = FakeAPI(645)
        engine, _ = make(api)
        engine.step()
        self.assertIsNotNone(engine.position)
        api.minute = 690
        at(engine, 690)
        self.assertEqual(len(engine.evals), 2)
        self.assertIn("이미 보유 중", engine.last_eval["reason"])
        self.assertEqual(engine.day["trades"], 1)

    def test_summary_counts_signals_outcomes_and_the_condition_funnel(self):
        engine, api = make(self.gapless())
        for second in (20, 55):
            at(engine, 645, second)
        at(engine, 646, 30)
        api.price["SOXL"] = engine.shadows[0]["tp"] + 0.1
        at(engine, 650)
        summary = engine.analysis()
        adv, strict = summary["adventure"], summary["strict"]
        self.assertEqual((adv["evals"], adv["signals"], adv["tracked"], adv["tp"]),
                         (1, 1, 1, 1))
        self.assertAlmostEqual(adv["avg_ret"], 2.0)
        self.assertEqual((strict["evals"], strict["signals"], strict["tracked"]),
                         (1, 0, 0))
        funnel = {f["name"]: f for f in strict["funnel"]}
        self.assertEqual(funnel["SOXX 국면"]["pass"], 1)
        self.assertEqual(funnel["5종목 데이터"]["unknown"], 1)   # 갭을 못 구했다
        self.assertEqual(engine.snapshot()["analysis"], summary)
        self.assertIn("모험적: 신호 SOXL", engine.snapshot()["other"])

    def test_csv_export(self):
        engine, api = make()
        engine.step()
        api.price["SOXL"] = engine.position["tp"] + 0.1
        at(engine, 650)
        evals = engine.export_csv("evals").splitlines()
        self.assertTrue(evals[0].startswith("\ufeff날짜,시각(ET),세션,프로필"))
        self.assertTrue(any("문서 기준" in line and "ETF RSI 50~70" in line
                            for line in evals))
        self.assertTrue(any("모험적" in line for line in evals))
        signals = engine.export_csv("signals").splitlines()
        self.assertEqual(len(signals), 3)               # 머리글 + 두 조건의 신호
        self.assertIn("익절", signals[1])
        trades = engine.export_csv("trades").splitlines()
        self.assertEqual(len(trades), 2)
        self.assertIn("SOXL", trades[1])
        with self.assertRaises(ValueError):
            engine.export_csv("everything")

    def test_analysis_survives_a_change_of_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "state.json")
            engine, api = make(state_path=state)
            engine.step()
            api.price["SOXL"] = engine.position["tp"] + 0.1
            at(engine, 650)
            again, _ = make(api, minute=660, state_path=state,
                            profile="adventure")
            self.assertFalse(again.restore_state())     # 모의 계좌는 새로
            self.assertEqual(again.equity, 4900.0)
            self.assertEqual(len(again.evals), 1)       # 분석 기록은 이어 간다
            self.assertEqual(len(again.signals), 2)


if __name__ == "__main__":
    unittest.main()
