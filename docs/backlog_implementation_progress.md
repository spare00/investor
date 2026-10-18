# 개선 백로그 구현 진행 — 2026-10-18

원본: `docs/improvement_backlog_2026-10-15.md` (로컬 분석 문서로 gitignore 대상). 이 파일은 코드와 함께 보존하는 진행 기록이다.


상태표 기준: 2026-10-18 Brisbane, 후속 47까지 반영. 상태는 backlog 완료 여부만 반복하지 않고 구현, 실제 자료/운영 검증, 외부 입력 대기를 구분한다. `완료`는 원래 완료 조건을 충족한 경우에만 쓰며, 코드 구현이 끝나도 자료·전진 검증이 남으면 그 내용을 상태에 적는다. 마지막 전체 unit 회귀는 후속 31의 1,129 passed/2 skipped이고, 이후 최신 관련 회귀는 후속 47의 funnel·screener·watchlist/workflow 54 passed다. 계산 버전은 1.5.0이다. 아래 표의 격리 worktree 산출물은 메인 통합·전체 회귀 전까지 구현 근거로 간주하지 않는다.

| ID | 현재 상태 | 구현 근거 / 남은 완료 조건 |
|---|---|---|
| 01 | 구현·실자료 수집 확인, 장기 coverage 검증 중 | `6c213a7` 실제 통화잔고와 aggregate 구분·raw tag 보존. 2026-10-16 운영 DB에 0015 적용 후 accountValues ledger의 currency snapshot 저장을 확인했다. 장기 수집 coverage가 남는다. |
| 02 | 구현 완료·원본 statement 대기 | `d508572`, `5e72241` 동일 AUD 대사·statement 연결. 2026-10-01 paper 390개 snapshot에서 무포지션 사례를 재현했으나 당시 raw 통화증거·계좌 환경과 statement가 없어 NAV 원인은 미확정이다. |
| 03 | 구현 완료·전진 coverage 검증 대기 | `617c220` US/AU 달력·완료 세션·UTC 토요일·누락 처리. 실제 조회에서 10/15 close mark 누락, 10/16 mark 수집을 확인했다. 누락은 currency-balance 테이블 부재로 sync transaction이 실패한 시간과 겹쳤다. 장기 forward coverage가 남는다. |
| 04 | 계산 구현 완료·실자료 검증 대기 | `617c220`, `5e72241` 정확 subperiod TWR·일별 위험·unitized MDD. 실제 입출금/FX 명세 대사가 남는다. |
| 05 | 수입 계약 구현·자료 대기 | `e932dff` AUD 배당 재투자·dated FX 증거 계약 및 runtime 검증. 2026-10-18 운영 DB의 `benchmark_snapshots`는 0건이며 실제 historical series 수입은 원자료 확보 후 진행한다. |
| 06 | API/UI 구현·자료/비용 검증 대기 | `11f60a1` 현금/고정 80·20/직전 실제 venue 비중 모델 API와 dashboard 비교 표시. 실제 자료·비용 민감도 검증이 남는다. |
| 07 | 체결 단위 수집 구현·legacy 대사 불완전 | `1315370` 및 후속 제출/동기화 경로가 broker execution ID별 부분체결·후행 commission을 멱등 보존한다. paper DB 541건 중 21건만 명시 execution ID와 적용 가능한 USD commission이 있고, 시작 inventory 미상 종료 19건(AUD 9/USD 10)의 과거 statement/초기 lot 대사가 필요하다. |
| 08 | coverage repair 적용·검증 완료; NAV 귀속 제한은 02 | `8ab8820` 제한된 멱등 canonical 재집계·누락 감지. 2026-08-10~10-18 paper snapshot 19,899개 전체에 canonical row가 있음을 확인했다. 추가 legacy row는 `BROKER_EQUITY_UNATTRIBUTED`로 보존한다. 이 coverage 결과는 NAV attribution이 아니다. |
| 09 | 저장 경로 구현·replay 범위 대기 | `9286102` 결과 영속화·고정 분석 cutoff·신뢰도·환경 분리. API와 CLI 재계산은 공통 helper로 전체 결과를 저장한다. 고정 전체 입력/SQL/offline replay 및 workflow 저장이 남는다. |
| 10 | pipeline/broker 계측·분석 연결 구현, upstream runtime/장기 coverage 대기 | `f556fe4`, `989af5f` pipeline/validator 및 broker ack·명시 execution별 영속 관측. 후속 45~46에서 screener 모집단과 `WorkflowService.run` 내 동일 workflow/funnel invocation ID 연결을 구현하고, 후속 49에서 screener 정책값을 config fingerprint에 포함했다. 후속 50에서 API를 `f6bbf51`로 재기동하고 health·funnel API 정상 응답을 확인했다. 2026-10-16~18 paper forward 확인은 제출 7/7 ACK 이벤트, 명시 execution 21/21 funnel 일치, execution-detail UNOBSERVED 0건이다. 90일 전체에는 ACK 이벤트가 없는 제출 주문 774건과 ID/source가 없는 legacy execution 520건이 있어 과거 coverage를 완료로 보지 않는다. 새 upstream 이벤트는 다음 허용된 자연 refresh 후 확인한다. |
| 11 | live horizon 보호 수정·cohort 대조 대기 | `fabedee` watchlist 변경 시 live horizon/exit 제약이 덮어써지지 않게 수정했다. 다른 horizon 추가 진입 및 전체 경로/당시 버전 대조는 남는다. |
| 12 | 진단 API/UI 구현·과거 상태 재현 대기 | 읽기 전용 `/performance/sleeve-supply`와 Performance 탭이 후보 부재·data 결손·분류 오류·조건 미충족을 관측 근거와 함께 표시한다. 과거 watchlist/mark 상태와 LLM 이후 gate 전체 재현은 남는다. |
| 13 | startup identity runtime 확인·배포 증명 대기 | 앱 시작 identity를 SystemEvent/health에 기록한다. 2026-10-16 paper API 재기동·`/health` 및 intraday 복구 후 runtime을 확인했다. OS process 시작의 독립 증명과 과거 9/23·10/7 cohort 원인은 미확정이다. |
| 14 | fail-closed/scheduler 경로 검증·전진 운영 대기 | `8ff33b6` 빈 LLM 응답 차단, cloud/local 경계·0.50 사례 재현. API 기본 실 LLM, cloud/no-key scheduler fake 선택, `PAPER_AUTOMATED` 주문 차단 및 실패 위험 이벤트 재시도 보존을 검증했다. 운영 전진 검증은 남는다. |
| 15 | 진단 API/UI 구현·운영 자료 및 alert delivery 대기 | `/performance/cash-sleeve-targets`가 목표 편차·미달액·관측 기간·원인·예외·알림 후보를 반환하고 Performance 탭에 표시한다. 실제 운영 자료 검증과 alert delivery가 남는다. |
| 16 | inventory API 구현·위험/체결 상세와 UI 대기 | `533b4a5` fresh AUD inventory의 시간가중 gross/cash·관측 최대·coverage API. 신규 위험·체결 금액 및 UI가 남는다. |
| 17 | 읽기 전용 진단 구현·실제 AU 주문 증거 대기 | `/execution/au-order-path`가 persisted AU 주문·execution·broker event·lifecycle의 계약/거래소/통화/주문형/broker 결과/보호 상태를 분리한다. 실제 계약/권한·broker 거절·보호 상태 evidence 확인이 남는다. |
| 18 | paper 대사 전진 확인·dual-listed/FX 검증 대기 | `/execution/reconciliation/monitor`와 후속 회귀로 persisted broker holding/app position/working protection/currency borrow를 대조한다. 2026-10-18 paper JPM 564주와 stop 564주, AUD·USD 현금에서 `RECONCILED`를 확인했다. dual-listed venue와 FX 검증은 남는다. |
| 19 | 과거 입력 자료 대기 | 발표/수정 시각이 보존된 금리·물가·고용·신용 경로가 필요하다. 현재 macro collector는 stub뿐이다. |
| 20 | 구현 대기 | 금리 정책 국면과 위험 국면을 분리하고 금리 변경 원인/예상 대비 변화를 기록해야 한다. |
| 21 | 구현·검증 대기 | 이전 상태와 새 증거를 결합하고 전환/유지/불확실성 및 시점별 상태를 기억해야 한다. |
| 22 | shadow 검증 대기 | 추세 유지/약화/전환 및 진입·유지·청산 확인 조건을 비교해야 한다. |
| 23 | 구현·검증 대기 | horizon별 시계열 요구와 신호 시간척도를 구분하고 재현해야 한다. |
| 24 | shadow 설계·검증 대기 | 단계 비중 조절 후보를 비교하되 즉시 손실/하드 위험 제약은 유지해야 한다. |
| 25 | 연구 검증 대기 | 사전 정의 예측 목표·지속 baseline·보정/비용 후 평가가 필요하다. 휴리스틱은 probability가 아니다. |
| 26 | 연구 설계 대기 | 네 슬리브와 저회전 core+tactical을 동일 입력/비용으로 비교하고 자본 사용을 명세해야 한다. |
| 27 | 구현·검증 대기 | 실제 dated FX·평균 NAV·회전/재진입 정의와 보호오류 비용 분리가 필요하다. |
| 28 | horizon overwrite 결함 수정·결과 분석 대기 | `fabedee`의 horizon/보유시간 제약 덮어쓰기를 수정했다. 당시 버전별 청산 사유 및 비용 후 분포 비교가 남는다. |
| 29 | 신규 provenance 구현·legacy 감사 대기 | `ab7107c` 새 진입 provenance 고정 및 현재 watchlist 기반 과거 FIFO 재분류 제거. legacy unknown과 전체 경로 감사가 남는다. |
| 30 | 주문 없는 비교·전진 검증 대기 | 동일 시점 입력, 누출/비용 민감도, 최종 미사용 기간과 paper forward sample이 필요하다. |
| 31 | 채택 기준 설계·표본 검증 대기 | 사전 채택/중단/rollback 기준과 충분한 표본이 필요하다. 우위/채택은 선언하지 않았다. |
| 32 | dashboard 일부 반영·설정/문서 통일 대기 | `2e8f00d` NAV/native price 진단 및 계산 문서, 후속 35의 비교 UI, 후속 43의 capital diagnostics를 반영했다. 목표/신뢰도/세 비교/설정의 일관된 전체 UI 통일은 남는다. |

