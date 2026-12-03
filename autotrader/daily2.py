"""DAILY 2% 전략 계산 (STR-V4A / STR-V5A).

DAILY 2% 기술 명세 3~6절과 연구 검증 문서 5~6절을 코드로 옮긴 것이다(요약은
docs/DAILY2.md). 여기에는 계산만 있다 — 시세 수집·모의매매 루프는
daily2_engine.py.

- 국면: SOXX 일봉 MA5/10/20/50 정·역배열 + MA20 기울기
- 진입: SOXX 4개 시간축 방향 일치, 5종목 중 3개 이상 동조, SOXX·QQQ 갭·VWAP
  방향, ETF 종가 > VWAP, RSI 50~70
- 비중: V4-A 100%, V5-A는 ATR에 따라 25~100%
- 청산: 순수익 ±2% 고정 익절·손절(수수료·슬리피지 반영), 세션 종료 청산

문서가 밝힌 대로 이 전략은 독립 표본 검증(10차)이 끝나지 않았다. 과거 연구
수치는 실거래 수익을 보장하지 않으며, 이 모듈은 모의매매와 검증을 위한 것이다.
"""

from __future__ import annotations

import datetime as dt
import random
from math import floor

VERSIONS = {"STR-V5A": "V5-A (ATR 가변 비중)", "STR-V4A": "V4-A (고정 100%)"}
ETFS = ("SOXL", "SOXS")
FEATURE_TICKERS = ("SOXX", "QQQ", "NVDA", "AMD", "AVGO")
TICKERS = ETFS + FEATURE_TICKERS
# 진입 후보 시각(ET, 자정부터 분): 06:45 07:30 10:00 10:15 10:45 11:30 12:30 13:30
# 14:30 15:15. 정규 10:00·10:15는 RSI 준비 봉이 모자라 실제로는 신호가 없다
CANDIDATE_MINUTES = (405, 450, 600, 615, 645, 690, 750, 810, 870, 915)
TREND_SPANS = (15, 30, 60, 120)
PRE_OPEN, REG_OPEN, REG_CLOSE, EARLY_CLOSE = 240, 570, 960, 780
BAR = 5                       # 5분봉. 봉 시각은 시작 시각이다
FEE, SLIP = 0.0007, 0.001     # 편도 수수료 0.07%, 연구 슬리피지 0.1%
TARGET, MAX_RISK = 0.02, 0.02
MIN_DAILY_BARS = 55
PASS, FAIL, UNKNOWN = "통과", "실패", "미확인"


def sign(x: float) -> int:
    return (x > 0) - (x < 0)


# ── 거래일 달력 (America/New_York) ────────────────────────
def _easter(year: int) -> dt.date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 19 * l) // 433
    month = (h + l - 7 * m + 90) // 25
    day = (h + l - 7 * m + 33 * month + 19) % 32
    return dt.date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    return first + dt.timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_monday(year: int, month: int) -> dt.date:
    last = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
    return last - dt.timedelta(days=last.weekday())


def _observed(day: dt.date) -> dt.date | None:
    """토요일 휴일은 금요일, 일요일 휴일은 월요일에 쉰다."""
    if day.weekday() == 5:
        return day - dt.timedelta(days=1)
    if day.weekday() == 6:
        return day + dt.timedelta(days=1)
    return day


def us_holidays(year: int) -> set[dt.date]:
    """뉴욕 증시 휴장일 (규칙으로 계산). 임시 휴장은 설정으로 더한다."""
    days = {
        _nth_weekday(year, 1, 0, 3),                 # 마틴 루터 킹
        _nth_weekday(year, 2, 0, 3),                 # 대통령의 날
        _easter(year) - dt.timedelta(days=2),        # 성금요일
        _last_monday(year, 5),                       # 메모리얼 데이
        _nth_weekday(year, 9, 0, 1),                 # 노동절
        _nth_weekday(year, 11, 3, 4),                # 추수감사절
    }
    for month, day in ((1, 1), (6, 19), (7, 4), (12, 25)):
        seen = _observed(dt.date(year, month, day))
        # 새해 첫날이 토요일이면 전년 12/31에 쉬지 않는다(거래소 규정)
        if seen and not (month == 1 and seen.year != year):
            days.add(seen)
    return days


