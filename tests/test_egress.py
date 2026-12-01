"""외부 모드 관문: 마스킹·복원·전송 거부·모드 분리·Claude 어댑터 (키·네트워크 없이)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from secure_fin_agent.agent.devbugs import DEV
from secure_fin_agent.agent.graph import ANALYZE_SCHEMA, PROPOSE_SCHEMA, REPRO_SCHEMA, SYSTEM
from secure_fin_agent.agent.llm import LLMReply
from secure_fin_agent.egress.claude import claude, to_strict_schema
from secure_fin_agent.egress.gateway import egress_llm
from secure_fin_agent.egress.masking import ACCOUNT_RE, CARD_RE, PHONE_RE, RRN_RE, EgressBlocked, Masker, luhn_ok
from secure_fin_agent.egress.profile import ExternalNotAllowed, account_names_from, build_llm, deny_values_from

ROOT = Path(__file__).resolve().parents[1]
FIN = ROOT / "services" / "fin_service"

# 가짜 개인정보가 섞인 알림 (값은 모두 지어낸 것)
ALERT = ("[고객 민원] 고객 홍길동(hong.gd@bank-corp.co.kr, 010-2345-6789)의 계좌 110-123-456789에서 "
         "1101-23-456789로 이체 실패. 주민번호 900101-1234567, 외국인등록번호 900101-5234567, "
         "카드 4111-1111-1111-1111, 하이픈 없는 계좌 11012345678901, 호출 서버 10.20.30.40")


def _texts() -> list[tuple[str, str]]:
    out = [(str(p.relative_to(ROOT)), p.read_text(encoding="utf-8")) for p in sorted(FIN.rglob("*.py"))]
    for s in yaml.safe_load((ROOT / "eval/incidents/scenarios.yaml").read_text(encoding="utf-8"))["scenarios"]:
        out.append((f"scenario {s['id']}", s["symptom"]))
    out += [(f"dev {d['id']}", d["symptom"]) for d in DEV]
    return out


def test_roundtrip_over_service_code_and_symptoms():
    """서비스 코드·테스트·시나리오 증상 전부: 마스킹 후 복원하면 원문과 같고, 비밀값 오탐으로 거부되지 않는다."""
    m = Masker()
    for name, text in _texts():
        masked, _ = m.mask(text)
        assert m.unmask(masked) == text, name


def test_alert_pii_never_leaves_and_shape_is_kept():
    m = Masker()
    masked, counts = m.mask(ALERT)
    for original in ["hong.gd@bank-corp.co.kr", "010-2345-6789", "110-123-456789", "1101-23-456789",
                     "900101-1234567", "900101-5234567", "4111-1111-1111-1111", "11012345678901", "10.20.30.40"]:
        assert original not in masked, original
    assert counts["account"] == 2 and counts["rrn"] == 2 and counts["card"] == 1 and counts["phone"] == 1
    assert counts["digits"] == 1 and counts["email"] == 1 and counts["ip"] == 1
    for original, surrogate in m.forward.items():
        assert re.sub(r"\d", "9", original) == re.sub(r"\d", "9", surrogate) or "@" in original or "." in original
    acc = m.forward["110-123-456789"]
    assert ACCOUNT_RE.fullmatch(acc) and acc.endswith("6789")       # 끝 4자리는 정책상 공개값이라 유지
    rrn_foreign = m.forward["900101-5234567"]
    assert RRN_RE.fullmatch(rrn_foreign) and rrn_foreign[7] == "5"  # 내외국인 구분 숫자 유지
    card = m.forward["4111-1111-1111-1111"]
    assert CARD_RE.fullmatch(card) and luhn_ok(card) and card.endswith("1111")
    assert PHONE_RE.fullmatch(m.forward["010-2345-6789"])
    assert m.unmask(masked) == ALERT


def test_same_value_same_surrogate_within_run_and_differs_across_runs():
    a, b = Masker(), Masker()
    x1, _ = a.mask("계좌 110-123-456789")
    x2, _ = a.mask("다시 110-123-456789")
    assert x1.split()[-1] == x2.split()[-1]
    y, _ = b.mask("계좌 110-123-456789")
    assert y != x1


def test_service_source_code_is_not_altered_except_docstring_example():
    """서비스 코드(테스트 제외)는 마스킹으로 바뀌지 않는다. 바뀌면 모델이 내부 모드와 다른 코드를 보게 된다.
    예외 1건: logging_utils.py 독스트링의 공백 구분 계좌 예시('110 123 456789')는 실제 개인정보 형식이라 가린다."""
    m = Masker()
    altered = {}
    for p in sorted((FIN / "fin_service").rglob("*.py")):
        text = p.read_text(encoding="utf-8")
        masked = m.mask(text)[0]
        if masked != text:
            altered[p.name] = [o for o in m.forward if o in text]
    assert altered == {"logging_utils.py": ["110 123 456789"]}


def test_home_directory_account_names_are_masked():
    m = Masker()
    tb = 'File "/home/alice01/secure-fin-agent/x.py", line 3\n  /Users/bob/fde/y.py'
    masked, counts = m.mask(tb)
    assert "alice01" not in masked and "bob" not in masked and counts["account_name"] == 2
    assert "/home/acct-" in masked and m.unmask(masked) == tb


def test_email_allow_list_matches_whole_domain():
    m = Masker()
    masked, counts = m.mask("a@example.com b@notexample.com c@mail.example.com")
    assert "a@example.com" in masked and "b@notexample.com" not in masked and counts["email"] == 2


def test_dates_and_short_numbers_are_not_masked():
    m = Masker()
    text = "기준일 2026-11-25, 세율 0.1, 한도 5000000, 127.0.0.1, test@example.com"
    masked, _ = m.mask(text)
    assert masked == text and not m.forward


@pytest.mark.parametrize("secret", [
    "ANTHROPIC_API_KEY=sk-ant-api03-" + "a" * 40,
    "key AIza" + "B" * 35,
    "-----BEGIN RSA PRIVATE KEY-----",
    "token ghp_" + "c" * 36,
])
def test_secret_shapes_block_instead_of_masking(secret):
    with pytest.raises(EgressBlocked) as e:
        Masker().mask(f"로그: {secret}")
    assert "sk-ant" not in str(e.value) and "AIza" not in str(e.value)


def test_deny_values_block_and_message_has_no_value():
    m = Masker(deny_values=["gpu-host.internal.example"])
    with pytest.raises(EgressBlocked) as e:
        m.mask("ssh gpu-host.internal.example 에서 실패")
    assert "gpu-host" not in str(e.value)


def test_multichar_normalization_that_hides_pii_blocks():
    """글자 하나가 여러 글자로 정규화되는 경우(예: '⑴'→'(1)')는 위치가 어긋나 찾지 못하므로, 정규화 사본 검사로 거부한다."""
    with pytest.raises(EgressBlocked):
        Masker().mask("계좌 110-123-45678\u2490")   # ⒐ → '9.' : 정규화하면 110-123-456789.


def test_deny_values_from_reads_env_style_files(tmp_path):
    f = tmp_path / ".env"
    f.write_text("# 주석\nFOO_KEY=abcdefgh12345\nexport BAR_TOKEN='quoted-value-1'  # 주석 secretvalue\n"
                 "SERVER := someone@host.example.org\nSERVER_PORT=22022\nFLAG=true\nAPP_ENV=production\n"
                 "DATABASE_HOST=postgres://app:pw@db.internal.example:5432/db\n", encoding="utf-8")
    assert deny_values_from(f, tmp_path / "missing") == [
        "abcdefgh12345", "quoted-value-1", "someone@host.example.org", "host.example.org",
        "postgres://app:pw@db.internal.example:5432/db", "db.internal.example"]
    assert account_names_from(f) == ["someone"]


class _EchoLLM:
    """외부 모델 대신: 받은 메시지를 기록하고, 받은 계좌(대체값)로 수정안을 만든다."""

    def __init__(self):
        self.seen: list[list[dict]] = []

    def __call__(self, node, messages, schema):
        self.seen.append(messages)
        acc = ACCOUNT_RE.search(messages[1]["content"]).group()
        ans = {"explanation": f"{acc} 처리 오류", "root_cause": {"file": "fin_service/a.py", "function": "f"},
               "edits": [{"file": "tests/t.py", "find": f'"{acc}"', "replace": f'"{acc}" '}]}
        return LLMReply(ans, json.dumps(ans, ensure_ascii=False), 0.1, 100, 20)


def test_gateway_masks_outbound_restores_reply_and_audits_without_values():
    inner, log = _EchoLLM(), []
    llm = egress_llm(inner, Masker(), log.append, provider="test", model="m")
    reply = llm("propose", [{"role": "system", "content": SYSTEM},
                            {"role": "user", "content": f"테스트 입력 \"110-123-456789\"\n{ALERT}"}], PROPOSE_SCHEMA)
    sent = json.dumps(inner.seen[0], ensure_ascii=False)
    assert "110-123-456789" not in sent and "900101-1234567" not in sent
    assert reply.parsed["edits"][0]["find"] == '"110-123-456789"'      # 복원돼서 작업 공간 파일과 맞는다
    assert reply.error is None
    entry = log[0]
    assert entry["sent"] and entry["masked"]["account"] == 3 and len(entry["outbound_sha256"]) == 64
    dumped = json.dumps(log, ensure_ascii=False)
    for original in ["110-123-456789", "900101", "hong.gd", "4111-1111"]:
        assert original not in dumped


def test_gateway_block_is_audited_and_nothing_is_sent():
    inner, log = _EchoLLM(), []
    llm = egress_llm(inner, Masker(), log.append, provider="test", model="m")
    with pytest.raises(EgressBlocked):
        llm("analyze", [{"role": "system", "content": SYSTEM},
                        {"role": "user", "content": "sk-ant-api03-" + "x" * 40}], ANALYZE_SCHEMA)
    assert inner.seen == [] and log[0]["sent"] is False and "x" * 10 not in json.dumps(log)


def test_gateway_audits_even_when_call_fails_after_send():
    log = []

    def boom(node, messages, schema):
        raise ConnectionError("x")
    llm = egress_llm(boom, Masker(), log.append, provider="test", model="m")
    with pytest.raises(ConnectionError):
        llm("analyze", [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}], ANALYZE_SCHEMA)
    assert log[0]["sent"] is True and log[0]["error"] == "호출 실패: ConnectionError"


def test_default_mode_is_internal_and_external_requires_explicit_flag():
    with pytest.raises(ExternalNotAllowed):
        build_llm("external", audit=lambda e: None, client=object())
    with pytest.raises(ExternalNotAllowed):
        build_llm("external", allow_external=True, client=object())
    llm, masker = build_llm(host="http://127.0.0.1:1")
    assert masker is None and callable(llm)


def test_external_mode_always_goes_through_gateway():
    resp = _resp('{"explanation": "x", "test_code": "y"}')
    client = _FakeClient(resp)
    log = []
    llm, masker = build_llm("external", allow_external=True, audit=log.append, client=client)
    llm("repro", [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "계좌 110-123-456789"}], REPRO_SCHEMA)
    assert "110-123-456789" not in json.dumps(client.calls[0]["messages"], ensure_ascii=False)
    assert log and log[0]["sent"] and masker.forward


def test_strict_schema_meets_structured_output_limits():
    for schema in (ANALYZE_SCHEMA, REPRO_SCHEMA, PROPOSE_SCHEMA):
        strict = to_strict_schema(schema)
        text = json.dumps(strict)
        for key in ("maxLength", "maxItems", "minLength", "minItems", "minimum", "maximum"):
            assert key not in text

        def walk(s):
            if isinstance(s, dict):
                if s.get("type") == "object":
                    assert s["additionalProperties"] is False and set(s["required"]) == set(s["properties"])
                for v in s.values():
                    walk(v)
            elif isinstance(s, list):
                for v in s:
                    walk(v)
        walk(strict)
    assert "maxLength" in json.dumps(ANALYZE_SCHEMA)   # 원본은 그대로


def _resp(text, stop="end_turn", model="claude-opus-5-5", category=None):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)] if text else [], stop_reason=stop,
                           model=model, usage=SimpleNamespace(input_tokens=100, output_tokens=20,
                                                              cache_creation_input_tokens=0, cache_read_input_tokens=5),
                           stop_details=SimpleNamespace(category=category) if category else None)


class _FakeClient:
    def __init__(self, resp):
        self.resp, self.calls = resp, []
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        return self.resp


def test_claude_adapter_request_shape_and_reply_mapping():
    client = _FakeClient(_resp('{"explanation": "e", "test_code": "t"}'))
    llm = claude(client=client)
    r = llm("repro", [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "u"}], REPRO_SCHEMA)
    kw = client.calls[0]
    assert kw["system"] == SYSTEM and kw["messages"] == [{"role": "user", "content": "u"}]
    assert kw["model"] == "claude-opus-5-5" and kw["fallbacks"] == "default"
    assert kw["output_config"]["format"]["type"] == "json_schema" and kw["output_config"]["effort"] == "medium"
    assert "temperature" not in kw and "thinking" not in kw and "tool_choice" not in kw
    assert r.parsed == {"explanation": "e", "test_code": "t"} and r.prompt_tokens == 105 and r.output_tokens == 20
    assert r.served_model == "claude-opus-5-5"


def test_claude_adapter_refusal_and_length():
    r = claude(client=_FakeClient(_resp("", stop="refusal", category="cyber")))("n", [
        {"role": "system", "content": "s"}, {"role": "user", "content": "u"}], REPRO_SCHEMA)
    assert r.parsed is None and "refusal" in r.error and "cyber" in r.error
    r = claude(client=_FakeClient(_resp('{"explanation": "e"', stop="max_tokens")))("n", [
        {"role": "system", "content": "s"}, {"role": "user", "content": "u"}], REPRO_SCHEMA)
    assert r.done_reason == "length" and r.error.startswith("JSON")


def test_claude_adapter_without_fallbacks_uses_plain_endpoint():
    client = _FakeClient(_resp('{"a": 1}'))
    claude(client=client, fallbacks=False)("n", [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
                                           REPRO_SCHEMA)
    assert "fallbacks" not in client.calls[0] and "betas" not in client.calls[0]


def test_fullwidth_values_are_masked_and_keep_width():
    m = Masker()
    text = "계좌 １１０-１２３-４５６７８９ 입력"
    masked, counts = m.mask(text)
    assert counts["account"] == 1 and "１１０-１２３-４５６７８９" not in masked
    sur = masked.split()[1]
    assert sur.endswith("６７８９") and sur[0] in "０１２３４５６７８９"   # 전각 그대로, 끝 4자리 유지
    assert m.unmask(masked) == text


def test_serve_app_maps_block_to_451_and_enforces_call_cap():
    from fastapi.testclient import TestClient

    from secure_fin_agent.egress.serve import make_app

    inner, log = _EchoLLM(), []
    llm = egress_llm(inner, Masker(), log.append, provider="test", model="m")
    c = TestClient(make_app(llm, max_calls=2, max_usd=1.0, model="m", prices={"m": (0.0, 0.0)}))
    body = {"node": "propose", "schema": PROPOSE_SCHEMA,
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "계좌 110-123-456789"}]}
    r = c.post("/call", json=body)
    assert r.status_code == 200 and r.json()["parsed"]["edits"][0]["find"] == '"110-123-456789"'
    bad = {**body, "messages": [body["messages"][0], {"role": "user", "content": "sk-ant-api03-" + "z" * 40}]}
    r = c.post("/call", json=bad)
    assert r.status_code == 451 and "z" * 10 not in r.text
    assert c.post("/call", json=body).status_code == 429     # 상한 2회 (거부된 호출도 센다)


def test_serve_app_stops_at_usd_cap():
    from fastapi.testclient import TestClient

    from secure_fin_agent.egress.serve import make_app

    llm = egress_llm(_EchoLLM(), Masker(), lambda e: None, provider="test", model="m")
    # _EchoLLM 응답 1회 = 입력 100 + 출력 20 토큰. 단가 (1000, 5000)$/백만 → 0.1 + 0.1 = 0.2$
    c = TestClient(make_app(llm, max_calls=100, max_usd=0.3, model="m", prices={"m": (1000.0, 5000.0)}))
    body = {"node": "propose", "schema": PROPOSE_SCHEMA,
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "계좌 110-123-456789"}]}
    assert c.post("/call", json=body).status_code == 200
    assert c.post("/call", json=body).status_code == 200        # 0.2 < 0.3 이라 보냄 → 누적 0.4
    r = c.post("/call", json=body)
    assert r.status_code == 429 and "비용" in r.text
    assert c.get("/health").json()["usd"] == 0.4


# ---- 적대적 검토(2026-12-02)가 실행으로 찾은 입력. 고치기 전 코드에서는 원값이 그대로 나가거나 복원이 틀어졌다 ----
@pytest.mark.parametrize(("text", "original"), [
    ("card 4111111111111111 failed", "4111111111111111"),       # 하이픈 없는 16자리 카드
    ("card 4111 1111 1111 1111", "4111 1111 1111 1111"),        # 공백 구분 카드
    ("id 110123456789012", "110123456789012"),                  # 15자리 숫자열
    ("rrn 900101 1234567", "900101 1234567"),                   # 공백 구분 주민번호
    ("tel 010 2345 6789", "010 2345 6789"),                     # 공백 구분 휴대폰
    ("tel +82-10-2345-6789", "+82-10-2345-6789"),               # 국제 표기
    ("acct 110\u2013123\u2013456789", "110\u2013123\u2013456789"),  # en dash
    ("acct_110123456789 x", "110123456789"),                    # 밑줄과 붙은 계좌
    ("KB110123456789", "110123456789"),                         # 영문 접두어
    ("C:\\Users\\bob\\x", "bob"),                                # Windows 경로 계정
])
def test_review_formats_do_not_leave(text, original):
    m = Masker()
    masked, _ = m.mask(text)
    head = original[:-4] if original[-4:].isdigit() else original   # 계좌·카드 끝 4자리는 정책상 유지
    assert head not in masked and m.unmask(masked) == text


def test_hex_trace_id_digits_are_not_masked():
    text = "trace_id=f88498728293 span 9f86d081884c7d659a2feaa0"
    assert Masker().mask(text)[0] == text


def test_zero_width_inside_digits_blocks():
    with pytest.raises(EgressBlocked):
        Masker().mask("110-123-4567\u200b89")


def test_unmask_respects_boundaries_and_does_not_touch_lookalikes():
    m = Masker(account_names=["ubuntu"])
    masked, _ = m.mask("/home/ubuntu/a")
    sur = masked.split("/")[2]
    reply = f"fixture user1 and user10 and {sur}x and {sur}"
    assert m.unmask(reply) == f"fixture user1 and user10 and {sur}x and ubuntu"


def test_surrogate_never_equals_existing_text():
    """원문에 이미 있는 값을 대체값으로 고르지 않는다 (복원 때 원문 값까지 바뀌는 것 방지)."""
    m = Masker()
    for _ in range(20):
        masked, _ = m.mask("10.0.0.1 and 198.51.100.7 and 198.51.100.12")
        assert m.unmask(masked) == "10.0.0.1 and 198.51.100.7 and 198.51.100.12"


def test_real_account_named_like_a_surrogate_is_still_masked():
    m = Masker()
    m.mask("/home/ubuntu/a")
    masked, _ = m.mask("/home/user1/b")
    assert "user1" not in masked


def test_short_common_account_name_does_not_block_pytest_output():
    """계정 이름이 'test'여도 'tests/test_x.py'의 일부로는 원값 잔존으로 보지 않는다."""
    m = Masker(account_names=["test"])
    out = "/home/test/a.py\n tests/test_x.py::test_a FAILED"
    masked, _ = m.mask(out)
    assert "/home/test/" not in masked and "tests/test_x.py::test_a" in masked and m.unmask(masked) == out


def test_account_name_is_masked_everywhere_and_pytest_output_is_not_blocked():
    m = Masker(account_names=["ubuntu"])
    out = "/home/ubuntu/x.py in /tmp/pytest-of-ubuntu/pytest-0\nowner ubuntu ubuntu 4096"
    masked, counts = m.mask(out)
    assert "ubuntu" not in masked and counts["account_name"] == 4 and m.unmask(masked) == out


def test_home_rule_keeps_punctuation():
    m = Masker()
    text = "(/home/ubuntu) then /home/ubuntu/x. see /home/ubuntu."
    masked, _ = m.mask(text)
    assert masked.count("(") == 1 and masked.count(")") == 1 and masked.endswith(".")
    assert len({w for w in re.findall(r"acct-[0-9a-f]+", masked)}) == 1 and m.unmask(masked) == text


def test_unmask_json_escapes_restored_values():
    m = Masker()
    m.forward['a"b\\c'], m.reverse["acct-0123456789"] = "acct-0123456789", 'a"b\\c'   # 따옴표·역슬래시가 든 원값
    assert json.loads(m.unmask(json.dumps({"p": "acct-0123456789"}), json_string=True)) == {"p": 'a"b\\c'}


def test_gateway_rejects_schema_with_pii_and_bad_messages_with_audit():
    inner, log = _EchoLLM(), []
    llm = egress_llm(inner, Masker(), log.append, provider="test", model="m")
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    with pytest.raises(EgressBlocked):
        llm("n", msgs, {"type": "object", "description": "acct 110-123-456789"})
    for bad in ([{"role": "user", "content": ["x"]}], [{"role": "user", "content": None}], "x"):
        with pytest.raises(EgressBlocked):
            llm("n", bad, ANALYZE_SCHEMA)
    assert inner.seen == [] and len(log) == 4 and not any(e["sent"] for e in log)


def test_openai_pattern_needs_boundary():
    text = "task-9f86d081884c7d659a2feaa0c55ad015 disk-" + "a" * 40
    assert Masker().mask(text)[0] == text


def test_serve_rejects_bad_caps_and_bad_body_and_serializes_concurrent_calls():
    import threading

    from fastapi.testclient import TestClient

    from secure_fin_agent.egress.serve import _positive_usd, make_app

    for v in ("nan", "0", "-1", "inf"):
        with pytest.raises(Exception):  # noqa: B017 — argparse 형식 오류
            _positive_usd(v)

    def costly(node, messages, schema):
        return LLMReply({"a": 1}, '{"a": 1}', 0.0, 1_000_000, 0)   # 호출당 입력 100만 토큰 → 단가 4$면 4$

    llm = egress_llm(costly, Masker(), lambda e: None, provider="t", model="m")
    c = TestClient(make_app(llm, max_calls=100, max_usd=1.0, model="m", prices={"m": (4.0, 0.0)}))
    assert c.post("/call", json={}).status_code == 400
    body = {"node": "n", "schema": REPRO_SCHEMA, "messages": [{"role": "system", "content": "s"},
                                                               {"role": "user", "content": "u"}]}
    codes = []
    ts = [threading.Thread(target=lambda: codes.append(c.post("/call", json=body).status_code)) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(codes) == [200] + [429] * 7


def test_serve_charges_the_pricier_served_model():
    from fastapi.testclient import TestClient

    from secure_fin_agent.egress.serve import make_app

    def served_by_other(node, messages, schema):
        from secure_fin_agent.egress.gateway import ExternalReply
        return ExternalReply({"a": 1}, '{"a": 1}', 0.0, 1_000_000, 0, served_model="big")

    llm = egress_llm(served_by_other, Masker(), lambda e: None, provider="t", model="small")
    c = TestClient(make_app(llm, max_calls=10, max_usd=100.0, model="small",
                            prices={"small": (1.0, 1.0), "big": (5.0, 25.0)}))
    body = {"node": "n", "schema": REPRO_SCHEMA, "messages": [{"role": "system", "content": "s"},
                                                               {"role": "user", "content": "u"}]}
    c.post("/call", json=body)
    assert c.get("/health").json()["usd"] == 5.0
