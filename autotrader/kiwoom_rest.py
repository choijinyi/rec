"""키움증권 REST API 클라이언트 (OCX 불필요, 표준 라이브러리만 사용).

- 토큰: POST {host}/oauth2/token  (grant_type=client_credentials, appkey, secretkey)
- 현재가: POST {host}/api/dostk/stkinfo, api-id=ka10001, body {stk_cd} → cur_prc
- 주문:  POST {host}/api/dostk/ordr,  api-id=kt10000(매수)/kt10001(매도)

모의투자 도메인(mockapi.kiwoom.com)이 기본이며, 실전(api.kiwoom.com)은
호출부에서 명시적으로 선택해야 한다. LiveTrader의 MarketAPI 프로토콜
(current_price, send_market_order)을 그대로 구현하므로 실시간 루프를
OCX 버전과 동일하게 재사용한다.
"""

from __future__ import annotations

import configparser
import json
import logging
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

MOCK_HOST = "https://mockapi.kiwoom.com"
REAL_HOST = "https://api.kiwoom.com"

# 국내주식
_API_PRICE_KR = ("/api/dostk/stkinfo", "ka10001")
_API_ORDER_KR = {"buy": ("/api/dostk/ordr", "kt10000"),
                 "sell": ("/api/dostk/ordr", "kt10001")}
# 미국주식 (주문은 지정가 방식: ord_uv 필수)
_API_PRICE_US = ("/api/us/mrkcond", "usa20100")
# 현재가 10호가 — usa20100이 서버 오류(1632 등)를 낼 때의 대체 시세원
_API_PRICE_US_BID = ("/api/us/mrkcond", "usa20101")
# 틱 차트 — mrkcond 엔드포인트가 통째로 죽었을 때의 3차 시세원 (다른 엔드포인트)
_API_PRICE_US_TICK = ("/api/us/chart", "usa06010")
_API_ORDER_US = {"buy": ("/api/us/ordr", "ust20000"),
                 "sell": ("/api/us/ordr", "ust20001")}
# 분봉 차트 — AI 매매 시점 판단에 넘길 장중 흐름
_API_BARS_US = ("/api/us/chart", "usa06011")
_API_BARS_KR = ("/api/dostk/chart", "ka10080")
# 미국주식 현재가 응답에서 시도할 필드 후보
_US_PRICE_KEYS = ("cur_prc", "last_pric", "cur_pric", "now_pric", "prpr")

# 순위 조회 (추천 후보 수집용): (market, criteria) → (경로, api-id, 본문)
_API_RANK = {
    ("kr", "volume"): ("/api/dostk/rkinfo", "ka10030", {   # 당일거래량상위
        "mrkt_tp": "000", "sort_tp": "1", "mang_stk_incls": "0", "crd_tp": "0",
        "trde_qty_tp": "0", "pric_tp": "0", "trde_prica_tp": "0",
        "mrkt_open_tp": "0", "stex_tp": "3",
    }),
    ("kr", "change"): ("/api/dostk/rkinfo", "ka10027", {   # 전일대비등락률상위
        "mrkt_tp": "000", "sort_tp": "1", "trde_qty_cnd": "0000",
        "stk_cnd": "0", "crd_cnd": "0", "updown_incls": "1",
        "pric_cnd": "0", "trde_prica_cnd": "0", "stex_tp": "3",
    }),
    ("kr", "value"): ("/api/dostk/rkinfo", "ka10032", {    # 거래대금상위
        "mrkt_tp": "000", "mang_stk_incls": "0", "stex_tp": "3",
    }),
    ("us", "value"): ("/api/us/rkinfo", "usa20530", {      # 당일 거래대금 상위
        "stex_tp": "0", "inds_cd": "", "stk_tp": "0", "trde_qty_tp": "0",
        "qry_tp": "1", "stk_cnd": "0", "pric_cnd": "0", "trde_prica_cnd": "0",
    }),
    ("us", "volume"): ("/api/us/rkinfo", "usa20530", {     # 당일 거래량 상위
        "stex_tp": "0", "inds_cd": "", "stk_tp": "0", "trde_qty_tp": "0",
        "qry_tp": "0", "stk_cnd": "0", "pric_cnd": "0", "trde_prica_cnd": "0",
    }),
    ("us", "change"): ("/api/us/rkinfo", "usa20910", {     # 전일대비 등락률상위
        "stex_tp": "0", "inds_cd": "", "inds_cls_tp": "0", "sort_tp": "1",
        "stk_tp": "0", "stk_cnd": "0", "pric_cnd": "0",
        "trde_prica_cnd": "0", "trde_qty_tp": "",
    }),
}
RANK_CRITERIA_LABELS = {"volume": "당일 거래량 상위", "change": "등락률 상위",
                        "value": "당일 거래대금 상위"}