# 조기폐장(13:00 ET)은 규칙이 해마다 달라 표로 둔다. 2027년 이후는 확인 필요 —
# config.ini [daily2] early_closes 로 더할 수 있다
EARLY_CLOSES = {dt.date(2026, 7, 2), dt.date(2026, 11, 27), dt.date(2026, 12, 24),
                dt.date(2027, 11, 26)}


def is_trading_day(day: dt.date, extra_holidays=()) -> bool:
    return (day.weekday() < 5 and day not in us_holidays(day.year)
            and day not in set(extra_holidays))


def close_minute(day: dt.date, extra_early=()) -> int:
    early = day in EARLY_CLOSES or day in set(extra_early)
    return EARLY_CLOSE if early else REG_CLOSE


def session_of(minute: int, close: int = REG_CLOSE) -> str:
    """'pre'(04:00~09:30) / 'regular'(09:30~종료) / ''(그 밖)."""
    if PRE_OPEN <= minute < REG_OPEN:
        return "pre"
    if REG_OPEN <= minute < close:
        return "regular"
    return ""


def session_end(session: str, close: int = REG_CLOSE) -> int:
    return REG_OPEN if session == "pre" else close


# ── 지표 ──────────────────────────────────────────────────
def regime(closes: list[float]) -> int:
    """SOXX 국면. closes는 전일까지의 확정 정규장 종가(오래된 것부터)."""
    if len(closes) < MIN_DAILY_BARS:
        return 0

    def ma(n: int) -> float:
        return sum(closes[-n:]) / n

    slope = ma(20) - sum(closes[-25:-5]) / 20      # MA20(t-1) - MA20(t-6)
    a, b, c, d = (ma(n) for n in (5, 10, 20, 50))
    if a > b > c > d and slope > 0:
        return 1
    if a < b < c < d and slope < 0:
        return -1
    return 0


def vwap(bars: list[dict]) -> float | None:
    """세션 VWAP = Σ(v·vw)/Σv. 봉별 vw가 없으면 대표가 (고+저+종)/3 으로 근사한다."""
    volume = sum(b["v"] for b in bars)
    if volume <= 0:
        return None
    return sum(b["v"] * (b.get("vw") or (b["h"] + b["l"] + b["c"]) / 3)
               for b in bars) / volume


def wilder_rsi(closes: list[float], n: int = 14) -> float | None:
    if len(closes) < n + 1:
        return None
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gain = sum(max(d, 0.0) for d in deltas[:n]) / n
    loss = sum(max(-d, 0.0) for d in deltas[:n]) / n
    for d in deltas[n:]:
        gain = (gain * (n - 1) + max(d, 0.0)) / n
        loss = (loss * (n - 1) + max(-d, 0.0)) / n
    if loss == 0:
        return 50.0 if gain == 0 else 100.0
    return 100 - 100 / (1 + gain / loss)


def wilder_atr(bars: list[dict], n: int = 14) -> float | None:
    """ATR14. 세션 첫 봉 자체의 TR은 빼고 그다음 변화부터 센다(연구 코드와 같다)."""
    if len(bars) < n + 1:
        return None
    ranges = []
    for prev, bar in zip(bars, bars[1:]):
        ranges.append(max(bar["h"] - bar["l"], abs(bar["h"] - prev["c"]),
                          abs(bar["l"] - prev["c"])))
    atr = sum(ranges[:n]) / n
    for tr in ranges[n:]:
        atr = (atr * (n - 1) + tr) / n
    return atr


def _upto(bars: list[dict], minute: int) -> list[dict]:
    """후보 시각 m에는 m-5 봉까지만 쓴다(완료된 봉)."""
    return [b for b in bars if b["m"] <= minute - BAR]


def trends(bars: list[dict], minute: int) -> list[int] | None:
    """D(n) = sign(C[m-5] - C[m-5-n]). 정확한 시각의 봉이 없으면 무효."""
    by_minute = {b["m"]: b["c"] for b in bars}
    last = by_minute.get(minute - BAR)
    if last is None:
        return None
    out = []
    for span in TREND_SPANS:
        past = by_minute.get(minute - BAR - span)
        if past is None:
            return None
        out.append(sign(last - past))
    return out


