"""Day 16: 개발용 버그의 조건 (Agent는 돌리지 않는다)."""
import pytest

from secure_fin_agent.agent.devbugs import DEV, grade_dev, prepare_dev
from secure_fin_agent.e2e.heldout import HELDOUT
from secure_fin_agent.e2e.scenario import DEMO
from secure_fin_agent.eval import incidents
from secure_fin_agent.eval.baseline import PILOT


def test_dev_bugs_do_not_overlap_eval_pilot_demo_or_heldout():
    known = {(sc["root_cause"]["file"], sc["root_cause"]["function"]) for sc in incidents.load_scenarios().values()}
    known |= {("fin_service/logging_utils.py", "ACCOUNT_DIGITS"), (DEMO["root_cause"]["file"], DEMO["root_cause"]["function"])}
    known |= {(h["root_cause"]["file"], h["root_cause"]["function"]) for h in HELDOUT}
    finds = {e["find"] for sc in incidents.load_scenarios().values() for e in sc["edits"]}
    finds |= {e["find"] for s in (PILOT, DEMO, *HELDOUT) for e in s["edits"]}
    for d in DEV:
        assert (d["root_cause"]["file"], d["root_cause"]["function"]) not in known, d["id"]
        assert not any(e["find"] in finds for e in d["edits"]), d["id"]
        assert d["root_cause"]["function"] not in d["symptom"]          # 증상이 원인 이름을 드러내지 않는다


@pytest.mark.parametrize("d", DEV, ids=[d["id"] for d in DEV])
def test_dev_bug_fails_grading_and_reverse_fix_passes(d, tmp_path):
    ws = prepare_dev(d["id"], tmp_path / "ws")
    assert not grade_dev(d["id"], ws, sandbox_backend="none", allow_unsandboxed=True)["passed"]
    for e in d["edits"]:
        p = ws / e["file"]
        p.write_text(p.read_text(encoding="utf-8").replace(e["replace"], e["find"]), encoding="utf-8")
    graded = grade_dev(d["id"], ws, sandbox_backend="none", allow_unsandboxed=True)
    assert graded["passed"], graded
