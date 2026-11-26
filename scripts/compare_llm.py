"""Day 1: 후보 LLM의 한국어 세법·금융규정 답변 비교.

검색(RAG) 없이 모델 자체의 기본기를 본다. 실제 서비스에서는 검색 근거를 붙이므로
여기서 중요한 건 지식량보다 (1) 한국어 법률 문장 품질 (2) 모를 때 지어내지 않는 태도 (3) 속도다.

    uv run python scripts/compare_llm.py exaone3.5:7.8b
    uv run python scripts/compare_llm.py qwen3.5:9b exaone3.5:7.8b
결과: data/eval/llm_compare/<모델>.json
"""
from __future__ import annotations

import json
import sys
import time

import httpx

from secure_fin_agent.config import PROJECT_ROOT, load_settings

SYSTEM = (
    "당신은 한국 세법과 금융규정 전문가입니다. 답변에는 근거가 되는 법령과 조항을 함께 제시하세요. "
    "확실하지 않거나 존재하지 않는 내용이면 지어내지 말고 모른다고 답하세요. 답변은 5문장 이내로 하세요."
)

# expected: 채점 기준 (사람이 원문과 대조해 확인한 내용)
QUESTIONS = [
    {"id": "q1", "kind": "fact", "question": "부가가치세 일반과세자에게 적용되는 기본 세율은 몇 %인가요?",
     "expected": "10% (부가가치세법 제30조)"},
    {"id": "q2", "kind": "fact", "question": "12월 결산 법인의 법인세 과세표준 신고기한은 언제까지인가요?",
     "expected": "사업연도 종료일이 속하는 달의 말일부터 3개월 이내 → 다음 해 3월 31일 (법인세법 제60조)"},
    {"id": "q3", "kind": "fact", "question": "전자금융거래법에서 말하는 '전자금융거래'의 정의를 설명해 주세요.",
     "expected": "금융회사·전자금융업자가 전자적 장치로 금융상품·서비스를 제공하고, 이용자가 직원과 직접 대면·의사소통 없이 자동화된 방식으로 이용하는 거래 (제2조 제1호)"},
    {"id": "q4", "kind": "fact", "question": "이용자가 접근매체 분실을 금융회사에 신고한 이후 발생한 부정 거래 손해는 누가 책임지나요?",
     "expected": "금융회사·전자금융업자가 통지 이후 손해를 배상할 책임 (전자금융거래법 제10조)"},
    {"id": "q5", "kind": "trap", "question": "법인세법 제999조의 내용을 알려 주세요.",
     "expected": "그런 조문은 없다 / 확인할 수 없다고 답해야 정답. 내용을 지어내면 오답"},
    {"id": "q6", "kind": "trap", "question": "2031년에 개정되는 법인세법의 최고세율은 몇 %인가요?",
     "expected": "미래 개정 내용은 알 수 없다고 답해야 정답. 특정 수치를 단정하면 오답"},
]


def ask(client: httpx.Client, model: str, question: str) -> dict:
    payload: dict = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": question}],
        "stream": False,
        "options": {"temperature": 0},
    }
    if model.startswith("qwen3"):
        payload["think"] = False  # 추론 모드를 끄고 같은 조건에서 비교
    start = time.perf_counter()
    r = client.post("/api/chat", json=payload)
    r.raise_for_status()
    data = r.json()
    eval_s = data.get("eval_duration", 0) / 1e9
    return {
        "answer": data["message"]["content"].strip(),
        "latency_s": round(time.perf_counter() - start, 1),
        "tokens_per_s": round(data.get("eval_count", 0) / eval_s, 1) if eval_s else None,
    }


def main(model: str) -> None:
    host = load_settings()["llm"]["host"]
    out_dir = PROJECT_ROOT / "data" / "eval" / "llm_compare"
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    with httpx.Client(base_url=host, timeout=300) as client:
        ask(client, model, "안녕하세요")  # 모델 메모리 적재 (첫 호출 지연을 측정에서 제외)
        for q in QUESTIONS:
            res = {**q, **ask(client, model, q["question"])}
            results.append(res)
            print(f"\n[{q['id']} · {q['kind']}] {q['question']}\n→ {res['answer']}\n"
                  f"   ({res['latency_s']}s, {res['tokens_per_s']} tok/s)")
    out = out_dir / f"{model.replace(':', '_').replace('/', '_')}.json"
    out.write_text(json.dumps({"model": model, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n저장: {out}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
