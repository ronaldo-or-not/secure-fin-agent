"""망연계 반출/반입 테스트.

공격 시나리오는 적대적 검토(Day 4)에서 실제로 재현된 것들을 회귀 테스트로 옮겼다.
공격자는 번들 내용·manifest·.sha256을 모두 다시 계산할 수 있다고 가정한다 (서명 키만 없음).
"""
import hashlib
import io
import json
import os
import tarfile
from pathlib import Path

import pytest

from secure_fin_agent.collect.bundle import (
    BundleVerificationError,
    export_bundle,
    generate_key,
    import_bundle,
    load_key,
    main,
)

KEY = bytes(range(32))
OTHER_KEY = bytes(range(1, 33))


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


@pytest.fixture
def raw_dir(tmp_path):
    src = tmp_path / "raw"
    (src / "law").mkdir(parents=True)
    (src / "law" / "법인세법.xml").write_text("<law>제1조</law>", encoding="utf-8")
    (src / "fred.json").write_text('{"DFF": []}')
    return src


def forge(path: Path, files: dict[str, bytes], manifest=None, *, sidecar=True) -> Path:
    """임의 멤버로 번들을 만들고 manifest와 .sha256까지 공격자가 다시 계산한다 (.sig는 못 만듦)."""
    if manifest is None:
        mf = {k.removeprefix("data/"): sha(v) for k, v in files.items()}
        manifest = {"file_count": len(mf), "files": mf}
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        raw = json.dumps(manifest).encode() if not isinstance(manifest, bytes) else manifest
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
    if sidecar:
        Path(f"{path}.sha256").write_text(f"{sha(path.read_bytes())}  {path.name}\n")
    return path


# ── 정상 동작 ──────────────────────────────────────────────

def test_roundtrip_signed(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "out" / "b.tar.gz", KEY)
    manifest = import_bundle(bundle, tmp_path / "inbox", KEY)
    assert (manifest["file_count"], manifest["written"]) == (2, 2)
    assert (tmp_path / "inbox" / "law" / "법인세법.xml").read_text(encoding="utf-8") == "<law>제1조</law>"


def test_reimport_same_bundle_is_idempotent(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "b.tar.gz", KEY)
    import_bundle(bundle, tmp_path / "inbox", KEY)
    again = import_bundle(bundle, tmp_path / "inbox", KEY)
    assert (again["written"], again["skipped_identical"]) == (0, 2)


def test_import_keeps_previous_files(raw_dir, tmp_path):
    # 수정 전: 번들 최상위 폴더(law/)를 통째로 지우고 옮겨서 이전 반입분이 사라졌다
    dest = tmp_path / "inbox"
    (dest / "law").mkdir(parents=True)
    (dest / "law" / "old.xml").write_text("이전 반입분")
    import_bundle(export_bundle(raw_dir, tmp_path / "b.tar.gz", KEY), dest, KEY)
    assert (dest / "law" / "old.xml").read_text() == "이전 반입분"
    assert (dest / "law" / "법인세법.xml").exists()


def test_conflicting_existing_file_rejects_whole_import(raw_dir, tmp_path):
    dest = tmp_path / "inbox"
    dest.mkdir()
    (dest / "fred.json").write_text("다른 내용")
    with pytest.raises(BundleVerificationError, match="기존 반입분과 내용이 다름"):
        import_bundle(export_bundle(raw_dir, tmp_path / "b.tar.gz", KEY), dest, KEY)
    assert (dest / "fred.json").read_text() == "다른 내용"
    assert not (dest / "law").exists()  # 충돌이 하나라도 있으면 아무것도 쓰지 않는다


# ── 서명·해시 ──────────────────────────────────────────────

def test_rejects_forged_bundle_with_recomputed_hashes(raw_dir, tmp_path):
    # 수정 전: 내용을 바꾸고 manifest·.sha256을 다시 계산하면 그대로 반입됐다
    export_bundle(raw_dir, tmp_path / "b.tar.gz", KEY)
    forged = forge(tmp_path / "b.tar.gz", {"data/law/법인세법.xml": "<law>위조</law>".encode()})
    with pytest.raises(BundleVerificationError, match="서명 불일치"):
        import_bundle(forged, tmp_path / "inbox", KEY)
    assert not (tmp_path / "inbox").exists()


