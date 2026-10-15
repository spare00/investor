# 개선 백로그 구현 진행 — 2026-10-15

원본: `docs/improvement_backlog_2026-10-15.md` (로컬 분석 문서로 gitignore 대상). 이 파일은 코드와 함께 보존하는 진행 기록이다.


아래는 `4ce972e`까지의 코드 확인 결과다. 구현과 운영 배포·실데이터 검증을 구분하며, 부분 구현을 완료로 계산하지 않는다. 기존 회귀 테스트 40개와 신규 재집계 테스트 24개, 총 64개가 통과했다.

| ID | 상태 | 반영 근거와 남은 조건 |
|---|---|---|
| 01 | 구현 반영, 운영 검증 대기 | `8d9960a`: 원본 통화별 잔고, 음수, aggregate fallback, 시각·태그·계좌 참조 저장. 마이그레이션 적용과 실제 수집 자료는 미확인. |
| 02 | 부분 | `6bc83c1`: 누락·잔차를 드러내는 대사 모델. 실제 AUD 구성요소 연결 및 무포지션 날짜의 원인 재현은 남음. |
| 03 | 부분 | `baf85a3`: 운영자 현지 날짜별 마지막 평가값 및 진행 중 날짜 제외. US/AU 휴장·완료 세션 판정은 남음. |
| 04 | 부분 | 분별 자료의 일별 연율화 오용을 줄임. 입출금 조정 TWR, 관측 간격, 일말/장중 MDD 구분 검증은 남음. |
| 05 | 부분 | `1d09a66`: 운영 상대성과 경로의 fixture 제거, persisted benchmark 없으면 미제공. AUD 환산·배당 재투자·동일 기간의 완전한 자료 공급은 남음. |
| 06 | 미완료 | 현금·80/20 정책·실제 비중 진단의 세 비교 기준은 아직 확보하지 못함. |
| 07 | 부분 | `f41c829`, `4ce972e`: broker polling 체결과 실제 commission 전달, 통화별 FIFO 경로. 초기 lot와 실제 과거 체결·비용 완전성 검증은 남음. |
| 08 | 부분 | `51045c3`: 신규 broker snapshot과 canonical valuation의 동일 트랜잭션 저장. 기간 제한·기본 조회 전용 누락 감지/재집계 CLI를 추가함. 기존 행 보존·멱등성·롤백·상한 초과 적용 거부 검증 완료. 운영 자료 검증은 남음. |
| 09 | 부분 | `4d7a128`의 추출 SQL/분석 도구 및 계산 버전 필드 존재. 고정 추출·추정/결측 비율·paper/live 구분을 일관되게 보존하는 체계는 남음. |
| 10~18 | 완료 판정 보류 | 기존 슬리브·위험·정합성 코드가 있으나 전체 퍼널 재현, 당시 버전별 원인 규명, 운영 보호주문 검증까지 충족한 근거는 미확보. |
| 19~28, 30~31 | 완료 판정 보류 | 기존 전략/시뮬레이션 기능의 존재를 이 목록의 검증·채택 조건 달성으로 간주하지 않음. |
| 29 | 부분 | 프롬프트 버전·일부 진입 attribution 존재. `fifo_ledger._horizon`의 현재 watchlist fallback 등 과거 재분류 경로가 남고, 진입 시 SHA·설정 해시 고정도 추가 확인 필요. |
| 32 | 부분 | `docs/portfolio_metrics.md`는 측정 변경에 맞춰 갱신됨. 대시보드·설정·정책 전체 일치는 미검증. |

08의 기간 제한·기본 조회 전용 재집계를 추가했다. 다음은 02~05의 실데이터/계산 조건 공백을 먼저 해소한다. 운영 배포나 주문 정책 변경은 이 점검에 포함하지 않았다.


## 이번 후속 작업

