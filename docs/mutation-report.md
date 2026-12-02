# 뮤테이션 테스트 보고서 (Day 3, Day 4 재실행)

도구: mutmut 3.8.1 (`make mutation`). fin-service 코드에 작은 변형을 자동으로 넣고, fin-service 테스트가 각 변형을 잡아내는지 확인했다.
살아남은 변형 = 테스트가 그 코드의 동작을 실제로 검증하지 않는다는 신호. 점수 = 잡힌 변형 / 전체 변형 (시간 초과는 못 잡은 것으로 셈).

## 결과

| 단계 | 변형 수 | 잡힘 | 생존 | 시간 초과 | 테스트 없음 | 점수 |
|---|---|---|---|---|---|---|
| Day 3 처음 | 503 | 343 | 120 | 0 | 40 | **68.2%** |
| Day 3 공백 보완 1차 | 501 | 443 | 58 | 0 | 0 | 88.4% |
| Day 3 공백 보완 2차 (fin-service 테스트 110개) | 501 | 469 | 32 | 0 | 0 | 93.6% |
| Day 4 검토 반영 후 (최종) | 663 | 631 | 31 | 0 | 1 | **95.2%** |

- 처음 보고서에는 첫 점수를 68.5%(343/501)로 적었다. 첫 실행의 변형 수는 503개였으므로 343/503 = 68.2%가 맞다 (독립 검토에서 지적).
- 처음 보고서의 테스트 개수(132개)는 저장소 전체 테스트 수였다. 뮤테이션 테스트가 실제로 돌린 것은 fin-service 테스트 110개다
  (커밋 `0cb4139`에서 다시 세어 확인). Day 3 처음 단계의 테스트 개수는 커밋 기록이 없어 적지 않는다.
- Day 4에 변형이 663개로 늘어난 것은 검토 후 추가한 방어 코드(환율 합의 검사, 계좌 정규화, 비동기 알림 등) 때문이다.
  **새로 넣은 방어 코드에서 살아남은 변형이 많았다**: 과반 조건 `or` → `and`, 1% 경계 `<=` → `<`, 0원 환율을 출처로 인정,
  환율 조회 전 한도 확인의 날짜 인자, 알림 실패 로그의 수준·추적 ID, 끝난 알림이 대기 목록에서 빠지지 않는 누수,
  긴 트레이스백을 자를 때 끝이 아니라 앞을 남기는 변형. 방어 코드와 회귀 테스트를 넣었는데도 조건 하나하나는 검증되지 않았던 것이다.
- **중간에 보고한 93.1%·97.5%는 철회한다.** 비동기 알림의 스레드 풀이 fork를 견디지 못하는 버그가 있었고, mutmut은 변형마다
  프로세스를 fork해서 테스트를 돌린다. 그래서 알림을 보내는 테스트가 자식 프로세스에서 멈춰 실패했고, 그 실패가 "변형을 잡았다"로
  집계됐다 (거짓 탐지). 의심이 든 계기: 테스트를 추가하지 않은 변형(웹훅 timeout 3 → 4초 등)이 실행할 때마다 잡힘·생존을 오갔다.
  해당 변형을 직접 적용해 테스트를 돌리면 전부 통과했다. 스레드 풀을 fork 후 자식에서 새로 만들도록 고친 뒤 다시 돌린 값이 95.2%다.
  이 버그는 서버를 import 후 fork하는 방식으로 띄우면 운영에서도 알림이 조용히 사라지는 실제 결함이었다.
- "테스트 없음" 1개는 fork 후 초기화 함수다. mutmut은 커버리지로 실행할 테스트를 고르는데 fork 훅은 자식에서 실행돼 보이지 않는다.
  fork 테스트를 직접 돌리면 이 변형을 잡는다 (확인함).

## 찾은 공백 중 중요한 것

| 살아남은 변형 | 의미 | 조치 |
|---|---|---|
| 기본 알림 전송을 "아무것도 안 함"으로 바꿔도 통과 | **테스트가 항상 가짜 알림 수신기를 주입해서, 실제 운영 배선이 한 번도 검증되지 않았다.** 알림은 2주차 Agent를 깨우는 출발점 | 실제 배선으로 웹훅 호출 검증 |
| 고시 단위 기본값 1 → 2 | JPY 데이터에 `unit`이 빠지면 1로 채워져 **환율 100배 오류**가 조용히 발생 | 기본값 제거, 단위 없으면 송금 차단 (코드 수정) |
| `astimezone(KST)` → `astimezone(None)` | 개발 PC가 KST라 결과가 같았다. **서버·Docker(UTC)에서는 하루 경계가 9시간 어긋난다** | 프로세스 시간대를 UTC·뉴욕으로 바꿔 가며 검사 |
| 기본 시계가 시간대 없는 시각을 반환 | 위와 같은 시간대 의존 문제 | 기본 시계가 UTC 시간대 정보를 갖는지 검사 |
| 해외송금 누적액 `+=` → `=` | 국내 이체 후 해외송금을 하면 누적액이 초기화되어 **1일 한도 우회** 가능. 테스트는 해외송금을 먼저 하는 순서만 확인 | 국내 → 해외 순서 테스트 추가 |
| 알림 전송 timeout 삭제 | 알림 서버가 응답하지 않으면 요청 처리가 무한정 막힘 | timeout 존재 검사 |
| 수수료 판정에서 은행 코드 무시 | 무료 횟수가 남아 있으면 결과가 같아서 자행 이체 면제 로직이 검증되지 않음 | 무료 횟수 소진 후 자행 이체 검사 |
| `value > 0` → `value > 1` | 1원 미만으로 고시되는 통화(1단위 기준 루피아 등)가 거부됨 | 경계 테스트 추가 |
| 감사 로그 필드(거래 ID·금액·수수료·계좌) 삭제 | Agent가 원인을 추적하는 근거인 감사 로그 내용이 검증되지 않음 | 로그 필드 검사 |
| 알림 페이로드 키 이름 변경 | 2주차 n8n이 읽을 필드 계약이 고정되지 않음 | 키 집합을 계약으로 검사 |

## 남은 32개 (Day 4 최종, 전부 직접 확인)