def ticker_features(bars: list[dict], minute: int, prior_close: float | None,
                    close: int = REG_CLOSE, gap_open: str = "exact") -> dict | None:
    """한 종목의 방향 4개·갭·VWAP 방향. 하나라도 계산할 수 없으면 None.

    bars는 그 거래일의 5분봉 [{"m","o","h","l","c","v"}], m은 ET 분(봉 시작).
    gap_open: 'exact'는 04:00 봉의 시가만, 'first'는 프리마켓 첫 봉의 시가.
    """
    session = session_of(minute, close)
    if not session or not prior_close or prior_close <= 0:
        return None
    done = _upto(bars, minute)
    start = PRE_OPEN if session == "pre" else REG_OPEN
    in_session = [b for b in done if start <= b["m"]]
    if len(in_session) < 6:
        return None
    directions = trends(done, minute)
    if directions is None:
        return None
    pre = [b for b in bars if PRE_OPEN <= b["m"] < REG_OPEN]
    if gap_open == "first":
        first = pre[0] if pre else None
    else:
        first = next((b for b in pre if b["m"] == PRE_OPEN), None)
    average = vwap(in_session)
    if first is None or average is None:
        return None
    return {"trends": directions, "gap": sign(first["o"] - prior_close),
            "vw": sign(in_session[-1]["c"] - average)}


def etf_state(bars: list[dict], minute: int, close: int = REG_CLOSE) -> dict | None:
    """매매할 ETF의 종가·세션 VWAP·RSI14·ATR14. 봉이 15개 미만이면 None."""
    session = session_of(minute, close)
    if not session:
        return None
    start = PRE_OPEN if session == "pre" else REG_OPEN
    in_session = [b for b in _upto(bars, minute) if start <= b["m"]]
    if len(in_session) < 15 or in_session[-1]["m"] != minute - BAR:
        return None
    average = vwap(in_session)
    rsi = wilder_rsi([b["c"] for b in in_session])
    atr = wilder_atr(in_session)
    if average is None or rsi is None or atr is None:
        return None
    return {"close": in_session[-1]["c"], "vwap": average, "rsi": rsi, "atr": atr}


# ── 진입 신호 ─────────────────────────────────────────────
def signal(z: int, features: dict, etf: dict | None) -> str | None:
    """기술 명세 4절의 진입 조건. 모두 맞으면 'SOXL'(상승) 또는 'SOXS'(하락)."""
    keys = FEATURE_TICKERS
    if z == 0 or any(features.get(k) is None for k in keys):
        return None
    if any(x != z for x in features["SOXX"]["trends"]):
        return None
    if sum(features[k]["trends"][0] == z for k in keys) < 3:
        return None
    if any(features[k][field] != z for k in ("SOXX", "QQQ")
           for field in ("gap", "vw")):
        return None
    if etf is None or not (etf["close"] > etf["vwap"] and 50 <= etf["rsi"] <= 70):
        return None
    return "SOXL" if z == 1 else "SOXS"


