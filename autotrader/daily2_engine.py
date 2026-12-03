"""DAILY 2% 모의매매 엔진.

DAILY 2% PRD·기술 명세를 따른다(요약은 docs/DAILY2.md). 이 엔진은
**모의매매(PAPER) 전용**이다.
문서가 정한 대로 실거래(LIVE)는 독립 표본 검증과 승인 게이트를 통과하기 전까지
잠겨 있으며, 이 엔진은 증권사에 주문을 내지 않는다 — 시세만 읽고, 체결은
수수료·슬리피지 모델로 가정해 장부에 적는다.

동작:
- 후보 시각(ET 06:45 … 15:15)에 7종목 5분봉과 일봉을 읽어, '문서 기준'과
  '모험적' 두 프로필의 조건을 모두 평가하고 기록한다(분석이 목적이다).
- 고른 프로필에서 신호가 나오면 그 시점 가격 ×(1+슬리피지)에 샀다고 적고, 순수익
  +2% 익절가와 손절가(당일 손실이 -2%를 넘지 않게 조정)를 정한다.
- 익절·손절·세션 종료 가운데 먼저 오는 것으로 청산한다. 세션당 1회, 하루 2회.
- 두 프로필의 모든 신호는 모의 계좌와 별개로 '가상 추적'한다: 같은 익절·손절
  규칙으로 결과와 보유 중 최대 상승·하락 폭을 적어, 조건을 비교할 수 있게 한다.
- 데이터가 없거나 오래됐으면 진입하지 않는다(fail-closed).

키움 시세로 연구 조건을 그대로 재현하지 못하는 부분(알려진 차이):
- 봉별 VWAP(vw)이 없어 대표가 (고+저+종)/3 으로 세션 VWAP을 근사한다.
- 분봉 시각의 시간대와 봉 시각이 시작/종료 중 무엇인지는 응답에서 추정한다.
- 일봉 종가가 정규장 종가인지, 프리마켓 봉이 빠짐없이 오는지는 확인되지 않았다.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import logging
import os
import threading
from typing import Callable

from . import daily2 as d2
from .scalper import _us_dst_active

logger = logging.getLogger(__name__)

LIVE_LOCK = ("실거래(LIVE)는 잠겨 있다 — 240거래일 독립 표본 검증(10차)과 승인 "
             "게이트를 통과하고 사용자가 명시적으로 승인하기 전에는 모의매매만 한다")
KST = 9


def et_now(utc: dt.datetime) -> dt.datetime:
    """UTC → 미국 동부 시각(시간대 정보 없는 값)."""
    return (utc + dt.timedelta(hours=-4 if _us_dst_active(utc) else -5)
            ).replace(tzinfo=None)


def minute_label(minute: int, utc: dt.datetime | None = None) -> str:
    """'10:45 ET (한국 00:45)' 같은 표시."""
    text = f"{minute // 60:02d}:{minute % 60:02d} ET"
    if utc is None:
        return text
    shift = 13 if _us_dst_active(utc) else 14
    korea = (minute + shift * 60) % 1440
    return f"{text} (한국 {korea // 60:02d}:{korea % 60:02d})"


class StaleData(RuntimeError):
    """시세가 없거나 오래돼 판단할 수 없다."""


def _parse_time(text: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(str(text)[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return None


def detect_clock(rows_by_code: dict[str, list[dict]],
                 now_utc: dt.datetime) -> tuple[int, int]:
    """분봉 시각의 (UTC 대비 시간차, 봉 시각 보정 분)을 응답에서 추정한다.

    가장 최근 봉을 한국 시각으로 읽었을 때와 미국 동부 시각으로 읽었을 때
    가운데 지금 시각과 맞는 쪽을 고른다. 가장 최근 봉의 시각이 지금보다 앞서
    있으면 봉 시각이 '종료 시각'이라고 보고 5분을 뺀다. 어느 쪽으로도 15분
    안에 들지 않으면 시세가 오래된 것으로 본다.
    """
    newest = max((t for rows in rows_by_code.values() for t in
                  (_parse_time(r.get("t", "")) for r in rows) if t), default=None)
    if newest is None:
        raise StaleData("분봉이 비어 있다")
    now = now_utc.replace(tzinfo=None)
    et_offset = -4 if _us_dst_active(now_utc) else -5
    best = None
    for offset in (KST, et_offset):
        lag = (now - (newest - dt.timedelta(hours=offset))).total_seconds()
        if -360 <= lag <= 900 and (best is None or abs(lag) < abs(best[1])):
            best = (offset, lag)
    if best is None:
        raise StaleData(f"가장 최근 봉({newest:%m-%d %H:%M})이 지금 시각과 맞지 않는다 "
                        f"— 시세가 오래됐거나 장이 열리지 않았다")
    return best[0], (d2.BAR if best[1] < -30 else 0)


def to_day_bars(rows: list[dict], offset: int, shift: int,
                day: dt.date) -> list[dict]:
    """키움 분봉 → 그 거래일(ET)의 5분봉 [{"m": ET 분(봉 시작), o,h,l,c,v}]."""
    out = {}
    for row in rows:
        stamp = _parse_time(row.get("t", ""))
        if stamp is None:
            continue
        utc = (stamp - dt.timedelta(hours=offset, minutes=shift)
               ).replace(tzinfo=dt.timezone.utc)
        local = et_now(utc)
        if local.date() != day:
            continue
        minute = local.hour * 60 + local.minute
        if minute % d2.BAR or min(row["o"], row["h"], row["l"], row["c"]) <= 0 \
                or not row["l"] <= min(row["o"], row["c"]) \
                or not max(row["o"], row["c"]) <= row["h"]:
            continue                       # 5분 경계가 아니거나 OHLC가 어긋난 봉
        out[minute] = {"m": minute, "o": row["o"], "h": row["h"], "l": row["l"],
                       "c": row["c"], "v": max(0.0, row.get("v", 0.0))}
    return [out[m] for m in sorted(out)]


class Daily2Engine:
    def __init__(self, api, base_capital: float | None = None,
                 version: str = "STR-V5A", profile: str = "strict",
                 mode: str = "PAPER",
                 utc_clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc),
                 sleep: Callable[[float], None] | None = None,
                 state_path: str | None = None, journal_path: str | None = None,
                 gap_open: str = "exact", holidays=(), early_closes=(),
                 poll_interval: float = 5.0, entry_window_min: int = 3,
                 exit_lead_min: int = 2):
        if mode != "PAPER":
            raise PermissionError(LIVE_LOCK)
        if version not in d2.VERSIONS:
            raise ValueError(f"전략 버전을 알 수 없다: {version}")
        if profile not in d2.PROFILES:
            raise ValueError(f"조건 프로필을 알 수 없다: {profile}")
        if base_capital is None or base_capital <= 0:
            raise ValueError("기준 원금을 입력해야 한다 (0보다 큰 금액)")
        if gap_open not in ("exact", "first"):
            raise ValueError("gap_open은 exact 또는 first 여야 한다")
        self.api = api
        self.version = version
        self.profile = profile
        # 모험적 조건은 문서의 전략과 다른 버전으로 적는다
        self.strategy_id = version + ("-ADV" if profile == "adventure" else "")
        self.mode = mode
        self.base_capital = float(base_capital)
        self.utc_clock = utc_clock
        self._stop_event = threading.Event()
        # 기본 대기는 중지 요청이 오면 바로 깨어난다
        self.sleep = sleep or self._stop_event.wait
        self.state_path = state_path
        self.journal_path = journal_path
        self.gap_open = gap_open
        self.holidays = set(holidays)
        self.early_closes = set(early_closes)
        self.poll_interval = poll_interval
        self.entry_window_min = entry_window_min
        self.exit_lead_min = exit_lead_min

        self.equity = float(base_capital)
        self.position: dict | None = None
        self.trades: list[dict] = []
        self.daily: dict[str, float] = {}     # 거래일 → 그날 계좌 수익(무거래 0)
        self.day = {"date": "", "start_equity": self.equity, "trades": 0,
                    "sessions": []}
        self.evaluated: list[str] = []        # 평가를 마친 "날짜 분"
        self.halted = False                   # 긴급정지: 신규 진입만 막는다
        self.last_eval: dict | None = None
        # 분석용 기록: 후보별 두 프로필의 판단, 신호 가상 추적(진행 중·끝난 것)
        self.evals: list[dict] = []
        self.shadows: list[dict] = []
        self.signals: list[dict] = []
        self.events: list[str] = []
        self.status = "대기"
        self.last_error = ""
        self._flatten = False
        self._daily_cache: dict[tuple, list[dict]] = {}
        self._tries: dict[str, int] = {}      # 후보 시각별 재시도 횟수
        self._retry_at: dt.datetime | None = None
        self._gate_cache: tuple | None = None
        self._analysis_cache: tuple | None = None
        self._lock = threading.RLock()
        self._running = False

    # ── 공통 ──────────────────────────────────────────────
    def _log(self, message: str) -> None:
        stamp = et_now(self.utc_clock()).strftime("%H:%M:%S ET")
        self.events.append(f"{stamp} {message}")
        del self.events[:-200]
        logger.info("DAILY2 %s", message)

    def _journal(self, kind: str, **data) -> None:
        if not self.journal_path:
            return
        try:
            with open(self.journal_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(
                    {"time": self.utc_clock().isoformat(timespec="seconds"),
                     "kind": kind, "version": self.strategy_id,
                     "mode": self.mode, **data},
                    ensure_ascii=False, default=str) + "\n")
        except OSError as e:
            logger.warning("DAILY2 매매일지 저장 실패: %s", e)

    @property
    def day_equity(self) -> float:
        start = self.day["start_equity"]
        return self.equity / start if start > 0 else 1.0

    # ── 사용자 조작 ───────────────────────────────────────
    def halt(self, on: bool = True) -> None:
        """긴급정지: 신규 진입만 막는다. 보유 포지션의 익절·손절 감시는 계속한다."""
        with self._lock:
            if self.halted != bool(on):
                self.halted = bool(on)
                self._log("긴급정지 — 신규 진입을 막는다(보유 포지션 보호는 계속)"
                          if on else "긴급정지 해제 — 다음 후보 시각부터 다시 판단한다")
                self._save_state()

    def flatten(self) -> None:
        """전량 청산 요청 (긴급정지와 별개의 명시적 동작)."""
        with self._lock:
            self._flatten = True

    # ── 시세 ──────────────────────────────────────────────
    def _daily_closes(self, code: str, day: dt.date) -> list[float]:
        """전일까지의 일봉 종가. 최신 일봉이 오래됐으면 StaleData."""
        key = (code, day.isoformat())
        rows = self._daily_cache.get(key)
        if rows is None:
            rows = self.api.daily_bars(code, 80)
            self._daily_cache = {k: v for k, v in self._daily_cache.items()
                                 if k[1] == key[1]}
            self._daily_cache[key] = rows
        today = day.strftime("%Y%m%d")
        past = [r for r in rows if r["d"] < today]
        if not past:
            raise StaleData(f"{code} 일봉이 없다")
        newest = dt.datetime.strptime(past[-1]["d"], "%Y%m%d").date()
        if (day - newest).days > 6:
            raise StaleData(f"{code} 일봉이 오래됐다(최신 {newest})")
        return [r["c"] for r in past]

    def _fetch_bars(self, codes: tuple, day: dt.date) -> tuple[dict, str]:
        """종목별 그날 5분봉과 입력 데이터 해시."""
        raw = {code: self.api.minute_bars(code, scope=d2.BAR, count=400)
               for code in codes}
        offset, shift = detect_clock(raw, self.utc_clock())
        bars = {code: to_day_bars(rows, offset, shift, day)
                for code, rows in raw.items()}
        digest = hashlib.sha256(json.dumps(bars, sort_keys=True).encode()
                                ).hexdigest()[:16]
        return bars, digest

    # ── 진입 판단 ─────────────────────────────────────────
    def _block_reason(self, session: str, day: dt.date) -> str:
        if self.halted:
            return "긴급정지 상태"
        if self.position:
            return "이미 보유 중이다"
        if d2.close_minute(day, self.early_closes) != d2.REG_CLOSE:
            return "조기폐장일에는 새로 진입하지 않는다"
        if session in self.day["sessions"]:
            return "이 세션에서는 이미 한 번 거래했다(세션당 1회)"
        if self.day["trades"] >= 2:
            return "오늘 두 번 거래했다(하루 2회)"
        if not .98 < self.day_equity < 1.02:
            return (f"당일 계좌 수익이 {(self.day_equity - 1) * 100:+.2f}%로 "
                    f"±2%에 닿았다")
        return ""

    def _evaluate(self, minute: int, day: dt.date, close: int) -> None:
        now = self.utc_clock()
        session = d2.session_of(minute, close)
        key = f"{day.isoformat()} {minute}"
        result = {"date": day.isoformat(), "minute": minute,
                  "label": minute_label(minute, now), "session": session,
                  "profile": self.profile, "regime": 0, "checks": [],
                  "ticker": None, "reason": "", "data_hash": "", "profiles": {}}
        self.last_eval = result
        try:
            closes = self._daily_closes("SOXX", day)
            bars, result["data_hash"] = self._fetch_bars(d2.TICKERS, day)
            prior = {code: self._daily_closes(code, day)[-1]
                     for code in d2.FEATURE_TICKERS}
            decisions = {name: d2.decide(name, closes, bars, minute, prior,
                                         close, self.gap_open)
                         for name in d2.PROFILES}
            result["profiles"] = {
                name: {"z": dec["z"], "ticker": dec["ticker"],
                       "checks": dec["checks"]}
                for name, dec in decisions.items()}
            # 분석용 원자료: 프로필과 무관하게 계산되는 값
            result["raw"] = {
                "features": {code: d2.loose_features(bars[code], minute,
                                                     prior[code], close)
                             for code in d2.FEATURE_TICKERS},
                "etf": {code: d2.etf_state_loose(bars[code], minute, close)
                        for code in d2.ETFS}}
            mine = decisions[self.profile]
            result.update(regime=mine["z"], checks=mine["checks"],
                          ticker=mine["ticker"])
            prices: dict[str, float] = {}

            def price_of(ticker: str) -> float:
                if ticker not in prices:
                    prices[ticker] = float(self.api.current_price(ticker))
                return prices[ticker]

            for name, dec in decisions.items():      # 모든 신호를 가상 추적한다
                if dec["ticker"]:
                    self._shadow(name, dec["ticker"], session, day, minute,
                                 price_of(dec["ticker"]))
            if mine["ticker"] is None:
                result["reason"] = "조건 미충족 — 현금 유지"
                return
            ticker = mine["ticker"]
            signal_id = hashlib.sha256("|".join(
                (self.strategy_id, self.mode, day.isoformat(), session,
                 str(minute), ticker)).encode()).hexdigest()[:16]
            result["signal_id"] = signal_id
            blocked = self._block_reason(session, day)
            if blocked:
                result["reason"] = f"신호 {ticker} — 진입하지 않음: {blocked}"
                self._log(result["reason"])
                return
            self._enter(ticker, mine["etf"], session, signal_id, result,
                        price_of(ticker))
        except StaleData as e:
            result["checks"] = result["checks"] or [
                {"name": "시세", "state": d2.UNKNOWN, "detail": str(e)}]
            result["reason"] = f"시세를 믿을 수 없어 진입하지 않는다: {e}"
        except Exception as e:
            self.last_error = f"DAILY2 평가 오류: {e}"
            result["checks"] = result["checks"] or [
                {"name": "시세", "state": d2.UNKNOWN, "detail": str(e)[:80]}]
            result["reason"] = f"시세 조회 실패로 진입하지 않는다: {str(e)[:80]}"
        finally:
            unknown = any(c["state"] == d2.UNKNOWN and c["name"] != "나머지 조건"
                          for c in result["checks"]) and not result["ticker"]
            self._tries[key] = self._tries.get(key, 0) + 1
            if unknown and self._tries[key] < 3:
                # 봉이 아직 덜 들어왔을 수 있다 — 30초 뒤 같은 후보를 다시 본다
                self._retry_at = self.utc_clock() + dt.timedelta(seconds=30)
                result["reason"] += " (30초 뒤 다시 확인)"
            else:
                self.evaluated.append(key)
                del self.evaluated[:-40]
                if result["profiles"]:
                    self.evals.append({"date": result["date"], "minute": minute,
                                       "session": session, **result["profiles"]})
                    del self.evals[:-1500]
                self._journal("signal", **{k: v for k, v in result.items()
                                           if k != "label"})
                if result.get("entered") and self.position:
                    self._journal("entry", **self.position)
                self._save_state()

    def _enter(self, ticker: str, etf: dict, session: str, signal_id: str,
               result: dict, market: float) -> None:
        price = market * (1 + d2.SLIP)              # 매수 체결가(슬리피지 포함)
        w = d2.weight(etf["atr"], etf["close"], self.version)
        levels = d2.thresholds(price, w, self.day_equity)
        if levels is None:
            result["reason"] = "당일 ±2%에 닿아 진입하지 않는다"
            return
        qty = d2.order_qty(self.equity, self.equity, w, price)
        if qty < 1:
            result["reason"] = (f"신호 {ticker} — 비중 {w:.0%}로는 1주"
                                f"({price:,.2f})를 살 수 없다")
            self._log(result["reason"])
            return
        self.position = {
            "ticker": ticker, "qty": qty, "entry": price, "market_entry": market,
            "weight": w, "tp": levels["target_trigger"],
            "sl": levels["stop_trigger"], "risk": levels["risk"],
            "conv": levels["conv"], "session": session, "signal_id": signal_id,
            "date": self.day["date"], "high": market, "low": market,
            "opened_at": self.utc_clock().isoformat(timespec="seconds"),
            "last": market, "equity_before": self.equity}
        self.day["trades"] += 1
        self.day["sessions"].append(session)
        result["reason"] = f"신호 {ticker} — 모의 매수 {qty}주"
        result["entered"] = True
        self._log(f"모의 매수: {ticker} {qty}주 @{price:,.2f} (비중 {w:.0%}, 익절 "
                  f"{levels['target_trigger']:,.2f} / 손절 "
                  f"{levels['stop_trigger']:,.2f}, 손절 폭 "
                  f"{levels['risk'] * 100:.2f}%)")

    def _shadow(self, profile: str, ticker: str, session: str, day: dt.date,
                minute: int, market: float) -> None:
        """신호 가상 추적: 모의 계좌와 무관하게 신호 하나의 결과만 따라간다."""
        if any(s["profile"] == profile for s in self.shadows):
            return                      # 그 프로필의 추적이 아직 끝나지 않았다
        levels = d2.thresholds(market * (1 + d2.SLIP), 1.0)
        self.shadows.append({
            "profile": profile, "ticker": ticker, "session": session,
            "date": day.isoformat(), "minute": minute,
            "entry": market * (1 + d2.SLIP), "conv": levels["conv"],
            "tp": levels["target_trigger"], "sl": levels["stop_trigger"],
            "high": market, "low": market, "last": market})
        self._log(f"신호 추적 시작[{d2.PROFILES[profile]}]: {ticker} "
                  f"@{market:,.2f}")

    # ── 청산 ──────────────────────────────────────────────
    def _exit(self, market: float, reason: str) -> None:
        pos = self.position
        ret = market / pos["conv"] - 1                  # 수수료·슬리피지 뺀 순수익
        cost = pos["qty"] * pos["entry"] * (1 + d2.FEE)
        proceeds = pos["qty"] * market * (1 - d2.SLIP) * (1 - d2.FEE)
        pnl = proceeds - cost
        before = self.equity
        self.equity += pnl
        trade = {"ticker": pos["ticker"], "qty": pos["qty"],
                 "entry": round(pos["entry"], 4), "exit": round(market, 4),
                 "ret": ret, "account_ret": pnl / before if before else 0.0,
                 "pnl": pnl, "weight": pos["weight"], "reason": reason,
                 "session": pos["session"], "signal_id": pos["signal_id"],
                 "mfe": pos["high"] / pos["conv"] - 1,
                 "mae": pos["low"] / pos["conv"] - 1,
                 "date": pos.get("date") or self.day["date"],
                 "opened_at": pos["opened_at"],
                 "closed_at": self.utc_clock().isoformat(timespec="seconds")}
        self.trades.append(trade)
        self.position = None
        self._log(f"모의 {reason}: {trade['ticker']} {trade['qty']}주 "
                  f"@{market:,.2f} — 순수익 {ret * 100:+.2f}%, 계좌 "
                  f"{trade['account_ret'] * 100:+.2f}% ({pnl:+,.2f})")
        self._journal("exit", **trade)
        self._save_state()

    @staticmethod
    def _outcome(item: dict, price: float, minute: int, session: str,
                 today: str, end: int, lead: int) -> tuple[float, str] | None:
        """익절·손절·세션 종료 가운데 해당하는 것. 없으면 None."""
        if price <= item["sl"]:
            return price, "손절"               # 갭으로 더 낮으면 그 가격 그대로
        if price >= item["tp"]:
            return item["tp"], "익절"
        if (item.get("date", today) != today or session != item["session"]
                or minute >= end - lead):
            return price, "세션 종료"
        return None

    def _tick(self, minute: int, session: str, close: int, today: str) -> None:
        """보유 중인 모의 포지션과 진행 중인 신호 추적을 한 번 점검한다."""
        tickers = {s["ticker"] for s in self.shadows}
        if self.position:
            tickers.add(self.position["ticker"])
        prices = {}
        for ticker in tickers:
            try:
                prices[ticker] = float(self.api.current_price(ticker))
            except Exception as e:
                self.last_error = f"DAILY2 시세 오류: {e}"
                if self.position and self.position["ticker"] == ticker:
                    self.status = f"보유 중 — 시세를 받지 못했다({str(e)[:40]})"
        pos = self.position
        if pos and pos["ticker"] in prices:
            price = prices[pos["ticker"]]
            pos["last"] = price
            pos["high"], pos["low"] = max(pos["high"], price), min(pos["low"], price)
            self.status = f"보유 중 · {pos['ticker']}"
            end = d2.session_end(pos["session"], close)
            if self._flatten:
                self._flatten = False
                self._exit(price, "전량 청산")
            else:
                out = self._outcome(pos, price, minute, session, today, end,
                                    self.exit_lead_min)
                if out:
                    self._exit(*out)
        changed = False
        for shadow in list(self.shadows):
            price = prices.get(shadow["ticker"])
            if price is None:
                continue
            shadow["last"] = price
            shadow["high"] = max(shadow["high"], price)
            shadow["low"] = min(shadow["low"], price)
            out = self._outcome(shadow, price, minute, session, today,
                                d2.session_end(shadow["session"], close),
                                self.exit_lead_min)
            if out:
                exit_price, reason = out
                done = {k: shadow[k] for k in ("profile", "ticker", "session",
                                               "date", "minute", "entry")}
                done.update(exit=exit_price, reason=reason,
                            ret=exit_price / shadow["conv"] - 1,
                            mfe=shadow["high"] / shadow["conv"] - 1,
                            mae=shadow["low"] / shadow["conv"] - 1)
                self.signals.append(done)
                del self.signals[:-2000]
                self.shadows.remove(shadow)
                self._journal("signal_outcome", **done)
                changed = True
        if changed:
            self._save_state()

    # ── 루프 ──────────────────────────────────────────────
    def _roll_day(self, day: dt.date) -> None:
        key = day.isoformat()
        if self.day["date"] == key:
            return
        if self.day["date"]:
            self.daily[self.day["date"]] = self.day_equity - 1
        self.day = {"date": key, "start_equity": self.equity, "trades": 0,
                    "sessions": []}
        self._save_state()

    def step(self) -> None:
        with self._lock:
            now = self.utc_clock()
            local = et_now(now)
            day, minute = local.date(), local.hour * 60 + local.minute
            trading = d2.is_trading_day(day, self.holidays)
            close = d2.close_minute(day, self.early_closes)
            session = d2.session_of(minute, close) if trading else ""
            if self.position or self.shadows:
                # 이월 금지: 다른 날·다른 세션으로 넘어온 것은 바로 정리한다
                self._tick(minute, session, close, day.isoformat())
            holding = self.position is not None
            if not holding:
                self._flatten = False
            if not trading:
                if not holding:
                    self.status = "휴장일"
                return
            if not holding:
                self._roll_day(day)
            if not session:
                if not holding:
                    self.status = "장외 (프리마켓 04:00 ET부터)"
                return
            if not holding:
                name = "프리마켓" if session == "pre" else "정규장"
                self.status = (f"{name} · 긴급정지" if self.halted
                               else f"{name} · 대기")
            # 보유 중에도 평가는 계속한다(계좌 진입은 막히고, 분석 기록은 쌓인다)
            self._maybe_evaluate(now, local, day, minute, close)

    def _maybe_evaluate(self, now, local, day, minute, close) -> None:
        if self._retry_at and now < self._retry_at:
            return
        for candidate in d2.CANDIDATE_MINUTES:
            # 직전 봉이 들어올 시간을 주려고 후보 시각 15초 뒤부터 본다
            due = (candidate * 60 + 15 <= minute * 60 + local.second
                   and minute < candidate + self.entry_window_min)
            if due and f"{day.isoformat()} {candidate}" not in self.evaluated:
                self._retry_at = None
                self._evaluate(candidate, day, close)
                break

    def run(self) -> None:
        self._running = True
        self._stop_event.clear()
        self._log(f"DAILY 2% 모의매매 시작: {d2.VERSIONS[self.version]} · 조건 "
                  f"{d2.PROFILES[self.profile]} · 기준 원금 "
                  f"{self.base_capital:,.2f} · 주문은 내지 않는다")
        while self._running:
            try:
                self.step()
            except Exception as e:      # 루프는 어떤 오류에도 살아남는다
                self.last_error = f"DAILY2 루프 오류: {e}"
                logger.exception("DAILY2 루프 오류, 계속 진행: %s", e)
            self.sleep(self.poll_interval)

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()

    # ── 상태 저장 / 복원 ──────────────────────────────────
    def _save_state(self) -> None:
        if not self.state_path:
            return
        data = {"version": self.version, "profile": self.profile,
                "mode": self.mode,
                "base_capital": self.base_capital, "equity": self.equity,
                "position": self.position, "trades": self.trades[-500:],
                "daily": self.daily, "day": self.day,
                "evaluated": self.evaluated, "halted": self.halted,
                "evals": self.evals, "shadows": self.shadows,
                "signals": self.signals}
        try:
            tmp = f"{self.state_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.state_path)
        except OSError as e:
            logger.warning("DAILY2 상태 저장 실패: %s", e)

    def restore_state(self) -> bool:
        """이전 기록을 이어 간다. 분석 기록(평가·신호 추적)은 늘 이어 가고,
        모의 계좌는 전략·조건·기준 원금이 같을 때만 이어 간다."""
        if not self.state_path or not os.path.exists(self.state_path):
            return False
        try:
            with open(self.state_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            logger.warning("DAILY2 상태 복원 실패: %s", e)
            return False
        self.evals = list(data.get("evals") or [])
        self.shadows = list(data.get("shadows") or [])
        self.signals = list(data.get("signals") or [])
        self.evaluated = list(data.get("evaluated") or [])
        if (data.get("version") != self.version
                or data.get("profile", "strict") != self.profile
                or float(data.get("base_capital") or 0) != self.base_capital):
            self._log("전략·조건·기준 원금이 바뀌어 모의 계좌를 새로 시작한다 "
                      "(분석 기록은 이어 간다)")
            return False
        self.equity = float(data.get("equity") or self.base_capital)
        self.position = data.get("position") or None
        if self.position:
            self.position.setdefault("high", self.position["last"])
            self.position.setdefault("low", self.position["last"])
        self.trades = list(data.get("trades") or [])
        self.daily = dict(data.get("daily") or {})
        self.day = data.get("day") or self.day
        self.halted = bool(data.get("halted"))
        self._log(f"모의매매 기록을 이어 간다: 자산 {self.equity:,.2f}, 거래 "
                  f"{len(self.trades)}회"
                  + (f", 보유 {self.position['ticker']}" if self.position else ""))
        return True

    # ── 분석 ──────────────────────────────────────────────
    def analysis(self) -> dict:
        """프로필별 평가·신호·가상 추적 결과와 조건별 통과율."""
        key = (len(self.evals), len(self.signals))
        if self._analysis_cache and self._analysis_cache[0] == key:
            return self._analysis_cache[1]
        out = {}
        for name, label in d2.PROFILES.items():
            rows = [e[name] for e in self.evals if name in e]
            funnel: dict[str, dict] = {}
            for row in rows:
                for check in row["checks"]:
                    if check["name"] == "나머지 조건":
                        continue
                    count = funnel.setdefault(check["name"], {
                        d2.PASS: 0, d2.FAIL: 0, d2.UNKNOWN: 0})
                    count[check["state"]] += 1
            done = [s for s in self.signals if s["profile"] == name]

            def mean(field: str) -> float:
                return (sum(s[field] for s in done) / len(done) * 100
                        if done else 0.0)

            total = 1.0
            for s in done:
                total *= 1 + s["ret"]
            out[name] = {
                "label": label, "evals": len(rows),
                "signals": sum(1 for row in rows if row["ticker"]),
                "tracked": len(done),
                "tp": sum(1 for s in done if s["reason"] == "익절"),
                "sl": sum(1 for s in done if s["reason"] == "손절"),
                "end": sum(1 for s in done if s["reason"] == "세션 종료"),
                "avg_ret": round(mean("ret"), 3),
                "sum_ret": round((total - 1) * 100, 2),
                "avg_mfe": round(mean("mfe"), 3),
                "avg_mae": round(mean("mae"), 3),
                "funnel": [{"name": check, "pass": c[d2.PASS],
                            "fail": c[d2.FAIL], "unknown": c[d2.UNKNOWN]}
                           for check, c in funnel.items()]}
        self._analysis_cache = (key, out)
        return out

    def export_csv(self, kind: str) -> str:
        """분석용 CSV. kind: evals(조건별 한 줄) | signals(신호 추적) | trades."""
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")

        def clock(minute: int) -> str:
            return f"{minute // 60:02d}:{minute % 60:02d}"

        if kind == "evals":
            writer.writerow(["날짜", "시각(ET)", "세션", "프로필", "국면", "신호",
                             "조건", "결과", "값"])
            for e in self.evals:
                for name, label in d2.PROFILES.items():
                    row = e.get(name)
                    for check in (row or {}).get("checks", []):
                        writer.writerow([e["date"], clock(e["minute"]),
                                         e["session"], label, row["z"],
                                         row["ticker"] or "", check["name"],
                                         check["state"], check["detail"]])
        elif kind == "signals":
            writer.writerow(["프로필", "날짜", "시각(ET)", "세션", "종목", "진입가",
                             "청산가", "순수익%", "사유", "최대상승%", "최대하락%"])
            for s in self.signals:
                writer.writerow([d2.PROFILES[s["profile"]], s["date"],
                                 clock(s["minute"]), s["session"], s["ticker"],
                                 f"{s['entry']:.4f}", f"{s['exit']:.4f}",
                                 f"{s['ret'] * 100:.3f}", s["reason"],
                                 f"{s['mfe'] * 100:.3f}", f"{s['mae'] * 100:.3f}"])
        elif kind == "trades":
            writer.writerow(["날짜", "종목", "수량", "진입가", "청산가", "순수익%",
                             "계좌수익%", "손익", "비중", "사유", "세션",
                             "최대상승%", "최대하락%", "신호ID"])
            for t in self.trades:
                writer.writerow([t["date"], t["ticker"], t["qty"], t["entry"],
                                 t["exit"], f"{t['ret'] * 100:.3f}",
                                 f"{t['account_ret'] * 100:.3f}",
                                 f"{t['pnl']:.2f}", t["weight"], t["reason"],
                                 t["session"],
                                 f"{t.get('mfe', 0) * 100:.3f}",
                                 f"{t.get('mae', 0) * 100:.3f}", t["signal_id"]])
        else:
            raise ValueError(f"내보낼 종류를 알 수 없다: {kind}")
        return "﻿" + buffer.getvalue()       # 엑셀이 한글을 읽게 BOM을 붙인다

    # ── 화면 표시 ─────────────────────────────────────────
    def next_candidate(self) -> str:
        now = self.utc_clock()
        local = et_now(now)
        day, minute = local.date(), local.hour * 60 + local.minute
        for _ in range(8):
            if d2.is_trading_day(day, self.holidays):
                close = d2.close_minute(day, self.early_closes)
                for candidate in d2.CANDIDATE_MINUTES:
                    if (candidate + self.entry_window_min > minute
                            and candidate < close
                            and f"{day.isoformat()} {candidate}"
                            not in self.evaluated):
                        prefix = "" if day == local.date() else f"{day:%m/%d} "
                        return prefix + minute_label(candidate, now)
            day, minute = day + dt.timedelta(days=1), 0
        return "-"

    def snapshot(self) -> dict:
        key = (len(self.trades), len(self.daily))
        if self._gate_cache is None or self._gate_cache[0] != key:
            # 끝난 거래일만으로 계산한다(부트스트랩이 무거워 바뀔 때만 다시 센다)
            self._gate_cache = (key, d2.approval_gate(
                self.trades, list(self.daily.values())))
        wins = sum(1 for t in self.trades if t["pnl"] > 0)
        pos = dict(self.position) if self.position else None
        if pos:
            pos["unrealized"] = (pos["last"] / pos["conv"] - 1) * 100
        last = self.last_eval
        other = None
        if last and last.get("profiles"):
            name = next(p for p in d2.PROFILES if p != self.profile)
            row = last["profiles"][name]
            failed = [c["name"] for c in row["checks"] if c["state"] != d2.PASS]
            other = (f"{d2.PROFILES[name]}: "
                     + (f"신호 {row['ticker']}" if row["ticker"]
                        else "신호 없음 — " + ", ".join(failed[:3])))
        return {
            "mode": self.mode, "version": self.version,
            "version_label": d2.VERSIONS[self.version],
            "profile": self.profile, "profile_label": d2.PROFILES[self.profile],
            "strategy_id": self.strategy_id,
            "running": self._running, "halted": self.halted,
            "status": self.status, "et": et_now(self.utc_clock()).strftime(
                "%m/%d %H:%M ET"),
            "base_capital": self.base_capital, "equity": round(self.equity, 2),
            "total_ret": round((self.equity / self.base_capital - 1) * 100, 2),
            "day_ret": round((self.day_equity - 1) * 100, 2),
            "day_trades": self.day["trades"], "trades": len(self.trades),
            "wins": wins, "targets": sum(1 for t in self.trades
                                         if t["reason"] == "익절"),
            "position": pos, "next": self.next_candidate(),
            "last_eval": ({k: v for k, v in last.items()
                           if k not in ("raw", "profiles")} if last else None),
            "other": other,
            "tracking": [f"{d2.PROFILES[s['profile']]} {s['ticker']} "
                         f"{(s['last'] / s['conv'] - 1) * 100:+.2f}%"
                         for s in self.shadows],
            "analysis": self.analysis(),
            "recent": [f"{t['date']} {t['ticker']} {t['qty']}주 {t['reason']} "
                       f"{t['ret'] * 100:+.2f}% (계좌 {t['account_ret'] * 100:+.2f}%)"
                       for t in self.trades[-10:]][::-1],
            "gate": self._gate_cache[1], "days": len(self.daily),
            "live_lock": LIVE_LOCK, "events": self.events[-12:],
            "last_error": self.last_error,
        }