- Claude 구현 위임: `claude/backlog-08-valuation-reaggregation`, worktree `/Users/brkim/git/.claude-bridge-51351a3aa9bc`. 응답 호출은 300초 제한으로 종료되어 작성된 코드를 Codex가 직접 검토·복사·검증했다.
- Codex 보완: truncated scan의 일부 범위 적용 거부, 해당 회귀 테스트, 운영 문서와 본 진행 기록.
- 검증: `test_valuation_reaggregation.py`, `test_broker_recon_perf.py`, `test_daily_marks.py`, `test_performance_benchmarks.py`, `test_nav_reconciliation.py`, `test_fifo_ledger.py`, `test_phase7_performance.py` 총 64개 통과. 신규 Python 파일 3개 Ruff 통과, `git diff --check` 통과.
- Claude 독립 전체 감사는 예산 한도에 도달해 최종 보고서를 반환하지 못했다. 위 상태표는 Codex의 코드 확인 결과이며 Claude 검증 완료를 뜻하지 않는다. review run: `run-dfa39382-8f45-4528-9769-fcc031487c21`.
- 운영 DB 재집계, 마이그레이션, 배포, 주문/전략 변경은 실행하지 않았다.

## 후속 2 — 04·05의 기간 및 관측 기준 수정

- Claude 위임: `claude/backlog-05-benchmark-intervals`, artifact `implementation-6726b32d-a6e2-45b0-b153-a6bca47368e8`. 벤치마크 수준값을 계좌의 모든 시작/종료 관측일에 먼저 맞춘 후 같은 구간의 수익률을 계산한다. 금요일→화요일 계좌 수익률을 월요일→화요일 벤치마크 수익률과 비교하던 결함과, 조회 이전 자료가 기간 수익률에 섞이던 결함을 수정했다. 시작일·중간 관측일 누락은 보간 없이 미제공한다.
- Codex 검토·통합: persisted fixture 제외, 서로 다른 지수/가격 단위 혼합 차단, 비유한 값 제외, 실제 service 경로의 상대성과 회귀 테스트. returns/risk 응답에 정렬 상태와 `currency_alignment=UNVERIFIED`, `session_alignment=CALENDAR_DATE_ONLY`를 제공한다. Claude 환경에서는 실행 도구가 없어 테스트를 실행하지 못했으며, 아래 검증은 Codex가 수행했다.
- 04: CAGR은 요청 구간 대신 실제 완료 일별 관측 시작/끝으로 계산한다. 관측 2개 미만이면 미제공한다. 일별 MDD와 raw broker 관측 기반 장중 MDD/current drawdown을 분리하고 관측 수를 표시한다. 충분한 관측이 있는 비감소 곡선의 MDD는 자료 부족 대신 0이다.
- 계산 의미 변경을 구별하도록 `CALCULATION_VERSION=1.1.0`으로 올렸다. 과거 저장 행을 재작성하지 않았다.
- 관련 테스트 101개 통과. 전체 단위 테스트는 771개 통과, 18개 실패, 2개 skip. 소켓 제한에 걸린 2개는 권한 허용 후 해당 파일 7개 전부 통과했다. 나머지 16개는 변경 전 `8ab8820` 복사본에서도 동일한 테스트 ID로 실패했다(선택 실행 결과 16 실패/31 통과). 기존 실패 범위는 market-intelligence fallback, 보유 시간 청산 기대값, phase3/phase4/workflow의 에이전트 출력 검증이다. 이번 성과 계산 변경의 통과로 전체 CI 통과를 주장하지 않는다.
- 전체 `ruff check app tests`, `ruff format --check app tests`, CI의 strict mypy 대상 3개 및 `git diff --check` 통과. 기존 린트/서식 정리는 별도 커밋 `d4cea21`로 분리했다.
- 04·05는 여전히 부분 완료다. 외부 입출금 조정 TWR, 누락/휴일 구간의 일별 연율화 검증, US/AU 완료 세션 판정, 과거 AUD FX 및 배당 재투자 자료 공급이 남았다. 다음 우선순위는 02의 실제 NAV 대사 자료 연결과 03의 완료 세션 판정이다.
- 배포, 운영 DB 적용, 주문·전략 정책 변경은 실행하지 않았다.

## 후속 3 — 01의 aggregate 오분류와 원본 증거 누락 수정

