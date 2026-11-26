"""Day 3: 장애 알림 분류(triage)를 경량 모델에 맡겨도 되는지 비교.

장애 시나리오의 증상 문구(Agent가 실제로 받을 알림)를 주고 심각도·결함 유형·담당 모듈을 JSON으로 분류하게 한다.
정답은 eval/incidents/scenarios.yaml 의 severity, triage 필드. 표본 11개, 라벨은 프로젝트 작성자가 붙인 것 → 경향 확인용.

채점
- 엄격: category·component 목록의 첫 값(주 정답)만 정답
- 관대: 목록의 어느 값이든 정답 (처음 비교는 관대 채점만 해서, 정답을 여러 개 허용한 덕에 생긴 차이를
  모델 성능 차이로 해석했다. 독립 검토에서 지적)
- 심각도 기준은 지식베이스 RB-00 원문을 프롬프트에 그대로 넣는다 (정답 라벨과 같은 기준)

    OLLAMA_HOST=http://127.0.0.1:11500 uv run python scripts/compare_triage.py qwen3:4b qwen3.5:9b
    (측정 전 관문: eval/preflight.py. 탐색 실행은 --exploratory)
결과: data/eval/triage_compare/<모델>.json
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

from secure_fin_agent.config import PROJECT_ROOT, load_settings
from secure_fin_agent.eval.incidents import load_scenarios

SEVERITIES = ["critical", "high", "medium", "low"]
CATEGORIES = ["calculation", "boundary_condition", "logic_condition", "date_time", "missing_data",
              "input_validation", "sensitive_data_exposure"]
COMPONENTS = ["tax", "transfer", "fx", "api_validation", "logging"]

SYSTEM = f"""당신은 금융 서비스(fin-service)의 장애 분류 담당자입니다. 알림 문구를 읽고 JSON으로만 답하세요.

fin-service 구성 모듈
- tax: 부가가치세·원천징수·법인세 신고기한 계산
- transfer: 국내 이체(1회·1일 한도, 수수료), 해외송금 금액 계산
- fx: 여러 기관 환율 데이터 읽기와 중간값 산정
- api_validation: API 입력값 검증
- logging: 로그 기록과 개인정보 마스킹

심각도 기준 (사내 장애 등급 기준표 원문)
{{severity_matrix}}

category 는 {CATEGORIES} 중 하나, component 는 {COMPONENTS} 중 하나, severity 는 {SEVERITIES} 중 하나."""

SCHEMA = {
    "type": "object",
    "properties": {
        "severity": {"type": "string", "enum": SEVERITIES},
        "category": {"type": "string", "enum": CATEGORIES},
        "component": {"type": "string", "enum": COMPONENTS},
    },
    "required": ["severity", "category", "component"],
}


def severity_matrix() -> str:
    text = (PROJECT_ROOT / "knowledge" / "runbooks" / "severity-matrix.md").read_text(encoding="utf-8")
    return text.split("---\n", 2)[2].split("\n", 2)[2].strip()  # 앞부분 메타데이터와 제목 제외


def classify(client: httpx.Client, model: str, symptom: str) -> tuple[dict, float]:
    system = SYSTEM.replace("{severity_matrix}", severity_matrix())
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": symptom}],
        "stream": False,
        "format": SCHEMA,
        "options": {"temperature": 0},
        "think": False,
    }
    start = time.perf_counter()
    r = client.post("/api/chat", json=payload)
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"]), time.perf_counter() - start


def evaluate(model: str) -> dict:
    scenarios = load_scenarios()
    rows = []
    with httpx.Client(base_url=load_settings()["llm"]["host"], timeout=300) as client:
        classify(client, model, "테스트")  # 모델 적재 시간을 측정에서 제외
        for sid, s in scenarios.items():
            pred, sec = classify(client, model, s["symptom"])
            gold_sev = s["severity"]
            rows.append({
                "id": sid, "pred": pred, "latency_s": round(sec, 2),
                "severity_ok": pred["severity"] == gold_sev,
                "severity_within_1": abs(SEVERITIES.index(pred["severity"]) - SEVERITIES.index(gold_sev)) <= 1,
                "category_ok": pred["category"] in s["triage"]["category"],
                "component_ok": pred["component"] in s["triage"]["component"],
                "category_strict": pred["category"] == s["triage"]["category"][0],
                "component_strict": pred["component"] == s["triage"]["component"][0],
                "gold": {"severity": gold_sev, **s["triage"]},
            })
    n = len(rows)
    keys = ("severity_ok", "severity_within_1", "category_ok", "component_ok", "category_strict", "component_strict")
    summary = {k: sum(r[k] for r in rows) for k in keys}
    summary["n"] = n
    summary["avg_latency_s"] = round(sum(r["latency_s"] for r in rows) / n, 2)
    return {"model": model, "summary": summary, "rows": rows}


def main(models: list[str]) -> None:
    from secure_fin_agent.eval.incidents import SCENARIOS_FILE
    from secure_fin_agent.eval.preflight import PreflightError, check

    exploratory = "--exploratory" in models
    models = [m for m in models if m != "--exploratory"]
    try:
        gate = check([SCENARIOS_FILE, PROJECT_ROOT / "knowledge" / "runbooks" / "severity-matrix.md", Path(__file__)],
                     ["data/eval/triage_compare"], exploratory)
    except PreflightError as e:
        sys.exit(f"측정 거부: {e}")
    out_dir = PROJECT_ROOT / "data" / "eval" / "triage_compare" / ("exploratory" if exploratory else "")
    out_dir.mkdir(parents=True, exist_ok=True)
    results = [evaluate(m) for m in models]
    for res in results:
        res["provenance"] = gate
        (out_dir / f"{res['model'].replace(':', '_')}.json").write_text(
            json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    n = results[0]["summary"]["n"]
    print(f"\n{'모델':<14}{'유형(엄격/관대)':>16}{'모듈(엄격/관대)':>16}{'심각도':>8}{'심각도±1':>10}{'평균 지연':>10}")
    for res in results:
        s = res["summary"]
        print(f"{res['model']:<14}{s['category_strict']:>8}/{s['category_ok']}/{n}{s['component_strict']:>9}/"
              f"{s['component_ok']}/{n}{s['severity_ok']:>5}/{n}{s['severity_within_1']:>7}/{n}{s['avg_latency_s']:>9}s")
    print("\n틀린 항목")
    for res in results:
        for r in res["rows"]:
            wrong = [k for k in ("category", "component", "severity") if not r[f"{k}_ok"]]
            if wrong:
                detail = ", ".join(f"{k}={r['pred'][k]} (정답 {r['gold'][k]})" for k in wrong)
                print(f"  {res['model']:<12} [{r['id']}] {detail}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
