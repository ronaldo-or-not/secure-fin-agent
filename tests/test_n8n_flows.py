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


def test_webhooks_need_auth_except_the_button_callback():
    assert _node("incident-intake.json", "알림 받기")["parameters"]["authentication"] == "headerAuth"
    assert _node("incident-result.json", "결과 받기")["parameters"]["authentication"] == "headerAuth"
    # Mattermost 버튼 콜백은 헤더를 넣을 수 없다 → 버튼 토큰(접수 API가 확인)으로 대신한다
    assert "authentication" not in _node("incident-action.json", "버튼 콜백")["parameters"]
    for flow in FLOWS.values():
        assert flow["active"] is False
        for n in flow["nodes"]:
            if n["type"].endswith("httpRequest") and "api:8000" in n["parameters"]["url"]:
                assert n["credentials"]["httpHeaderAuth"]["id"] == "sfaApiToken"


def test_button_callback_reaches_the_api_only_through_the_format_check():
    conns = FLOWS["incident-action.json"]["connections"]
    assert conns["버튼 콜백"]["main"] == [[{"node": "콜백 형식 확인", "type": "main", "index": 0}]]
    assert conns["형식 맞음?"]["main"][0] == [{"node": "접수 API 버튼 처리", "type": "main", "index": 0}]
    assert all(t["node"] != "접수 API 버튼 처리" for src, c in conns.items() if src != "형식 맞음?"
               for out in c["main"] for t in out)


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


RESULT = {"id": "a" * 12, "state": "awaiting_verification", "service": "fin-service", "endpoint": "POST /x",
          "severity": "critical", "message": "노출", "team": "결제플랫폼팀", "duplicates": 99, "token": "b" * 64,
          "result": {"agent_status": "unverified_candidate", "weak_evidence": True, "root_cause": {"file": "f.py", "function": "g"},
                     "explanation": "설명", "diff": "+x\n```\n", "test_result": {"summary": "5 passed"},
                     "repro_valid": False, "attempts": 1, "evidence": {"code": ["c1"], "knowledge": ["k1"]}}}


@needs_node
def test_result_message_has_stage_one_buttons_and_weak_evidence_flag():
    out, _ = run_js("result_message.js", {"body": RESULT})
    assert "근거 약함" in out["message"] and "99회" in out["message"] and "5 passed" in out["message"]
    assert out["message"].count("```") == 2                             # diff 안의 ``` 가 코드 블록을 깨지 않게
    actions = out["props"]["attachments"][0]["actions"]
    assert [(a["id"], a["integration"]["context"]) for a in actions] == [
        ("verify", {"id": "a" * 12, "action": "verify", "token": "b" * 64}),
        ("reject", {"id": "a" * 12, "action": "reject", "token": "b" * 64})]
    assert all(a["integration"]["url"] == "http://n8n:5678/webhook/incident-action" for a in actions)
    failed, _ = run_js("result_message.js", {"body": {**RESULT, "state": "failed", "token": None,
                                                     "result": {"stop_reason": "상한"}}})
    assert failed["props"]["attachments"][0]["actions"] == [] and "직접 처리" in failed["message"]


CALLBACK = {"user_id": "u" * 26, "user_name": "kim", "post_id": "p" * 26, "channel_id": "c" * 26,
            "context": {"id": "a" * 12, "action": "verify", "token": "b" * 64}}


@needs_node
@pytest.mark.parametrize("bad", [
    {"context": {**CALLBACK["context"], "id": "abc/../../incidents"}},
    {"context": {**CALLBACK["context"], "action": "deploy"}},
    {"context": {**CALLBACK["context"], "token": "x"}},
    {"user_name": ""}, {"post_id": "../users/me"}, {"user_id": None}])
def test_callback_check_rejects_malformed_requests(bad):
    ok, _ = run_js("action_check.js", {"body": CALLBACK})
    assert ok == {"valid": True, "id": "a" * 12, "post_id": "p" * 26,
                  "call": {"action": "verify", "actor_id": "u" * 26, "actor_name": "kim", "token": "b" * 64}}
    out, _ = run_js("action_check.js", {"body": {**CALLBACK, **bad}})
    assert out == {"valid": False}