Transport = Callable[[str, dict, dict], dict]


class KiwoomRestError(RuntimeError):
    pass


def _decode_json(raw: bytes, url: str) -> dict:
    """서버 응답을 JSON으로 해석한다. 빈/비정상 응답은 원인 안내와 함께 실패."""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        raise KiwoomRestError(
            f"키움 서버가 빈 응답을 반환했다 ({url}). "
            "서버 점검 시간이거나 일시 장애일 수 있으니 잠시 후 다시 시도해 달라."
        )
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise KiwoomRestError(
            f"키움 서버 응답이 JSON이 아니다 ({url}): {text[:200]}"
        ) from None


# 요청 간 최소 간격: 포지션 감시(종목 수만큼 연속 조회)와 백그라운드 탐색이
# 겹칠 때 순간 폭주로 서버가 1632(처리 중 오류)를 내는 것을 막는다
_RATE_LOCK = threading.Lock()
_MIN_REQUEST_INTERVAL = 0.25
_last_request_at = 0.0


def _rate_limit_wait() -> None:
    global _last_request_at
    with _RATE_LOCK:
        wait = _MIN_REQUEST_INTERVAL - (time.monotonic() - _last_request_at)
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.monotonic()


def _http_post(url: str, headers: dict, body: dict) -> dict:
    _rate_limit_wait()
    import urllib.error

    data = json.dumps(body).encode("utf-8")
    error: KiwoomRestError | None = None
    for attempt in (1, 2):  # 일시 장애는 1회 재시도
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return _decode_json(resp.read(), url)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return json.loads(raw.decode("utf-8"))  # JSON 오류 응답은 그대로 전달
            except (json.JSONDecodeError, UnicodeDecodeError):
                error = KiwoomRestError(
                    f"HTTP {e.code} 오류 ({url}): {raw[:200]!r}")
        except urllib.error.URLError as e:
            error = KiwoomRestError(f"네트워크 오류 ({url}): {e.reason}")
        except KiwoomRestError as e:
            error = e
        if attempt == 1:
            logger.warning("요청 실패, 1초 후 재시도: %s", error)
            time.sleep(1.0)
    assert error is not None
    raise error


