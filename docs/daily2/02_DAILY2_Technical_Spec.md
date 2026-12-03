# DAILY 2% — 전략 및 시스템 기술 명세서

버전 1.0 | 2026-12-03 | PRD FR-001~020 구현 기준

## 1. 전략 식별 및 구현 원칙
STR-V4A: 고정 100% 비중. STR-V5A: ATR 가변 비중. 동일 진입 필터 및 고정 청산. 연구 재현 모드 LEGACY_REPLAY와 실제 운영용 SAFE_EXECUTION을 분리한다. 아래 알고리즘은 대화에 기록된 9차 연구 코드 기준이며 원본 전체 저장소는 제공되지 않았다. 예시 코드는 구현 명세이지 실행 검증된 완성 앱이 아니다.

## 2. 데이터 계약
7개 종목 SOXL, SOXS, SOXX, QQQ, NVDA, AMD, AVGO. 5분봉 시작 UTC timestamp(ms), ticker, o,h,l,c,v,vw,n, source, adjusted, received_at, revision. 유일키 (ticker, timestamp, source, adjusted). 가격 양수, low<=open/close<=high, volume>=0, VWAP 유효, 중복 검사. 누락을 임의 보간하지 않는다. 기업행동 조정 데이터와 실거래 비조정 가격을 혼합하지 않는다. 모든 신호에 입력 데이터 해시/버전 저장. 완료 봉만 사용. ET 달력은 IANA America/New_York, 한국 표시 Asia/Seoul. SOXX 정규장 일봉은 실제 거래소 종료 시각까지 집계한다.

## 3. 지표 계산
- MA(n): 전일까지의 확정 SOXX 정규장 종가 n개 산술평균. 최소 55개 유효 일봉 준비. slope20 = MA20(t-1)-MA20(t-6).
- 국면 z=+1: MA5>MA10>MA20>MA50 및 slope20>0. z=-1: 모두 역순 및 slope20<0. 나머지 0.
- 세션 VWAP = sum(v*vw)/sum(v). 프리 04:00, 정규 09:30 ET 초기화. 분모 0이면 무효.
- Wilder RSI14: 첫 14개 종가 변화의 양수/음수 절댓값 평균 G,L. 이후 G=(13G+max(delta,0))/14, L=(13L+max(-delta,0))/14. RSI=100-100/(1+G/L); L=0이면 G=0일 때 50, 아니면 100.
- TR=max(H-L, abs(H-prevClose), abs(L-prevClose)). ATR14 첫 14 TR 산술평균, 이후 (13ATR+TR)/14. 연구 코드는 세션 첫 봉 자체 TR을 제외하고 다음 14개 변화부터 계산한다. RSI/ATR 최소 15봉.
- 방향 D(k,n,m)=sign(C[k,m-5]-C[k,m-5-n]), n=15,30,60,120분. 정확한 시각의 봉이 없으면 무효. 120분 비교는 정규장 이전 프리마켓 봉을 포함할 수 있다.
- 갭 G(k)=sign(O[k,04:00]-전일 정규장 마지막 종가). VWAP 방향 W(k)=sign(C[k,m-5]-VWAP[k,session,m]).

## 4. 진입 엔진 (FR-003~007)
후보 ET 분: [405,450,600,615,645,690,750,810,870,915] = 06:45,07:30,10:00,10:15,10:45,11:30,12:30,13:30,14:30,15:15. 정규 10:00/10:15는 RSI 준비 부족으로 불가. 5분봉 시각 m은 시작 시각이며 m-5 봉까지 사용한다. 겨울 한국시간은 +14시간, 여름 +13시간. 휴장/조기폐장 신규 진입은 차단(연구 재현은 원래 제외일 정책 유지).

```python
from math import floor

def sign(x): return (x > 0) - (x < 0)

def regime(closes):
    if len(closes) < 55: return 0
    ma = lambda n: sum(closes[-n:])/n
    slope = ma(20)-sum(closes[-25:-5])/20
    a,b,c,d = [ma(n) for n in (5,10,20,50)]
    return 1 if a>b>c>d and slope>0 else -1 if a<b<c<d and slope<0 else 0

def signal(z, features, etf):
    keys = ('SOXX','QQQ','NVDA','AMD','AVGO')
    if z == 0 or any(features.get(k) is None for k in keys): return None
    if any(x != z for x in features['SOXX']['trends']): return None
    if sum(features[k]['trends'][0] == z for k in keys) < 3: return None
    if any(features[k][field] != z for k in ('SOXX','QQQ') for field in ('gap','vw')): return None
    if etf is None or not (etf['close'] > etf['vwap'] and 50 <= etf['rsi'] <= 70): return None
    return 'SOXL' if z == 1 else 'SOXS'

def weight(atr, prior_close, version):
    if version == 'STR-V4A': return 1.0
    if prior_close <= 0 or atr < 0: raise ValueError('invalid ATR/price')
    return max(.25,min(1.,floor(.01/max(.01,2*atr/prior_close)*4)/4))
```
features는 5개 모두 유효한 4개 시간축, 갭, VWAP 방향을 포함해야 한다(연구 코드와 동일). 각 종목 세션 봉 최소 6개, ETF 최소 15개. 실제 운영에서는 지표에 필요한 봉의 연속성 및 신선도도 검증하며 이는 추가 안전 규칙이다. 진입 전 계좌·미체결·세션 사용 여부·위험 한도 확인. 신호가 없으면 현금 유지.