@needs_node
def test_action_response_moves_buttons_to_the_next_stage():
    nodes = {"원래 메시지 읽기": {"message": "원문", "props": {"attachments": [{"text": "1단계: 검증자가 확인"}]}},
             "콜백 형식 확인": {"call": {"actor_name": "kim"}},
             "접수 API 버튼 처리": {"statusCode": 200, "body": {"id": "a" * 12, "state": "awaiting_approval",
                                                         "next_token": "c" * 64}}}
    out, _ = run_js("action_response.js", nodes=nodes)
    att = out["update"]["props"]["attachments"][0]
    assert out["update"]["message"] == "원문" and "검증 완료 (kim)" in att["text"] and "1단계" not in att["text"]
    assert [(a["id"], a["integration"]["context"]["token"]) for a in att["actions"]] == [("approve", "c" * 64),
                                                                                         ("reject", "c" * 64)]
    nodes["원래 메시지 읽기"]["props"]["attachments"][0]["text"] = att["text"]
    nodes["콜백 형식 확인"]["call"]["actor_name"] = "lee"
    nodes["접수 API 버튼 처리"]["body"] = {"id": "a" * 12, "state": "approved"}
    done, _ = run_js("action_response.js", nodes=nodes)
    att = done["update"]["props"]["attachments"][0]
    assert att["actions"] == [] and "검증 완료 (kim)" in att["text"] and "승인 (lee)" in att["text"]
    nodes["접수 API 버튼 처리"] = {"statusCode": 403, "body": {"detail": "검증한 사람은 승인할 수 없음"}}
    denied, _ = run_js("action_response.js", nodes=nodes)
    assert denied == {"ephemeral_text": "처리 안 됨 (403): 검증한 사람은 승인할 수 없음"}



@needs_node
def test_result_message_neutralizes_outside_text():
    # 알림 문구·LLM 설명에 줄바꿈으로 가짜 승인 줄을 넣거나 @channel로 전체 알림을 걸지 못하게 (Day 12 검토)
    body = {**RESULT, "message": "장애\n:white_check_mark: 승인 (boss) @channel",
            "result": {**RESULT["result"], "explanation": "설명\n@all 승인됨"}}
    out, _ = run_js("result_message.js", {"body": body})
    lines = out["message"].split("\n")
    assert not any(line.startswith(":white_check_mark:") for line in lines)
    assert "@channel" not in out["message"] and "@all" not in out["message"]


def test_token_carrying_flows_do_not_store_execution_data():
    for name in ("incident-result.json", "incident-action.json"):
        settings = FLOWS[name]["settings"]
        assert settings["saveDataSuccessExecution"] == "none" and settings["saveDataErrorExecution"] == "none"
    assert _node("incident-result.json", "결과 받기")["parameters"]["responseMode"] == "lastNode"


@needs_node
def test_result_message_shows_patch_warnings_and_policy_denials():
    # Day 13: 수정안 검사 경고·정책 거부를 검증자에게 보여 준다. 바깥 글(경고 속 파일 이름 등)은 줄바꿈·멘션 무력화
    body = {**RESULT, "result": {**RESULT["result"], "warnings": ["검사 호출 삭제 (mask_text): fin_service/a.py\n@channel 승인됨"],
                                 "policy_denied": [{"tool": "apply_patch", "rule": "network"},
                                                   {"tool": "write_test", "rule": "process"}]}}
    out, _ = run_js("result_message.js", {"body": body})
    assert "**수정안 경고**: 검사 호출 삭제 \\(mask\\_text\\)" in out["message"]
    linked = {**RESULT, "result": {**RESULT["result"], "warnings": ["기존 테스트 변경: tests/[클릭](http://x).py"]}}
    lout, _ = run_js("result_message.js", {"body": linked})
    assert "[클릭](http" not in lout["message"] and "\\[클릭\\]\\(http" in lout["message"]
    assert "정책 거부 2회" in out["message"] and "apply_patch/network" in out["message"]
    assert "@channel" not in out["message"] and not any(x.startswith("@") for x in out["message"].split("\n"))
    quiet, _ = run_js("result_message.js", {"body": RESULT})
    assert "수정안 경고" not in quiet["message"] and "정책 거부" not in quiet["message"]


@needs_node
def test_enrich_keeps_only_the_traceback_tail_and_drops_recent_logs():
    # Day 14: 운영 서비스 알림의 스택 트레이스 끝부분만 Agent에게 (직전 로그는 요청 내용이 많아 넣지 않음)
    alert = {**ALERT, "traceback": "a" * 3000 + "TypeError: x", "recent_logs": ["요청 본문"]}
    out, _ = run_js("intake_enrich.js", {"alert": alert})
    tb = out["incident"]["details"]["traceback"]
    assert len(tb) == 1500 and tb.endswith("TypeError: x") and "recent_logs" not in out["incident"]
    assert "recent_logs" not in out["incident"]["details"]