def explain(z: int, features: dict, etf: dict | None) -> list[dict]:
    """조건별 통과/실패/미확인 — 화면과 매매일지에 쓴다. 판단 자체는 signal()."""
    def item(name, state, detail=""):
        return {"name": name, "state": state, "detail": detail}

    label = {1: "상승(정배열)", -1: "하락(역배열)", 0: "횡보"}[z]
    checks = [item("SOXX 국면", PASS if z else FAIL, label)]
    if z == 0:
        return checks + [item("나머지 조건", UNKNOWN,
                              "횡보 국면이라 계산하지 않는다(신규 진입 없음)")]
    missing = [k for k in FEATURE_TICKERS if features.get(k) is None]
    checks.append(item("5종목 데이터", UNKNOWN if missing else PASS,
                       "계산 불가: " + ", ".join(missing) if missing
                       else "5종목 모두 유효"))
    if missing:
        return checks + [item("나머지 조건", UNKNOWN, "데이터가 모자라 진입하지 않는다")]
    soxx = features["SOXX"]["trends"]
    checks.append(item("SOXX 15·30·60·120분 방향",
                       PASS if all(x == z for x in soxx) else FAIL,
                       "/".join(f"{x:+d}" for x in soxx)))
    same = [k for k in FEATURE_TICKERS if features[k]["trends"][0] == z]
    checks.append(item("5종목 중 3개 이상 동조(15분)",
                       PASS if len(same) >= 3 else FAIL,
                       f"{len(same)}개: {', '.join(same) or '-'}"))
    for field, name in (("gap", "SOXX·QQQ 갭 방향"), ("vw", "SOXX·QQQ VWAP 방향")):
        values = [features[k][field] for k in ("SOXX", "QQQ")]
        checks.append(item(name, PASS if all(v == z for v in values) else FAIL,
                           "/".join(f"{v:+d}" for v in values)))
    if etf is None:
        checks.append(item("ETF 종가 > VWAP · RSI 50~70", UNKNOWN,
                           "ETF 봉이 15개 미만이거나 직전 봉이 없다"))
        return checks
    checks.append(item("ETF 종가 > VWAP",
                       PASS if etf["close"] > etf["vwap"] else FAIL,
                       f"{etf['close']:.2f} / {etf['vwap']:.2f}"))
    checks.append(item("ETF RSI 50~70", PASS if 50 <= etf["rsi"] <= 70 else FAIL,
                       f"{etf['rsi']:.1f}"))
    return checks


# ── 모험적 조건 (문서 기준과 다른 별도 버전) ───────────────
# 문서 기준은 조건이 여러 겹이라 신호가 드물다. 분석할 표본을 늘리려고 조건을
# 푼 것이 '모험적' 프로필이다. 연구로 검증된 조건이 아니므로 결과는 문서 기준과
# 섞지 않고 따로 적는다(전략 버전에 -ADV가 붙는다).
PROFILES = {"strict": "문서 기준", "adventure": "모험적"}
ADV_RSI = (45.0, 80.0)
ADV_MIN_DAILY = 20


def regime_adventure(closes: list[float]) -> int:
    """모험적 국면: MA5가 MA20 위면 상승, 아래면 하락 (정배열·기울기는 보지 않는다)."""
    if len(closes) < ADV_MIN_DAILY:
        return 0
    return sign(sum(closes[-5:]) / 5 - sum(closes[-20:]) / 20)


def loose_features(bars: list[dict], minute: int, prior_close: float | None,
                   close: int = REG_CLOSE) -> dict | None:
    """계산되는 것만 채운 특징. 직전 봉(m-5)이 없으면 None, 못 구한 항목은 None.

    방향은 시간축별로 따로 구하고, 갭은 프리마켓 첫 봉의 시가로 본다.
    """
    session = session_of(minute, close)
    if not session:
        return None
    done = _upto(bars, minute)
    by_minute = {b["m"]: b["c"] for b in done}
    last = by_minute.get(minute - BAR)
    if last is None:
        return None
    directions = []
    for span in TREND_SPANS:
        past = by_minute.get(minute - BAR - span)
        directions.append(None if past is None else sign(last - past))
    start = PRE_OPEN if session == "pre" else REG_OPEN
    average = vwap([b for b in done if start <= b["m"]])
    pre = [b for b in bars if PRE_OPEN <= b["m"] < REG_OPEN]
    gap = (sign(pre[0]["o"] - prior_close)
           if pre and prior_close and prior_close > 0 else None)
    return {"trends": directions, "gap": gap,
            "vw": None if average is None else sign(last - average)}


def etf_state_loose(bars: list[dict], minute: int,
                    close: int = REG_CLOSE) -> dict | None:
    """ETF 상태(모험적): 세션 봉이 15개가 안 되면 그날 프리마켓 봉까지 이어서
    RSI·ATR을 구한다 — 정규장 10:00·10:15 후보도 평가할 수 있게 된다."""
    session = session_of(minute, close)
    if not session:
        return None
    done = _upto(bars, minute)
    start = PRE_OPEN if session == "pre" else REG_OPEN
    in_session = [b for b in done if start <= b["m"]]
    if not in_session or in_session[-1]["m"] != minute - BAR:
        return None
    series = in_session if len(in_session) >= 15 else done
    average = vwap(in_session)
    rsi = wilder_rsi([b["c"] for b in series])
    atr = wilder_atr(series)
    if average is None or rsi is None or atr is None:
        return None
    return {"close": in_session[-1]["c"], "vwap": average, "rsi": rsi, "atr": atr}