운영 DB 읽기 확인에서는 기존 snapshot 19,010개에 raw_account_values가 없었고 0015 테이블도 미적용이었다. 따라서 새 코드 존재를 운영 수집 완료로 보지 않는다. 원본 statement 경로 질문은 응답 대기 중이며, 그동안 독립 구현/검증을 계속한다. 이후 이력의 숫자와 상태는 해당 시점의 기록이다.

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

## 후속 19 — 13의 앱 시작/checkout/artifact 식별 분리

- 앱 lifespan 시작 시 고유 application instance·관측 시각·PID·비밀값 제외 설정 fingerprint를 고정하고 SystemEvent에 멱등 저장한다. `/health`와 startup log에도 같은 identity를 노출한다. recovery 실패가 별도 관측 저장을 되돌리지 않도록 먼저 저장한다.
- checkout SHA/commit 시각과 operator-supplied artifact SHA를 별도 필드로 구분한다. OS process 시작·실제 deployment 시각은 관측하지 못했으므로 null/NOT_OBSERVED다. checkout HEAD를 로드된 빌드의 입증 자료로 취급하거나 commit 시각을 배포 시각으로 대체하지 않는다.
- startup 실제 연결·비밀키 비노출·artifact 불일치/invalid·반복 저장/다른 시작 구분을 포함한 관련 50개 테스트 통과. 과거 구간의 candidate/호출/주문 cohort 분석은 남아 13은 부분이다. 이 코드는 아직 운영 프로세스에서 실행되지 않았다.
- 초기 요약표를 현재 01~32 각각의 상태로 갱신했다. 이후 이력은 해당 과거 시점의 결과로 보존한다.

## 후속 20 — 07의 실행별 부분체결·후행 commission 수집

- `1315370`은 IBKR의 execution ID·실제 execution 시각·asset/commission 통화·수수료를 각 체결 행에 보존한다. 반복 poll은 중복 행을 만들지 않으며, 늦게 도착한 commission은 아직 미확정인 동일 execution에만 병합한다. commission 통화가 asset 통화와 다르면 FX 없이 FIFO 손익에 차감하지 않는다.
- Claude Code의 격리 worktree 구현을 Codex가 검토·통합했다. 주문 제출 직후 FILLED 및 `OrderManager` 동기화도 polling과 같은 실행별 persistence를 사용한다. 따라서 명시적 fill 목록이 있으면 aggregate execution을 추가하지 않으며, 이후 poll과 충돌하거나 이중 집계하지 않는다. fill 상세가 없을 때만 broker가 명시한 filled quantity와 average price로 label된 aggregate fallback을 남긴다.
- 전용 회귀는 부분체결 반복 poll, 지연 commission, 취소 전 체결, 통화 불일치 수수료, IBKR `UNSET_DOUBLE`, 제출/동기화 직후 fill, 이후 poll 멱등성을 포함한다. 관련 36개 테스트와 Ruff를 통과했고, 전체 unit 회귀는 두 묶음 합계 969 passed, 2 skipped였다.
- 이 구현은 초기 lot을 복구하거나 과거 broker/statement 기록의 누락을 채우지 않는다. 운영 배포·과거 데이터 재작성·주문 정책 변경은 수행하지 않았다.

## 후속 21 — 10의 broker acknowledgement·명시 체결 관측 계약