class KiwoomRestClient:
    """MarketAPI 프로토콜 구현. transport 주입으로 테스트 가능."""

    def __init__(self, appkey: str, secretkey: str, mock: bool = True,
                 market: str = "kr", exchange: str = "ND",
                 transport: Transport = _http_post):
        if not appkey or not secretkey:
            raise KiwoomRestError(
                "API 키가 없다. openapi.kiwoom.com 에서 발급받은 appkey/secretkey를 "
                "config.ini에 입력해야 한다."
            )
        if market not in ("kr", "us"):
            raise KiwoomRestError(f"market은 'kr' 또는 'us'여야 한다: {market}")
        self.appkey = appkey
        self.secretkey = secretkey
        self.mock = mock
        self.market = market
        self.exchange = exchange  # 미국주식 거래소 구분 (ND=나스닥 등)
        self.host = MOCK_HOST if mock else REAL_HOST
        self._transport = transport
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._last_prices: dict[str, float] = {}
        self._quote_pref = ""          # 최근 성공한 대체 시세 소스 (bid/tick)
        self._quote_pref_until = 0.0   # 그 소스를 우선 쓰는 기한(monotonic)
        self._exchanges: dict[str, str] = {}      # 종목별 거래소구분 캐시 (NA/ND/NY)

    # ── 인증 ────────────────────────────────────────────────
    def _ensure_token(self) -> str:
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        res = self._transport(
            self.host + "/oauth2/token",
            {"Content-Type": "application/json;charset=UTF-8"},
            {"grant_type": "client_credentials",
             "appkey": self.appkey, "secretkey": self.secretkey},
        )
        token = res.get("token")
        if not token:
            hint = ""
            if "투자구분" in str(res):
                hint = (
                    "\n→ 키 종류와 접속 서버가 어긋났다. 모의투자(mode=mock)에는 "
                    "openapi.kiwoom.com에서 발급한 '모의투자용' 키가, "
                    "실전(mode=real)에는 '실전용' 키가 필요하다. "
                    "config.ini의 mode와 키를 같은 종류로 맞춰야 한다."
                )
            raise KiwoomRestError(f"토큰 발급 실패: {res}{hint}")
        self._token = token
        # expires_dt(yyyyMMddHHmmss)가 있으면 사용, 없으면 23시간으로 가정
        expires_dt = str(res.get("expires_dt", ""))
        if len(expires_dt) == 14:
            expires = time.mktime(time.strptime(expires_dt, "%Y%m%d%H%M%S"))
        else:
            expires = time.time() + 23 * 3600
        self._token_expires_at = expires
        logger.info("접근토큰 발급 완료 (%s)", "모의투자" if self.mock else "실전")
        return token

    def _call(self, path: str, api_id: str, body: dict) -> dict:
        token = self._ensure_token()
        headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "authorization": f"Bearer {token}",
            "api-id": api_id,
        }
        res = self._transport(self.host + path, headers, body)
        code = res.get("return_code")
        if code is not None and int(code) != 0:
            raise KiwoomRestError(
                f"{api_id} 실패 (return_code={code}): {res.get('return_msg', '')}")
        return res

    # ── MarketAPI 구현 ──────────────────────────────────────
    @staticmethod
    def _parse_price(raw) -> float:
        return abs(float(str(raw).replace(",", "").replace("+", "")))

    def resolve_exchange(self, code: str) -> str:
        """종목의 거래소구분(NA=AMEX, ND=NASDAQ, NY=NYSE)을 조회·캐시한다."""
        cached = self._exchanges.get(code)
        if cached:
            return cached
        try:
            res = self._call("/api/us/stkinfo", "usa10098", {"stk_cd": code})
            rows = res.get("list") or []
            ex = str(rows[0].get("stex_tp", "")).strip() if rows else ""
        except (KiwoomRestError, IndexError, AttributeError):
            ex = ""
        ex = ex or self.exchange
        self._exchanges[code] = ex
        return ex

    def _us_price_once(self, code: str, api: tuple, exchange: str) -> float:
        res = self._call(api[0], api[1], {"stex_tp": exchange, "stk_cd": code})
        for key in _US_PRICE_KEYS:
            if res.get(key) not in (None, ""):
                return self._parse_price(res[key])
        raise KiwoomRestError(
            f"미국주식 현재가 필드를 찾지 못했다. 응답 키: {sorted(res.keys())}")

    def _us_tick_price(self, code: str, exchange: str) -> float:
        """틱 차트(usa06010)의 최근 체결가. mrkcond 엔드포인트 장애 때의 3차 시세원."""
        res = self._call(_API_PRICE_US_TICK[0], _API_PRICE_US_TICK[1],
                         {"stex_tp": exchange, "stk_cd": code,
                          "tic_scope": "1", "upd_stkpc_tp": "0",
                          "exrt_appl_tp": "0"})
        for row in (res.get("result_list") or [])[:3]:
            raw = row.get("cur_prc")
            if raw not in (None, ""):
                return self._parse_price(raw)
        raise KiwoomRestError("틱 차트에서 현재가를 찾지 못했다")

    def _us_price(self, code: str) -> float:
        """미국 시세 3중 조회: 현재가(usa20100) → 10호가(usa20101) → 틱차트(usa06010).

        20100/20101은 같은 mrkcond 엔드포인트라 함께 죽을 수 있어, 다른
        엔드포인트(chart)의 틱 종가를 마지막 보루로 둔다. 첫 실패 시
        거래소 구분을 한 번 재확인하고(캐시 오염 치유), 대체 소스가
        성공하면 2분간 그 소스를 우선 사용해 실패 호출을 반복하지 않는다.
        """
        fetchers = {
            "main": lambda ex: self._us_price_once(code, _API_PRICE_US, ex),
            "bid": lambda ex: self._us_price_once(code, _API_PRICE_US_BID, ex),
            "tick": lambda ex: self._us_tick_price(code, ex),
        }
        order = ["main", "bid", "tick"]
        if time.monotonic() < self._quote_pref_until and self._quote_pref in order:
            order.remove(self._quote_pref)
            order.insert(0, self._quote_pref)
        exchange = self.resolve_exchange(code)
        first_err = None
        tried_refresh = False
        i = 0
        while i < len(order):
            name = order[i]
            try:
                price = fetchers[name](exchange)
            except KiwoomRestError as e:
                if first_err is None:
                    first_err = e
                if not tried_refresh:
                    # 순위 응답이 심은 거래소 구분이 틀렸을 수 있으니 재확인
                    tried_refresh = True
                    self._exchanges.pop(code, None)
                    fresh = self.resolve_exchange(code)
                    if fresh != exchange:
                        exchange = fresh
                        continue   # 같은 소스를 새 거래소 구분으로 재시도
                i += 1
                continue
            if name == "main":
                self._quote_pref_until = 0.0
            elif self._quote_pref != name:
                self._quote_pref = name
                self._quote_pref_until = time.monotonic() + 120
                logger.info("%s 시세를 대체 소스(%s)로 조회한다", code,
                            "10호가(usa20101)" if name == "bid"
                            else "틱차트(usa06010)")
            else:
                self._quote_pref_until = time.monotonic() + 120
            return price
        raise first_err

    def current_price(self, code: str) -> float:
        if self.market == "us":
            price = self._us_price(code)
        else:
            res = self._call(_API_PRICE_KR[0], _API_PRICE_KR[1], {"stk_cd": code})
            raw = res.get("cur_prc")
            if raw in (None, ""):
                raise KiwoomRestError(
                    f"현재가(cur_prc)를 찾지 못했다. 응답 키: {sorted(res.keys())}")
            price = self._parse_price(raw)
        self._last_prices[code] = price
        return price

    def best_bid_ask(self, code: str) -> tuple[float, float]:
        """최우선 (매수호가, 매도호가). 호가 간격으로 유동성을 확인하는 데 쓴다."""
        if self.market == "us":
            res = self._call(_API_PRICE_US_BID[0], _API_PRICE_US_BID[1],
                             {"stex_tp": self.resolve_exchange(code),
                              "stk_cd": code})
            bid_raw, ask_raw = res.get("fpr_buy_bid"), res.get("fpr_sel_bid")
        else:
            res = self._call("/api/dostk/mrkcond", "ka10004", {"stk_cd": code})
            bid_raw, ask_raw = res.get("buy_fpr_bid"), res.get("sel_fpr_bid")
        if bid_raw in (None, "") or ask_raw in (None, ""):
            raise KiwoomRestError(f"{code} 호가를 찾지 못했다")
        bid, ask = self._parse_price(bid_raw), self._parse_price(ask_raw)
        if bid <= 0 or ask <= 0:
            raise KiwoomRestError(f"{code} 호가가 비어 있다 (매수 {bid}, 매도 {ask})")
        return bid, ask

    def minute_bars(self, code: str, scope: int = 1, count: int = 90) -> list[dict]:
        """최근 분봉을 오래된 것부터 돌려준다: [{"t", "o", "h", "l", "c", "v"}].

        t는 체결시각(YYYYMMDDHHMMSS). AI 매매 시점 판단의 입력으로 쓴다.
        """
        if self.market == "us":
            res = self._call(_API_BARS_US[0], _API_BARS_US[1],
                             {"stex_tp": self.resolve_exchange(code),
                              "stk_cd": code, "tic_scope": str(scope),
                              "upd_stkpc_tp": "0", "exrt_appl_tp": "0"})
            rows = res.get("result_list") or []
        else:
            res = self._call(_API_BARS_KR[0], _API_BARS_KR[1],
                             {"stk_cd": code, "tic_scope": str(scope),
                              "upd_stkpc_tp": "1"})
            rows = res.get("stk_min_pole_chart_qry") or []
        bars = []
        for row in rows:
            try:
                close = self._parse_price(row.get("cur_prc"))
            except (TypeError, ValueError):
                continue
            if close <= 0:
                continue

            def num(key, default=close):
                try:
                    return self._parse_price(row.get(key)) or default
                except (TypeError, ValueError):
                    return default
            bars.append({"t": str(row.get("cntr_tm", "")).strip(),
                         "o": num("open_pric"), "h": num("high_pric"),
                         "l": num("low_pric"), "c": close,
                         "v": num("trde_qty", 0.0)})
        if not bars:
            raise KiwoomRestError(f"{code} 분봉을 받지 못했다")
        bars.sort(key=lambda b: b["t"])
        return bars[-count:]

    def daily_bars(self, code: str, count: int = 80) -> list[dict]:
        """미국주식 일봉(usa06012)을 오래된 것부터: [{"d": "YYYYMMDD", "c": 종가}].

        수정주가 기준이다. 시작일자의 뜻(그날부터인지 그날까지인지)이 명세에
        분명하지 않아, 먼저 비워서 조회하고 모자라면 약 130일 전으로 다시 조회해
        더 많이 받은 쪽을 쓴다. 최신 여부는 쓰는 쪽에서 확인한다.
        """
        if self.market != "us":
            raise KiwoomRestError("일봉 조회는 미국주식만 지원한다")
        best: list[dict] = []
        older = time.strftime("%Y%m%d", time.gmtime(time.time() - 130 * 86400))
        for start in ("", older):
            res = self._call("/api/us/chart", "usa06012",
                             {"stex_tp": self.resolve_exchange(code),
                              "stk_cd": code, "strt_dt": start,
                              "upd_stkpc_tp": "1", "exrt_appl_tp": "0"})
            rows = []
            for row in res.get("result_list") or []:
                day = str(row.get("dt", "")).strip()
                try:
                    close = self._parse_price(row.get("cur_prc"))
                except (TypeError, ValueError):
                    continue
                if len(day) == 8 and day.isdigit() and close > 0:
                    rows.append({"d": day, "c": close})
            if len(rows) > len(best):
                best = rows
            if len(best) >= count:
                break
        if not best:
            raise KiwoomRestError(f"{code} 일봉을 받지 못했다")
        unique = {row["d"]: row for row in best}
        return [unique[day] for day in sorted(unique)][-count:]

    def send_market_order(self, account_no: str, code: str, side: str,
                          quantity: int, kr_exchange: str = "KRX",
                          limit_price: float | None = None) -> str:
        """시장가(근사) 주문. kr_exchange: KRX(정규장) | NXT(장전·장후 대체거래소).

        NXT로 보낼 때는 시장가 대신 직전 시세 지정가로 집행한다.
        """
        if self.market == "us":
            # 같은 종목의 미체결 주문이 남아 있으면 자전거래 거부(999999)와
            # 유령 포지션의 원인이 되므로 먼저 취소한다
            try:
                self.cancel_open_orders(code)
            except Exception as e:
                logger.warning("%s 미체결 취소 중 오류(주문은 계속 진행): %s", code, e)
            # 미국주식은 시장가 코드가 없어 해당 종목의 직전 시세 지정가로 집행한다
            last = limit_price or self._last_prices.get(code)
            if last is None:
                raise KiwoomRestError(f"{code}의 직전 시세가 없어 주문 단가를 정할 수 없다")
            path, api_id = _API_ORDER_US[side]
            body = {
                "stex_tp": self.resolve_exchange(code),
                "stk_cd": code,
                "ord_qty": str(quantity),
                "ord_uv": f"{last:.2f}",
                "trde_tp": "00",     # 00 = 지정가
            }
            if side == "sell":
                body["stop_pric"] = ""
        else:
            path, api_id = _API_ORDER_KR[side]
            if kr_exchange == "NXT":
                last = self._last_prices.get(code)
                if last is None:
                    raise KiwoomRestError(
                        f"{code}의 직전 시세가 없어 NXT 주문 단가를 정할 수 없다")
                ord_uv, trde_tp = f"{last:.0f}", "0"   # 0 = 보통(지정가)
            else:
                ord_uv, trde_tp = "", "3"              # 3 = 시장가
            body = {
                "dmst_stex_tp": kr_exchange,
                "stk_cd": code,
                "ord_qty": str(quantity),
                "ord_uv": ord_uv,
                "trde_tp": trde_tp,
                "cond_uv": "",
            }
        res = self._call(path, api_id, body)
        ord_no = str(res.get("ord_no", "")).strip()
        logger.info("주문 전송: [%s] %s %s %d주 (주문번호=%s)",
                    self.market, code, side, quantity, ord_no or "?")
        return ord_no

    def top_stocks(self, criteria: str = "volume", limit: int = 10) -> list[dict]:
        """순위 상위 종목 목록(추천 후보). criteria: volume(거래량) | change(등락률)."""
        try:
            path, api_id, body = _API_RANK[(self.market, criteria)]
        except KeyError:
            raise KiwoomRestError(f"지원하지 않는 순위 기준이다: {criteria}")
        res = self._call(path, api_id, dict(body))
        rows = next(
            (v for v in res.values() if isinstance(v, list) and v
             and isinstance(v[0], dict)),
            [],
        )
        out = []
        for row in rows[:limit]:
            def pick(*keys):
                for k in keys:
                    if row.get(k) not in (None, ""):
                        return str(row[k]).strip()
                return ""
            # 국내 순위 응답은 NXT 통합 표기(예: 005930_AL)로 올 수 있는데,
            # 주문·시세 API는 순수 6자리 코드만 받으므로 접미사를 뗀다
            code = pick("stk_cd", "code")
            if self.market != "us" and "_" in code:
                code = code.split("_", 1)[0]
            item = {
                "code": code,
                "name": pick("stk_nm", "name"),
                "price": pick("cur_prc", "last_pric", "now_pric"),
                "change_pct": pick("flu_rt", "updown_rt", "chg_rt"),
                "volume": pick("trde_qty", "now_trde_qty", "acc_trde_qty"),
                "value": pick("trde_prica"),
                "exchange": pick("stex_tp"),
            }
            # 순위 응답이 알려준 거래소를 캐시해 두면 시세·주문에 그대로 쓴다.
            # 문서화된 값(NA/ND/NY) 외의 형식은 캐시를 오염시키므로 버린다
            if item["code"] and item["exchange"] in ("NA", "ND", "NY"):
                self._exchanges[item["code"]] = item["exchange"]
            out.append(item)
        return out

    # ── 미국주식 계좌·주문 관리 ─────────────────────────────
    @staticmethod
    def _to_int(raw) -> int:
        try:
            return int(float(str(raw).strip() or 0))
        except ValueError:
            return 0

    def us_balances(self) -> dict[str, dict]:
        """실제 계좌의 미국주식 보유 현황(ust21070). {종목: {qty, sellable}}"""
        res = self._call("/api/us/acnt", "ust21070", {"stex_tp": "", "stk_cd": ""})
        out: dict[str, dict] = {}
        for row in res.get("result_list") or []:
            code = str(row.get("stk_cd", "")).strip()
            if code:
                def num(key):
                    try:
                        return self._parse_price(row.get(key) or 0)
                    except (TypeError, ValueError):
                        return 0.0
                avg, now = num("frgn_stk_book_uv"), num("now_pric")
                # 손익률은 부호가 뜻이다(손실은 음수). 가격 파서는 부호를 떼므로
                # 따로 읽고, 매입단가·현재가가 있으면 그 둘로 방향을 다시 확인한다
                try:
                    pl_rt = float(str(row.get("pl_rt") or 0).replace(",", "")
                                  .replace("%", "").strip() or 0)
                except ValueError:
                    pl_rt = 0.0
                if avg > 0 and now > 0:
                    direction = (now > avg) - (now < avg)
                    if direction and (pl_rt > 0) - (pl_rt < 0) != direction:
                        pl_rt = (abs(pl_rt) or abs(now / avg - 1) * 100) * direction
                out[code] = {"qty": self._to_int(row.get("poss_qty")),
                             "sellable": self._to_int(row.get("sell_alowq")),
                             "avg_price": avg,
                             "now_price": now,
                             "pl_rt": round(pl_rt, 2),
                             "name": str(row.get("frgn_stk_nm", "")).strip()}
        return out

    def buying_power(self) -> dict:
        """지금 새로 주문할 수 있는 금액.

        미국: 달러 주문가능금액(ust21110) — 원화 예수금까지 합쳐 주문할 수 있는
        계좌(통합증거금)는 그만큼이 포함된 값이 온다. 국내: 주문가능금액(kt00001).
        반환: {"currency", "orderable", "deposit", "krw_deposit"}
        """
        def num(raw) -> float:
            try:
                return float(str(raw or 0).replace(",", "").strip() or 0)
            except ValueError:
                return 0.0

        if self.market == "us":
            res = self._call("/api/us/acnt", "ust21110", {})
            usd = next((row for row in res.get("result_list") or []
                        if str(row.get("crnc_code", "")).strip().upper() == "USD"),
                       None)
            if usd is None:
                raise KiwoomRestError("달러 예수금 정보를 찾지 못했다 (ust21110)")
            return {"currency": "USD",
                    "orderable": num(usd.get("fc_ord_alowa")),
                    "deposit": num(usd.get("fc_entra")),
                    "krw_deposit": num(res.get("krw_entra"))}
        res = self._call("/api/dostk/acnt", "kt00001", {"qry_tp": "3"})
        if res.get("ord_alow_amt") in (None, ""):
            raise KiwoomRestError("주문가능금액을 찾지 못했다 (kt00001)")
        return {"currency": "KRW",
                "orderable": num(res.get("ord_alow_amt")),
                "deposit": num(res.get("entr")),
                "krw_deposit": num(res.get("entr"))}

    def us_open_orders(self, code: str = "") -> list[dict]:
        """미체결 주문 목록(ust21050).

        종목을 지정해 조회하면 stex_tp가 필수라 1517 오류가 나므로,
        항상 전체를 조회한 뒤 파이썬에서 종목을 걸러낸다.
        """
        try:
            res = self._call("/api/us/acnt", "ust21050",
                             {"ord_dt": "", "slby_tp": "0", "stex_tp": "",
                              "stk_cd": ""})
        except KiwoomRestError as e:
            if "571758" in str(e) or "미체결내역이 없" in str(e):
                return []          # 미체결이 없다는 정상 응답
            raise
        out = []
        for row in res.get("result_list") or []:
            ord_no = str(row.get("ord_no", "")).strip()
            row_code = str(row.get("stk_cd", "")).strip()
            if ord_no and (not code or row_code == code):
                out.append({"ord_no": ord_no, "code": row_code,
                            "remaining": self._to_int(row.get("ord_remnq")),
                            "filled": self._to_int(row.get("cntr_qty")),
                            "side": str(row.get("slby_tp", "")).strip()})
        return out

    def order_fill(self, ord_no: str) -> tuple[int, float] | None:
        """당일 주문의 (체결수량, 평균 체결단가). 체결이 없으면 None (ust21510).

        프로그램 손익을 주문가가 아니라 실제 체결가로 기록하는 데 쓴다.
        """
        res = self._call("/api/us/acnt", "ust21510",
                         {"slby_tp": "0", "stex_tp": "", "stk_cd": ""})
        rows = next((v for v in res.values() if isinstance(v, list)), [])
        key = str(ord_no or "").strip().lstrip("0")
        qty, amount = 0, 0.0
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("ord_no", "")).strip().lstrip("0") != key:
                continue
            filled = self._to_int(row.get("cntr_qty"))
            try:
                price = self._parse_price(row.get("cntr_uv") or 0)
            except (TypeError, ValueError):
                price = 0.0
            if filled > 0 and price > 0:
                qty += filled
                amount += filled * price
        return (qty, amount / qty) if qty else None

    def cancel_order(self, ord_no: str, code: str) -> None:
        """미체결 주문 1건 취소(ust20003)."""
        self._call("/api/us/ordr", "ust20003",
                   {"orig_ord_no": ord_no,
                    "stex_tp": self.resolve_exchange(code), "stk_cd": code})

    def cancel_open_orders(self, code: str) -> int:
        """해당 종목의 미체결 주문을 전부 취소(ust20003)한다. 취소 건수 반환."""
        count = 0
        for order in self.us_open_orders(code):
            try:
                self._call("/api/us/ordr", "ust20003",
                           {"orig_ord_no": order["ord_no"],
                            "stex_tp": self.resolve_exchange(code),
                            "stk_cd": code})
                count += 1
            except KiwoomRestError as e:
                logger.warning("%s 미체결 취소 실패(%s): %s",
                               code, order["ord_no"], e)
        if count:
            logger.info("%s 미체결 %d건 취소", code, count)
        return count