| 분류 | 개수 | 변형 |
|---|---|---|
| 동등 변형 (결과가 원본과 같음) | 15 | `quantize(Decimal(1))` → `Decimal(2)` 2개 (지수만 쓰므로 같음), 계좌 숫자 필터에 `X` 추가 (계좌에 X가 없음), 등급 기본값 문자열 2개 (`premium`인지만 비교), 월 키 형식 2개 (키 유일성 유지), 로그 포맷터 2개 (기본 포맷이 `%(message)s`로 같음), `ensure_ascii=None` (거짓으로 취급), 인코딩 `utf-8` → `UTF-8`, 알림 스레드 이름 4개 |
| 환경 의존 동등 | 1 | 파일 인코딩 `utf-8` → `None`. Mac·서버 기본 인코딩이 UTF-8이라 같음 (다른 로캘에서는 다를 수 있음 → 3주차 Docker 테스트에서 확인) |
| 정책 값(숫자) | 6 | 알림 스레드 수 3개 (2 → 3, 기본값 등), 웹훅 timeout 3 → 4초 (테스트는 "5초 이하"만 요구), 테스트용 대기 시간 5 → 6초, 알림에 싣는 직전 로그 20 → 21줄 |
| 오류 문구 | 5 | 환율 오류 문구 3개, 계좌 검증 문구 2개. **일부러 검사하지 않는다**: 숨긴 채점 테스트가 문구를 요구하면 문구만 다른 올바른 수정이 0점이 되기 때문 ([eval/incidents/README.md](../eval/incidents/README.md)) |
| API 메타데이터 | 2 | FastAPI 문서 제목·버전 |
| 테스트용 대기 함수 | 2 | timeout 제거. 운영 코드 경로가 아님 |
| fork 후 초기화 | 1 | 위 "테스트 없음". fork 테스트를 직접 돌리면 잡힘 |

Day 3 보고서는 남은 32개를 "약 15개 동등, 약 6개 경계 숫자, 약 9개 문구"처럼 어림으로 분류하고 "남은 변형은 모두 동등"이라고 말했는데,
실제로는 동등이 아닌 것(문구·경계 숫자 등)도 섞여 있었다. 이번에는 하나씩 확인해서 적었다.

## 교훈

1. **주입한 가짜 부품만 검증하면 운영 배선은 검증되지 않는다.** 의존성 주입은 테스트를 쉽게 하지만, 기본값 경로를 따로 테스트해야 한다.
2. **개발 PC 환경이 버그를 숨긴다.** 시간대·인코딩처럼 PC와 서버가 다른 설정은 테스트에서 명시적으로 바꿔 봐야 한다.
3. **기본값은 조용한 오류를 만든다.** 금융 데이터에서 "없으면 1"은 100배 오류가 될 수 있다. 없으면 멈추는 게 안전하다.
4. 테스트가 모두 통과해도 처음에는 변형의 약 32%를 못 잡았다. **테스트 개수는 품질 지표가 아니다.**
5. **방어 코드도 검증 대상이다.** 검토에서 찾은 결함을 막는 코드를 넣고 회귀 테스트를 썼는데도, 그 방어 조건 하나하나는 뮤테이션 테스트에서 살아남았다.

---

# 방어 코드 뮤테이션 테스트 (Day 10 늦은 검토)

"지금까지 만든 것이 버그를 그냥 통과시키지 않았다는 보장이 있나"라는 질문에서 시작했다. 테스트가 통과한다는 사실만으로는
그 테스트가 방어 조건을 실제로 확인하는지 알 수 없다. 그래서 2주차에 쓴 방어 코드 6개 파일(작업 공간 툴, Agent 그래프,
오케스트레이터 상태·저장소·워커, 채점기)을 일부러 바꿔 보고, 테스트가 그 변경을 잡는지 쟀다.

표는 `mutation_guards report`가 결과 파일에서 만든다. 손으로 고치지 않는다. 두 번 쟀다.

1·2차는 커밋 `6457d7f`의 소스로 쟀다. 3주차(Day 15~17)에 고정 파일 4개(`agent/graph.py`, `mcp_server/workspace.py`,
`orchestrator/worker.py`, `orchestrator/store.py`)를 고친 뒤 커밋 `6a330f3`의 소스로 3차를 쟀다. 지금 코드는 3차와 같다
(소스가 다시 바뀌면 문서 대조 테스트가 "측정 뒤 코드가 바뀜" 표시를 요구한다).

### 1차: Mac, 테스트 추가 전 (eval/mutation/guards.json)

<!-- guards:begin -->
| 파일 | 변형 수 | 잡힘 | 생존 (그중 문구만 바뀜) | 테스트 없음 | 기타 | 점수 |
|---|---|---|---|---|---|---|
| `agent/graph.py` | 1154 | 781 | 372 (152) | 0 | 1 | 67.7% |
| `eval/incidents.py` | 740 | 463 | 156 (56) | 121 | 0 | 62.6% |
| `mcp_server/workspace.py` | 521 | 411 | 110 (43) | 0 | 0 | 78.9% |
| `orchestrator/states.py` | 2 | 1 | 1 (0) | 0 | 0 | 50.0% |
| `orchestrator/store.py` | 444 | 359 | 85 (36) | 0 | 0 | 80.9% |
| `orchestrator/worker.py` | 144 | 107 | 37 (8) | 0 | 0 | 74.3% |
| **합계** | 3005 | 2122 | 761 (295) | 121 | 1 | 70.6% |

살아남은 변형의 기계적 분류 (규칙: `mutation_guards.category`)

| 분류 | 개수 |
|---|---|
| 메시지 문구 | 13 |
| 여러 줄 문자열의 이어진 줄 | 71 |
| 인코딩·JSON 표기 | 64 |
| 로그·예외 인자 | 40 |
| 기본값 인자 | 93 |
| 실행 기록 | 46 |
| 사람이 분류 | 434 |

전체 실행 뒤 테스트를 추가하고 생존 변형 58개를 골라 다시 돌림: 잡힘 55, 여전히 생존 3 (목록: guards.json `followup`). 위 표는 추가 전 값이다.
<!-- guards:end -->

### 2차: Linux 서버, 테스트 추가 후 (eval/mutation/guards-linux.json)

<!-- guards-linux:begin -->
| 파일 | 변형 수 | 잡힘 | 생존 (그중 문구만 바뀜) | 테스트 없음 | 기타 | 점수 |
|---|---|---|---|---|---|---|
| `agent/graph.py` | 1154 | 934 | 220 (71) | 0 | 0 | 80.9% |
| `eval/incidents.py` | 740 | 490 | 129 (45) | 121 | 0 | 66.2% |
| `mcp_server/workspace.py` | 521 | 423 | 98 (39) | 0 | 0 | 81.2% |
| `orchestrator/states.py` | 2 | 1 | 1 (0) | 0 | 0 | 50.0% |
| `orchestrator/store.py` | 444 | 359 | 85 (36) | 0 | 0 | 80.9% |
| `orchestrator/worker.py` | 144 | 111 | 33 (8) | 0 | 0 | 77.1% |
| **합계** | 3005 | 2318 | 566 (199) | 121 | 0 | 77.1% |