- IBKR의 통화별 `CashBalance`가 없을 때 `TotalCashValue`를 실제 통화잔고처럼 만들던 경로를 제거했다. 실제 통화 행과 합산 fallback을 분리하고, 실제 합산 현금 0도 보존한다.
- 원본 계좌 summary의 tag/currency/value를 `raw_account_values`로 snapshot에 보존한다. broker 시각 미제공은 null이며 수집 시각과 혼동하지 않는다. 계좌 식별자는 원본 행에 중복 저장하지 않는다.
- aggregate NAV·현금이 같아도 통화별 잔고/원본 계좌 값이 바뀌면 snapshot을 남긴다. 비유한 잔고값은 유효 잔고로 수집하지 않는다.
- 검증: IBKR broker/잔고 대사/위험용 포트폴리오 테스트. 과거에 잘못 표시된 행을 임의로 재작성하거나 해당 자료로 FX 원인을 확정하지 않았다.

## 후속 4 — 02의 실제 snapshot 기반 대사 조회

- `GET /performance/nav-reconciliation`으로 기간 제한 읽기 전용 대사 보고서를 연결했다. 실제 snapshot ID, 계좌 일치, AUD NAV 통화, 원본 잔고·환율을 검증한다. 외화 차입을 포함한 기초 잔고의 FX 변화를 표시하며, 원본 증거가 없으면 누락 및 잔차를 유지한다.
- 서로 다른 계좌/미환산 NAV는 미제공한다. 중복 구성요소와 비유한 입력은 거절한다. 무포지션 양 끝점만으로 무거래·무비용을 추정하지 않는다.
- 관련 테스트 28개 통과. 이 조회는 statement의 이자·배당·입출금·모든 체결을 복구하지 않으며 02 전체 완료를 뜻하지 않는다.
- 실제 DB 읽기 전용 조회: snapshot 19,010건(2026-08-10~2026-10-15), `raw_account_values` 보존 0건. `account_currency_balance_snapshots` 테이블 없음(0015 미적용). 운영 배포 및 마이그레이션 검증 대기 상태를 확인했다. 증거 없이 과거 FX 원인을 확정하거나 과거 행을 재작성하지 않았다.

## 후속 5 — 03의 US/AU 완료 세션 경로 및 04 연율화 누락 방지

- Claude의 `session_marks.py` 구현을 검토·통합했다. XNYS/XASX의 휴장·DST·조기 종료를 사용하며, 활성 거래소의 같은 세션 날짜 중 가장 늦은 regular close 이후 30분 관측 창의 마지막 실제 NAV를 선택한다. 창이 끝나기 전에는 진행 중이며, 관측이 없으면 누락이다. 이는 합산 계좌 평가 정책이며 US/AU가 동시에 종가를 형성한다는 주장이 아니다.
- Codex 보완: 넓은 창도 다음 세션의 개장 이후 관측을 빌리지 못하게 하고, 명시적 기준시각으로 재현 가능하게 했다. UTC 토요일 NAV도 금요일 세션 label로 벤치마크와 맞춘다. 각 계좌 관측 이후의 벤치마크 가격은 사용하지 않는다.
- 완료 세션 사이에 자료가 빠지면 일별 연율화 지표를 미제공한다. 기간 누적 비교 및 실제 경과시간 CAGR은 별도 유지한다. 세션별 cutoff/관측시각, 누락/진행 중 상태를 API에 제공한다.
- 잔고 불변으로 장마감 평가가 누락되지 않도록 기본 5분 heartbeat를 추가했다. 설정 범위와 정책은 `portfolio_metrics.md` 참조. 계산 버전 1.2.0.
- 관련 테스트 113개 통과(세션 달력, 관측창, 비교구간, broker heartbeat, 대사 등). 실제 자료에서 이 정책에 맞는 mark의 충족률 및 운영 적용은 추가 검증 대상이다.

## 후속 6 — 미적용 0015 마이그레이션 실행 결함 수정

- 0015의 revision ID가 39자로 Alembic 기본 `version_num VARCHAR(32)`에 들어가지 않는 결함을 발견했다. 현재 연결 DB에 미적용인 것을 확인한 변경이므로 적용 전에 ID를 `0015_currency_balances`로 수정했다. revision 길이 회귀 검사를 추가했다.
- 테이블 DDL이나 기존 데이터는 바꾸지 않았으며 운영 마이그레이션은 실행하지 않았다.