def test_rejects_wrong_key(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "b.tar.gz", OTHER_KEY)
    with pytest.raises(BundleVerificationError, match="서명 불일치"):
        import_bundle(bundle, tmp_path / "inbox", KEY)


def test_rejects_missing_signature(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "b.tar.gz", None)
    with pytest.raises(BundleVerificationError, match=r"서명 파일\(.sig\) 없음"):
        import_bundle(bundle, tmp_path / "inbox", KEY)


def test_rejects_missing_or_empty_sidecar(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "b.tar.gz", KEY)
    sidecar = Path(f"{bundle}.sha256")
    sidecar.write_text("")
    with pytest.raises(BundleVerificationError, match="형식 오류"):
        import_bundle(bundle, tmp_path / "inbox", KEY)
    sidecar.unlink()
    with pytest.raises(BundleVerificationError, match="해시 파일"):
        import_bundle(bundle, tmp_path / "inbox", KEY)


def test_rejects_corrupted_bundle(raw_dir, tmp_path):
    bundle = export_bundle(raw_dir, tmp_path / "b.tar.gz", KEY)
    with bundle.open("ab") as f:
        f.write(b"x")
    with pytest.raises(BundleVerificationError, match="번들 전체 해시 불일치"):
        import_bundle(bundle, tmp_path / "inbox", KEY)


# ── manifest 대조 (서명 없는 모드에서도 동작해야 함) ─────────────

def test_rejects_modified_file(tmp_path):
    bad = forge(tmp_path / "bad.tar.gz", {"data/fred.json": b"[999]"},
                {"file_count": 1, "files": {"fred.json": sha(b"[]")}})
    with pytest.raises(BundleVerificationError, match="해시 불일치"):
        import_bundle(bad, tmp_path / "inbox", None)
    assert not (tmp_path / "inbox").exists()


def test_rejects_extra_and_missing_file(tmp_path):
    bad = forge(tmp_path / "bad.tar.gz", {"data/a": b"a", "data/evil.sh": b"x"},
                {"file_count": 2, "files": {"a": sha(b"a"), "b": sha(b"b")}})
    with pytest.raises(BundleVerificationError, match=r"누락 \['b'\].*manifest에 없는 파일 \['evil.sh'\]"):
        import_bundle(bad, tmp_path / "inbox", None)


@pytest.mark.parametrize("manifest", [b"[]", b"not json", {"files": []}, {"files": {"a": "zz"}, "file_count": 1},
                                      {"files": {"a": sha(b"a")}, "file_count": 5}])
def test_rejects_malformed_manifest(tmp_path, manifest):
    # 수정 전: manifest가 list면 AttributeError로 죽었다 (검증 오류가 아닌 예외)
    bad = forge(tmp_path / "bad.tar.gz", {"data/a": b"a"}, manifest)
    with pytest.raises(BundleVerificationError, match="manifest"):
        import_bundle(bad, tmp_path / "inbox", None)


# ── 경로 조작 ──────────────────────────────────────────────

def test_rejects_absolute_path_via_empty_segment(tmp_path):
    # 수정 전 실제로 뚫린 공격: 'data//<절대경로>' → 문자열 자르기 후 절대경로가 되어 반입 폴더 밖에 파일 생성
    outside = tmp_path / "OUTSIDE" / "pwned.txt"
    name = "data/" + str(outside)
    bad = forge(tmp_path / "bad.tar.gz", {name: b"x"}, {"file_count": 1, "files": {str(outside): sha(b"x")}})
    with pytest.raises(BundleVerificationError, match="허용되지 않는 경로"):
        import_bundle(bad, tmp_path / "inbox", None)
    assert not outside.exists()


@pytest.mark.parametrize("name", ["data/../../escape.txt", "data/./a", "data/a//b", "data/", "/data/a",
                                  "data/a\\..\\b", "data/a\x00b", "other/a"])
def test_rejects_unsafe_paths(tmp_path, name):
    bad = forge(tmp_path / "bad.tar.gz", {name: b"x"})
    with pytest.raises(BundleVerificationError):
        import_bundle(bad, tmp_path / "inbox", None)
    assert not (tmp_path / "escape.txt").exists()


