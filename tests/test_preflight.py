"""측정 전 관문 테스트. 임시 git 저장소에서 돈다."""
import subprocess

import pytest
import yaml

from secure_fin_agent.eval import preflight


@pytest.fixture
def repo(tmp_path, monkeypatch):
    def git(*a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", *a], cwd=tmp_path, check=True,
                       capture_output=True)
    git("init", "-q")
    (tmp_path / "labels.yaml").write_text("q: 1\n")
    (tmp_path / "eval" / "reviews").mkdir(parents=True)
    (tmp_path / "data" / "out").mkdir(parents=True)
    git("add", "-A")
    git("commit", "-q", "-m", "init")
    monkeypatch.setattr(preflight, "PROJECT_ROOT", tmp_path)
    return tmp_path, git


def _review(root, target, **over):
    rec = {"targets": {"labels.yaml": preflight.sha256(target)}, "verdict": "approved",
           "checklist": {k: "확인함" for k in preflight.CHECKLIST}}
    rec.update(over)
    (root / "eval" / "reviews" / "r.yaml").write_text(yaml.safe_dump(rec, allow_unicode=True))


def test_uncommitted_changes_block_measurement(repo):
    root, _ = repo
    (root / "labels.yaml").write_text("q: 2\n")
    with pytest.raises(preflight.PreflightError, match="미커밋"):
        preflight.require_committed(["data/out"])


def test_results_dir_is_ignored(repo):
    root, _ = repo
    (root / "data" / "out" / "r.json").write_text("{}")
    preflight.require_committed(["data/out"])


def test_missing_review_blocks(repo):
    root, _ = repo
    with pytest.raises(preflight.PreflightError, match="설계 검토 기록이 없음"):
        preflight.find_review([root / "labels.yaml"], root / "eval" / "reviews")


def test_review_must_match_current_hash(repo):
    root, _ = repo
    _review(root, root / "labels.yaml")
    assert preflight.find_review([root / "labels.yaml"], root / "eval" / "reviews").name == "r.yaml"
    (root / "labels.yaml").write_text("q: 3\n")  # 검토 후 정답이 바뀌면 다시 검토해야 한다
    with pytest.raises(preflight.PreflightError):
        preflight.find_review([root / "labels.yaml"], root / "eval" / "reviews")


@pytest.mark.parametrize("over,msg", [({"verdict": "changes_requested"}, "approved"),
                                      ({"checklist": {"equal_budget": "확인함"}}, "점검표")])
def test_review_needs_approval_and_full_checklist(repo, over, msg):
    root, _ = repo
    _review(root, root / "labels.yaml", **over)
    with pytest.raises(preflight.PreflightError, match=msg):
        preflight.find_review([root / "labels.yaml"], root / "eval" / "reviews")


def test_exploratory_skips_gate_and_is_marked(repo):
    root, _ = repo
    (root / "labels.yaml").write_text("dirty\n")
    assert preflight.check([root / "labels.yaml"], ["data/out"], exploratory=True) == {"exploratory": True}