- 주문 제출, order-manager 상태 동기화 및 intraday poller가 같은 broker 사실을 보더라도 local order와 outcome/execution ID로 만든 안정 event ID에 한 번만 저장한다. acknowledgement는 broker outcome별 PASS/DROP이고, 명시 broker execution만 execution-stage PASS로 기록한다.
- order-level aggregate fill 또는 broker detail 부재는 execution으로 부풀리지 않는다. 제출 경로는 각각 aggregate/missing `UNOBSERVED` event로 남기며, poller가 aggregate-only 결과를 처음 본 경우에는 acknowledgement만 남기는 현재 관측 한계를 문서화했다.
- 관측 event 구성 또는 저장 실패는 이미 발생한 broker action을 실패시키지 않는다. event builder를 보호된 기록 경계 안에서 실행하도록 수정했다.
- Claude Code 산출물을 검토·통합했으며 broker 퍼널 전용 9개를 포함한 관련 51개 테스트와 Ruff를 통과했다. 전체 unit 회귀는 두 묶음 합계 978 passed, 2 skipped였다. upstream screener 모집단, broker 제출 실패 전 결과, aggregate-only poller의 execution-detail 관측은 여전히 10의 미완료 범위다.

## 후속 22 — 12·15의 읽기 전용 공급·자본편차 진단

- `/performance/sleeve-supply`는 현재 roster, 기간 내 persisted market snapshot, entry-funnel event만 SELECT해 scalp/day/short/medium 각각을 후보 부재·data 결손·분류 오류·재현 가능한 조건 미충족·replayable supply 통과로 구분한다. source별 상한과 truncation을 공개하며, LLM/market-regime/CIO 등 재현 불가 이후 gate는 통과로 추정하지 않는다.
- `/performance/cash-sleeve-targets`는 reconciled AUD inventory와 entry 시점에 고정된 horizon만 사용해 20% cash target/10% floor와 각 sleeve의 20% target·5pp band 대비 금액·비중·미투자액·covered duration을 계산한다. stale/불완전 inventory와 미귀속 포지션은 0으로 만들지 않는다. alert는 read-only candidate이며 발신하지 않는다.
- 두 구현 모두 주문·target·sizing·selection·alert state를 바꾸지 않는다. Claude Code의 격리 worktree 산출물을 충돌 검토해 통합했고, 전용 테스트 58개와 Ruff를 통과했다. 현재 watchlist의 과거 상태, 실제 운영 자료, UI·alert delivery 및 LLM 이후 전체 history replay는 남아 있다.

## 후속 23 — 위임 경로 복구 및 17·18 격리 산출물 상태

- Claude Code bridge는 CLI 2.x의 가변 `--tools`/`--allowed-tools` 옵션 때문에 prompt가 도구명으로 소비되던 결함, command pattern을 `--tools`에 전달해 Bash가 제한되던 결함, 새 worktree에 `.venv`가 없어 테스트를 실행하지 못하던 결함을 수정했다. prompt 구분자 `--`, 실제 Bash tool name과 별도 allowlist, gitignore 되는 `.venv/bin` 링크, source checkout의 절대 venv test command 정규화를 추가했다.
- bridge 회귀 5개와 실제 Claude read-only/Bash/pytest smoke test를 통과했다. 위임 자체의 OAuth DNS 오류는 일시적인 외부 연결 문제였으며, 이후 실제 구현 위임이 정상 실행됐다.
- 17의 격리 worktree(`/Users/brkim/git/.claude-bridge-7b3aecbabb14`)는 AU contract·exchange·currency·quote/권한·최종 주문형·broker 결과와 보호주문 증거를 읽기 전용으로 분리하는 산출물을 만들었다. 전용 27개와 Ruff는 통과했지만 아직 메인에 통합하지 않았다.
- 18의 격리 worktree(`/Users/brkim/git/.claude-bridge-ddd376fa2e2a`)는 persisted broker holding/app position/protective order/foreign borrow 대조 산출물을 만들었다. Ruff는 통과했으나 immutable diagnostic이 `MISMATCH`에서 `RECONCILED`로 바뀔 때 새 행을 남기지 않는 회귀가 1건 확인됐다(29 pass, 1 fail). 따라서 수정·재검증 전에는 통합하거나 완료로 기록하지 않는다.

## 후속 24 — 17의 AU 주문 경로 읽기 전용 진단

- `/execution/au-order-path`는 기간 내 저장된 AU 주문·체결·broker event·position lifecycle만 조회해 contract 식별, routing/exchange·currency, final order form, broker 결과와 보호주문 상태의 증거를 단계별로 표시한다. 관측되지 않은 항목은 성공으로 추정하지 않고 `UNOBSERVED`/unknown으로 유지한다.
- Claude Code 격리 worktree 산출물을 검토·통합했다. 전용·API·인접 실행 경로 97개와 Ruff를 통과했고, 전체 unit 회귀는 1,072 passed, 2 skipped였다.
- 이 진단은 broker 호출·주문·정책·보호주문을 변경하지 않는다. 실제 배포 이력, IBKR 권한/계약 qualification, 실제 거절 및 보호 상태의 운영 증거는 별도로 수집·대조해야 한다.

## 후속 25 — 최신 실행 확인과 다음 재개 지점

- 최신 메인 `d3a6a13`에서 API를 재기동해 `/health`가 `ok`, `trading_mode=paper`, `live_trading_allowed=false`, IBKR gateway reachable을 반환하는 것을 확인했다. startup identity는 checkout SHA와 deployment/OS-start 관측 한계를 계속 분리해 표시한다.
- 실제 HTTP smoke test에서 `/execution/au-order-path`와 `/performance/sleeve-supply`는 정상 JSON을 반환했다. `/performance/cash-sleeve-targets`는 `UNAVAILABLE/no_verified_fresh_inventory`를 반환했다. 이는 현금/슬리브를 0으로 추정하지 않고, 최신 검증 inventory가 없음을 명시하는 기대 동작이다.
- 다음 구현 재개 대상은 18이다. 격리 worktree `/Users/brkim/git/.claude-bridge-ddd376fa2e2a`의 `tests/unit/test_broker_reconciliation_monitor.py::test_a_changed_finding_is_recorded_as_a_new_diagnostic`가 현재 29 passed/1 failed다. 동일 finding의 status가 `MISMATCH`에서 `RECONCILED`로 바뀌면 immutable 새 diagnostic을 남기고, 완전히 같은 반복만 멱등 무시하도록 `broker_reconciliation` persistence를 수정한다. 수정 뒤 전용 pytest·Ruff, 관련 reconciliation/API 테스트, 전체 unit 회귀를 실행한 뒤에만 메인 통합한다.
- Claude 재위임은 bridge 코드 자체가 아니라 간헐적인 `oauth2.googleapis.com` DNS `ENOTFOUND`에 막힐 수 있다. bridge는 `1b1a30d`까지 prompt delimiter·Bash allowlist·worktree `.venv`·절대 venv test command 정규화를 갖췄다. DNS가 정상화되면 위 P1-18의 좁은 regression-fix 작업부터 재개한다.

## 후속 26 — intraday valuation 운영 복구