def _adventure_parts(z: int, features: dict, etf: dict | None) -> list[tuple]:
    """(조건 이름, 통과 여부 또는 None(미확인), 값) 목록."""
    label = {1: "상승(MA5 > MA20)", -1: "하락(MA5 < MA20)", 0: "판단 불가"}[z]
    parts = [("SOXX 국면(모험적)", bool(z) if z else None, label)]
    if z == 0:
        return parts
    soxx, qqq = features.get("SOXX"), features.get("QQQ")
    if soxx is None:
        parts.append(("SOXX 방향(15분 포함 3개 이상)", None, "직전 봉이 없다"))
    else:
        agree = sum(1 for x in soxx["trends"] if x == z)
        text = "/".join("?" if x is None else f"{x:+d}" for x in soxx["trends"])
        parts.append(("SOXX 방향(15분 포함 3개 이상)",
                      soxx["trends"][0] == z and agree >= 3, text))
    same = [k for k in FEATURE_TICKERS
            if features.get(k) and features[k]["trends"][0] == z]
    seen = [k for k in FEATURE_TICKERS
            if features.get(k) and features[k]["trends"][0] is not None]
    parts.append(("5종목 중 2개 이상 동조(15분)",
                  True if len(same) >= 2 else
                  None if len(seen) < len(FEATURE_TICKERS) else False,
                  f"{len(same)}개: {', '.join(same) or '-'}"))
    values = [None if f is None else f["vw"] for f in (soxx, qqq)]
    parts.append(("SOXX·QQQ VWAP 방향",
                  None if None in values else all(v == z for v in values),
                  "/".join("?" if v is None else f"{v:+d}" for v in values)))
    if etf is None:
        parts.append(("ETF 종가 > VWAP", None, "ETF 봉이 모자라다"))
        parts.append((f"ETF RSI {ADV_RSI[0]:.0f}~{ADV_RSI[1]:.0f}", None, "-"))
    else:
        parts.append(("ETF 종가 > VWAP", etf["close"] > etf["vwap"],
                      f"{etf['close']:.2f} / {etf['vwap']:.2f}"))
        parts.append((f"ETF RSI {ADV_RSI[0]:.0f}~{ADV_RSI[1]:.0f}",
                      ADV_RSI[0] <= etf["rsi"] <= ADV_RSI[1], f"{etf['rsi']:.1f}"))
    return parts


def signal_adventure(z: int, features: dict, etf: dict | None) -> str | None:
    """모험적 진입 조건: 모든 항목이 통과여야 한다(미확인은 진입하지 않는다)."""
    parts = _adventure_parts(z, features, etf)
    if z == 0 or any(ok is not True for _name, ok, _value in parts):
        return None
    return "SOXL" if z == 1 else "SOXS"


def explain_adventure(z: int, features: dict, etf: dict | None) -> list[dict]:
    return [{"name": name,
             "state": UNKNOWN if ok is None else PASS if ok else FAIL,
             "detail": value}
            for name, ok, value in _adventure_parts(z, features, etf)]


def decide(profile: str, closes: list[float], bars: dict, minute: int,
           prior_closes: dict, close: int = REG_CLOSE,
           gap_open: str = "exact") -> dict:
    """한 프로필의 판단: {"z", "ticker", "checks", "etf_code", "etf"}.

    bars: 종목 → 그날 5분봉. prior_closes: 종목 → 전일 종가.
    """
    strict = profile == "strict"
    if strict and len(closes) < MIN_DAILY_BARS:
        return {"z": 0, "ticker": None, "etf_code": None, "etf": None,
                "checks": [{"name": "SOXX 국면", "state": UNKNOWN,
                            "detail": f"일봉 {len(closes)}개 — 55개가 필요하다"}]}
    z = regime(closes) if strict else regime_adventure(closes)
    etf_code = {1: "SOXL", -1: "SOXS"}.get(z)
    features = {}
    for code in FEATURE_TICKERS:
        rows = bars.get(code) or []
        features[code] = (
            ticker_features(rows, minute, prior_closes.get(code), close, gap_open)
            if strict else
            loose_features(rows, minute, prior_closes.get(code), close))
    etf = None
    if etf_code:
        rows = bars.get(etf_code) or []
        etf = (etf_state(rows, minute, close) if strict
               else etf_state_loose(rows, minute, close))
    if strict:
        ticker, checks = signal(z, features, etf), explain(z, features, etf)
    else:
        ticker = signal_adventure(z, features, etf)
        checks = explain_adventure(z, features, etf)
    return {"z": z, "ticker": ticker, "checks": checks, "etf_code": etf_code,
            "etf": etf}


