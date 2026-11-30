"""붙들 장애 세트 (held-out, Day 15). 3주차 재측정(Day 18)에서만 쓴다. 개발·프롬프트 조정에는 쓰지 않는다.

왜 따로 두나: Day 15 그래프 수정(알림 예외 종류로 실패하는 재현 테스트도 유효)은 '운영 알림에서 시작한 장애'에서만 효과가 날 수 있다.
평가 시나리오 11개의 증상에는 예외 종류가 없고, DEMO는 이미 개발 중에 봤다. 그래서 측정 전에 정답과 함께 고정한 예외형 장애가 필요하다.

조건 (tests/test_heldout.py가 확인)
- 원인 위치가 평가 시나리오 11개·PILOT·DEMO와 겹치지 않는다
- 장애 요청이 처리되지 않은 예외(critical 알림)를 낸다, 예외 종류 = error_type
- 올바른 수정(장애 주입의 역)을 하면 그 요청이 200이고 원래 테스트가 모두 통과한다
이 파일을 커밋한 뒤에는 정답을 바꾸지 않는다 (바꾸면 새 버전으로, CLAUDE.md §2).
"""
from __future__ import annotations

HELDOUT = [
    {"id": "h1", "error_type": "TypeError",
     "root_cause": {"file": "fin_service/money.py", "function": "floor_unit"},
     "edits": [{"file": "fin_service/money.py", "find": "    u = Decimal(unit)\n", "replace": "    u = str(unit)\n"}],
     "trigger": {"method": "POST", "path": "/tax/withholding/business",
                 "json": {"payment_amount": 1000000, "personal_service": True}}},
    {"id": "h2", "error_type": "TypeError",
     "root_cause": {"file": "fin_service/tax.py", "function": "vat_from_total"},
     "edits": [{"file": "fin_service/tax.py", "find": "    return VatResult(int(total - vat), int(vat), int(total))",
                "replace": "    return VatResult(int(total - vat), int(vat))"}],
     "trigger": {"method": "POST", "path": "/tax/vat/from-total", "json": {"total_amount": 11000}}},
    {"id": "h3", "error_type": "TypeError",
     "root_cause": {"file": "fin_service/main.py", "function": "withholding"},
     "edits": [{"file": "fin_service/main.py",
                "find": "        return tax.business_income_withholding(body.payment_amount, body.personal_service)",
                "replace": "        return tax.business_income_withholding(body.payment_amount, personal=body.personal_service)"}],
     "trigger": {"method": "POST", "path": "/tax/withholding/business",
                 "json": {"payment_amount": 1000000, "personal_service": True}}},
]