- 반복되던 intraday 실패의 최초 원인은 운영 DB가 `0014_method_trials`에 머물러 `account_currency_balance_snapshots` 테이블이 없던 것이었다. broker sync가 currency-balance snapshot을 flush한 뒤 같은 세션으로 run 상태를 기록하면서, 원래의 `UndefinedTableError`가 후속 `PendingRollbackError`로 표시됐다.
- 앱을 중지한 뒤 additive migration `0015_currency_balances`와 `0016_accounting_evidence`를 `alembic upgrade head`로 적용했다. 확인 결과는 `0016_accounting_evidence (head)`이며, 기존 이력 데이터를 재작성하거나 주문/전략 설정을 변경하지 않았다.
- paper 앱을 재기동하고 `/health`에서 IBKR gateway reachable을 확인했다. 재기동 뒤 broker position sync가 currency snapshot을 정상 저장했고, 실제 `AU:intraday_eval_8`은 2026-10-16 01:18:10Z부터 01:20:26Z까지 실행되어 `completed`가 됐다. 이전의 missing-table/rollback 오류는 이 실행에서 재발하지 않았다.
- 이 실행 중 local LLM의 손상된 JSON 응답 1회는 기존 fallback으로 처리됐으며 valuation DB 실패와 별개다. scheduler의 broker reconciliation도 `IN_SYNC`로 완료됐다.
- 다음 재개 대상은 상태 전이 fix가 아니라 실제 persisted broker evidence의 전진 대조다. sync flush 실패에서 원인 예외를 보존하고 rollback 후 상태 기록을 하는 방어 코드도 별도 작업으로 남긴다.

## 후속 27 — 18의 읽기 전용 보유·보호·차입 대사 관측 통합

- 기존 `ReconciliationService`의 open-order 대조와 별도로, `/execution/reconciliation/monitor`는 persisted broker 보유·application position·working 보호주문·통화별 raw balance를 읽기 전용으로 대조한다. 증거 부재와 aggregate-only cash는 일치로 추정하지 않는다.
- `POST /execution/reconciliation/monitor/record`는 보고서만 immutable `SystemEvent`로 기록한다. 동일 발견은 멱등이며, status·holding/protection/borrow 내용이 바뀌면 새 diagnostic이 남는다. 상태 전이 회귀는 fixture가 quantity만 복구하고 market value 불일치를 남긴 문제였고, 두 값을 모두 복구해 `MISMATCH`와 `RECONCILED` 두 행을 검증하도록 바로잡았다.
- Claude Code 격리 산출물을 검토·통합했고, 전용 30개·Ruff 및 전체 unit 1,066 통과/2 skip을 독립 확인했다. 실제 운영 자료 대조, broker 측 보호주문 직접 확인, dual-listed venue 및 FX 검증은 남아 있다.

## 후속 28 — 18의 실제 broker 보유·보호주문 전진 대조 (2026-10-18)

- checkout `bf54491`에서 전용 `tests/unit/test_broker_reconciliation_monitor.py`를 재실행해 30개 모두 통과했다. 과거 상태 전이 회귀는 재현되지 않았다. 이번 실행은 전체 unit 회귀를 다시 수행한 것은 아니다.
- 07:55:59Z의 실제 `GET /execution/reconciliation/monitor`는 HTTP 200, `MISMATCH`를 반환했다. broker snapshot과 application position은 JPM 564주, USD market value 191,393.4로 일치했다. 저장된 working stop은 376주여서 보호 부족 188주를 `PARTIAL`로 보고했다. 자료 조회 truncation은 없었다.
- 07:56:50Z 별도 IBKR client의 `readonly=True` 연결로 positions와 `reqAllOpenOrdersAsync`를 직접 조회했다. JPM 564주 및 SELL STP 376주(remaining 376, `PreSubmitted`)가 확인되어 저장 자료의 보호 부족을 독립 대조했다. 주문 ID는 연결 client별로 달라질 수 있어 여기서는 동일 ID로의 연결을 주장하지 않는다.
- 같은 연결에서 accountValues와 accountSummary 모두 `TotalCashValue/AUD=714897.58`만 제공했고 `CashBalance` 통화별 행은 없었다. 따라서 AUD aggregate-only와 USD evidence-missing은 이번 실제 broker 조회와 부합하며, `foreign_borrows=0`을 USD 차입 없음으로 해석할 수 없다.
- 이번 `MISMATCH`는 실행 실패가 아니라 실제 보호 수량 부족을 탐지한 결과다. 주문 제출·취소·수량 수정, DB 보정, 앱 재기동이나 배포는 하지 않았다. 18은 부분 완료를 유지한다. 다음 범위는 부족 보호주문의 발생 경로 분석, 통화별 원본 잔고 공급 경로 확보, dual-listed venue·FX 검증이다.

## 후속 29 — 보유 수량 변경 후 보호 상태 재확인 (2026-10-18)

- 실제 `/positions/monitored`에서도 같은 JPM lifecycle이 564주/stop 331.3669로 확인됐다. 코드에서는 broker sync가 quantity만 갱신하고 `protection_submitted`를 유지하며, 제출 경로도 true 플래그 또는 같은 가격의 working stop만으로 수량 비교 없이 보호됐다고 처리하는 결함을 확인했다. 이는 앞서 확인한 564주 보유/376주 stop 부족을 놓칠 수 있는 경로다. 과거 주문·체결의 전체 발생 순서를 입증한 것은 아니다. 로컬 설정을 이용한 직접 DB 읽기는 `role "investor" does not exist`로 실패해 그 연결로 과거 자료를 확인하지 못했다.
- broker sync에서 보유 수량이 바뀌면 보호 플래그를 해제한다. 자동 보호주문이 허용된 monitor 경로는 기존 true 플래그도 재확인하며, 해당 lifecycle의 working stop 총수량과 가격을 대조한다. 기존 정상 stop은 재제출하지 않는다.
- 수량 또는 가격이 달라 교체할 때 기존 stop의 취소가 확인돼야 대체 주문을 제출한다. 취소 대기·이미 체결·취소 예외이면 중단하며 보호 플래그를 false로 유지한다. 같은 가격에서 수량이 바뀌는 경우를 구별하도록 idempotency key에 수량을 포함했다. 신규 주문 차단 상태에서는 취소·대체를 하지 않는다.
- 추가/축소/방향 변경 시 플래그 해제, 동일 수량 유지, 기존 true 플래그의 monitor 재확인, 수량 교체 및 취소 확인 전 중복 제출 차단, pause 상태를 회귀 테스트로 추가했다. 보호주문·lifecycle·intraday·대사·order-manager·execution 관련 104 passed/1 skipped, 변경 Python 파일 Ruff 및 format 검사, `git diff --check` 통과.
- 소스 수정과 오프라인 검증까지 수행했다. 앱 재기동·배포·운영 주문 변경은 하지 않았으므로 실제 JPM 188주 부족이 해소됐다고 주장하지 않는다. 18의 통화별 잔고 공급 및 dual-listed/FX 검증은 여전히 남아 있다.

## 후속 30 — stop 취소 중 체결과 대체 주문의 과매도 방지 (2026-10-18)