살아남은 변형의 기계적 분류 (규칙: `mutation_guards.category`)

| 분류 | 개수 |
|---|---|
| 메시지 문구 | 13 |
| 여러 줄 문자열의 이어진 줄 | 27 |
| 인코딩·JSON 표기 | 63 |
| 로그·예외 인자 | 36 |
| 기본값 인자 | 93 |
| 실행 기록 | 23 |
| 사람이 분류 | 311 |

전체 실행 뒤 테스트를 추가하고 생존 변형 152개를 골라 다시 돌림: 잡힘 69, 여전히 생존 83 (목록: guards-linux.json `followup`). 위 표는 추가 전 값이다.

생존 변형마다의 판정 (eval/mutation/verdicts.yaml, 566개)

| 판정 | 개수 | 그중 테스트 추가 후 잡힘 | 이유 코드 (개수, 괄호는 추가 후 잡힘) |
|---|---|---|---|
| 동등 | 239 | 0 | `STATE_KEY_DEFAULT` 53, `ENC_UPPER` 21, `COUNT_DEFAULT` 15, `LIB_DEFAULT` 15, `SEVERITY_VALIDATED` 15, `ENSURE_STORAGE` 14, `FINGERPRINT_STABLE` 14, `ENV_LAYOUT` 12, `ENSURE_NONE` 11, `EDIT_DEFAULT` 8, `RECURSION_SLACK` 7, `DEAD_INIT` 6, `GUARD_NONE_INPUT` 6, `TEST_SEAM` 6, `LINENO_ALWAYS` 5, `READ_FILTER` 5, `CHECK_FALSE` 4, `COPY_IGNORE` 4, `SPLIT_EQ` 4, `TMP_NAME` 4, `GIT_DASHDASH` 3, `JSON_INDENT` 3, `TAIL_ON_PASSED` 3, `ACTORS_FIRST` 1 |
| 남긴 공백 | 223 | 68 | `RUN_RECORD` 47 (47), `ENC_LOCALE` 30, `OUTPUT_KEY` 24, `TIMEOUT_PATH` 20 (20), `HINT` 17, `HISTORY_RECORD` 14, `CHECK_TRUE` 12, `FEEDBACK_TAIL` 9, `SEARCH_IN_PROMPT` 7, `OUTPUT_LIMIT` 5, `REMOVE_COMMENTS` 5, `EDIT_REPLACE_DEFAULT` 3, `PROPOSAL_ROOT_CAUSE` 3, `REPRO_ERROR_LINE` 3, `XADD_EXACT` 3, `ALIAS_SPLIT` 2, `ENSURE_PROMPT` 2, `ENSURE_RESULT` 2, `GRADE_DETAIL` 2, `RECURSION_SHORT` 2, `REPRO_EMPTY_FEEDBACK` 2, `STALE_TEST_RESULT` 2, `BACKEND_DEFAULT` 1 (1), `CLEANUP` 1, `LOG_TAIL` 1, `PYTEST_ARGS` 1, `RESULT_OVERWRITE` 1, `TIMEZONE` 1, `VERIFY_ALL` 1 |
| 일부러 검사 안 함 (문구) | 104 | 1 | `MSG` 49, `PROMPT_TEXT` 20, `ERROR_DETAIL_TEXT` 16, `CLI_OUTPUT` 6, `GIT_IDENTITY` 4, `STOP_REASON_TEXT` 4, `SUMMARY_DUP` 4 (1), `NOTE_TEXT` 1 |
<!-- guards-linux:end -->

### 3차: Linux 서버, 3주차 고정 파일 변경 뒤 (eval/mutation/guards-day18.json)

공용 GPU 서버에서 전체 실행 한 번 (`nice -n 19`, 동시 8개). 3주차에 바뀐 코드에서 변형이 3005개 → 3629개로 늘었다.
생존 변형의 판정은 2차 판정을 물려받고(같은 함수에서 같은 줄을 같은 줄로 바꾼 변형, `mutation_guards.inherit`), 물려받지 못한 것만 새로 판정했다.

<!-- day18-inherit:begin -->생존 711개: 2차 판정 물려받음 472, 규칙으로 판정 17, 새로 판정 222 (남긴 공백 171, 동등 42, 일부러 검사 안 함 9)<!-- day18-inherit:end -->

- **전체 점수는 77.1%로 2차(77.1%)와 소수 첫째 자리까지 같지만, 3주차에 새로 쓴 코드의 테스트가 약했다.** 새로 판정한 변형의 대부분이 공백이다.
  가장 큰 묶음은 새 단계 기록(`STEP_RECORD_NEW`: 재현 테스트 다시 쓰기 단계와 반복 감지 적용 단계의 기록)과
  재현 테스트 다시 쓰기(`repro_revision`, Day 16, 기본 꺼짐)의 오류 경로(`REVISE_ERROR_PATH`)다.
  다시 쓰기는 기본으로 꺼져 있어 Agent 재측정(v3)에서는 실행되지 않았다. 오류 경로 테스트는 Day 23에 추가했다 (아래 절).
- find 허용(Day 16, 기본 켜짐)의 세부(들여쓰기 옮기기 `REINDENT`, 주석 되돌리기 `COMMENT_RESTORE`, 두 곳 일치 경계 `FIND_AMBIGUOUS` 등)도 공백이 남았다.
  `FIND_AMBIGUOUS`(`count > 1` → `> 2`)는 두 번 나오는 find를 한 곳에 적용할 수 있게 하는 변형이라 안전과 관련된 공백이다 (Day 23에 이 변형을 잡는 테스트를 추가했다).
- 워커(Day 17)는 실패 메모의 상태 조건(`NOTE_ONLY_IN`)과 재시도 대상 필터(`RETRY_PENDING_FILTER`)가 공백이다. 실제 Redis 경합 조건은 단위 테스트에서 재현하지 않았다.
- 새 판정은 독립 에이전트가 소스와 diff를 읽고 정했다. 판정 에이전트가 확신이 낮다고 표시한 것 중 `TOUCH_MIN_IDLE`(1ms 창)은 동등으로 단정하지 못해 공백으로 옮겼다.
  전제에 기대는 동등 판정은 전제를 이유 코드 설명에 적었다 (예: `TB_SECTION`은 "알림 예외로 실패한 pytest 구간에는 항상 `E` 줄이 있다"는 전제).
  커밋 전 독립 검토가 새로 판정한 동등·일부러 검사 안 함 판정 약 40개를 소스와 대조했고, 실제 동작 차이로 바뀐 것은 없었다.

