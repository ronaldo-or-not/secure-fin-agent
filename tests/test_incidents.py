"""장애 주입 도구 자체의 회귀 테스트.

과거 버그: 복구를 "바뀐 문자열을 다시 찾아 되돌리기"로 했더니, 코드를 삭제하는 시나리오(replace="")는
빈 문자열을 찾게 되어 복구에 실패하고 서비스 코드가 버그 상태로 남았다. → 원본 백업 복원 방식으로 변경.
"""
import pytest

from secure_fin_agent.eval import incidents


def _snapshot(scenario: dict) -> dict[str, str]:
    return {e["file"]: (incidents.SERVICE_ROOT / e["file"]).read_text(encoding="utf-8") for e in scenario["edits"]}


@pytest.fixture(autouse=True)
def nothing_active():
    assert incidents.active() is None, "테스트 전에 주입된 시나리오가 있음"
    yield
    incidents.reset()


@pytest.mark.parametrize("scenario_id", list(incidents.load_scenarios()))
def test_inject_then_reset_restores_exact_original(scenario_id):
    scenario = incidents.load_scenarios()[scenario_id]
    before = _snapshot(scenario)
    incidents.inject(scenario_id)
    assert _snapshot(scenario) != before, "주입했는데 코드가 바뀌지 않음"
    assert incidents.reset() == scenario_id
    assert _snapshot(scenario) == before


def test_cannot_inject_twice():
    incidents.inject("01")
    with pytest.raises(incidents.IncidentError, match="이미 시나리오 01"):
        incidents.inject("02")
