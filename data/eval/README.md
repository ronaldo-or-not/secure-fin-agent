# 평가셋 형식

`qa_v0.jsonl` — 한 줄에 질문 하나 (Day 7에 50개 작성)

```json
{"id": "law-001", "type": "article_lookup", "question": "...", "gold_citations": ["법인세법 제○조 ①"], "answerable": true, "notes": "출처·근거 메모"}
```

| 필드 | 설명 |
|---|---|
| `type` | `article_lookup` (조문 조회) · `financial` (재무 수치) · `unanswerable` (답 없음, 거절이 정답) |
| `gold_citations` | 검색이 찾아와야 하는 정답 조항. 검색 지표(Recall@k, MRR)의 기준 |
| `answerable` | `false`면 Agent가 근거 없음을 밝히고 거절해야 정답 |

정답 조항은 반드시 **원문을 직접 확인**하고 적는다. LLM이 만든 정답을 그대로 쓰지 않는다.