<!-- guards-day18:begin -->
| 파일 | 변형 수 | 잡힘 | 생존 (그중 문구만 바뀜) | 테스트 없음 | 기타 | 점수 |
|---|---|---|---|---|---|---|
| `agent/graph.py` | 1519 | 1216 | 303 (100) | 0 | 0 | 80.1% |
| `eval/incidents.py` | 740 | 498 | 121 (44) | 121 | 0 | 67.3% |
| `mcp_server/workspace.py` | 683 | 548 | 135 (45) | 0 | 0 | 80.2% |
| `orchestrator/states.py` | 2 | 1 | 1 (0) | 0 | 0 | 50.0% |
| `orchestrator/store.py` | 460 | 374 | 86 (36) | 0 | 0 | 81.3% |
| `orchestrator/worker.py` | 225 | 160 | 65 (12) | 0 | 0 | 71.1% |
| **합계** | 3629 | 2797 | 711 (237) | 121 | 0 | 77.1% |

살아남은 변형의 기계적 분류 (규칙: `mutation_guards.category`)

| 분류 | 개수 |
|---|---|
| 메시지 문구 | 17 |
| 여러 줄 문자열의 이어진 줄 | 40 |
| 인코딩·JSON 표기 | 65 |
| 로그·예외 인자 | 47 |
| 기본값 인자 | 75 |
| 실행 기록 | 55 |
| 사람이 분류 | 412 |

전체 실행 뒤 테스트를 추가하고 생존 변형 57개를 골라 다시 돌림: 잡힘 57, 여전히 생존 0 (목록: guards-day18.json `followup`). 위 표는 추가 전 값이다.

생존 변형마다의 판정 (eval/mutation/verdicts-day18.yaml, 711개)

| 판정 | 개수 | 그중 테스트 추가 후 잡힘 | 이유 코드 (개수, 괄호는 추가 후 잡힘) |
|---|---|---|---|
| 동등 | 269 | 0 | `STATE_KEY_DEFAULT` 50, `ENC_UPPER` 21, `LIB_DEFAULT` 18, `COUNT_DEFAULT` 15, `SEVERITY_VALIDATED` 15, `ENSURE_STORAGE` 14, `FINGERPRINT_STABLE` 14, `ENSURE_NONE` 12, `ENV_LAYOUT` 12, `RECURSION_SLACK` 10, `DEAD_INIT` 8, `EDIT_DEFAULT` 8, `UNUSED_VALUE` 8, `GUARD_NONE_INPUT` 6, `TEST_SEAM` 6, `LINENO_ALWAYS` 5, `READ_FILTER` 5, `TB_SECTION` 5, `CHECK_FALSE` 4, `COPY_IGNORE` 4, `SPLIT_EQ` 4, `TMP_NAME` 4, `GIT_DASHDASH` 3, `JSON_INDENT` 3, `KEY_ENCODING` 3, `REVISE_FAILURE_LOG` 3, `TAIL_ON_PASSED` 3, `XCLAIM_JUSTID` 3, `REPRO_VALID_ALREADY_FALSE` 2, `ACTORS_FIRST` 1 |
| 남긴 공백 | 319 | 57 | `STEP_RECORD_NEW` 59, `ENC_LOCALE` 30, `OUTPUT_KEY` 24, `REVISE_ERROR_PATH` 23 (23), `HINT` 17, `HISTORY_RECORD` 14, `REINDENT` 14 (14), `CHECK_TRUE` 12, `PROMPT_CONTENT` 12, `NORMALIZED_RECORD` 10, `FEEDBACK_TAIL` 9, `CONFIG_CHECK_BOUNDARY` 7, `SEARCH_IN_PROMPT` 7, `COMMENT_RESTORE` 6, `OUTPUT_LIMIT` 5, `REMOVE_COMMENTS` 5, `REPRO_CLASS_TEST` 5, `ENSURE_PROMPT` 4, `RETRY_PENDING_FILTER` 4, `REVISE_STATE` 4 (4), `EDIT_REPLACE_DEFAULT` 3 (3), `FIND_KEY_GUARD` 3 (3), `LOOKUP_COUNT` 3, `PROPOSAL_ROOT_CAUSE` 3, `REPRO_ERROR_LINE` 3, `XADD_EXACT` 3, `ALIAS_SPLIT` 2, `ENSURE_RESULT` 2, `FIND_LEADING_BLANK` 2 (2), `GRADE_DETAIL` 2, `NOTE_ONLY_IN` 2 (2), `REPRO_EMPTY_FEEDBACK` 2, `STALE_TEST_RESULT` 2 (2), `TB_CHAINED` 2, `TRAILING_NEWLINE` 2 (2), `WORKER_TIMING_DEFAULT` 2, `CLEANUP` 1, `FIND_AMBIGUOUS` 1 (1), `LOG_TAIL` 1, `PYTEST_ARGS` 1, `RECURSION_SHORT` 1, `RESULT_OVERWRITE` 1 (1), `SCHEMA_ARG` 1, `TIMEZONE` 1, `TOUCH_MIN_IDLE` 1, `VERIFY_ALL` 1 |
| 일부러 검사 안 함 (문구) | 123 | 0 | `MSG` 64, `PROMPT_TEXT` 22, `ERROR_DETAIL_TEXT` 16, `STOP_REASON_TEXT` 7, `CLI_OUTPUT` 6, `GIT_IDENTITY` 4, `SUMMARY_DUP` 3, `NOTE_TEXT` 1 |
<!-- guards-day18:end -->

### Day 23: 3차의 남긴 공백 중 이유 코드 11개에 테스트 추가 (서버에서 해당 변형만 다시 돌림)

3차 판정의 '남긴 공백' 중 다음 세 가지에 해당하는 이유 코드 11개를 골랐다. 안전과 관련된 공백 전부가 아니다 (아래 '고르지 않은 것').
- 수정안이 엉뚱한 곳·엉뚱한 내용으로 적용되는 것: `FIND_AMBIGUOUS`, `FIND_KEY_GUARD`, `FIND_LEADING_BLANK`, `REINDENT`, `TRAILING_NEWLINE`, `EDIT_REPLACE_DEFAULT`
- 승인자에게 틀린 정보가 보이는 것: `STALE_TEST_RESULT`, `RESULT_OVERWRITE`
- 감사 이력이 오염되거나 실패가 실패로 끝나지 않는 것: `NOTE_ONLY_IN`, `REVISE_ERROR_PATH`, `REVISE_STATE`

<!-- day23-codes:begin -->`EDIT_REPLACE_DEFAULT`, `FIND_AMBIGUOUS`, `FIND_KEY_GUARD`, `FIND_LEADING_BLANK`, `NOTE_ONLY_IN`, `REINDENT`, `RESULT_OVERWRITE`, `REVISE_ERROR_PATH`, `REVISE_STATE`, `STALE_TEST_RESULT`, `TRAILING_NEWLINE`<!-- day23-codes:end -->

