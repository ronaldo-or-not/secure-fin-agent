import io
import tarfile

import pytest

from secure_fin_agent.collect.bundle import BundleVerificationError, export_bundle, import_bundle


@pytest.fixture
def raw_dir(tmp_path):
    src = tmp_path / "raw"
    (src / "law").mkdir(parents=True)
    (src / "law" / "법인세법.xml").write_text("<law>제1조</law>", encoding="utf-8")
    (src / "fred.json").write_text('{"DFF": []}')
    return src


def _rewrite(bundle, out, *, replace=None, add=None):
    """번들을 복사하면서 특정 파일 내용을 바꾸거나 파일을 추가한다 (변조 시뮬레이션)."""
    with tarfile.open(bundle, "r:gz") as src, tarfile.open(out, "w:gz") as dst:
        for m in src.getmembers():
            data = src.extractfile(m).read()
            if replace and m.name == replace[0]:
                data = replace[1]
            info = tarfile.TarInfo(m.name)
            info.size = len(data)
            dst.addfile(info, io.BytesIO(data))
        if add:
            info = tarfile.TarInfo(add[0])
            info.size = len(add[1])
            dst.addfile(info, io.BytesIO(add[1]))
    return out


def test_roundtrip(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "out" / "b.tar.gz")
    manifest = import_bundle(bundle, tmp_path / "inbox")
    assert manifest["file_count"] == 2
    assert (tmp_path / "inbox" / "law" / "법인세법.xml").read_text(encoding="utf-8") == "<law>제1조</law>"


def test_rejects_tampered_bundle_hash(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "b.tar.gz")
    with bundle.open("ab") as f:
        f.write(b"x")
    with pytest.raises(BundleVerificationError, match="번들 전체 해시"):
        import_bundle(bundle, tmp_path / "inbox")


def test_rejects_modified_file(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "b.tar.gz")
    bad = _rewrite(bundle, tmp_path / "bad.tar.gz", replace=("data/fred.json", b'{"DFF": [999]}'))
    with pytest.raises(BundleVerificationError, match="해시 불일치"):
        import_bundle(bad, tmp_path / "inbox")
    assert not (tmp_path / "inbox" / "fred.json").exists()


def test_rejects_extra_file(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "b.tar.gz")
    bad = _rewrite(bundle, tmp_path / "bad.tar.gz", add=("data/evil.sh", b"rm -rf /"))
    with pytest.raises(BundleVerificationError, match="manifest에 없는 파일"):
        import_bundle(bad, tmp_path / "inbox")


def test_rejects_path_traversal(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "b.tar.gz")
    bad = _rewrite(bundle, tmp_path / "bad.tar.gz", add=("data/../../escape.txt", b"x"))
    with pytest.raises(BundleVerificationError, match="허용되지 않는 경로"):
        import_bundle(bad, tmp_path / "inbox")
    assert not (tmp_path / "escape.txt").exists()
