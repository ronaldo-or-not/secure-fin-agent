# 측정 전 설계 검토 기록

측정 스크립트(`retrieval_bench`, `compare_triage`, 이후 기준선 측정)는 결과를 남기기 전에 이 폴더에서
**현재 정답 파일·측정 코드의 SHA-256을 대상으로 한 승인된 검토 기록**을 찾는다 (`src/secure_fin_agent/eval/preflight.py`).
정답이나 측정 코드가 한 글자라도 바뀌면 해시가 달라져서 다시 검토해야 한다.

## 흐름

1. 정답·측정 코드를 작성하고 커밋한다 (결과는 아직 없음)
2. **독립 검토 에이전트**에게 설계만 보여 준다 (결론·기대 결과는 알려 주지 않음). 점검표 6개 항목에 답하게 한다
3. 지적을 반영한다. 반영하면 해시가 바뀌므로 다시 커밋하고, 바뀐 해시로 기록을 쓴다
4. 기록(`<이름>.yaml`)을 커밋한 뒤 측정한다
5. 측정 후 해석에 대해 다시 검토를 받는다

## 양식

```yaml
name: retrieval-v3
reviewed_at: 2026-11-27
reviewer: 독립 검토 에이전트 (설계만 제공, 결과 없음)
targets:                      # 대상 파일의 현재 SHA-256 (preflight 오류 메시지에 나오는 값)
  eval/retrieval/law_queries.yaml: <sha256>
  eval/incidents/scenarios.yaml: <sha256>
  src/secure_fin_agent/eval/retrieval_bench.py: <sha256>
checklist:                    # 6개 모두 비어 있지 않아야 함
  equal_budget: 비교 대상의 후보 수·시간·비용이 같은가
  label_unit_alignment: 정답이 평가 단위와 맞는지 기계적으로 확인했는가
  edge_inputs: 빈 입력·안 맞는 입력·동점에서의 동작
  independent_verification: 순환 검증이 아닌가
  library_assumptions: 라이브러리 동작 가정을 문서·실패 사례로 확인했는가
  pre_mortem: 결과가 틀렸다면 가장 그럴듯한 이유 3가지와 확인 방법
findings: 검토에서 나온 지적과 반영 내용
verdict: approved             # approved 일 때만 측정 가능
```

Day 5 측정(v1·v2)은 이 관문을 만들기 전이라 설계 검토 없이 측정했고, 검토는 측정 후에 받았다 (`docs/challenges.md` H).