## 후속 7 — 02·04·09의 statement 증거 및 정확 TWR 계산 경계

- 원본 해시·정규화 해시·redacted 계좌·paper/live·조회 기간·이용 가능 시각·분류별 완전성 선언을 보존하는 `AccountingDocument`와 append-only 멱등 수입 경로, 0016 마이그레이션을 추가했다. 기본 CLI는 DB 연결도 하지 않고 검증만 한다. 적용에는 명시 DB와 원본 파일 해시 일치가 필요하다.
- 원본 통화·과거 환율·실제/추정 구분을 검증한다. 완전성이 선언되지 않은 거래 부재는 0으로 해석하지 않는다. 이 계약은 정규화 명세 수입이며 IBKR PDF/XML 자동 파서나 statement 진위 검증기가 아니다.
- 입출금 직전 AUD NAV와 실제 환산액이 있으면 subperiod chain-link로 정확 TWR을 계산하는 순수 함수를 추가했다. coverage 부족·NAV 부족·추정 FX·모호한 동시 입출금은 미제공한다. 수수료를 broker NAV에서 재차감하지 않는다.
- 관련 테스트 33개 통과. 0015/0016 실제 SQLite upgrade/downgrade 검증 포함. 운영 적용·statement 실제 수입·runtime return API 연결은 별도 단계다. 명세와 JSON schema는 `docs/accounting_evidence.md` 참조.

## 후속 8 — 02·04의 runtime statement 연결 및 입출금 오인 방지

- Runtime returns/risk/drawdowns/NAV 대사에 statement 증거를 연결했다. 원본 snapshot의 계좌·환경·AUD 통화, 조회 범위·available_at·정규화 checksum을 검증한다. 겹치는 명세는 자동 합산하지 않으며 `evidence_checksum`으로 선택할 수 있다.
- coverage가 없으면 TWR은 미제공하고 미조정 NAV 변화를 별도 제공한다. 미조정 상대성과·위험값은 UNRELIABLE로 구분한다. 충분한 실제 증거가 있으면 subperiod TWR, 조정 성장률 CAGR, unitized 일별 MDD를 계산한다. broker NAV에서 비용을 재차감하지 않는다.
- NAV 대사에는 disjoint 구성요소를 statement에서 공급할 수 있다. PnL/FX의 측정 시작·끝을 강제하고, 월간 합계를 분별/일별 구간에 배분하지 않는다. 완전한 증거를 갖춘 합성 사례에서 잔차 0/COMPLETE, 실제 자료 없는 경우 누락/INCOMPLETE를 검증했다.
- 계산 버전 1.3.0. 입출금/회계/세션/대사/관측 기간 등 관련 테스트 138개 통과, 전체 lint/format 통과. 실제 statement 수입과 운영 적용은 대기이며 과거 성과 대사가 완료됐다고 주장하지 않는다.

## 후속 9 — 29의 진입 provenance 고정 및 과거 watchlist 재분류 제거

- Claude artifact `implementation-5bab509c-c143-4a12-b529-a4bef08163b8`의 구현을 검토·통합했다. 새 intent에 당시 SHA, 비밀값 제외 설정 hash, horizon·기법·모델/프롬프트 메타데이터를 고정하고 주문으로 동일 payload를 전달한다.
- Codex 보완: 실제 CIO entry plan도 고정하고, 과거 종목/시각 추정만으로 provenance를 연결하지 못하도록 명시 decision link와 venue/time을 검증한다. 추정 decision 링크는 다음 호출에서도 권위 있는 연결로 바뀌지 않는다. SQL 시각 bound를 limit 전에 적용한다.
- 과거 FIFO/decision 성과의 현재 watchlist fallback을 제거했다. 동결 provenance→명시 동결 trial→저장 policy/plan을 우선하며, 근거 없으면 unknown이다. legacy policy/trial은 진입 당시 고정됐다는 보장이 없어 별도 한계로 명시했다.
- 관련 테스트 81개, 전체 lint/format 및 새 프로세스 application import 검증 통과. 운영 주문 정책은 변경하지 않았으며 배포·과거 데이터 보정도 실행하지 않았다. 상세 계약은 `docs/entry_provenance.md`.

