"""수집기 테스트: 실제 API를 부르지 않고 응답을 흉내 낸다 (httpx.MockTransport).

확인하는 주장: "API 키는 요청 파라미터에만 쓰고 파일·예외 메시지에 남기지 않는다".
여기서 쓰는 키는 가짜 값이다.
"""
import json

import httpx
import pytest

from secure_fin_agent.collect import fred, law
from secure_fin_agent.collect.law import CollectError

FAKE_OC = "fake-oc-SECRET-123"
FAKE_KEY = "fakefredkeySECRET456"

SEARCH_XML = """<LawSearch><law><법령명한글>국고금 관리법</법령명한글><법령일련번호>12345</법령일련번호>
<시행일자>20260102</시행일자><공포일자>20251230</공포일자><공포번호>21000</공포번호></law></LawSearch>""".encode()
BODY_XML = "<법령><조문>제47조</조문></법령>".encode()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(law.time, "sleep", lambda s: None)
    monkeypatch.setattr(fred.time, "sleep", lambda s: None)


def _patch_client(monkeypatch, module, handler):
    real = httpx.Client

    def factory(*args, **kwargs):
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(module.httpx, "Client", factory)


def _no_secret(*texts):
    for t in texts:
        assert FAKE_OC not in t and FAKE_KEY not in t


def test_law_collect_saves_files_without_key(monkeypatch, tmp_path):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, content=SEARCH_XML if "lawSearch" in request.url.path else BODY_XML)

    _patch_client(monkeypatch, law, handler)
    saved = law.collect(["국고금 관리법"], "law", FAKE_OC, tmp_path)
    assert [p.name for p in saved] == ["국고금_관리법.xml"]
    assert all(FAKE_OC in u for u in seen)  # 키는 요청에만 쓰인다
    meta = json.loads((tmp_path / "국고금_관리법.meta.json").read_text(encoding="utf-8"))
    assert (meta["serial"], meta["effective_date"]) == ("12345", "20260102")
    _no_secret(*(p.read_text(encoding="utf-8") for p in tmp_path.iterdir()))


def test_law_http_error_message_hides_key(monkeypatch, tmp_path):
    _patch_client(monkeypatch, law, lambda request: httpx.Response(500))
    with pytest.raises(CollectError) as exc:
        law.collect(["국고금 관리법"], "law", FAKE_OC, tmp_path)
    _no_secret(str(exc.value), repr(exc.value))
    assert exc.value.__suppress_context__  # 원래 예외(키가 든 URL 포함)를 연쇄로 출력하지 않음
    assert "3회 시도" in str(exc.value)


def test_law_requires_key(tmp_path):
    with pytest.raises(CollectError, match="LAW_OC"):
        law.collect(["국고금 관리법"], "law", "", tmp_path)


def test_law_rejects_non_xml_body(monkeypatch, tmp_path):
    def handler(request):
        return httpx.Response(200, content=SEARCH_XML if "lawSearch" in request.url.path else b"<html>error")

    _patch_client(monkeypatch, law, handler)
    with pytest.raises(Exception):  # noqa: B017 — XML 파싱 실패면 저장하지 않는다
        law.collect(["국고금 관리법"], "law", FAKE_OC, tmp_path)
    assert not (tmp_path / "국고금_관리법.xml").exists()


def test_fred_collect_saves_without_key(monkeypatch, tmp_path):
    obs = {"observations": [{"date": "2026-11-20", "value": "1342.41"}]}
    _patch_client(monkeypatch, fred, lambda request: httpx.Response(200, json=obs))
    saved = fred.collect_series(["DEXKOUS"], FAKE_KEY, tmp_path)
    record = json.loads(saved[0].read_text(encoding="utf-8"))
    assert record["observations"] == obs["observations"]
    _no_secret(saved[0].read_text(encoding="utf-8"))


def test_fred_http_error_hides_key(monkeypatch, tmp_path):
    _patch_client(monkeypatch, fred, lambda request: httpx.Response(403))
    with pytest.raises(CollectError) as exc:
        fred.collect_series(["DEXKOUS"], FAKE_KEY, tmp_path)
    _no_secret(str(exc.value), repr(exc.value))


def test_fred_error_message_echoing_key_is_redacted(monkeypatch, tmp_path):
    # 서버 오류 문구가 키를 되풀이하는 경우 (수정 전에는 그대로 예외 메시지에 들어갔다)
    body = {"error_message": f"api_key {FAKE_KEY} is not registered"}
    _patch_client(monkeypatch, fred, lambda request: httpx.Response(200, json=body))
    with pytest.raises(CollectError, match=r"\*\*\*") as exc:
        fred.collect_series(["DEXKOUS"], FAKE_KEY, tmp_path)
    _no_secret(str(exc.value))