테스트는 주제가 같은 기존 파일(`test_find_tolerance.py`, `test_orchestrator.py`, `test_agent_graph.py`, `test_repro_revision.py`)에 넣었다.
뮤테이션 테스트 묶음(`pyproject [tool.mutmut] tests_dir`)에 들어 있는 파일이라야 `followup`이 기록을 받기 때문이다.
테스트를 쓴 뒤 서버의 3차 변형 폴더에서 이 코드에 해당하는 생존 변형만 다시 돌렸다 (목록: `eval/mutation/rerun-day23.txt`).

<!-- day23:begin -->다시 돌린 생존 변형 57개 (이유 코드 11개): 1회차 잡힘 51, 1회차에 살아남은 6개에 테스트를 더한 2회차 뒤 잡힘 57, 여전히 생존 0<!-- day23:end -->

- 1회차의 변형별 결과는 `eval/mutation/rerun-day23-round1-result.txt`다 (서버 mutmut 출력에서 결과 줄만 뽑음. 원본 로그는 서버 홈 경로가 있어 커밋하지 않았다).
  `followup`에는 2회차 뒤 상태와 2회차 테스트의 해시만 남는다. 1회차에 잡힌 51개는 1회차 테스트로 잡은 것이고, 2회차에는 테스트를 더하기만 했다.
- 1회차에 살아남은 6개(`eval/mutation/rerun-day23-round2.txt`)는 들여쓰기 옮기기의 공백뿐인 줄 처리·탭과 스페이스가 섞인 경우의 거부(`REINDENT` 4개)와,
  다시 쓴 재현 테스트를 상태에 쓰는 키 이름(`REVISE_STATE` 2개)이었다. 처음 쓴 테스트는 같은 코드 안에서도 대표 경우만 다뤘다.
  다시 쓴 재현 테스트가 다음 수정안 프롬프트에 들어가는지 확인하는 테스트와 들여쓰기 경계 테스트를 더한 뒤 6개만 다시 돌렸다.
- 서버 실행 전에 Mac에서 판정표 설명대로 소스를 고친 변형을 손으로 넣어, 기존 테스트에서는 살아남고 새 테스트에서는 잡히는지 확인했다 (확인용 스크립트·출력은 커밋하지 않았다. 위 숫자의 근거는 서버 mutmut 결과뿐이다).
- 위 판정 표의 '그중 테스트 추가 후 잡힘'이 이 재실행 결과다. 표의 생존·점수는 여전히 테스트 추가 전 값이다.
- 고르지 않은 것: 안전과 관련된 공백 중 `COMMENT_RESTORE`(주석 되돌리기가 주석 없는 줄에 파일 주석을 붙임), `RETRY_PENDING_FILTER`(죽은 다른 워커의 메시지를 회수 대기 전에 가져옴),
  `CONFIG_CHECK_BOUNDARY`(워커 설정 검사의 경계), `TOUCH_MIN_IDLE`(1ms 창)은 이번에 다루지 않았다.
  남은 공백 262개(`STEP_RECORD_NEW`, `ENC_LOCALE`, `OUTPUT_KEY` 포함)가 그대로 남아 있다.
- 새 장애 큐 테스트 2개는 fakeredis와 실제 Redis(`SFA_TEST_REDIS_URL`) 두 경우로 돌게 되어 있고, 이번에는 fakeredis로만 실행했다.
- 재실행 중 실수: 목록 파일 복사가 실패한 것을 확인하지 않고 `mutmut run $(cat 목록)`을 실행해, 빈 인자로 변형 전체 실행이 시작됐다.
  변형 생성 단계에서 멈추고, `mutmut results`의 잡힘·생존 수가 1회차 직후 값(잡힘 2848 = 2797 + 51, 생존 660)과 같은 것을 확인했다 (화면 출력만 보고 기록 파일은 남기지 않았다). 빈 목록을 거부하는 `make mutation-rerun LIST=...`를 만들었다.

### 읽는 법

- **1차(Mac)** 는 전체 실행 한 번의 결과다. 측정한 코드는 커밋 437935c 위의 커밋 전 상태였다 (`git_dirty: true`).
  아래 '찾은 공백'의 테스트는 1차 **뒤에** 썼으므로 1차 표에는 들어 있지 않다.
- **2차(Linux)** 는 그 테스트를 모두 넣은 커밋 1f13dc8로 공용 GPU 서버에서 다시 돈 전체 실행이다 (3005개, 11:39–20:00 약 8시간 20분,
  `nice -n 19`, 동시 4개). 결과는 커밋 6457d7f에서 모았다(결과 파일의 `commit`). 두 커밋 사이에 바뀐 파일은
  `mutation_guards.py`와 `tests/test_doc_numbers.py`뿐이고, 변형한 소스 6개의 SHA-256은 두 결과 파일에서 같다.
- 결과 파일에는 변형한 소스 6개의 SHA-256을 남겼고, 소스가 바뀌면 `tests/test_doc_numbers.py`가 실패한다.
  한계: 해시는 결과를 모은 시점에 계산하고, 변형하지 않은 의존 파일(`agent/tools.py`, `sandbox.py`, `llm.py`)과 테스트는 넣지 않는다.
- "테스트 없음"은 전부 `eval/incidents.py`의 명령줄 진입점 `main`이다 (사람이 손으로 부르는 CLI).
- **'문구만 바뀜'은 메시지라는 뜻이 아니다.** 문자열 리터럴 안의 글자만 바뀐 변형이다 (dict 키, LangGraph 상태 키, 경로도 섞여 있다).
  처음 판정 함수는 f-string 전체를 문자열로 지워서 `{}` 안의 식이 바뀐 변형까지 문구로 셌다 (독립 검토 지적, 63개 재분류).
- 기계적 분류는 바뀐 코드의 **종류**일 뿐 판정이 아니다. 같은 분류 안에서도 판정이 갈린다
  (예: '기본값 인자' 중 항상 있는 상태 키는 동등, 샌드박스 결과 키는 시간 초과 때 없어서 공백).
- **2차의 생존 566개는 변형마다 판정을 기록했다** (`eval/mutation/verdicts.yaml`). 판정은 동등·남긴 공백·일부러 검사 안 함 셋이고,
  변형마다 이유 코드가 붙는다. 테스트가 확인하는 것: 판정 목록이 생존 변형과 정확히 같은 집합인지, 이유 코드가 모두 정의됐는지,
  규칙으로 정한 이유(`enc_upper`, `enc_locale`, `ensure_none`, `log_or_message`)가 저장된 diff에서 양방향으로 다시 나오는지.
  규칙이 없는 이유는 diff와 소스를 읽고 정했으므로 테스트로는 맞는지 알 수 없다. 그래서 독립 검토로 표본을 확인했다 (아래).