## 후속 10 — 05의 AUD·배당 재투자 증거 기준 및 명시적 수입

- `BenchmarkEvidencePoint`와 검증 전용/명시 적용 CLI를 추가했다. 원본 hash·provider/series ID·native total-return level·배당 재투자 기준·동일 mark 시각의 실제 과거 FX·AUD 환산값·available_at을 보존한다. 기존 conflicting 행은 덮지 않으며 반복 수입은 멱등이다.
- 운영 상대성과는 이 기준을 통과한 persisted AUD 총수익 지수만 사용한다. unverified adjusted/raw 가격, 추정 FX, 단위/series 변경, 상충 관측은 미제공한다. 계좌 자체 AUD 통화가 미확정이어도 상대성과를 계산하지 않는다. 소스 문서와 point checksum을 API에 반환한다.
- 관련 테스트 136개, 전체 lint/format 통과. 계산 버전 1.4.0. 실제 historical total-return/FX 자료 수입은 아직 수행하지 않았으며 공급 자료가 없는 구간은 미제공이다.
- equity chart의 native price 라인은 별도 진단 경로다. 화면에서 AUD 성과와 혼동되지 않게 하는 작업은 32에 남아 있다. 수입 계약은 `docs/benchmark_evidence.md`.

## 후속 11 — 10의 실제 pipeline/validator 계측과 실패 전 관측 보존

- Claude artifact `implementation-dbf3a0e4-eff0-4606-b966-379bb953cdf1`의 실제 단계 계측을 검토했다. collection/진입 allowlist/horizon/bar/quant-view/pre-CIO 위험판정/CIO 계획/validator 후보에 버전·종목·사유를 기록한다. 위험판정이 CIO보다 앞서는 실제 순서를 보존한다.
- Codex 보완: index bar도 포함해 medium 입력을 누락 집계하지 않으며, 후보 개별 통과와 최종 batch 결과를 구분했다. invocation ID·시장/세션 label·실제 recorded_at을 보존한다. 원래 upstream screener 입력은 관측하지 않았다고 명시한다.
- 동일 event UUID로 SystemEvent에 멱등 저장하며 분석 실패 직전 관측도 각 단계 sink를 통해 남긴다. 주요 workflow/daily/intraday/analysis API와 실행 intent 경로에 연결했다. 읽기 전용 `/performance/entry-funnel`은 제한된 원본 및 stage/status/horizon/session/venue/code/config별 집계를 제공한다. event 수와 선언된 모집단 수를 분리하고 truncation을 표시한다.
- 관련 테스트 88개와 전체 lint/format 통과. 실패한 pipeline에서 초기 관측만 남고 downstream이 만들어지지 않는 사례, 일부 후보가 통과해도 batch가 거절되어 실제 반환 intent 0인 사례를 검증했다.
- 아직 upstream screener 전체 모집단, broker ack와 개별 fill 단계가 남아 10은 부분이다. 상세 범위는 `docs/entry_funnel.md`. 주문·위험 승인 정책은 변경하지 않았다.
- 전체 단위 회귀 확인(소켓 테스트 파일 제외): 856 통과/16 실패/2 skip. 실패 ID는 앞서 변경 전에도 재현한 16개와 동일하다. 해당 기존 실패도 fallback/보유 규칙 점검 단계에서 해소할 대상으로 유지한다.

## 후속 12 — 06의 세 비교 포트폴리오 정의와 API

