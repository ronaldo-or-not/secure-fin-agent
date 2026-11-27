"""장애 상태와 허용되는 전이. 정해진 순서로만 움직인다 (예: 승인 없이 반영 불가).

    접수 ─▶ 분석 중 ─▶ 검증 대기 ─▶ 승인 대기 ─▶ 승인 ─▶ 반영
              │            │            │
              ▼            ▼            ▼
             실패          반려          반려

- 분석 중 → 분석 중: 워커가 죽어 다른 워커가 이어받는 경우 (시도 횟수가 늘어난다)
- 검증(제3자 검증, 시행세칙 제2조의7 제3호)과 승인(책임자 승인, 제7호)은 다른 단계다
"""
from __future__ import annotations

from enum import StrEnum


class State(StrEnum):
    RECEIVED = "received"                          # 접수
    ANALYZING = "analyzing"                        # 분석 중 (Agent)
    AWAITING_VERIFICATION = "awaiting_verification"  # 검증 대기
    AWAITING_APPROVAL = "awaiting_approval"        # 승인 대기
    APPROVED = "approved"                          # 승인
    DEPLOYED = "deployed"                          # 반영
    REJECTED = "rejected"                          # 반려
    FAILED = "failed"                              # 실패 (Agent가 해결 못 함 → 사람이 직접)


TRANSITIONS: dict[State, frozenset[State]] = {
    # 접수 → 실패: 시도 횟수를 올린 직후(분석 중으로 바꾸기 전) 워커가 죽기를 반복하면 접수 상태에서 상한을 넘는다
    State.RECEIVED: frozenset({State.ANALYZING, State.FAILED}),
    State.ANALYZING: frozenset({State.ANALYZING, State.AWAITING_VERIFICATION, State.FAILED}),
    State.AWAITING_VERIFICATION: frozenset({State.AWAITING_APPROVAL, State.REJECTED}),
    State.AWAITING_APPROVAL: frozenset({State.APPROVED, State.REJECTED}),
    State.APPROVED: frozenset({State.DEPLOYED}),
    State.DEPLOYED: frozenset(),
    State.REJECTED: frozenset(),
    State.FAILED: frozenset(),
}


TERMINAL = frozenset({State.DEPLOYED, State.REJECTED, State.FAILED})
# 워커가 맡는 상태. 이 밖의 상태(검증 대기 이후)인 메시지가 다시 오면 이미 처리된 것이다
WORKER_STATES = frozenset({State.RECEIVED, State.ANALYZING})


class InvalidTransition(Exception):
    pass


def check(current: State, target: State) -> None:
    if target not in TRANSITIONS[current]:
        raise InvalidTransition(f"{current.value} → {target.value} 전이는 허용되지 않음")