### 1차와 2차의 차이

- 생존이 761개에서 566개로 줄었다. 1차에서 살아남고 2차에서 잡힌 것이 199개, 1차에서 잡히고 2차에서 살아남은 것이 4개다.
- 잡힌 199개 중 55개는 1차 뒤에 하나씩 다시 돌려 이미 확인한 것(guards.json `followup`)이고, 49개는 문자열을 대문자로 바꾼 변형
  (`fin_service` → `FIN_SERVICE` 등)이다. 나머지가 새 테스트 때문인지 Linux라서인지는 **구분하지 않았다**
  (Mac에서 새 테스트로 전체를 다시 돌려야 알 수 있다). Mac에서 가려졌던 경로 대문자 변형은 2차에서 경로로 쓰인 것이 모두 잡혔고,
  남은 `FIN_SERVICE` 두 개는 프롬프트 문구 안의 글자다.
- 거꾸로 바뀐 4개는 하나씩 확인했다.
  - `grade__mutmut_37`(채점 샌드박스 인자 제거 → 기본값 `bwrap`): Mac에는 bwrap이 없어 오류로 잡혔고 Linux에서는 통과한다.
    Mac에서 다시 돌려도 잡힌다. **운영체제 때문에 판정이 갈린 경우**이고, 어떤 샌드박스로 채점했는지 보는 테스트가 없다.
  - `read_code__mutmut_16`(`"utf-8"` → `"UTF-8"`, 같은 코덱)과 `build_graph__mutmut_602`(단계 기록의 노드 이름): 지금 테스트로
    Mac에서 다시 돌리면 둘 다 살아남는다. 즉 **1차에서 '잡힘'은 거짓이었다**. 원인은 찾지 못했다 (1차는 부하가 큰 PC에서 동시 실행).
    1차의 '잡힘' 2122개에는 이런 거짓 판정이 더 섞여 있을 수 있다.
  - `build_graph__mutmut_723`(실패 로그의 출력 꼬리 키): 1차에서 'suspicious'(시간 초과에 가까움), Mac에서 다시 돌리면 30분 넘게 끝나지 않았다.
    Linux에서는 정상적으로 생존. 출력 꼬리를 피드백에 넣는지 보는 테스트가 없다는 같은 줄의 다른 변형들과 판정이 같다.
- 인코딩 지정을 없앤 변형 30개는 2차에서도 살아남았다. 서버도 UTF-8 로케일이기 때문이다 (비대화형 ssh에서
  `locale.getpreferredencoding()` = UTF-8, `LANG=en_US.UTF-8`).

### 판정 표본 독립 검토

규칙이 없는(사람이 정한) 판정에서 40개를 무작위로 뽑았다(동등 26, 공백 10, 문구 4, 시드 20261128). 독립 검토 에이전트에게는
제 판정·이유 없이 diff와 소스만 주고 직접 분류하게 했다. 31개가 일치했고, 불일치 9개는 하나씩 확인했다.

- **검토가 맞아 판정을 바꾼 것 (5개, 같은 이유 코드 전체에 반영)**:
  - `- 5`(노드 수 상한): `max_attempts = 0`에서 한도 부족 → 공백.
  - 스트림 정확 트리밍: XLEN이 달라짐 → 공백.
  - 처리 결과 JSON의 `ensure_ascii`: LLM 출력의 짝 없는 서로게이트에서 동작이 갈림 → 공백.
  - 배포 커밋 작성자 값: 동등이 아니라 글자 변경 → 문구.
  - 요약 줄 중복: 정보는 같지만 프롬프트 글자가 달라짐 → 문구.
- **검토 지적을 확인했지만 판정을 유지한 것**:
  - 상태 파일의 `ensure_ascii`(경로에 디코딩 불가 바이트가 있을 때만 다름).
  - 접수 payload: 짝 없는 서로게이트가 든 JSON은 접수 API(pydantic)가 거부함을 재현.
- **분류 기준 차이 (판정 유지)**:
  - 수정안 기본값: 거부되는 것은 같고 메시지만 다르다 → 동등 대 문구.
  - 힌트 세부: LLM에 가는 데이터로 봄 → 공백 대 문구.
  - 기록 자르기 길이 ±1 → 공백 대 문구.

바꾼 뒤 판정은 위 표와 같다. 40개 표본이라 나머지 판정에도 오류가 남아 있을 수 있다. 특히 검토가 찾은 종류(경계값 0, 드문 입력)는
표본 밖에서도 다시 볼 만하다.

### 찾은 공백 (테스트를 추가해 막음)

"이렇게 망가져도 기존 테스트가 통과했다"는 뜻이다. 실제로 그렇게 동작하는 버그가 있었다는 뜻은 아니다.