- 현금 대안(AUD_CASH), 사전 정의 80/20 모델(SPY/QQQ/VAS/IOZ 각 20% + 현금 20%), 직전 endpoint의 실제 US/AU/현금 비중을 반영한 진단 모델을 추가했다. policy version `comparison_policy_v1`, 비교 endpoint마다 다음 구간용 재균형, 비용 0 가정을 명시한다. 실제 운용/주문 정책을 바꾸지 않는다.
- 세 비교의 동일 기간 AUD 총수익 자료와 실제 현금 이자 지수를 요구하며 미제공 자료를 보간/0으로 대체하지 않는다. 진단 모델은 미래 closing 비중을 소급 사용하지 않고 source snapshot ID를 보존한다. 미확정 FX·차입/short 비용·불완전 잔고·NAV 불일치면 미제공이다.
- `/performance/comparison-portfolios`로 규칙·원본 checksum·계좌/세션 신뢰도와 각 결과를 제공한다. 실제 종목 성과 복제가 아닌 venue별 index proxy라는 한계를 명시했다.
- 관련 테스트 113개와 전체 lint/format 통과. 실제 자료 공급과 UI 반영은 남아 있어 06의 운영 완료를 뜻하지 않는다. 계약은 `docs/comparison_portfolios.md`.

## 후속 13 — 11·28의 broker sync 재분류 결함 수정

- 현재 watchlist가 바뀌어도 보유 포지션의 유효한 저장 horizon, 명시 보유 시간·overnight·closing 제약을 broker sync가 덮어쓰지 않게 했다. 미배정만 동결 entry 근거/현재 watchlist로 초기화하며, 이때도 명시된 exit-policy 제약은 보존한다.
- 누락된 보호 stop/target의 기본값도 현재 watchlist가 아닌 해당 live position의 저장 book을 기준으로 선택한다. 실제 기존 stop은 움직이지 않는다. incoming stop을 적용하지 않은 경우 저장 policy가 적용됐다고 잘못 기록하던 부분도 실제 stop과 일치시켰다.
- Claude `claude/backlog-11-preserve-live-horizon` 구현 검토 및 Codex 보완. 관련 테스트 87 통과/1 skip, 전체 lint/format 통과. 변경 전 실패하던 `test_max_holding_submits_when_armed`가 실제 코드 수정으로 통과했다. day/60분 포지션이 medium으로 바뀌어 시간 청산이 무력화되던 사례를 회귀로 고정했다.
- 기존 포지션과 다른 horizon의 추가 진입, 당시 버전별 신호 배정 및 공급 재현 등 11·12의 남은 범위는 계속 점검한다. 운영 배포나 기존 보유분의 소급 재분류는 하지 않았다.

## 후속 14 — 14의 빈 응답 차단 및 fallback 경계 검증

- Claude `claude/backlog-14-fallback-contract` 결과를 검토·통합했다. 원본 LLM 응답 `{}`를 schema 기본값 보충 전에 거부하여, 분석 없는 응답이 정상 committee 판단으로 기록되지 않게 했다.
- cloud 오류는 AgentExecutionError로 차단하며 규칙 fallback을 호출하지 않는다. local의 명시적 규칙 경로만 fallback-rules로 표시한다. 중립 SIDEWAYS/STEADY의 0.50은 `rule: base=0.50` 휴리스틱이며 보정 확률이 아니다. 문턱이나 매매 승인 정책은 변경하지 않았다.
- 오프라인 workflow 테스트는 명시적으로 local runtime과 broker/automation 비활성 상태를 선택한다. cloud guard 테스트는 cloud를 유지한다. 기존 실패하던 workflow/agent 사례를 포함해 관련 69개 테스트가 통과했다.
- scheduler의 자동 fake 선택 및 운영 API의 fake 요청 경로는 별도 점검이 남아 있다. 이번 변경은 cloud에 규칙 거래를 허용하거나 운영 배포한 것이 아니다.

## 후속 15 — 32의 NAV/native-price 그래프 의미 구분

- 대시보드 그래프 제목·범례·접근성 문구·hover를 미조정 NAV/native-price 진단으로 표시했다. NAV의 입출금 영향, ETF 가격의 AUD FX·배당 재투자 제외, 각 첫 유효 관측을 기준으로 정규화한다는 점을 화면에 명시한다. 검증된 상대성과와 혼동하지 않도록 설명을 추가했다.
- 누락된 null 가격을 JavaScript Number(null)이 0으로 바꾸던 표시 오류를 수정했다. 공백은 선을 끊고 미제공으로 유지한다. hover에도 임의의 달러 통화 표기를 붙이지 않는다.
- dashboard/equity-chart 테스트 8개, 추출된 전체 JavaScript 문법 검사, 실제 그래프 함수의 null·0·첫 관측 기준 검사를 통과했다. 세 비교 포트폴리오·신뢰도·설정의 전체 화면 통합은 남아 있어 32는 부분이다.

