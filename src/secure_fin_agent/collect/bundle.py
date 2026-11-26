"""망연계 시뮬레이션: 수집망 → 내부망 반출/반입.

수집망에서 모은 원천 데이터를 tar.gz 번들로 묶고 파일별 SHA-256을 manifest에 기록한다.
번들 전체 해시(<번들>.sha256)와 HMAC-SHA256 서명(<번들>.sig)을 함께 만든다.

반입 검증 (하나라도 실패하면 아무것도 쓰지 않고 거부)
1. 서명: 양쪽 망에 미리 나눠 둔 키로 HMAC을 다시 계산해 대조한다. 키가 없는 사람은 manifest와 해시를
   다시 계산해도 서명을 만들 수 없다 (해시만으로는 '손상·누락'은 잡아도 '위조'는 못 잡는다).
2. 번들 전체 해시 (전송 중 손상)
3. 경로: data/ 아래 상대경로만. 절대경로, '..', 빈 경로 조각('data//x'), '.', 역슬래시, NUL,
   중복 이름, 대소문자만 다른 이름(대소문자를 구분하지 않는 파일 시스템에서 덮어쓰기)을 거부한다.
4. manifest와 실제 파일 대조 (누락·추가·해시 불일치)
5. 기존 반입분과 충돌: 같은 경로에 내용이 다른 파일이 이미 있으면 거부한다 (조용히 덮어쓰지 않음).

반입은 파일 단위로 추가만 한다. 이전 반입분을 지우지 않는다.

키 파일: 환경변수 BUNDLE_HMAC_KEY_FILE (기본 ~/.config/secure-fin-agent/bundle.key, 권한 600).
실제 망연계에서는 키를 번들과 다른 경로(사전 배포)로 전달한다.

    python -m secure_fin_agent.collect.bundle keygen
    python -m secure_fin_agent.collect.bundle export data/raw data/outbox/bundle.tar.gz
    python -m secure_fin_agent.collect.bundle import data/outbox/bundle.tar.gz data/inbox
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sys
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

MANIFEST = "manifest.json"
DATA_PREFIX = "data/"
DEFAULT_KEY_FILE = Path.home() / ".config" / "secure-fin-agent" / "bundle.key"
_HEX64 = re.compile(r"[0-9a-f]{64}")


class BundleVerificationError(Exception):
    """반입 검증 실패. 이 예외가 나면 내부망에는 아무것도 반입되지 않는다."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _signature(key: bytes, bundle_sha256: str) -> str:
    return hmac.new(key, bundle_sha256.encode("ascii"), hashlib.sha256).hexdigest()


def key_file() -> Path:
    return Path(os.environ.get("BUNDLE_HMAC_KEY_FILE", DEFAULT_KEY_FILE)).expanduser()


def load_key(path: Path | None = None) -> bytes | None:
    path = path or key_file()
    if not path.exists():
        return None
    try:
        key = bytes.fromhex(path.read_text().strip())
    except ValueError:
        raise ValueError(f"서명 키 형식 오류 (16진수가 아님): {path}") from None
    if len(key) < 32:
        raise ValueError(f"서명 키가 너무 짧음 ({len(key)}바이트, 최소 32바이트)")
    return key


def generate_key(path: Path | None = None) -> Path:
    path = path or key_file()
    if path.exists():
        raise FileExistsError(f"이미 키가 있음: {path} (덮어쓰지 않음)")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_hex(32) + "\n")
    return path


def export_bundle(src_dir: Path, out_path: Path, key: bytes | None) -> Path:
    """src_dir의 모든 파일을 manifest와 함께 번들로 묶고, 전체 해시와 서명을 옆에 기록한다.

    key=None이면 서명 파일을 만들지 않는다 (테스트·키 미배포 상황). 그런 번들은 서명을 요구하는 반입에서 거부된다.
    """
    src_dir, out_path = Path(src_dir), Path(out_path)
    links = sorted(p for p in src_dir.rglob("*") if p.is_symlink())
    if links:
        # 링크를 따라가면 반출 대상 폴더 밖의 파일이 번들에 들어간다
        raise ValueError(f"심볼릭 링크는 반출하지 않음: {[str(p.relative_to(src_dir)) for p in links]}")
    files = sorted(p for p in src_dir.rglob("*") if p.is_file() and p.name != ".gitkeep")
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "file_count": len(files),
        "files": {p.relative_to(src_dir).as_posix(): _sha256_file(p) for p in files},
    }
    for rel in manifest["files"]:
        _safe_relpath(DATA_PREFIX + rel)  # 반입에서 거부될 이름은 반출 단계에서 먼저 막는다
    _check_collisions(list(manifest["files"]))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_path, "w:gz") as tar:
        for p in files:
            tar.add(p, arcname=DATA_PREFIX + p.relative_to(src_dir).as_posix(), recursive=False)
        raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        info = tarfile.TarInfo(MANIFEST)
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
    digest = _sha256_file(out_path)
    Path(f"{out_path}.sha256").write_text(f"{digest}  {out_path.name}\n")
    if key is not None:
        Path(f"{out_path}.sig").write_text(_signature(key, digest) + "\n")
    return out_path


