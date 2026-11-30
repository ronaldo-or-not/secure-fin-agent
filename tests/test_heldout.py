"""Day 15: 붙들 장애 세트의 조건 확인 (Agent는 돌리지 않는다). 정답은 측정 전에 이 커밋으로 고정."""
import json
import subprocess
import sys

import pytest

from secure_fin_agent.agent.pilot import PILOT
from secure_fin_agent.e2e.heldout import HELDOUT
from secure_fin_agent.e2e.scenario import DEMO, clone_deployed, prepare_deployed
from secure_fin_agent.eval import incidents

CALL = """
import json, sys
root, method, path, body = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.path.insert(0, root)
from fastapi.testclient import TestClient
from fin_service.main import create_app
alerts = []
r = TestClient(create_app(alert_sender=alerts.append)).request(method, path, json=body)
print(json.dumps({"status": r.status_code, "alerts": [(a["error_type"], a["severity"]) for a in alerts]}))
"""


def call(root, trig):
    out = subprocess.run([sys.executable, "-c", CALL, str(root), trig["method"], trig["path"], json.dumps(trig["json"])],
                         capture_output=True, text=True, check=True, cwd=root.parent).stdout.strip().splitlines()[-1]
    return json.loads(out)


def test_heldout_causes_do_not_overlap_known_scenarios():
    known = {(sc["root_cause"]["file"], sc["root_cause"]["function"]) for sc in incidents.load_scenarios().values()}
    known |= {("fin_service/logging_utils.py", "ACCOUNT_DIGITS"), (DEMO["root_cause"]["file"], DEMO["root_cause"]["function"])}
    finds = {e["find"] for sc in incidents.load_scenarios().values() for e in sc["edits"]} | {
        e["find"] for e in PILOT["edits"] + DEMO["edits"]}
    for h in HELDOUT:
        assert (h["root_cause"]["file"], h["root_cause"]["function"]) not in known, h["id"]
        assert not any(e["find"] in finds for e in h["edits"]), h["id"]
    assert len({h["id"] for h in HELDOUT}) == len(HELDOUT)


@pytest.mark.parametrize("h", HELDOUT, ids=[h["id"] for h in HELDOUT])
def test_heldout_bug_raises_its_exception_and_the_reverse_fix_restores_200(h, tmp_path):
    root = tmp_path / "deployed"
    prepare_deployed(root, h)                                     # 장애로 깨지는 테스트는 빠지고 남은 테스트는 통과
    assert call(root, h["trigger"]) == {"status": 500, "alerts": [[h["error_type"], "critical"]]}   # n8n 필터를 통과하는 알림
    fixed = clone_deployed(root, tmp_path / "fixed")
    for e in h["edits"]:
        p = fixed / e["file"]
        p.write_text(p.read_text(encoding="utf-8").replace(e["replace"], e["find"]), encoding="utf-8")
        assert p.read_text(encoding="utf-8") == (incidents.SERVICE_ROOT / e["file"]).read_text(encoding="utf-8")
    assert call(fixed, h["trigger"]) == {"status": 200, "alerts": []}