## 후속 16 — 전체 회귀의 보유 horizon 계약 갱신

- 전체 unit 회귀(소켓 파일 제외)에서 912 통과/1 실패/2 skip을 확인했다. 실패는 watchlist를 scalp→short로 바꿀 때 live exit horizon도 short로 바뀌길 기대한 기존 assertion이었다. 앞서 수정한 11·28의 보유 규칙과 충돌하므로 scalp horizon·max holding·overnight 금지 유지로 계약을 갱신했다.
- universe/watchlist와 horizon 안정성 23개 재검증 통과. 기존 16개 baseline agent/workflow/보유 실패는 모두 해소됐다. 소켓 파일은 이 실행에서 제외했으므로 전체 CI 통과로 확대 표현하지 않는다.

## 후속 17 — 09의 실제 결과 영속화와 고정 분석시각

- Claude `claude/backlog-09-durable-results` 구현을 검토·통합했다. 재계산 API는 섹션 이름 대신 중첩 dataclass·시각·UUID 등을 안전하게 직렬화한 전체 결과를 저장한다. `/performance/runs/{run_id}`는 재계산 없이 원본 결과를 읽으며 legacy metadata-only 행은 미제공이다. 같은 날의 시간 구간·벤치마크·무위험 수익률을 cache key에서 구분한다.
- Codex 보완: 최초 응답과 DB 저장/재조회 JSON을 동일하게 만들고, 분석시각을 service 생성 시 한 번 고정했다. 완료 세션·statement/benchmark available_at에 동일 시각을 적용한다. 과거 계좌 요약이 최신 전체 잔고를 표시하던 조회를 요청 기간/분석 cutoff로 제한했다. canonical/raw 두 경로를 검증했다.
- 계산 버전 1.5.0. code/config 식별, 요청/실효 종료시각, 실제 관측 수와 완료 세션 결측 비율을 저장한다. 현재 계산 runtime mode와 원본 historical broker environment를 분리한다. 미관측 추정 비율, 고정 전체 입력 replay, caller transaction 격리는 확보됐다고 주장하지 않는다. CLI/workflow의 자동 결과 저장은 이번 범위에 포함하지 않았다.
- 관련 53개 테스트와 전체 unit 회귀(소켓 파일 제외) 927 통과/2 skip, 전체 lint/format, CI strict mypy allowlist, 새 application import 통과. 09의 immutable 입력 추출·정확한 SQL·offline replay는 남아 있다. 실제 배포나 운영 자료 수정은 하지 않았다.

## 후속 18 — 16의 관측 시간가중 장중 노출

- 읽기 전용 `/performance/exposure-usage`를 추가했다. 동일 계좌·환경의 AUD NAV 대사와 실제 dated FX를 통과한 inventory만 사용하며, 직전 관측을 다음 관측/최대 유효시간까지 적분한다. 기본 300초, 상한 1800초다. 오래된 공백·미확정 자료·동시각 충돌을 무노출 0으로 처리하지 않는다.
- 관측 시간가중 gross/cash 비중, 관측 최대 노출, 자료 coverage/unknown 초, 20% 현금 참조 초과 관측시간 및 source snapshot ID를 반환한다. 부분 관측 평균과 전체 기간 평균을 구분하고 paper/live나 다른 계좌를 합치지 않는다. 요청 종료를 현재 시각으로 제한하며 SQL 상한 초과는 묵시적 truncation 대신 거부한다.
- 일말 flat이 장중 미운용으로 바뀌지 않는 사례, stale gap·기간 전후 경계·결측/충돌·계좌환경 혼합·DB 조회 상한을 포함한 관련 테스트 28개와 전체 lint/format 통과. 신규 위험·체결 금액 연결과 UI 표시는 남아 16은 부분이다. 주문·배포·자본배분 정책은 변경하지 않았다.
