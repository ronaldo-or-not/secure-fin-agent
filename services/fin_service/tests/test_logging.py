import json

from fin_service.config import OUR_BANK_CODE
from fin_service.logging_utils import RECENT_LOGS, mask_account, mask_text

A = "110-123-456789"
B = "220-456-789012"


def test_mask_account_keeps_last_four():
    assert mask_account(A) == "***-***-**6789"


def test_mask_text_masks_all_accounts():
    text = f"{A}에서 {B}로 이체 실패"
    masked = mask_text(text)
    assert A not in masked and B not in masked
    assert "**6789" in masked and "**9012" in masked


def test_mask_text_with_korean_particles():
    # \b 기반 정규식은 한글 조사가 붙으면 계좌를 놓친다 (실제로 발견된 버그)
    for text in (f"{A}로 이체", f"{A}에서", f"계좌:{A}입니다"):
        assert A not in mask_text(text)


def test_mask_text_leaves_other_numbers():
    assert mask_text("금액 1,000,000원 2026-11-25") == "금액 1,000,000원 2026-11-25"


def test_transfer_log_never_contains_full_account(service, caplog):
    service.transfer(A, B, OUR_BANK_CODE, 10_000)
    output = caplog.text + json.dumps(list(RECENT_LOGS), ensure_ascii=False)
    assert A not in output and B not in output
    assert "6789" in output


def test_overseas_log_never_contains_full_account(service, caplog):
    service.overseas(A, 100_000)
    output = caplog.text + json.dumps(list(RECENT_LOGS), ensure_ascii=False)
    assert A not in output


def test_recent_logs_buffer_records_events(service):
    service.transfer(A, B, OUR_BANK_CODE, 10_000)
    assert RECENT_LOGS[-1]["event"] == "transfer_completed"
    assert RECENT_LOGS[-1]["amount"] == 10_000