# ── 비중·수량·청산 기준 ───────────────────────────────────
def weight(atr: float, prior_close: float, version: str) -> float:
    """계좌 대비 투입 비중. V5-A는 ATR/가격이 클수록 줄인다(최소 25%)."""
    if version.startswith("STR-V4A"):
        return 1.0
    if prior_close <= 0 or atr < 0:
        raise ValueError("invalid ATR/price")
    return max(.25, min(1., floor(.01 / max(.01, 2 * atr / prior_close) * 4) / 4))


def order_qty(cash: float, equity: float, w: float, price: float,
              fee: float = FEE) -> int:
    """정수 주문 수량 = floor(min(주문가능현금, 자산×비중) / (체결가×(1+수수료)))."""
    if price <= 0:
        return 0
    return max(0, int(min(cash, equity * w) // (price * (1 + fee))))


def thresholds(p: float, w: float, day_equity: float = 1.,
               f: float = FEE, s: float = SLIP) -> dict | None:
    """체결가 p 기준 익절·손절 발동가(시장가격). 당일 ±2%에 닿았으면 None.

    순수익 = x/C - 1, C = p(1+f)/((1-f)(1-s)). 손절 폭은 당일 손실이 -2%를
    넘지 않도록 줄인다: r = min(2%, (1 - 0.98/E)/w).
    """
    if not .98 < day_equity < 1.02:
        return None
    r = min(MAX_RISK, (1 - .98 / day_equity) / w)
    conv = p * (1 + f) / ((1 - f) * (1 - s))
    return {"target_trigger": conv * (1 + TARGET), "stop_trigger": conv * (1 - r),
            "risk": r, "conv": conv}


def simulate_exit(bars: list[dict], tp: float, sl: float,
                  mode: str = "LEGACY_REPLAY") -> tuple[float, str, int]:
    """5분봉으로 청산을 재현한다 → (청산가, 사유, 봉 번호).

    LEGACY_REPLAY: 연구 코드의 순서 그대로. 시가가 익절가 이상이어도 같은 봉
    저가가 손절가 이하면 손절로 처리하는 알려진 결함을 유지한다.
    FIXED: 시가 갭을 먼저 처리한 뒤, 봉 안에서 양쪽에 닿으면 손절 우선.
    """
    if not bars:
        raise ValueError("no bars")
    for i, bar in enumerate(bars):
        if mode == "LEGACY_REPLAY":
            if bar["o"] <= sl or bar["l"] <= sl:
                return (bar["o"] if bar["o"] <= sl else sl), "손절", i
            if bar["o"] >= tp or bar["h"] >= tp:
                return tp, "익절", i
        else:
            if bar["o"] <= sl:
                return bar["o"], "손절", i
            if bar["o"] >= tp:
                return tp, "익절", i
            if bar["l"] <= sl:
                return sl, "손절", i
            if bar["h"] >= tp:
                return tp, "익절", i
    return bars[-1]["c"], "세션 종료", len(bars) - 1


# ── 검증: 블록 부트스트랩과 승인 게이트 ───────────────────
def block_bootstrap(r: list[float], block: int, reps: int = 10000,
                    seed: int = 20261203) -> dict:
    """일별 순수익(무거래일 0 포함)의 블록 부트스트랩.

    연속 block일 묶음을 복원추출해 같은 길이의 경로를 만들고, 최종 수익 분위,
    손실 확률, 일별 기준 MDD를 낸다. 표준 라이브러리 난수를 쓰므로 같은 seed의
    numpy 구현과 숫자가 똑같지는 않다(분포는 같다).
    """
    n = len(r)
    if n < block or block < 1 or any(x != x or abs(x) == float("inf") for x in r):
        raise ValueError("invalid sample")
    rng = random.Random(seed)
    pieces = -(-n // block)
    finals, drawdowns = [], []
    for _ in range(reps):
        path: list[float] = []
        for _ in range(pieces):
            start = rng.randrange(0, n - block + 1)
            path.extend(r[start:start + block])
        equity = peak = 1.0
        worst = 0.0
        for x in path[:n]:
            equity *= 1 + x
            peak = max(peak, equity)
            worst = min(worst, equity / peak - 1)
        finals.append(equity - 1)
        drawdowns.append(worst)

    def quantile(values: list[float], q: float) -> float:
        ordered = sorted(values)
        pos = (len(ordered) - 1) * q
        low = int(pos)
        high = min(low + 1, len(ordered) - 1)
        return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)

    return {"quantiles": [quantile(finals, q) for q in (.05, .5, .95)],
            "loss_prob": sum(x < 0 for x in finals) / reps,
            "mdd_p05": quantile(drawdowns, .05),
            "terminal_loss": {str(x): sum(v <= -x for v in finals) / reps
                              for x in (.05, .1, .2)},
            "drawdown_risk": {str(x): sum(v <= -x for v in drawdowns) / reps
                              for x in (.05, .1, .2)}}


def approval_gate(trades: list[dict], daily_returns: list[float]) -> list[dict]:
    """실거래 승인 게이트(제안 기준, 통계적으로 입증된 합격선이 아니다).

    trades: [{"ret": 순수익, "account_ret": 계좌 수익, "reason": 사유}].
    항목마다 통과/실패/미확인을 돌려준다. 전부 통과해도 실거래가 자동으로
    열리지 않는다 — 독립 표본 검증·장애 시험·사용자 승인이 따로 필요하다.
    """
    def item(name, state, detail):
        return {"name": name, "state": state, "detail": detail}

    count = len(trades)
    total = 1.0
    for x in daily_returns:
        total *= 1 + x
    equity = peak = 1.0
    mdd = 0.0
    for x in daily_returns:
        equity *= 1 + x
        peak = max(peak, equity)
        mdd = min(mdd, equity / peak - 1)
    hits = sum(1 for t in trades if t.get("reason") == "익절")
    out = [
        item("순수익이 양수",
             UNKNOWN if not daily_returns else PASS if total > 1 else FAIL,
             f"{(total - 1) * 100:+.2f}% (끝난 거래일 {len(daily_returns)}일)"),
        item("거래 30회 이상", PASS if count >= 30 else FAIL, f"{count}회"),
        item("목표 도달률 60% 이상",
             UNKNOWN if not count else PASS if hits / count >= .6 else FAIL,
             f"{hits}/{count}"),
        item("MDD 5% 이하(일별 기준)",
             UNKNOWN if not daily_returns else PASS if mdd >= -.05 else FAIL,
             f"{mdd * 100:.2f}%"),
        item("수익/MDD 2 이상",
             UNKNOWN if mdd == 0 else
             PASS if (total - 1) / abs(mdd) >= 2 else FAIL,
             "-" if mdd == 0 else f"{(total - 1) / abs(mdd):.2f}"),
    ]
    if len(daily_returns) >= 20:
        boot = block_bootstrap(daily_returns, 10, reps=2000)
        out.append(item("블록 부트스트랩 손실 확률 10% 이하",
                        PASS if boot["loss_prob"] <= .1 else FAIL,
                        f"{boot['loss_prob'] * 100:.1f}%"))
    else:
        out.append(item("블록 부트스트랩 손실 확률 10% 이하", UNKNOWN,
                        f"일별 표본 {len(daily_returns)}일 (20일 이상 필요)"))
    out.append(item("독립 표본(240거래일) 검증", UNKNOWN,
                    "10차 검증 미완료 — 이 프로그램 밖에서 수행해야 한다"))
    out.append(item("0.2% 슬리피지에서도 양의 성과", UNKNOWN,
                    "모의매매로는 확인할 수 없다 — 백테스트 필요"))
    return out