## 5. 비중 및 주문 수량 (FR-007)
V5-A 비중 w=max(.25,min(1,floor(.01/max(.01,2*ATR/priorClose)*4)/4)). 예: ATR/가격 0.5% → 100%; 1% → 50%; 1.5% → 25%; 2% → 25%. 최소 25% 때문에 변동성이 높을 때도 위험이 1%로 보장되지 않는다. 실제 고정 손절은 2%이므로 100% 비중은 계좌 약 2% 위험. 별도 비중 상한은 새로운 운영 설정으로 기록. 정수 수량=floor(min(주문가능현금,계좌자산*w)/(예상체결가*(1+f))). 소수점 수량은 브로커 지원 확인 전 금지. 연구는 연속 비중 모델로 정수 수량 실거래와 차이 발생.

## 6. 청산 및 비용 (FR-009~010)
f=.0007, s=.001. 연구 진입 체결가 P=후보 봉 시가*(1+s). 매도 기준 변환 C=P*(1+f)/((1-f)*(1-s)). 당일 상대자산 E(시작=1), 위험폭 r=min(.02,(1-.98/E)/w). E<=.98 또는 E>=1.02이면 신규 진입 금지. TP=C*1.02, SL=C*(1-r). 시장가격 x의 순수익=x/C-1. 계좌 거래수익=w*(x/C-1). 실제 체결가 기반 TP=P*1.02*(1+f)/(1-f), SL=P*(1-r)*(1+f)/(1-f). 실제 체결 비용은 브로커 명세 우선. Decimal 및 호가 단위 사용. 매도 발동 가격은 예상 슬리피지로 나누어 계산하되 체결 보장 없음.

```python
def thresholds(p, w, day_equity=1., f=.0007, s=.001):
    if not .98 < day_equity < 1.02: return None
    r=min(.02,(1-.98/day_equity)/w)
    conv=p*(1+f)/((1-f)*(1-s))
    return {'target_trigger':conv*1.02,'stop_trigger':conv*(1-r),'risk':r}
```
연구 LEGACY_REPLAY 봉 순서: (1) open<=SL 또는 low<=SL이면 open(갭) 또는 SL 청산, (2) open>=TP이면 TP, (3) high>=TP이면 TP, (4) 마지막 봉 close 청산. 동일 봉 양쪽 도달은 손절 우선. 알려진 결함: open>=TP인데 이후 low<=SL인 봉도 손절 처리한다. 재현 모드에서는 유지하고, 수정 모드에서는 open 갭을 먼저 처리한 뒤 봉 내 양쪽 도달 손절 우선으로 별도 검증한다. 실시간 주문은 실제 이벤트 순서/체결에 따르며 OHLC 추정 순서로 주문하지 않는다.

프리마켓 종료 09:30 ET, 정규장 종료 16:00 ET(조기폐장 별도). 연구는 마지막 5분봉 종가 청산, 실거래는 종료 전 충분한 시간 여유를 설정하고 체결 확인. 세션당 최대 1회, 일일 최대 2회, 두 번째 거래 위험폭 조정. 분할/추적 손절/물타기 없음. 당일 목표는 신규 진입 차단 기준이며 두 번째 거래의 TP 자체는 2% 유지.

## 7. 주문 상태기계 및 장애 대응 (FR-008~011)
FLAT → ENTRY_PENDING → PARTIAL/OPEN → EXIT_PENDING → FLAT. 예외 UNKNOWN/RECONCILING/HALTED. 신호 ID = hash(strategy_version, account, ET_date, session, candidate_time, ticker). DB unique 제약 및 트랜잭션 잠금으로 중복 진입 방지. 주문 제출 전 intent 영속화, 응답 타임아웃이면 client ID로 조회 후 대사; 무조건 재주문 금지. 부분체결마다 실제 보유 수량에 맞춰 보호주문 설정/조정. OCO 지원 확인 후 사용; 미지원 시 단일 청산 락, 취소 확인, 잔량 대사로 과매도 방지. 브로커 주문/체결이 최종 진실 원천. 재시작 시 계좌·주문·체결 대사 완료 전 신규 진입 금지. 보호 실패 시 긴급 경보, 운영자 개입. 긴급정지와 전량청산 분리. 거래정지/갭/연결 끊김은 손실 한도를 보장할 수 없다.

