"""지식베이스(Agent가 검색하는 문서)가 평가 시나리오의 정답을 흘리지 않는지 자동 검사.

정답 = 시나리오의 원인 함수. 런북·과거 보고서에는 모듈(파일)까지만 적고 함수 이름은 쓰지 않는다.
처음 작성본은 시나리오 03·05·06·07·08·11의 원인 함수를 런북이, 02의 원인 함수를 과거 보고서가 직접 적고 있었다.
"""
import ast
import re

import pytest

from secure_fin_agent.config import PROJECT_ROOT
from secure_fin_agent.eval.incidents import SERVICE_ROOT, load_scenarios
from secure_fin_agent.ingest.loaders import load_dir

KNOWLEDGE = PROJECT_ROOT / "knowledge"


def _service_identifiers() -> set[str]:
    """서비스 코드의 함수·메서드 이름. 흔한 영어 단어(quote, transfer 등)는 'Class.method' 형태로만 검사한다."""
    names = set()
    for path in (SERVICE_ROOT / "fin_service").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef):
                        names.add(f"{node.name}.{item.name}")
                        if "_" in item.name.strip("_"):
                            names.add(item.name)
            elif isinstance(node, ast.FunctionDef) and "_" in node.name.strip("_"):
                names.add(node.name)
    return names


ROOT_CAUSES = {s["root_cause"]["function"] for s in load_scenarios().values()}
IDENTIFIERS = _service_identifiers()


def _knowledge_texts() -> dict[str, str]:
    """Agent가 실제로 검색하게 될 텍스트: 마크다운 원본 + 변환본(docx·pdf·xlsx·pptx). 이미지 OCR은 느려서 제외."""
    docs = load_dir(KNOWLEDGE / "runbooks") + load_dir(KNOWLEDGE / "incidents")
    texts = {d.path: d.text for d in docs}
    for path in (KNOWLEDGE / "generated").iterdir():
        if path.suffix in {".docx", ".pdf", ".xlsx", ".pptx"}:
            texts.update({d.path: d.text for d in load_dir(path.parent) if d.path == str(path)})
    return texts


TEXTS = _knowledge_texts()


def test_identifier_list_is_meaningful():
    assert {"TransferService._check_limits", "FxRates.quote", "floor_won", "interbank_fee"} <= IDENTIFIERS
    assert ROOT_CAUSES - {"Won"} <= {*IDENTIFIERS, *(r.split(".")[-1] for r in IDENTIFIERS)}


@pytest.mark.parametrize("path", sorted(TEXTS))
def test_no_service_function_names_in_knowledge(path):
    text = TEXTS[path]
    found = sorted(name for name in IDENTIFIERS if re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", text))
    assert not found, f"{path}: 함수 이름 노출 {found}"


MODULE_LEVEL_CAUSES = {"VAT_RATE", "Won"}  # 함수가 아닌 원인(상수·타입 별칭). 함수 이름 검사에 걸리지 않으므로 따로 본다


@pytest.mark.parametrize("path", sorted(TEXTS))
def test_no_module_level_cause_names_in_knowledge(path):
    found = sorted(n for n in MODULE_LEVEL_CAUSES if re.search(rf"(?<![\w.]){n}(?!\w)", TEXTS[path]))
    assert not found, f"{path}: 원인 이름 노출 {found}"


@pytest.mark.parametrize("path", sorted(TEXTS))
def test_no_eval_artifacts_in_knowledge(path):
    for marker in ("scenarios.yaml", "expected_failures", "시나리오 0", "시나리오 1", "root_cause"):
        assert marker not in TEXTS[path], f"{path}: {marker}"