def test_rejects_case_only_collision(tmp_path):
    # 대소문자를 구분하지 않는 파일 시스템(macOS 기본)에서는 한 파일이 다른 파일을 덮어쓴다
    bad = forge(tmp_path / "bad.tar.gz", {"data/Rate.json": b"1385", "data/rate.json": b"13.85"})
    with pytest.raises(BundleVerificationError, match="이름 충돌"):
        import_bundle(bad, tmp_path / "inbox", None)


def test_rejects_duplicate_member(tmp_path):
    p = tmp_path / "dup.tar.gz"
    with tarfile.open(p, "w:gz") as tar:
        for data in (b"good", b"evil"):
            info = tarfile.TarInfo("data/a")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        raw = json.dumps({"file_count": 1, "files": {"a": sha(b"evil")}}).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
    Path(f"{p}.sha256").write_text(sha(p.read_bytes()))
    with pytest.raises(BundleVerificationError, match="중복"):
        import_bundle(p, tmp_path / "inbox", None)


def test_export_refuses_symlinks(raw_dir, tmp_path):
    # 수정 전: 링크를 따라가 반출 폴더 밖 파일이 번들에 들어갔다
    secret = tmp_path / "secret.txt"
    secret.write_text("수집망 비밀")
    os.symlink(secret, raw_dir / "link.txt")
    with pytest.raises(ValueError, match="심볼릭 링크"):
        export_bundle(raw_dir, tmp_path / "b.tar.gz", KEY)


def test_import_refuses_symlink_in_destination(raw_dir, tmp_path):
    dest = tmp_path / "inbox"
    dest.mkdir()
    os.symlink(tmp_path / "elsewhere.json", dest / "fred.json")  # 링크를 따라 폴더 밖에 쓰게 만드는 시도
    with pytest.raises(BundleVerificationError, match="반입 폴더 밖"):
        import_bundle(export_bundle(raw_dir, tmp_path / "b.tar.gz", KEY), dest, KEY)
    assert not (tmp_path / "elsewhere.json").exists()


# ── 키 관리 ───────────────────────────────────────────────

def test_keygen_creates_private_file_and_never_overwrites(tmp_path):
    path = generate_key(tmp_path / "k" / "bundle.key")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert len(load_key(path)) == 32
    with pytest.raises(FileExistsError):
        generate_key(path)


def test_short_key_rejected(tmp_path):
    p = tmp_path / "short.key"
    p.write_text("abcd")
    with pytest.raises(ValueError, match="너무 짧음"):
        load_key(p)


def test_short_or_non_hex_key_rejected(tmp_path):
    p = tmp_path / "bad.key"
    p.write_text("zz")
    with pytest.raises(ValueError, match="형식 오류"):
        load_key(p)


# ── CLI ──────────────────────────────────────────────────

def test_cli_requires_key_or_explicit_unsigned(raw_dir, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BUNDLE_HMAC_KEY_FILE", str(tmp_path / "none.key"))
    assert main(["export", str(raw_dir), str(tmp_path / "b.tar.gz")]) == 1
    assert "서명 키 없음" in capsys.readouterr().err
    assert main(["export", str(raw_dir), str(tmp_path / "b.tar.gz"), "--unsigned"]) == 0
    assert not Path(f"{tmp_path / 'b.tar.gz'}.sig").exists()


def test_cli_signed_roundtrip_and_reject(raw_dir, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BUNDLE_HMAC_KEY_FILE", str(tmp_path / "k" / "bundle.key"))
    assert main(["keygen"]) == 0
    b = str(tmp_path / "b.tar.gz")
    assert main(["export", str(raw_dir), b]) == 0
    assert main(["import", b, str(tmp_path / "inbox")]) == 0
    Path(f"{b}.sig").write_text("0" * 64)
    assert main(["import", b, str(tmp_path / "inbox2")]) == 1
    assert "서명 불일치" in capsys.readouterr().err


def test_cli_bad_key_file_is_clean_error(raw_dir, tmp_path, monkeypatch, capsys):
    bad = tmp_path / "bad.key"
    bad.write_text("zz")
    monkeypatch.setenv("BUNDLE_HMAC_KEY_FILE", str(bad))
    assert main(["export", str(raw_dir), str(tmp_path / "b.tar.gz")]) == 1
    assert "형식 오류" in capsys.readouterr().err