| 자리 | 살아남은 변형 | 그대로 두면 생기는 일 | 막은 테스트 |
|---|---|---|---|
| 읽기 툴 `resolve` | 숨김 경로 검사 무력화 | 작업 공간의 숨김 파일(`.git/`, `.venv/`, `fin_service/.secret.py`)을 Agent가 읽음. 기존 테스트는 확장자·'파일 없음' 검사에서 먼저 막혀 숨김 검사를 한 번도 실행하지 않았다 | `test_hidden_files_are_refused_even_when_they_exist` |
| 작업 공간 준비 `prepare` | 복사 제외 목록 제거 | 서비스 폴더에 mutmut의 `mutants/`(숨긴 테스트를 포함한 사본)가 있으면 Agent 작업 공간으로 복사됨 | `test_prepare_does_not_copy_mutation_copies_or_caches` |
| 채점기 `grade` | 작업 공간 복사 시 제외 목록 제거 | 작업 공간의 `__pycache__`가 채점 사본으로 넘어감 (diff에 보이는 소스와 다른 바이트코드가 채점될 여지) | `test_grade_does_not_copy_workspace_caches` |
| 채점기 `grade` | 매개변수 붙은 숨긴 테스트(`test_x[a]`)를 `hidden_failed`에서 빠뜨림 | 숨긴 테스트 실패가 일부만 보고됨 (시나리오 03: 18개 중 2개) | `test_prepare_hides_answers_and_grade_detects_fix` (목록 전체 대조) |
| 채점기 상태 파일 | 권한 0o600 제거, 상위 폴더 생성 제거 | 주입한 시나리오(정답 위치)를 공용 서버의 다른 사용자가 읽음 | `test_inject_state_file_is_owner_only` |
| 채점 기준 `expected_test_count` | 캐시 키를 None으로 | 서비스 사본이 여럿이면 첫 사본의 테스트 수를 모두에 씀 | `test_expected_test_count_is_cached_per_root` |
| 시나리오 검증 `verify` | `ids or 전체` → `ids and 전체` | 요청과 무관하게 전체 시나리오를 돎 | `test_verify_only_requested_scenarios` |
| 테스트 실행 `_run_tests_detail` | "종료 코드 1인데 실패 목록 없음" 방어 조건 | pytest 출력 형식이 바뀌면 실패를 통과로 오판 | `test_failure_exit_without_failure_list_is_an_error` |
| 되돌리기 `revert_code` | 재현 테스트 제외 패턴을 대문자로 | Linux에서 되돌릴 때 재현 테스트까지 지움. Mac의 git은 대소문자를 무시해서(`core.ignorecase`) 가려졌다 | `test_revert_restores_everything_except_repro_tests` (대소문자 구분 설정) |
| 가짜 LLM | 메시지의 `role`/`content` 키, 분석 프롬프트 전체를 None으로 | 실제 LLM API 호출이 깨지거나 증상 없이 분석. 가짜 LLM이 메시지를 보지 않아 테스트도 보지 않았다 | `ScriptedLLM`의 메시지 형식 검사, `test_result_fields_shown_to_approver` |
| Agent 프롬프트 | 원인 분석 결과·직전 수정안·실패 목록을 프롬프트에서 뺌, 재현 못 한 테스트를 "지금 실패함"으로 넣음 | LLM이 근거 없이, 또는 틀린 재현 테스트를 기준으로 수정안을 만듦 | `test_retry_prompts_keep_symptom_and_code`, `test_wrong_fix_then_retry_with_failure_log`, `test_repro_that_passes_on_buggy_code_is_rejected` |
| Agent 재현 피드백 | 쓰기 오류 내용·'실행되지 못함' 피드백을 None으로 | 다음 재현 시도가 같은 실수를 반복 | `test_repro_write_error_is_rejected_and_fed_back`, `test_repro_without_any_test_function_is_fed_back` |
| Agent 상태 | 재현 테스트 수 초깃값 0→1, 적용 실패 때 직전 수정안 미기록, 원인 위치 `file` 키 오독 | 기대 통과 수가 틀어짐, 같은 실패 수정안 반복, 원인 파일을 안 읽음 | `test_fix_without_valid_repro_expects_only_base_tests`, `test_same_failed_patch_twice_stops_early`, `test_read_node_reads_root_cause_file_when_no_files_listed` |
| Agent 결과 | 원인·설명·수정 내용·테스트 결과를 None으로, 도구 오류 결과의 `repro_valid`를 True로 | 승인자가 보는 내용이 비거나 틀림 | `test_result_fields_shown_to_approver`, `test_root_cause_falls_back_to_analysis_when_no_proposal`, `test_tool_error_returns_failed_and_reverts` |
| Agent 노드 수 상한 | `recursion_limit` 설정 제거 | LangGraph 기본값(10007)이 쓰여 라우팅 버그로 생긴 루프가 사실상 멈추지 않음 (독립 검토가 찾음. 처음에는 동등으로 잘못 분류했다) | `test_graph_runs_with_a_small_node_limit` |
| Agent 실행 기록 | 토큰 수, 재현 `valid`, 적용 `ok`, 검색 결과 기록을 바꿈 | Day 11 비용 측정과 감사 기록이 틀림 | `test_run_record_totals_and_step_flags`, `test_unparseable_answers_end_in_failed_not_exception` |
| 워커 `_messages` | `xreadgroup`의 `block` 제거, 기본 대기 시간 변경 | 빈 큐에서 대기 없이 돌아와 상시 루프가 공용 서버 Redis를 계속 두드림 | `test_worker_waits_on_empty_queue_instead_of_spinning` |
| 툴 상한·인코딩 | `apply_patch` 10곳, `write_test` 20,000바이트의 `>`를 `>=`로, `errors="replace"` 변경 | 문서의 상한과 실제 상한이 1 다름, UTF-8이 아닌 파일에서 읽기 툴이 죽음 | `test_limits_are_inclusive`, `test_non_utf8_file_is_read_with_replacement` |

같은 날 앞선 부분 실행에서 찾아 막은 공백(시도 횟수 상한 `>`/`>=`, 중복 제거 TTL, 스트림 길이 상한, 한 번에 하나씩 읽기·회수,
경합 경로의 ack, 이력의 주체·메모, 읽기 툴의 범위·상한, 수정안 힌트의 줄 번호, 채점기의 통과 수 대조 등)은 위 표의 전체 실행
**전에** 테스트를 넣었으므로 표의 '잡힘'에 이미 들어 있다.

### 남긴 공백 (2차에서 살아남았고 동작이 다른 것)

변형별 목록과 이유는 `eval/mutation/verdicts.yaml`에 있다 (판정 `gap`, 표의 '남긴 공백'). 이번 판정에서 새로 찾은 것 중 중요한 것:

- **`RESULT_OVERWRITE` (store)**: 결과 없이 상태를 바꾸면 원래는 기존 결과를 두는데, `result is not None` 조건을 무력화하면 `null`로 덮어쓴다.
  결과가 있는 장애를 결과 없이 다시 전이한 뒤 결과를 확인하는 테스트가 없다.
- **`STALE_TEST_RESULT`**: 수정안 적용이 실패했을 때 `test_result`를 비우지 않으면 앞 시도의 테스트 결과가 승인자에게 보인다.
- **`PROPOSAL_ROOT_CAUSE`**: 결과의 원인을 수정안이 아니라 원인 분석에서 가져와도 통과한다 (두 값이 같은 테스트만 있다).
- **`SEARCH_IN_PROMPT`**: 검색 결과를 프롬프트에 넣는 부분이 통째로 '(없음)'이 되어도 통과한다.
- **`TIMEZONE`**: 이력 시각을 `datetime.now(UTC)` 대신 시간대 없는 현지 시각으로 바꿔도 통과한다 (Day 4 시간대 문제와 같은 종류).
- **`RECURSION_SHORT`**: 노드 수 상한 공식에서 `3 * max_attempts`가 `3 / max_attempts`가 되면 `max_attempts ≥ 5`에서, `+ 5`가 `- 5`가 되면
  `max_attempts = 0`(CLI가 허용)에서 한도가 최장 경로보다 작아진다. 테스트는 기본값 3만 쓴다. 처음에는 `- 5`를 '여유 상수'로 동등 판정했는데
  독립 검토가 0인 경우를 찾았다. (나머지 상수 변형 7개는 `max_attempts ≥ 0` 전체에서 한도가 충분해 동등)