- 취소 결과가 `canceled`여도 취소 직전에 부분체결됐을 수 있으며, 취소 호출 전 lifecycle 수량으로 대체 주문을 내면 과매도할 수 있는 경로를 보완했다. `OrderManager.cancel_order`는 취소 응답의 원본/filled quantity와 명시 execution을 기존 멱등 체결 저장 경로로 보존한다. 체결 없는 취소를 execution으로 만들지 않는다.
- 취소 응답에 체결 수량·fill 목록이 있거나 상태가 `filled`면 lifecycle을 `reconciliation_required=true`, `protection_submitted=false`로 저장하고 대체 주문을 내지 않는다. broker portfolio cache가 이전 수량을 보여도 관측된 체결을 무시하지 않으며, 반복 호출도 차단한다. 실제 잔여 보유·체결을 대사한 뒤 reconciliation flag를 명시적으로 해제해야 재개된다. 단순 position sync만으로 이 flag를 자동 해제하지 않는다.
- 그 외 신규/대체 stop 제출 직전에도 broker 보유를 다시 조회하고 contract ID 또는 venue로 식별해 lifecycle 수량과 대조한다. 수량·방향 변화, flat, 비유한 수량, 누락·중복·다른 계약·조회 오류는 제출하지 않는다. 취소 대기 주문이 다음 호출에서 사라진 뒤에도 같은 검사를 수행한다.
- 취소 후 보유가 564→464주/flat/short로 바뀌는 경우, stale lifecycle 재시도, 정상 sync 후 464주 제출, stale broker cache와 fill-bearing cancel의 충돌, 불명확한 계약/보유 증거 및 취소 응답 execution의 반복 저장을 검증했다. 관련 118 passed/1 skipped, 변경 Python 파일 Ruff·format 및 `git diff --check` 통과. 전체 unit 회귀는 이번에 재실행하지 않았다.
- 이는 오프라인 회귀와 소스 보완 결과이며 배포·운영 주문 변경은 하지 않았다. 서로 독립적인 주문·다른 client가 새 포지션 조회 이후 거래하는 상황까지 원자적으로 차단하는 보장은 아니다. 실제 paper 적용·JPM 보호 부족 해소 확인 및 18의 통화/FX 검증은 남아 있다.

## 후속 31 — 커밋 및 paper 적용 전 전체 회귀·주문 참조 검토 (2026-10-18)

- 후속 28~30의 소스·테스트·진행 기록을 `a4a7a80`으로 커밋했다. 작업 시작 전부터 있던 `scripts/start.sh` 변경은 포함하지 않았다.
- IBKR `orderRef`가 idempotency key의 앞 32자만 사용해 같은 lifecycle의 서로 다른 가격·수량을 구별하지 못하는 복구 경로를 확인했다. 새 수량 포함 보호주문 형식만 전체 key의 SHA-256으로 만든 32자 참조를 사용하도록 제출·복구 경로를 맞췄다. 기존 형식의 주문은 이전 참조를 유지한다. 가격·수량별 구별과 정확한 주문 복구, 존재하지 않는 새 주문을 과거 stop으로 잘못 복구하지 않는 회귀를 추가했다.
- 최초 전체 unit 실행은 1,117 passed/11 failed/2 skipped였다. 2개는 sandbox 소켓 bind 제한으로 권한 허용 후 gateway 파일 7개 모두 통과했다. 보호주문 테스트의 8개 실패는 다른 파일의 singleton 거래 중단 상태가 남은 순서 의존성이어서 fixture를 격리했다. 나머지 1개는 broker 보유가 비어 있는 fixture에서 stop 제출을 기대해, 새 실제 보유 확인 계약에 맞춰 broker SPY 10주도 설정했다. 안전 검사를 약화하지 않았다.
- 보완 후 소켓 권한을 허용한 전체 unit 재실행은 **1,129 passed/2 skipped**였다. 전체 Ruff lint, CI strict mypy 지정 3개, 변경 파일 format, `git diff --check`도 통과했다. 전체 format 검사는 이번 변경 밖의 기존 13개 파일에서 실패하므로 전체 CI 통과로 기록하지 않는다.
- paper 적용 전 검토·소스 보완·전체 회귀까지 수행했다. 앱 재기동·배포·broker 주문 변경은 하지 않았다. 다음 단계는 기존 전체 서식 검사 실패 정리와 paper 적용·최신 JPM 보유/stop 잔여 수량 전진 대조다.

## 후속 32 — 전체 서식 정리 및 paper 보호수량 교체·대조 (2026-10-18)

- 기존 전체 Ruff format 실패 13개 파일을 formatter로 정리했다. `ruff format --check app tests`에서 366개 Python 파일 모두 formatted를 확인했다. 해당 13개만 별도 커밋 `0e0592a`에 포함했다.
- 재기동 때 `.env`의 `localhost:5432`가 compose DB가 아닌 호스트 PostgreSQL 18을 가리켜 `role investor does not exist`가 발생했다. 실행 중인 사용자 PostgreSQL을 중지하지 않고, compose DB host bind를 `127.0.0.1:15432`로 옮기고 `.env.example` 기본 포트도 맞췄다. 기존 `investor_pgdata` 볼륨을 유지한 compose 재생성 후 앱 연결·읽기 API가 정상화됐다. 설정 변경은 `f00b085`; 개인 `.env`의 DATABASE_URL 포트도 15432로 변경했다.
- paper 전용 안전조건·564주 lifecycle·331.3669 stop·기존 376주 stop·취소 전 broker 보유 564주를 한 번 더 검사한 뒤 앱 보호주문 교체 경로를 실행했다. 기존 stop은 취소됐고 cancel 응답에는 fill이 없었다. 취소 직후 broker 보유도 564주로 재확인되어 같은 stop 가격의 564주 GTC stop을 제출했다. 새 broker permId `1086102661`, 주문 ID `1635`, 상태 `PreSubmitted`, remaining 564를 직접 조회했다. 앱/DB 주문 ID는 `332a0424-a349-4c80-b734-217fc55a2bf7`다.
- 앱을 checkout `f00b085`로 재기동했다. `/health`, `/intraday/status`, `/execution/reconciliation/monitor`가 HTTP 200이며 paper mode, `live_trading_allowed=false`, IBKR gateway reachable을 확인했다. 직접 IBKR 조회에서 JPM 564주/stop 564주, API 대사에서 holding `MATCHED`, protection `COVERED`, uncovered 0을 확인했다.
- API 전체 상태는 통화별 현금 원본 부족으로 `EVIDENCE_MISSING`이다. broker가 `TotalCashValue/AUD` 합산만 제공하고 통화별 CashBalance가 없어 AUD/USD 차입 여부는 여전히 판정할 수 없다. 전체 unit 테스트는 후속 31의 1,129 passed/2 skipped를 유지하며, 이번 formatter-only 변경 뒤 재실행하지 않았다.

## 후속 33 — IBKR 통화별 ledger 원본 연결