# ── 설정 파일 ───────────────────────────────────────────────
def _read_parser(path: str | Path) -> configparser.ConfigParser:
    """UTF-8과 CP949(한글 Windows 메모장 기본)를 모두 허용해 ini를 읽는다."""
    path = Path(path)
    if not path.exists():
        raise KiwoomRestError(
            f"설정 파일이 없다: {path}\n"
            "config.ini를 만들고 [kiwoom] 섹션에 appkey/secretkey를 입력해야 한다."
        )
    # interpolation=None: 값/주석에 %가 있어도 오류 없이 그대로 읽는다.
    # inline_comment_prefixes: "값 ; 설명" 형태의 줄 끝 주석을 허용한다.
    parser = configparser.ConfigParser(
        interpolation=None, inline_comment_prefixes=(";", "#"))
    for enc in ("utf-8-sig", "cp949"):
        try:
            parser.read(path, encoding=enc)
            break
        except UnicodeDecodeError:
            continue
    return parser


def _flag(raw: str) -> bool:
    return str(raw).strip().lower() in ("1", "true", "yes", "y", "on")


def _opt_float(raw: str) -> float | None:
    try:
        return float(str(raw).replace("%", "").strip())
    except ValueError:
        return None


def load_config(path: str | Path) -> dict:
    """config.ini에서 [kiwoom] 접속 정보와 [claude]·[universe] 설정을 읽는다."""
    parser = _read_parser(path)
    section = parser["kiwoom"] if parser.has_section("kiwoom") else {}
    claude = parser["claude"] if parser.has_section("claude") else {}
    universe = parser["universe"] if parser.has_section("universe") else {}
    strategy = parser["strategy"] if parser.has_section("strategy") else {}
    return {
        # AI 매매 시점 판단: 모델과 판단 강도 (비우면 기본값)
        "claude_model": claude.get("model", "").strip(),
        "claude_effort": claude.get("effort", "").strip().lower(),
        # 종목군: 대형주·주요 ETF로 제한(기본). add/remove로 조정
        "universe_restrict": _flag(universe.get("restrict", "true")),
        "universe_add": universe.get("add", "").strip(),
        "universe_remove": universe.get("remove", "").strip(),
        # 손익에 반영할 편도 수수료(%)·매도 세금(%). 비우면 시장별 기본값
        "fee_pct": _opt_float(strategy.get("fee_pct", "")),
        "sell_tax_pct": _opt_float(strategy.get("sell_tax_pct", "")),
        "appkey": section.get("appkey", "").strip(),
        "secretkey": section.get("secretkey", "").strip(),
        "mode": section.get("mode", "mock").strip().lower(),
        # 미국주식 주간거래(한국 낮) 매매 허용. 기본 켬 — 끄려면 false
        "us_day_session": section.get("us_day_session", "true").strip().lower()
                          in ("1", "true", "yes", "y", "on"),
    }