def _safe_relpath(name: str) -> str:
    """번들 안 경로가 data/ 아래 정상 상대경로인지 확인하고 data/ 를 뗀 경로를 돌려준다.

    문자열을 자르지 않고 경로 조각을 하나씩 검사한다. 'data//etc/x' 처럼 빈 조각이 끼면
    문자열 자르기로는 '/etc/x'(절대경로)가 남는다 (적대적 검토에서 발견, 수정 전에는 반입 폴더 밖에 파일 생성).
    """
    if not name.startswith(DATA_PREFIX) or "\x00" in name or "\\" in name:
        raise BundleVerificationError(f"허용되지 않는 경로: {name!r}")
    parts = name.split("/")[1:]
    if not parts or any(p in ("", ".", "..") for p in parts) or PurePosixPath(name).is_absolute():
        raise BundleVerificationError(f"허용되지 않는 경로: {name!r}")
    return "/".join(parts)


def _check_collisions(rels: list[str]) -> None:
    seen: dict[str, str] = {}
    for rel in rels:
        folded = rel.casefold()
        if folded in seen:
            raise BundleVerificationError(f"이름 충돌 (중복이거나 대소문자만 다름): {seen[folded]!r}, {rel!r}")
        seen[folded] = rel


def _verify_sidecars(bundle_path: Path, key: bytes | None) -> None:
    sidecar = Path(f"{bundle_path}.sha256")
    if not sidecar.exists():
        raise BundleVerificationError("번들 전체 해시 파일(.sha256) 없음")
    fields = sidecar.read_text().split()
    if not fields or not _HEX64.fullmatch(fields[0]):
        raise BundleVerificationError("번들 전체 해시 파일 형식 오류")
    digest = _sha256_file(bundle_path)
    if not hmac.compare_digest(fields[0], digest):
        raise BundleVerificationError("번들 전체 해시 불일치")
    if key is None:
        return
    sig = Path(f"{bundle_path}.sig")
    if not sig.exists():
        raise BundleVerificationError("서명 파일(.sig) 없음")
    if not hmac.compare_digest(sig.read_text().strip(), _signature(key, digest)):
        raise BundleVerificationError("서명 불일치 (키가 다르거나 번들이 위조됨)")


def _read_manifest(tar: tarfile.TarFile) -> dict[str, str]:
    try:
        manifest = json.loads(tar.extractfile(MANIFEST).read())  # type: ignore[union-attr]
    except (KeyError, AttributeError, json.JSONDecodeError, UnicodeDecodeError) as e:
        raise BundleVerificationError("manifest 없음 또는 손상") from e
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str) and _HEX64.fullmatch(v)
                                              for k, v in files.items()):
        raise BundleVerificationError("manifest 형식 오류 (files는 경로 → SHA-256 사전이어야 함)")
    if manifest.get("file_count") != len(files):
        raise BundleVerificationError(f"manifest file_count {manifest.get('file_count')} ≠ 실제 항목 {len(files)}")
    return manifest