- 별도 IBKR paper `readonly=True` 조회에서 통화별 원본은 `accountValues`의 `$LEDGER-CashBalance` 및 `$LEDGER-ExchangeRate`로 제공됐다. 확인값은 AUD 322,646.19, USD 272,472.63, 환산 기준 `BASE` 714,898.8884, USD 환율 1.4396041이다. 일반 `accountSummary`는 `TotalCashValue/AUD` 714,898.89만 반환했다. 앞선 `EVIDENCE_MISSING`은 broker 데이터 부재가 아니라 adapter가 account-summary 결과만 저장한 수집 누락이었다.
- IBKR adapter가 account-update ledger 행에서 실제 통화 `CashBalance`와 `ExchangeRate`를 정규화해 기존 payload·currency snapshot 경로에 연결한다. `BASE` 합계는 실제 통화 행에서 제외하고 원본 API tag는 provenance로 보존한다. 현재 관측된 AUD·USD 잔고는 양수여서 이번 스냅샷에는 외화 차입이 보이지 않는다.
- 전용 broker·reconciliation·snapshot·NAV·cash-sleeve·accounting 경로 79 passed/1 skipped, Ruff 및 format 검사를 통과했다. `54c31f9`를 paper 앱에 반영한 뒤 health에서 `trading_mode=paper`, `live_trading_allowed=false`, checkout SHA 일치를 확인했다.
- 재기동 후 최신 broker snapshot `515c7374-4eed-4237-bec5-91df23c08442`(08:34:41Z)를 monitor가 사용했다. `/execution/reconciliation/monitor`는 `RECONCILED`, JPM 564주와 보호 stop 564주 `COVERED`, AUD 322,646.19 및 USD 272,472.63 `NO_BORROW`, 외화 차입 0건·누락 증거 0건을 반환했다. 읽은 balance rows는 truncation 없이 259건이었다. 주문 제출·취소나 DB 수동 보정은 하지 않았다.

## 후속 34 — 02 무포지션 NAV 사례와 03 paper session mark 전진 확인

- paper API의 2026-10-01 NAV 대사에서 snapshot 390개/인접 쌍 389개를 확인했다. 모든 쌍의 양 끝은 포지션 0이었고, NAV 범위는 AUD 983,549.60~988,108.73이었다. 인접 NAV 변화의 부호합은 +1,756.53, 절대값 합은 43,145.11이지만 이는 거래손익이나 대사 잔차의 합이 아니다. 당시 pair의 통화잔고 증거는 0/389였다.
- DB에는 `AccountingEvidenceRecord`가 0건이었다. 10/1 표본 snapshot에는 AUD base만 있고 `account_evidence_version`, broker environment 및 `raw_account_values`가 없었다. 그래서 endpoint가 statement를 선택하지 못한 이유는 `account_environment_or_AUD_currency_unverified`이며, 거래·FX·이자·입출금 중 원인은 확정하지 않는다. 작업공간에도 입력용 Activity Statement 파일을 찾지 못했다.
- 9/1~10/18 요청의 canonical performance series는 실제로 766개 관측만 10/15~10/16에 제공했다. 결합 US/AU session 두 개 중 10/15 close mark는 없고, 10/16은 cutoff 20:00Z 이후 20:28:16Z 관측이 선택됐다. canonical DB의 10/15 close window에는 valuation 0개, 10/16에는 11개가 있었다.
- 로그에서 10/15 `account_currency_balance_snapshots` 테이블 부재로 sync transaction이 실패한 사례 302건을 확인했다(17:39~22:40Z). 10/15 close window와 겹치는 19:50~20:40Z에도 매분 실패했고 그 구간 `positions_synced` 기록은 없다. 이 DB 오류가 해당 close mark 미수집의 운영 원인으로 확인됐다. 다음 날 close window에서는 실제 mark가 선택됐다.
- 02는 historical Activity Statement의 실제 현금흐름·이자·배당·수수료·FX 증거가 없어 부분 상태다. 03은 누락 원인을 규명했지만 과거 session coverage는 복원되지 않으므로 이후 거래일의 forward 확인이 남는다. 조회는 읽기 전용이었고 기존 DB 이력이나 주문을 수정하지 않았다.

## 후속 35 — 05 벤치마크 자료 coverage와 06 비교 화면

- 운영 DB `benchmark_snapshots`를 읽기 전용 조회해 0행, 0개 symbol/source, 검증 가능한 AUD total-return point 0개를 확인했다. 프로젝트 작업공간에도 source document나 import manifest가 없어 05의 실제 시계열 연결은 자료 확보 전까지 대기다. benchmark 자료를 생성하거나 가격만으로 대체하지 않았다.
- Dashboard 성과 탭에 세 비교 기준의 상태·수익률·구간 수와 API provenance JSON을 표시했다. 비교는 동일 완료 session의 AUD total-return 기준이며, 정책 포트폴리오의 SPY/QQQ/VAS/IOZ 각 20%와 AUD 현금 20%, 완료 endpoint 재조정 및 0 비용 모델 가정을 화면에 명시한다. 이는 실행 정책이 아니다.
- `tests/unit/test_policy_comparisons.py`: 7 passed. `git diff --check` 통과. UI 검증용 backend regression만 실행했고, 운영 DB에는 쓰지 않았으며 비교 정책·주문 동작을 바꾸지 않았다.

## 후속 36 — 07 paper executions·commission·FIFO coverage audit

- Paper DB를 읽기 전용으로 집계했다. Execution 541행 중 520행은 broker execution ID와 commission이 모두 없다(2026-08 75, 09 431, 10월 legacy 14). 2026-10의 나머지 21행은 명시 execution ID와 USD commission을 보존하며, 모두 USD 자산 통화와 일치해 FIFO에 수수료로 적용 가능하다. FIFO 입력 누락/skip은 0행이다.
- 전체 이력에서 종료 lot 401개, open lot 63개, 시작 inventory가 없어서 basis 미상인 매도 종료 19개(AUD 9, USD 10)를 확인했다. 이는 실현손익 0으로 채우지 않는다. 과거 520행을 개별 broker execution으로 소급 분해하거나 시작 lot를 재구성할 statement 증거는 확인되지 않아 재작성하지 않았다.
- 체결-ID별 부분체결·지연 commission 경로는 기존 구현을 유지했다. `test_fifo_ledger.py`, `test_polled_partial_fills.py`, `test_broker_recon_perf.py`: 34 passed. `git diff --check` 통과. DB는 읽기만 했고 주문·체결·장부를 수정하지 않았다.

## 후속 37 — 08 paper canonical valuation 재집계·검증

- 적용 전 read-only inspect는 2026-08-10 00:00Z~10-18 23:59:59Z에 raw snapshot 19,899개, canonical 기존 778개, 누락 19,121개를 찾았다. 중복 시각·원본 없는 canonical row·truncation은 0이었다. 마지막 누락 원본은 10-15 17:36:32.932166Z, 첫 기존 canonical은 10-16 01:13:10.455400Z여서 적용 범위를 10-15 마지막 누락 시각까지 제한했다.
- `calculation_version=1.5.0`의 기존 repair 경로로 과거 누락 19,121개를 추가했다. 10-16 이후 기존 canonical row는 건드리지 않았다. 직후 전체 기간 재검사는 raw/canonical 각각 19,899개, missing 0, duplicate 0, canonical-without-source 0, truncated false를 반환했다.
- 추가된 19,121행 모두 raw snapshot과 equity·cash·source ID가 일치하고 `BROKER_EQUITY_UNATTRIBUTED` 표식을 가졌다. 성과 서비스 `_equity_curve`도 canonical 경로에서 19,899개를 반환했다. 이 coverage repair는 누락 NAV component를 복원하지 않으므로 02의 대사 완료를 뜻하지 않는다.
- 재집계 후 `returns_summary`는 intraday 19,899개를 읽고 완료 세션 37개를 선택했다. 13개 완료 세션 날짜(10-15 포함)는 여전히 close mark 누락으로 표시된다. 외부 cash-flow statement와 검증된 benchmark가 없어 TWR·상대성과는 계속 unavailable이며, repair는 이 값을 추정하지 않았다.
- 전체 apply/verification JSON: `/private/tmp/investor-reaggregation-2026-08-10_2026-10-15.json`. `tests/unit/test_valuation_reaggregation.py`: 24 passed; `git diff --check` 통과. 재집계는 paper DB의 canonical valuation만 추가했으며 주문·체결·전략 기록은 변경하지 않았다.

