"""Day 12: n8n 흐름. 생성 스크립트와 커밋된 JSON이 같은지, Code 노드 JavaScript가 규칙대로 동작하는지 (node로 실행)."""
import importlib.util
import json
import shutil
import subprocess

import pytest

from secure_fin_agent.config import PROJECT_ROOT

spec = importlib.util.spec_from_file_location("build_n8n", PROJECT_ROOT / "scripts" / "build_n8n_workflows.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)
FLOWS = {name: json.loads(text) for name, text in build.render().items()}
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node 없음")

# n8n Code 노드와 같은 모양으로 실행: $input.first().json, $getWorkflowStaticData('global'), $('노드 이름').first().json
HARNESS = r"""
const fs = require('fs');
const req = JSON.parse(fs.readFileSync(0, 'utf8'));
const staticData = req.static || {};
const $input = { first: () => ({ json: req.input }) };
const $getWorkflowStaticData = () => staticData;
const $ = (name) => ({ first: () => ({ json: req.nodes[name] }) });
const out = new Function('$input', '$getWorkflowStaticData', '$', req.code)($input, $getWorkflowStaticData, $);
process.stdout.write(JSON.stringify({ out: out.map((i) => i.json), static: staticData }));
"""


def run_js(file, input=None, static=None, nodes=None):
    req = {"code": (PROJECT_ROOT / "n8n" / "code" / file).read_text(encoding="utf-8"), "input": input,
           "static": static or {}, "nodes": nodes or {}}
    p = subprocess.run([NODE, "-e", HARNESS], input=json.dumps(req), capture_output=True, text=True, timeout=30, check=True)
    res = json.loads(p.stdout)
    return res["out"][0], res["static"]


def test_committed_workflows_match_the_build_script():
    committed = {p.name: p.read_text(encoding="utf-8") for p in (PROJECT_ROOT / "n8n" / "workflows").glob("*.json")}
    assert committed == build.render(), "python scripts/build_n8n_workflows.py 로 다시 생성"


def _node(flow, name):
    return next(n for n in FLOWS[flow]["nodes"] if n["name"] == name)


def test_only_the_intake_flow_remains_and_it_needs_auth():
    # Day 19: 결과 알림·버튼 흐름을 없앴다 (실행기가 Mattermost에 직접 올리고 버튼은 접수 API로 바로) → n8n은 버튼 토큰을 보지 않는다
    assert set(FLOWS) == {"incident-intake.json"}
    assert _node("incident-intake.json", "알림 받기")["parameters"]["authentication"] == "headerAuth"
    for flow in FLOWS.values():
        assert flow["active"] is False
        for n in flow["nodes"]:
            if n["type"].endswith("httpRequest"):
                assert "api:8000" in n["parameters"]["url"] and n["credentials"]["httpHeaderAuth"]["id"] == "sfaApiToken"
                assert "/action" not in n["parameters"]["url"] and "mattermost" not in n["parameters"]["url"]
    assert not list((PROJECT_ROOT / "n8n" / "code").glob("result_*.js")) + list((PROJECT_ROOT / "n8n" / "code").glob("action_*.js"))


ALERT = {"service": "fin-service", "error_type": "PrivacyLeak", "endpoint": "POST /notifications/123",
         "message": "계좌번호 노출 (3건)", "severity": "high", "trace_id": "t1", "details": {"scenario": "pilot"}}


@needs_node
def test_filter_drops_repeats_within_a_minute_and_low_severity():
    static = {}
    first, static = run_js("intake_filter.js", {"body": ALERT}, static)
    again, static = run_js("intake_filter.js", {"body": {**ALERT, "trace_id": "t2", "message": "계좌번호 노출 (7건)",
                                                         "endpoint": "POST /notifications/9"}}, static)
    assert first["forward"] is True and again == {"forward": False, "reason": "1분 안에 같은 알림"}
    louder, static = run_js("intake_filter.js", {"body": {**ALERT, "severity": "critical"}}, static)
    assert louder["forward"] is True                                    # 심각도 상승은 접수 API로 보낸다
    low, _ = run_js("intake_filter.js", {"body": {**ALERT, "severity": "low"}}, {})
    assert low["forward"] is False and "low" in low["reason"]
    expired = {"dedupe": {k: 0 for k in static["dedupe"]}}             # 1분 지난 기록은 지운다
    later, after = run_js("intake_filter.js", {"body": ALERT}, expired)
    assert later["forward"] is True and len(after["dedupe"]) == 1


@needs_node
def test_enrich_adds_team_and_keeps_only_api_fields():
    out, _ = run_js("intake_enrich.js", {"alert": {**ALERT, "extra": "x"}})
    assert set(out["incident"]) == {"service", "error_type", "endpoint", "message", "severity", "trace_id", "details"}
    assert out["incident"]["details"] == {"scenario": "pilot", "team": "결제플랫폼팀", "deploy_version": "v1.4.2"}
    unknown, _ = run_js("intake_enrich.js", {"alert": {**ALERT, "service": "other"}})
    assert unknown["incident"]["details"]["team"] == "미지정"


@needs_node
def test_enrich_keeps_only_the_traceback_tail_and_drops_recent_logs():
    # Day 14: 운영 서비스 알림의 스택 트레이스 끝부분만 Agent에게 (직전 로그는 요청 내용이 많아 넣지 않음)
    alert = {**ALERT, "traceback": "a" * 3000 + "TypeError: x", "recent_logs": ["요청 본문"]}
    out, _ = run_js("intake_enrich.js", {"alert": alert})
    tb = out["incident"]["details"]["traceback"]
    assert len(tb) == 1500 and tb.endswith("TypeError: x") and "recent_logs" not in out["incident"]
    assert "recent_logs" not in out["incident"]["details"]