## 8. 내부 API 계약 (제안)
| 메서드/경로 | 요청 및 응답 핵심 |
|---|---|
| GET /v1/account | equity,cash,buying_power,positions,as_of,mode |
| GET /v1/market/{ticker}/bars | from,to,interval; bars,source,as_of,quality |
| GET /v1/signals/latest | version,regime,checks,reason,signal_id,as_of |
| POST /v1/orders/preview | signal_id; qty,estimated_cost,tp,sl,risk,expires_at |
| POST /v1/orders/approve | preview_id,idempotency_key; order_id,status |
| POST /v1/control/halt | reason; state,open_orders,positions |
| POST /v1/control/flatten | explicit_confirmation,idempotency_key; exit_status |
| POST /v1/backtests | strategy_version,dataset_id,costs,dates,seed; run_id |
| GET /v1/backtests/{id} | metrics,trades,config,data_hash,limitations |

모든 변경 요청 인증/인가 및 감사로그 필수. LIVE 승인 별도. 브로커 어댑터 인터페이스: get_account/get_positions/get_orders/submit_order/cancel_order/get_order/stream_executions. 데이터 어댑터: historical_bars/stream_quotes/stream_bars. 실제 공급자 URL, 인증, 주문 타입은 미확정이며 공식 명세 검증 필요.

## 9. DB 및 배포
users, accounts, market_bars, daily_bars, indicators, market_regimes, strategies, signals, orders, executions, positions, trade_journal, equity_history, risk_events, backtest_runs, backtest_trades, system_logs, notifications. 모든 주문/체결은 account_id, strategy_version, signal_id, broker_order_id, client_order_id, UTC timestamps 연결. 가격/수량/수수료는 NUMERIC. append-only 감사 이벤트, 모의/실거래 계좌 분리, secrets 서버 보관. Next.js UI + FastAPI + PostgreSQL + 지속 worker 제안. Redis는 캐시/큐 후보이며 주문의 영속 상태는 DB. UI 종료와 독립적으로 실행. 데이터 stale 임계값, heartbeat, 재시도 backoff는 공급자 검증 후 설정하고 기본 fail-closed.

## 10. 인수 테스트
| ID | 입력/상황 | 기대 결과 |
|---|---|---|
| T01 | MA 정배열+양수 slope | 상승 국면 |
| T02 | 역배열+음수 slope | 하락 국면 |
| T03 | MA 동률 또는 54일 | 거래 없음 |
| T04 | SOXX 4축 중 하나 불일치 | 신호 없음 |
| T05 | 5개 중 2개 동조 | 신호 없음 |
| T06 | 3개 동조, 나머지 조건 충족 | 후보 신호 |
| T07 | RSI 50/70 | 경계 포함 |
| T08 | RSI 49.99/70.01 또는 14봉 | 신호 없음 |
| T09 | ETF 종가=VWAP | 신호 없음 |
| T10 | ATR/가격 .01 | V5-A 비중 .5 |
| T11 | 매수가 100, f=.0007, s=0 | TP 약 102.1429, SL 약 98.1373 |
| T12 | 당일 E=.99,w=1 | 손절폭 약 1.0101% |
| T13 | 동일 봉 TP/SL | LEGACY 손절 우선 |
| T14 | 갭 시가 TP 이상, 저가 SL 이하 | LEGACY와 수정 모드 차이 기록 |
| T15 | 중복 신호/응답 타임아웃 | 중복 주문 없음, 대사 |
| T16 | 부분체결 | 실제 체결 수량만 보호 |
| T17 | 재시작/데이터 지연 | 신규 진입 차단 |
| T18 | DST/휴장/조기폐장 | 정확한 세션 및 차단 |
| T19 | 세션 종료 | 청산 시도 및 체결 확인 |
| T20 | PAPER 자격증명으로 LIVE | 거부 |
| T21 | 긴급정지 | 신규 진입 차단, 보호 유지 |
| T22 | 당일 E<=.98 또는 >=1.02 | 신규 진입 차단 |

기존 연구 재현은 동일 데이터와 비용, 결측 처리, 제외일을 사용한다. 별도 SAFE_EXECUTION 결과와 혼합하지 않는다. 테스트는 명세이며 아직 실행되지 않았다.