## 후속 38 — 09 CLI 재계산 결과 영속화

- `performance recalculate` CLI가 계산 결과를 출력만 하고 DB에 남기지 않던 경로를 보완했다. API와 CLI가 같은 row builder를 사용하며, CLI는 설정의 primary benchmark·risk-free rate를 계산에 전달하고 결과 전체를 커밋한다.
- SQLite 회귀 테스트에서 CLI 호출 뒤 별도 세션으로 run을 다시 읽어 전체 JSON payload, 기간, 계산 버전, 처리 건수와 설정 입력을 확인한다. 성과 관련 테스트 7개 파일 87 passed, Ruff·format 및 `git diff --check` 통과. SQL 고정 입력 추출, offline replay, workflow 결과 저장 및 운영 전진 검증은 09의 남은 범위다.

## 후속 39 — 10 broker submit 실패의 UNOBSERVED 계측

- submit timeout 및 `BrokerError` 경로도 broker ack stage에 `UNOBSERVED` 진단을 남긴다. 이 기록은 broker 응답을 증명하지 않으며, funnel의 acknowledged-order 수에서도 제외한다. 기존 주문 상태·재시도/복구·broker 호출 동작은 바꾸지 않았다.
- timeout/error 회귀는 stable event ID와 미관측 상태를 확인한다. 관련 order manager·AU order path·funnel 테스트 5개 파일 73 passed, Ruff·format 및 `git diff --check` 통과. upstream screener 모집단 및 poller가 aggregate-only fill을 먼저 관측한 경우의 detail 상태는 남아 있다.

## 후속 40 — 10 poller의 aggregate fill detail 한계 표시

- intraday poller가 FILLED를 처음 확인했을 때도 submission 경로와 같은 stable ID로 `UNOBSERVED` execution-detail 행을 남긴다. order-level aggregate/filled aggregate는 broker execution으로 세지 않으며, polling 반복은 멱등이다.
- 회귀에서 first poll, 반복 poll, UNOBSERVED 집계와 실행 ID 부재를 확인한다. 관련 execution·AU order path·funnel 테스트 7개 파일 92 passed, Ruff·format 및 `git diff --check` 통과. upstream screener의 원래 모집단을 trading funnel과 같은 invocation으로 연결하는 작업은 여전히 남아 있다.

## 후속 41 — 14 intraday API의 기본 fake 선택 제거

- `/intraday/evaluate`는 `fake_llm=true`를 기본값으로 두어 일반 API 호출도 stub LLM을 택했다. 이제 기본은 실 LLM 경로이며, fake는 query로 명시 요청한 경우에만 선택한다. 다른 일일 workflow API와 같은 기본 의미다.
- API handler 단위 회귀로 기본 false, 명시 true 전달과 commit 동작을 확인한다. 관련 fallback·LLM 설정·intraday 테스트 4개 파일 35 passed/1 skipped, Ruff·format 및 `git diff --check` 통과. scheduler가 설정으로 fake를 선택하는 cloud/no-key 경로와 PAPER_AUTOMATED 조합은 별도로 검증해야 한다.

## 후속 42 — 14 scheduler fake 선택과 실패한 재분석 재시도 보존

- cloud runtime에 API key가 없을 때 scheduler가 설정에 따라 fake LLM을 선택해 intraday workflow에 전달하는 경로를 검증했다. `PAPER_AUTOMATED` 및 broker 실행 플래그가 켜진 통합 agent 사례에서도 빈 fake 응답은 실패로 닫히며 주문 intent나 broker 주문을 만들지 않는다.
- workflow가 해당 실패를 성공한 재분석으로 계수하고 위험 이벤트를 `PROCESSED`로 닫던 후속 결함을 수정했다. 실패 사유를 metadata에 남기되 재분석 횟수는 소비하지 않고 pending 위험 이벤트를 유지해 다음 scheduler 실행에서 재시도할 수 있다.
- scheduler/agent 실패 경계와 정규장 workflow 회귀를 추가했다. scheduler fake 선택·intraday·workflow 관련 5개 테스트 파일 **59 passed**, Ruff 및 format 검사와 `git diff --check`를 통과했다. 실계정 전진 검증은 수행하지 않았다.

## 후속 43 — 12·15 현금/슬리브 진단을 Performance 대시보드에 표시

- Performance 탭에 최근 90일의 `/performance/cash-sleeve-targets`와 `/performance/sleeve-supply`를 연결했다. reconciled inventory 기준 현금 및 네 sleeve의 현재/목표 금액·비중·편차·미달/가용 금액, 관측 coverage·unknown 시간·계좌 환경을 표시한다. 진단 endpoint 오류는 기존 성과 패널 전체를 막지 않고 해당 진단 칸에서만 드러난다.
- 후보 공급은 각 book의 주 원인·원인별 후보 수·재생 가능한 입력 수·entry funnel 관측 여부와 자료 제한(truncation)을 구분해 보여준다. 현재 roster를 과거 roster로 오해하지 않도록 한계를 표시하고, `SUPPLY_OK`를 LLM/위험/CIO 승인으로 간주하지 않는다. alert는 발송되지 않는 읽기 전용 후보라고 명시한다.
- Dashboard route·공급 진단·현금/슬리브 API 회귀 3개 파일 **42 passed**. inline JavaScript `node --check`, Ruff 및 `git diff --check` 통과. 실제 자료 검증과 alert delivery는 여전히 남아 있다.

## 후속 44 — 상태표를 구현·운영·자료 단계로 세분화

- 상단 표의 여러 항목이 `부분`으로만 표시돼 구현 완료, 운영/전진 검증, 원자료 대기 상태를 구별할 수 없었다. backlog 원래 완료 조건과 후속 기록을 다시 대조해 01~32 상태를 각각 구체적인 milestone으로 바꿨다.
- 08은 2026-08-10~10-18의 19,899개 snapshot canonical coverage repair가 적용·검증된 것으로 표시하고, NAV attribution 미완료는 별도 02에 남겼다. 그 외 항목도 코드 구현과 실자료·운영·연구 조건을 구분했으며, 열려 있는 완료 조건이 있는 항목을 backlog 전체 완료로 표시하지 않았다.
- 상태표 기준일과 최신 관련 회귀 범위를 갱신했다. 문서 변경만 수행했으며 `git diff --check` 통과.