def import_bundle(bundle_path: Path, dest_dir: Path, key: bytes | None) -> dict:
    """번들을 검증한 뒤 dest_dir에 반입하고 manifest를 돌려준다. 검증 실패 시 BundleVerificationError.

    key가 있으면 서명을 반드시 확인한다. key=None은 서명 없이 손상·누락만 확인하는 모드이며,
    CLI에서는 --unsigned 를 명시해야만 쓸 수 있다.
    """
    bundle_path, dest_dir = Path(bundle_path), Path(dest_dir)
    _verify_sidecars(bundle_path, key)

    try:
        tar = tarfile.open(bundle_path, "r:gz")  # noqa: SIM115 — 여는 실패만 따로 검증 오류로 바꾸고 바로 with로 닫는다
    except (tarfile.TarError, OSError) as e:
        raise BundleVerificationError(f"번들을 열 수 없음: {type(e).__name__}") from e
    with tar:
        manifest = _read_manifest(tar)
        contents: dict[str, bytes] = {}
        for m in tar.getmembers():
            if m.name == MANIFEST:
                continue
            if not m.isfile():
                raise BundleVerificationError(f"일반 파일이 아닌 항목: {m.name!r}")
            rel = _safe_relpath(m.name)
            if rel in contents:
                raise BundleVerificationError(f"중복 항목: {m.name!r}")
            contents[rel] = tar.extractfile(m).read()  # type: ignore[union-attr]

    expected_files: dict[str, str] = manifest["files"]
    for rel in expected_files:
        _safe_relpath(DATA_PREFIX + rel)
    _check_collisions(list(contents))
    missing = sorted(set(expected_files) - set(contents))
    extra = sorted(set(contents) - set(expected_files))
    mismatched = sorted(r for r in expected_files.keys() & contents.keys()
                        if _sha256_bytes(contents[r]) != expected_files[r])
    if missing or extra or mismatched:
        raise BundleVerificationError(
            f"검증 실패 — 누락 {missing}, manifest에 없는 파일 {extra}, 해시 불일치 {mismatched}"
        )

    # 기존 반입분과 충돌 검사: 같은 내용이면 건너뛰고, 다른 내용이면 아무것도 쓰기 전에 거부한다.
    dest_root = dest_dir.resolve()
    to_write: dict[str, bytes] = {}
    for rel, data in contents.items():
        target = (dest_root / rel).resolve()
        if not target.is_relative_to(dest_root):  # 이중 방어: 경로 검사를 통과했더라도 폴더 밖이면 거부
            raise BundleVerificationError(f"반입 폴더 밖 경로: {rel!r}")
        if target.exists() or target.is_symlink():
            if target.is_symlink() or not target.is_file() or _sha256_file(target) != expected_files[rel]:
                raise BundleVerificationError(f"기존 반입분과 내용이 다름 (덮어쓰지 않음): {rel!r}")
            continue
        to_write[rel] = data

    # 검증을 모두 통과한 뒤에만 쓴다. 파일마다 같은 폴더의 임시 파일에 쓰고 원자적으로 이름을 바꾼다.
    for rel, data in to_write.items():
        target = dest_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            tmp.write(data)
        os.replace(tmp.name, target)
    return {**manifest, "written": len(to_write), "skipped_identical": len(contents) - len(to_write)}


def main(argv: list[str]) -> int:
    unsigned = "--unsigned" in argv
    args = [a for a in argv if a != "--unsigned"]
    if args == ["keygen"]:
        try:
            print(f"서명 키 생성: {generate_key()} (권한 600). 반입 쪽에는 번들과 다른 경로로 전달할 것")
        except FileExistsError as e:
            print(e, file=sys.stderr)
            return 1
        return 0
    if len(args) != 3 or args[0] not in {"export", "import"}:
        print(__doc__)
        return 2
    cmd, a, b = args
    try:
        key = None if unsigned else load_key()
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    if key is None and not unsigned:
        print(f"서명 키 없음: {key_file()} — 'keygen'으로 만들거나, 서명 없이 진행하려면 --unsigned 를 명시",
              file=sys.stderr)
        return 1
    if unsigned:
        print("경고: 서명 없이 진행 (손상·누락만 확인, 위조는 탐지 못함)", file=sys.stderr)
    if cmd == "export":
        out = export_bundle(Path(a), Path(b), key)
        print(f"반출 번들 생성: {out}" + ("" if key is None else " (+ .sha256, .sig)"))
        return 0
    try:
        manifest = import_bundle(Path(a), Path(b), key)
    except BundleVerificationError as e:
        print(f"반입 거부: {e}", file=sys.stderr)
        return 1
    print(f"반입 완료: 파일 {manifest['file_count']}개 (새로 씀 {manifest['written']}, "
          f"동일해서 건너뜀 {manifest['skipped_identical']}) → {b}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
