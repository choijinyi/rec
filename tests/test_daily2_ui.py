"""대시보드 연결: DAILY 2% 모의매매 시작·조작·상태, 실거래 잠금."""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from autotrader.webui import PAGE, AppState, Handler


class FakeClient:
    orders = []

    def __init__(self, appkey, secretkey, mock=True, market="kr"):
        self.market = market

    def daily_bars(self, code, count=80):
        return []

    def minute_bars(self, code, scope=1, count=90):
        return []

    def current_price(self, code):
        return 50.0

    def send_market_order(self, *args, **kwargs):
        FakeClient.orders.append(args)
        return "1"


def shut_down(state):
    """엔진 스레드가 끝난 뒤에 임시 폴더를 지우게 한다."""
    if state.daily2:
        state.daily2.stop()
    if state.daily2_thread:
        state.daily2_thread.join(timeout=10)


def make_state(tmp, mode="mock", extra=""):
    cfg = Path(tmp) / "config.ini"
    cfg.write_text(f"[kiwoom]\nappkey=A\nsecretkey=B\nmode={mode}\n{extra}",
                   encoding="utf-8")
    state = AppState(str(cfg))
    state.client_factory = FakeClient
    FakeClient.orders = []
    return state


class Daily2UiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.state = make_state(self.tmp)
        self.addCleanup(shut_down, self.state)

    def test_status_before_start_shows_the_live_lock(self):
        d = self.state.status()["daily2"]
        self.assertFalse(d["running"])
        self.assertIn("잠겨", d["live_lock"])

    def test_start_runs_a_paper_engine(self):
        self.assertEqual(self.state.daily2_start("STR-V4A", "5,000"), {"ok": True})
        engine = self.state.daily2
        self.assertEqual((engine.mode, engine.version, engine.base_capital),
                         ("PAPER", "STR-V4A", 5000.0))
        d = self.state.status()["daily2"]
        self.assertTrue(d["running"])
        self.assertEqual((d["mode"], d["equity"]), ("PAPER", 5000.0))
        self.assertIn("이미 실행 중",
                      self.state.daily2_start("STR-V5A", "4900")["error"])
        self.assertEqual(FakeClient.orders, [])

    def test_live_mode_and_bad_input_are_refused(self):
        self.assertIn("잠겨", self.state.daily2_start(mode="LIVE")["error"])
        self.assertIn("전략 버전", self.state.daily2_start("STR-X")["error"])
        self.assertIn("조건 프로필",
                      self.state.daily2_start(profile="wild")["error"])
        # 기준 원금에는 기본값이 없다 — 직접 넣어야 시작된다
        for capital in ("", "  ", None):
            self.assertIn("직접 입력",
                          self.state.daily2_start(capital=capital)["error"])
        self.assertIn("기준 원금", self.state.daily2_start(capital="0")["error"])
        self.assertIn("숫자가 아니다",
                      self.state.daily2_start(capital="abc")["error"])
        self.assertIsNone(self.state.daily2)

    def test_real_account_mode_still_only_paper_trades(self):
        state = make_state(self.tmp, mode="real")
        self.addCleanup(shut_down, state)
        self.assertEqual(state.daily2_start(capital="3000"), {"ok": True})  # YES 불필요
        self.assertEqual(state.daily2.mode, "PAPER")

    def test_actions(self):
        self.assertIn("실행 중이 아니다", self.state.daily2_action("halt")["error"])
        self.state.daily2_start(capital="3000")
        self.assertEqual(self.state.daily2_action("halt"), {"ok": True})
        self.assertTrue(self.state.daily2.halted)
        self.assertTrue(self.state.status()["daily2"]["halted"])
        self.state.daily2_action("resume")
        self.assertFalse(self.state.daily2.halted)
        self.assertEqual(self.state.daily2_action("flatten"), {"ok": True})
        self.assertIn("알 수 없는", self.state.daily2_action("boom")["error"])
        self.state.daily2_action("stop")
        self.state.daily2_thread.join(timeout=10)
        self.assertFalse(self.state.status()["daily2"]["running"])

    def test_config_options_reach_the_engine(self):
        state = make_state(self.tmp, extra=(
            "[daily2]\ngap_open = first\nholidays = 2026-12-09\n"
            "early_closes = 2026-12-31, 2027-07-02\n"))
        self.addCleanup(shut_down, state)
        state.daily2_start(capital="3000")
        engine = state.daily2
        self.assertEqual(engine.gap_open, "first")
        self.assertEqual(len(engine.holidays), 1)
        self.assertEqual(len(engine.early_closes), 2)
        bad = make_state(self.tmp, extra="[daily2]\nholidays = 12/09\n")
        self.assertIn("날짜 형식", bad.daily2_start(capital="1")["error"])
        bad = make_state(self.tmp, extra="[daily2]\ngap_open = maybe\n")
        self.assertIn("gap_open", bad.daily2_start(capital="1")["error"])

    def test_paper_record_is_kept_next_to_the_config(self):
        self.state.daily2_start(capital="3000")
        self.state.daily2.halt(True)                 # 상태를 한 번 저장하게 한다
        saved = json.loads(Path(self.tmp, "autotrader_state_daily2.json")
                           .read_text(encoding="utf-8"))
        self.assertEqual((saved["mode"], saved["halted"]), ("PAPER", True))

    def test_profile_is_passed_to_the_engine(self):
        self.state.daily2_start("STR-V5A", "3000", profile="adventure")
        engine = self.state.daily2
        self.assertEqual((engine.profile, engine.strategy_id),
                         ("adventure", "STR-V5A-ADV"))
        d = self.state.status()["daily2"]
        self.assertEqual(d["profile_label"], "모험적")
        self.assertEqual(set(d["analysis"]), {"strict", "adventure"})

    def test_split_trading_and_break_even_watch_keep_working_alongside(self):
        """DAILY 2%를 켜도 지정가 분할 매매와 본전 감시는 그대로 동작한다."""
        FakeClient.top_stocks = lambda self, criteria="volume", limit=10: []
        self.addCleanup(lambda: delattr(FakeClient, "top_stocks"))
        self.state.daily2_start(capital="3000")
        # 지정가 분할 매매
        self.assertEqual(self.state.split_start(
            code="SOXL", price="50", budget="1000", sell_start="52"),
            {"ok": True})
        self.addCleanup(lambda: [e.stop() for e in
                                 self.state.splitters.values()])
        job = self.state.status()["split"]["jobs"][0]
        self.assertEqual((job["code"], job["status"], job["market"]),
                         ("SOXL", "진행", "us"))
        # 본전 감시 (AI 단타 엔진의 보유 종목 관리)
        self.assertEqual(self.state.start(market="us", target_pct="2",
                                          max_positions="2", cash="1000"),
                         {"ok": True})
        self.addCleanup(self.state.trader.stop)
        self.assertEqual(self.state.adopt("NVDA", "watch"), {"ok": True})
        self.assertIn(("NVDA", "watch"), self.state.trader._requests)
        # 분할 매매 중인 종목은 여전히 AI 단타 쪽에서 건드리지 못한다
        self.assertIn("분할 매매 중", self.state.adopt("SOXL", "sell")["error"])
        status = self.state.status()
        self.assertTrue(status["daily2"]["running"])
        self.assertTrue(status["running"])
        self.assertEqual(FakeClient.orders, [])

    def test_page_has_the_panel(self):
        self.assertNotIn('value="4900"', PAGE)       # 기준 원금 기본값은 없다
        for needle in ('id="d2Version"', 'id="d2Checks"', 'id="d2Gate"',
                       'id="d2Profile"', 'id="d2Analysis"', 'id="d2Funnel"',
                       'placeholder="직접 입력"', "/api/daily2/export?kind=evals",
                       "모의매매 전용", "/api/daily2/start", "DAILY 2% 전략"):
            self.assertIn(needle, PAGE)

    def test_routes(self):
        Handler.state = self.state
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def post(path, body):
            req = urllib.request.Request(
                base + path, data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        self.assertEqual(post("/api/daily2/start",
                              {"version": "STR-V5A", "capital": "4900"}),
                         {"ok": True})
        self.assertEqual(post("/api/daily2/action", {"action": "halt"}),
                         {"ok": True})
        with urllib.request.urlopen(base + "/api/status", timeout=5) as resp:
            status = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(status["daily2"]["halted"])
        with urllib.request.urlopen(base + "/api/daily2/export?kind=signals",
                                    timeout=5) as resp:
            self.assertIn("text/csv", resp.headers["Content-Type"])
            self.assertIn("프로필,날짜", resp.read().decode("utf-8-sig"))
        with self.assertRaises(urllib.error.HTTPError) as bad:
            urllib.request.urlopen(base + "/api/daily2/export?kind=nope",
                                   timeout=5)
        self.assertEqual(bad.exception.code, 400)


class DailyBarsTest(unittest.TestCase):
    def test_daily_bars_are_sorted_and_deduplicated(self):
        from autotrader.kiwoom_rest import KiwoomRestClient, KiwoomRestError

        calls = []

        def transport(url, headers, body):
            if url.endswith("/oauth2/token"):
                return {"token": "T", "expires_dt": ""}
            if headers["api-id"] != "usa06012":           # 거래소 확인용 현재가 조회
                return {"return_code": 0, "cur_prc": "240.00"}
            calls.append(body)
            rows = [{"dt": "20261201", "cur_prc": "+241.5000"},
                    {"dt": "20261130", "cur_prc": "240.1000"},
                    {"dt": "20261130", "cur_prc": "240.1000"},
                    {"dt": "bad", "cur_prc": "1"},
                    {"dt": "20261127", "cur_prc": "0"}]
            return {"return_code": 0, "result_list": rows}

        client = KiwoomRestClient("A", "B", market="us", transport=transport)
        bars = client.daily_bars("SOXX", 80)
        self.assertEqual(bars, [{"d": "20261130", "c": 240.1},
                                {"d": "20261201", "c": 241.5}])
        self.assertEqual(calls[0]["upd_stkpc_tp"], "1")       # 수정주가
        self.assertEqual(len(calls), 2)       # 모자라면 시작일자를 바꿔 한 번 더
        with self.assertRaises(KiwoomRestError):
            KiwoomRestClient("A", "B", market="kr",
                             transport=transport).daily_bars("005930")


if __name__ == "__main__":
    unittest.main()
