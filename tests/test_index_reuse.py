"""Day 20: 임베딩 모델을 프로세스 안에서 한 번만 올린다 (agent.run.build_search). 모델은 가짜로 바꿔 올리는 횟수만 센다."""
import numpy as np
import pytest

from secure_fin_agent.agent import run
from secure_fin_agent.eval import incidents


class CountingEncoder:
    revision, max_seq_length = "fake-rev", 512
    loads = 0

    def __init__(self):
        CountingEncoder.loads += 1

    def __call__(self, texts):
        return np.array([[t.count(ch) for ch in "환율이체한도세수료"] for t in texts], dtype=float) + 1e-3


@pytest.fixture
def fake_model(monkeypatch, tmp_path):
    from secure_fin_agent.retrieval import embed

    CountingEncoder.loads = 0
    run._shared_encoder.cache_clear()
    monkeypatch.setattr(embed, "sentence_transformer_encoder", lambda name: CountingEncoder())
    monkeypatch.setenv("SFA_EMBED_CACHE", str(tmp_path / "cache"))
    yield
    run._shared_encoder.cache_clear()


def test_encoder_is_loaded_once_and_results_are_the_same(fake_model, tmp_path):
    a = incidents.prepare("01", tmp_path / "a")
    b = incidents.prepare("02", tmp_path / "b")
    _, stats_a = run.build_search(a, "vector")
    idx_b, _ = run.build_search(b, "vector")
    assert CountingEncoder.loads == 1 and "encoder_seconds" in stats_a
    fresh, _ = run.build_search(b, "vector", reuse_encoder=False)     # 예전 방식: 매번 올림
    assert CountingEncoder.loads == 2
    q = "이체 한도 초과"
    assert idx_b.search_code(q, 5) == fresh.search_code(q, 5)


def test_bm25_does_not_load_a_model(fake_model, tmp_path):
    run.build_search(incidents.prepare("01", tmp_path / "a"), "bm25")
    assert CountingEncoder.loads == 0