## 후속 45 — 10 upstream screener 모집단 별도 계측

- Universe 재구성·refresh·active-watchlist hygiene에서 실제 bounded 후보 입력 수와 심볼별 screener 통과, 유동성 탈락 사유, quote-data 부재 또는 비활성 screener의 UNOBSERVED를 `entry_funnel`에 기록한다. 대시보드 snapshot 조회는 기록하지 않아 반복 조회가 모집단 관측을 부풀리지 않는다.
- screener invocation은 후속 pipeline invocation과 아직 연결되지 않으므로 별도 식별자로 보존하고 report에 `upstream_screener` 요약과 `linkage_gaps`를 노출한다. symbol-filtered/truncated 보고서는 완전 모집단 분모를 내놓지 않는다. 주문·위험 승인 정책은 바꾸지 않았다.
- Codex가 직접 구현했으며 Claude Code 위임은 사용하지 않았다. 관련 screener·watchlist·entry-funnel 회귀 5개 파일 **49 passed**, Ruff 및 `git diff --check` 통과. upstream-to-pipeline linkage와 broker 실자료 coverage는 10의 남은 조건이다.

## 후속 46 — 10 upstream screener와 분석 workflow 연결

- `WorkflowService.run`이 동일 workflow ID와 funnel invocation ID를 universe refresh와 AgentPipeline에 전달한다. 재구성·갱신·active-watchlist hygiene 계측은 이를 보존하고 screener별 run_ref는 구분한다. scheduler/manual refresh에는 임의의 분석 ID를 만들지 않는다.
- funnel report는 workflow ID와 invocation ID 연결을 각각 보여주며 filtered/truncated 결과에서 확인할 수 없는 연결은 미확정으로 반환한다. workflow-only와 exact invocation 연결을 각각 회귀로 확인했다.
- 관련 funnel·watchlist/workflow 회귀 6개 파일 **54 passed**, Ruff 및 `git diff --check`를 통과했다. Claude Code 위임은 사용하지 않았다. 독립 scheduler/manual refresh는 분석 pipeline과 연결되지 않으며, broker 실자료 coverage는 남는다.

## 후속 47 — 10 paper funnel forward coverage 확인

- 로컬 paper PostgreSQL을 read-only로 대조했다. 2026-10-16 00:00Z 이후 제출 주문 7건 모두 broker ACK funnel 이벤트가 있었고, 명시 broker execution 21건 모두 persisted execution row와 funnel event가 일치했다. execution-detail UNOBSERVED는 0건이다. 시작 표본이므로 장기 coverage 검증은 계속 필요하다.
- 최근 90일 전체에는 submitted 주문 784건 중 ACK funnel 이벤트에 연결되지 않은 774건과 execution 541건 중 명시 broker execution ID/source를 가진 21건이 있다. 나머지 520건은 legacy detail 근거가 부족해 broker execution으로 재구성하지 않는다. 현재 `not_yet_instrumented`는 이벤트 존재 여부만 표시하므로 coverage 비율을 대신하지 않는다.
- 동일 90일 보고서에 upstream screener 이벤트는 아직 없어 운영 모집단은 미관측이다. 보고서가 이를 population 0으로 오해하지 않도록 no-input 상태의 분모를 null로 수정했다. 관련 funnel·screener·watchlist·workflow 회귀 6개 파일 **54 passed**, Ruff 및 `git diff --check` 통과. 다음 운영 refresh 이후 모집단 관측을 재확인한다.

## 후속 48 — 10 실제 API 배포 상태 확인

- 2026-10-18 활성 API의 `/health`는 checkout SHA `54c31f9`와 시작시각 `08:34 UTC`를 보고했다. 이 커밋은 screener 계측 `b1c84b9`보다 앞선다. 같은 API의 read-only `/performance/entry-funnel`도 기존 coverage 형식(`upstream_screener_population` 미계측)을 반환해 새 코드가 실행 중이지 않음을 확인했다.
- 로그에서 가장 최근 성공한 Universe refresh는 `2026-10-16T21:59Z`; 그 뒤 확인 가능한 마지막 scheduler 기록은 `2026-10-18T03:59Z`의 `min_interval` skip이다. 현재 API는 `08:34Z`에 시작해 아직 다음 주기적 refresh를 기록하지 않았다. 7일 최소 간격을 강제로 우회하면 LLM 호출과 유니버스 변경이 발생하므로 실행하지 않았다. paper 모드라도 broker 연결·주문·자동 실행이 활성인 API는 재시작하지 않았다.
- 따라서 upstream 모집단은 여전히 미관측이다. 새 코드 배포와 7일 주기가 지난 자연 refresh 후 다시 확인한다.

## 후속 49 — 10 upstream 스크리너 정책 fingerprint 보완

- 완료 조건을 재검토하다 `config_hash` allowlist에서 후보 추가 정책, 스크리너 활성화, 거래량/스프레드/가격 기준, 실시간 시세 사용, 비유동 종목 pause 설정이 빠진 것을 확인했다. 따라서 같은 코드에서 이 정책만 바뀌면 funnel 이벤트의 설정 버전이 같게 보일 수 있었다.
- 해당 비밀값 제외 scalar 설정을 provenance allowlist에 추가해 funnel 및 신규 entry provenance가 같은 정책 fingerprint를 쓰도록 했다. 각 설정 변경이 hash를 바꾸는 회귀를 추가했다. 후보 모집단 자체는 이벤트별 symbol/count로 보존하며 목록형 설정은 hash에 포함하지 않는다.
- config/provenance·upstream screener·funnel report 회귀 3개 파일 **25 passed**, Ruff check/format 및 `git diff --check` 통과. 이 구현 gap은 닫혔으며, upstream runtime·장기 coverage는 배포 후 자연 refresh와 계속되는 paper 자료 확인만 남는다.

## 후속 50 — 10 새 코드 재기동 및 읽기 전용 smoke 확인

- API만 `scripts/stop.sh --force --api-only` 후 `scripts/start.sh`로 재기동하고 기존 `0.0.0.0:8000` bind를 유지했다. DB 관리는 비활성화했다. `/health`는 `ok`, checkout SHA `f6bbf51`, 시작 시각 `2026-10-18T11:01:10Z`, paper 모드, live 비허용, IBKR gateway 연결을 반환했다. config fingerprint는 스크리너 정책을 포함한 54개 필드다.
- 스케줄러가 시작됐고 시작 직후 브로커 동기화는 1건 확인·오류 0건이었다. read-only funnel API는 새 upstream summary 형식(`UNOBSERVED`, 모집단 null)을 반환했다. 현재 보고서의 기존 이벤트는 이전 코드 버전이며 새 upstream 이벤트는 아직 없다.
- 수동/강제 refresh는 실행하지 않았다. 실제 스크리너 모집단 기록과 장기 broker coverage는 다음 허용된 자연 refresh 및 paper 자료로 확인한다. 재기동 직후 확인 가능한 시작/헬스 오류는 없었다.
