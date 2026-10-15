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
