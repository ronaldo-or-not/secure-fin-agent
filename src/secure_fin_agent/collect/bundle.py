"""망연계 시뮬레이션: 수집망 → 내부망 반출/반입.

수집망에서 모은 원천 데이터를 tar.gz 번들로 묶고 파일별 SHA-256을 manifest에 기록한다.
내부망은 반입할 때 manifest와 실제 해시를 대조해서 변조·누락·추가 파일·경로 조작이 있으면
아무것도 반입하지 않고 거부한다.

    python -m secure_fin_agent.collect.bundle export data/raw data/outbox/bundle.tar.gz
    python -m secure_fin_agent.collect.bundle import data/outbox/bundle.tar.gz data/inbox
"""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

MANIFEST = "manifest.json"
DATA_PREFIX = "data/"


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


def export_bundle(src_dir: Path, out_path: Path) -> Path:
    """src_dir의 모든 파일을 manifest와 함께 번들로 묶는다. 번들 자체 해시는 <번들>.sha256에 기록."""
    src_dir, out_path = Path(src_dir), Path(out_path)
    files = sorted(p for p in src_dir.rglob("*") if p.is_file() and p.name != ".gitkeep")
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "file_count": len(files),
        "files": {p.relative_to(src_dir).as_posix(): _sha256_file(p) for p in files},
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_path, "w:gz") as tar:
        for p in files:
            tar.add(p, arcname=DATA_PREFIX + p.relative_to(src_dir).as_posix(), recursive=False)
        raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        info = tarfile.TarInfo(MANIFEST)
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
    Path(f"{out_path}.sha256").write_text(f"{_sha256_file(out_path)}  {out_path.name}\n")
    return out_path


def _safe_relpath(name: str) -> str:
    """번들 안 경로가 data/ 아래 상대경로인지 확인 (경로 조작·tar slip 방지)."""
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or not name.startswith(DATA_PREFIX):
        raise BundleVerificationError(f"허용되지 않는 경로: {name}")
    rel = name[len(DATA_PREFIX):]
    if not rel:
        raise BundleVerificationError(f"빈 경로: {name}")
    return rel


def import_bundle(bundle_path: Path, dest_dir: Path) -> dict:
    """번들을 검증한 뒤 dest_dir에 반입하고 manifest를 돌려준다. 검증 실패 시 BundleVerificationError."""
    bundle_path, dest_dir = Path(bundle_path), Path(dest_dir)

    sidecar = Path(f"{bundle_path}.sha256")
    if sidecar.exists():
        expected = sidecar.read_text().split()[0]
        if expected != _sha256_file(bundle_path):
            raise BundleVerificationError("번들 전체 해시 불일치")

    with tarfile.open(bundle_path, "r:gz") as tar:
        members = tar.getmembers()
        try:
            manifest = json.loads(tar.extractfile(MANIFEST).read())  # type: ignore[union-attr]
        except (KeyError, AttributeError, json.JSONDecodeError) as e:
            raise BundleVerificationError("manifest 없음 또는 손상") from e

        contents: dict[str, bytes] = {}
        for m in members:
            if m.name == MANIFEST:
                continue
            if not m.isfile():
                raise BundleVerificationError(f"일반 파일이 아닌 항목: {m.name}")
            rel = _safe_relpath(m.name)
            contents[rel] = tar.extractfile(m).read()  # type: ignore[union-attr]

    expected_files: dict[str, str] = manifest.get("files", {})
    missing = sorted(set(expected_files) - set(contents))
    extra = sorted(set(contents) - set(expected_files))
    mismatched = sorted(r for r in expected_files.keys() & contents.keys()
                        if _sha256_bytes(contents[r]) != expected_files[r])
    if missing or extra or mismatched:
        raise BundleVerificationError(
            f"검증 실패 — 누락 {missing}, manifest에 없는 파일 {extra}, 해시 불일치 {mismatched}"
        )

    # 검증을 모두 통과한 뒤에만 임시 폴더에 쓰고 한 번에 옮긴다.
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest_dir) as tmp:
        staging = Path(tmp)
        for rel, data in contents.items():
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        for item in staging.iterdir():
            final = dest_dir / item.name
            if final.exists():
                shutil.rmtree(final) if final.is_dir() else final.unlink()
            shutil.move(str(item), final)
    return manifest


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] not in {"export", "import"}:
        print(__doc__)
        return 2
    cmd, a, b = argv
    if cmd == "export":
        out = export_bundle(Path(a), Path(b))
        print(f"반출 번들 생성: {out}")
        return 0
    try:
        manifest = import_bundle(Path(a), Path(b))
    except BundleVerificationError as e:
        print(f"반입 거부: {e}", file=sys.stderr)
        return 1
    print(f"반입 완료: 파일 {manifest['file_count']}개 → {b}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