- **`BACKEND_DEFAULT`**: 위 '1차와 2차의 차이' 참고.

1차 때부터 알던 공백도 그대로 남았다:
- 인코딩 지정 제거(`ENC_LOCALE` 30개)
- 직전 수정안의 `ensure_ascii`(`ENSURE_PROMPT`)
- API·툴·이력 키 이름(`OUTPUT_KEY`, `HISTORY_RECORD`). 소비하는 쪽이 생기는 Day 12에 정한다.
- `check=True`(`CHECK_TRUE`)
- 수정안 힌트 세부(`HINT`)
- 숨긴 테스트 주석 범위(`REMOVE_COMMENTS`)

### Day 11 측정 전에 막은 공백 (2차 뒤 테스트 추가 → 서버에서 해당 변형만 다시 돌림)

Day 11 비용·지연 측정이 쓰는 단계 기록(`RUN_RECORD`)과 샌드박스 시간 초과 경로(`TIMEOUT_PATH`)를 테스트로 막았다.
- `test_step_records_are_exact`, `test_repro_record_keeps_reason_and_code_within_limits`: 시계를 고정해 단계 기록 전체를 대조한다.
- `test_repro_timeout_is_fed_back_and_retried`, `test_test_timeout_is_fed_back_as_failure_log`,
  `test_grade_handles_sandbox_timeout_and_defaults_to_no_sandbox`: 시간 초과 경로를 지난다.

이 이유 코드들과 같은 경로의 기본값 코드(`COUNT_DEFAULT`, `STATE_KEY_DEFAULT`, `FEEDBACK_TAIL`, `SUMMARY_DUP`)에 해당하는
152개를 서버에서 다시 돌렸다(guards-linux.json `followup`). 결과는 69개가 잡혔고, `RUN_RECORD` 47개와 `TIMEOUT_PATH` 20개는 모두 잡혔다.
이 결과로 판정 두 가지를 고쳤다.
- 채점기 쪽 `_count` 기본값 2개는 '동등'으로 판정했는데 새 테스트에 잡혔다 (채점기의 `_count`는 agent 쪽과 달리 None을 받지 못한다.
  독립 검토도 지적했던 것). → 시간 초과 경로 공백으로 고침.
- '테스트가 빠졌음' 분기의 출력 꼬리 3개는 시간 초과 경로로 넣었는데 살아남았다. 그 분기는 통과(passed) 결과에서만 지나고,
  통과 결과에는 출력 꼬리가 항상 있다 → 동등으로 고침.
위 판정 표의 '그중 테스트 추가 후 잡힘'이 이 재실행 결과이고, '동등' 판정이 잡히면 문서 대조 테스트가 실패한다.
표의 생존·점수는 여전히 테스트 추가 전 값이다.

### 동등하다고 판단한 것

목록은 verdicts.yaml(판정 `equivalent`)에 있다. 주요 종류:
- 항상 들어가는 상태 키의 기본값(`STATE_KEY_DEFAULT`)
- `_count`가 0으로 세는 기본값(`COUNT_DEFAULT`)
- `"utf-8"`/`"UTF-8"`(`ENC_UPPER`)
- 저장 후 다시 읽는 JSON의 `ensure_ascii`(`ENSURE_STORAGE`)
- 라이브러리 기본값과 같은 인자(`LIB_DEFAULT`)
- API가 검증하는 심각도의 기본값(`SEVERITY_VALIDATED`)
- 같은 입력에 같은 값이 나오는 지문 계산(`FINGERPRINT_STABLE`)
- 지금 폴더 구조에서의 환경 변수(`ENV_LAYOUT`)
- 경합 테스트용 주입 지점 이름(`TEST_SEAM`)

동등 판정에 붙인 조건(예: "폴더 구조가 바뀌면 다시 볼 것", "배포 중 지문 계산이 바뀌면 기존 지문과 안 맞음")은 이유 설명에 적었다.
'일부러 검사 안 함'은 예외·로그 메시지, 프롬프트 문구, CLI 출력이다. `incidents.main` 121개는 테스트 없음으로 따로 센다.

### 교훈

1. **"테스트가 있다"와 "테스트가 그 조건을 확인한다"는 다르다.** 숨김 경로 테스트는 있었지만 다른 검사에서 먼저 막혀
   숨김 검사 자체는 한 번도 실행되지 않았다. 채점기 테스트는 숨긴 테스트 실패가 "있는지"만 봤다.
2. **가짜 부품이 확인하지 않는 것은 테스트도 확인하지 않는다.** 가짜 LLM은 메시지 형식도 프롬프트도 보지 않아서,
   프롬프트를 통째로 None으로 보내도 모든 테스트가 통과했다. 가짜에 실제 API의 형식 검사를 넣었다.
3. **개발 PC가 버그를 가린다 (다시).** 대소문자를 무시하는 Mac 파일 시스템과 git 설정이 경로 버그를 가렸다. Day 4의 시간대 문제와 같은 종류다.
4. **분류 도구도 검증 대상이다.** 처음에는 '문자열만 바뀜'을 모두 문구로 봤고(키·경로·API 형식이 섞여 있었음), 판정 함수가
   f-string의 식 변경까지 문구로 셌으며, `recursion_limit` 제거를 동등으로 판단했다. 세 가지 모두 독립 검토에서 나왔다.
5. **도구가 만든 가짜 생존을 먼저 의심한다.** `expected_test_count`의 생존은 테스트 공백이 아니라 mutmut이 fork하기 전에 채운
   모듈 캐시 때문이었다 (Day 4 fork 문제와 같은 종류). 캐시를 비우는 테스트로 바꾼 뒤에야 함수 본문이 실제로 실행됐다.
6. **'잡힘'도 의심한다.** 같은 코덱(`"UTF-8"`)으로 바꾼 변형이 1차에서 '잡힘'이었다. 다시 돌리면 살아남는다.
   생존만 의심하면 점수가 실제보다 높게 보인다. 또 운영체제에 없는 도구(bwrap) 때문에 잡힌 변형도 있었다. 판정이 갈리는 변형은 하나씩 다시 돌린다.
7. **분류(종류)와 판정(동등 여부)은 다르다.** 같은 '기본값 인자' 분류 안에서도 항상 있는 상태 키는 동등이고,
   시간 초과 때 없는 샌드박스 결과 키는 공백이었다. 판정은 변형마다 기록하고, 기계로 다시 확인할 수 있는 것만 규칙으로 정했다.
