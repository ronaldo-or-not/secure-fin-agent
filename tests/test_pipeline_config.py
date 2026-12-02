"""2주차 파이프라인 설정 검사: 공용 서버 수칙(localhost 포트, 버전 고정, 서버 폴더 미연결)과 비밀값 보호."""
import re
from pathlib import Path

import pytest
import yaml

from secure_fin_agent.config import PROJECT_ROOT

COMPOSE = yaml.safe_load((PROJECT_ROOT / "docker" / "compose.pipeline.yaml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]


def test_images_are_pinned():
    for name, svc in SERVICES.items():
        if "build" in svc:  # 직접 빌드하는 이미지는 Dockerfile 쪽에서 버전을 고정한다 (아래 테스트)
            continue
        image = svc["image"]
        assert ":" in image and not image.endswith((":latest", ":stable")), f"{name}: 버전 고정 필요 ({image})"
        assert re.search(r":\d+\.\d+", image), f"{name}: 숫자 버전으로 고정 ({image})"


def test_ports_bind_to_localhost_only():
    for name, svc in SERVICES.items():
        for port in svc.get("ports", []):
            assert port.startswith("127.0.0.1:"), f"{name}: 공용 서버에서 외부에 포트를 열면 안 됨 ({port})"


def test_only_proxy_is_reachable_and_services_cannot_go_out():
    # Day 8: 일반 브리지 네트워크라 n8n 컨테이너가 외부 인터넷에 접속됐다. 서비스는 외부 차단 네트워크에만 둔다
    assert COMPOSE["networks"]["internal"]["internal"] is True
    for name, svc in SERVICES.items():
        if name == "proxy":
            assert set(svc["networks"]) == {"internal", "edge"}
            continue
        assert svc["networks"] == ["internal"], f"{name}: 내부 네트워크에만 있어야 함"
        assert not svc.get("ports"), f"{name}: 포트는 proxy만 연다"


def test_built_image_pins_packages():
    dockerfile = (PROJECT_ROOT / "docker" / "orchestrator.Dockerfile").read_text()
    assert re.search(r"^FROM python:\d+\.\d+\.\d+-slim", dockerfile, re.MULTILINE)
    for pkg in ("fastapi", "uvicorn", "redis", "pydantic"):
        assert re.search(rf"{pkg}==\d", dockerfile), f"{pkg} 버전 고정 필요"
    assert "USER app" in dockerfile  # root로 실행하지 않는다


def test_no_host_directories_mounted():
    # docker 그룹은 사실상 root 권한이라, 서버 폴더(홈·/etc 등)를 컨테이너에 연결하지 않는다
    for name, svc in SERVICES.items():
        for vol in svc.get("volumes", []):
            source = vol.split(":")[0]
            assert not source.startswith(("/", ".", "~")), f"{name}: 서버 폴더 연결 금지 ({vol})"


def test_secrets_come_from_env_file_not_compose():
    text = (PROJECT_ROOT / "docker" / "compose.pipeline.yaml").read_text(encoding="utf-8")
    for key in ("MM_DB_PASSWORD", "N8N_ENCRYPTION_KEY", "REDIS_PASSWORD", "REDIS_API_PASSWORD", "REDIS_RUNNER_PASSWORD",
                "REDIS_DEPLOYER_PASSWORD", "API_TOKEN"):
        assert "${" + key in text  # 값이 아니라 변수로만
    assert not re.search(r"PASSWORD:\s*[\"']?[A-Za-z0-9]{8,}", text.replace("${", ""))


def test_no_secret_in_command_line():
    # 명령줄 인자는 호스트 `ps`에 모든 사용자에게 보인다 (Day 9 검토: Redis --requirepass)
    for name, svc in SERVICES.items():
        for part in (svc.get("command") or []) + (svc.get("entrypoint") or []):
            assert "${" not in str(part), f"{name}: 명령줄에 비밀값 변수 ({part})"
    assert "user ops on >${REDIS_PASSWORD" in COMPOSE["configs"]["redis_conf"]["content"]   # 비밀번호는 설정 파일로


def test_api_not_exposed_on_host_and_requires_token():
    # 같은 서버의 다른 사용자도 127.0.0.1에 접근할 수 있다 → 접수 API는 호스트 포트 없음 + 토큰.
    # 단 호스트 포트가 없어도 호스트에서 컨테이너 IP로는 닿는다 (Day 19 검토, 서버 확인) → 지키는 것은 토큰(콜백은 출발지 확인)
    exposed = " ".join(SERVICES["proxy"]["ports"]) + COMPOSE["configs"]["proxy_conf"]["content"]
    assert "api:8000" not in exposed and "11540" not in exposed
    assert "API_TOKEN" in SERVICES["api"]["environment"]


def test_shared_server_resource_limits():
    for name, svc in SERVICES.items():
        assert svc.get("mem_limit"), f"{name}: 메모리 상한 없음"
        assert svc.get("pids_limit"), f"{name}: 프로세스 수 상한 없음"
        assert "no-new-privileges:true" in svc.get("security_opt", []), f"{name}: 권한 상승 금지 없음"
    conf = COMPOSE["configs"]["redis_conf"]["content"]
    assert "maxmemory " in conf and "maxmemory-policy noeviction" in conf  # 가득 차면 쓰기 거부 (장애 기록을 지우지 않음)


def test_secret_file_is_gitignored_and_not_synced():
    assert ".env.pipeline" in (PROJECT_ROOT / ".gitignore").read_text().splitlines()
    make = (PROJECT_ROOT / "Makefile").read_text()
    # rsync --delete가 서버에만 있는 비밀 파일을 지우지 않게 (지우면 DB 비밀번호를 잃음)
    sync = make[make.index("sync-server:"):].split("\n\n")[0]
    assert "--exclude .env.pipeline" in sync
    assert "--exclude 'data/index/embeddings'" in sync  # 서버에서 만든 임베딩 캐시 (Mac에는 없음)
    assert "--filter 'protect data/eval/**'" in sync     # 서버에서 만든 측정 결과 (Day 10에 한 번 지워짐)


def test_telemetry_off_for_closed_network():
    n8n = SERVICES["n8n"]["environment"]
    mm = SERVICES["mattermost"]["environment"]
    assert n8n["N8N_DIAGNOSTICS_ENABLED"] == "false" and n8n["N8N_VERSION_NOTIFICATIONS_ENABLED"] == "false"
    assert mm["MM_LOGSETTINGS_ENABLEDIAGNOSTICS"] == "false"


def test_workflows_contain_no_secrets():
    # 흐름 파일은 git에 올라간다. 토큰·웹훅 URL·비밀번호가 들어가면 안 되고, 자격 증명은 이름으로만 참조한다
    import json
    for path in (PROJECT_ROOT / "n8n" / "workflows").glob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert "Bearer " not in text and "/hooks/" not in text, path.name
        assert not re.search(r"[a-z0-9]{26}", text.replace("__MM_CHANNEL_ID__", "")), f"{path.name}: 토큰처럼 보이는 값"
        wf = json.loads(text)
        for node in wf["nodes"]:
            for cred in node.get("credentials", {}).values():
                assert set(cred) <= {"id", "name"}, f"{path.name}: 자격 증명은 참조만"


def test_containers_drop_capabilities_and_mostly_run_read_only():
    # Day 12: Day 8·9 검토에서 미룬 것. 권한은 전부 빼고 시작에 필요한 것만 되돌린다
    allowed_caps = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"}
    for name, svc in SERVICES.items():
        assert svc["cap_drop"] == ["ALL"], name
        assert set(svc.get("cap_add", [])) <= allowed_caps, name
    for name in ("api", "n8n"):
        assert SERVICES[name]["read_only"] is True, name
    for name, svc in SERVICES.items():   # Compose configs(content)는 읽기 전용 컨테이너에 넣을 수 없다 (서버에서 확인)
        assert not (svc.get("read_only") and svc.get("configs")), name
    assert not SERVICES["api"].get("cap_add") and not SERVICES["mattermost"].get("cap_add")


def test_proxy_resolves_upstreams_per_connection():
    # 시작 때 한 번만 찾으면 컨테이너를 다시 만들었을 때(IP 변경) 프록시가 옛 주소로 보냈다
    conf = COMPOSE["configs"]["proxy_conf"]["content"]
    assert "resolver 127.0.0.11" in conf and "proxy_pass $$sfa_upstream;" in conf
    assert not re.search(r"proxy_pass [a-z]+:\d+;", conf)


def test_button_secret_is_required_by_the_api():
    assert "ACTION_SECRET:?" in SERVICES["api"]["environment"]["ACTION_SECRET"]


def test_deploy_and_audit_secrets_go_only_to_the_api():
    # Day 13: 배포 토큰은 반영 주체(접수 API)에만. n8n이 가지면 버튼 흐름에서 반영까지 할 수 있다
    env = SERVICES["api"]["environment"]
    assert "DEPLOY_TOKEN:?" in env["DEPLOY_TOKEN"] and "AUDIT_SECRET:?" in env["AUDIT_SECRET"]
    assert env["AUDIT_ANCHOR"].startswith("/var/lib/sfa-audit/") and "audit_anchor:/var/lib/sfa-audit" in SERVICES["api"]["volumes"]
    for name, svc in SERVICES.items():
        if name != "api":
            assert "DEPLOY_TOKEN" not in str(svc.get("environment", "")), name
    runner = (PROJECT_ROOT / "src" / "secure_fin_agent" / "orchestrator" / "runner.py").read_text(encoding="utf-8")
    # 실행기(Agent)는 필요한 키만 메모리에 남긴다. 같은 파일이라 파일 자체는 같은 OS 사용자가 읽을 수 있다 (문서의 한계)
    assert 'env["AUDIT_SECRET"]' in runner and "DEPLOY_TOKEN" not in runner and "if k in wanted" in runner
    secrets = (PROJECT_ROOT / "scripts" / "pipeline_secrets.sh").read_text(encoding="utf-8")
    assert "gen DEPLOY_TOKEN 32" in secrets and "gen AUDIT_SECRET 32" in secrets


def test_server_result_folders_survive_sync():
    # Day 10(data/eval)과 Day 12(data/pipeline): sync-server의 --delete가 서버에서 만든 기록을 지웠다
    make = (PROJECT_ROOT / "Makefile").read_text(encoding="utf-8")
    sync = make[make.index("sync-server:"):make.index("fetch-results:")]
    for folder in ("data/eval", "data/pipeline"):
        assert f"--filter 'protect {folder}/**'" in sync, folder
        assert f"secure-fin-agent/{folder}/ ./{folder}/" in make, f"fetch-results가 {folder}를 가져와야 함"


def _acl_users() -> dict[str, list[str]]:
    lines = [ln.strip() for ln in COMPOSE["configs"]["redis_conf"]["content"].splitlines() if ln.strip().startswith("user ")]
    return {ln.split()[1]: ln.split()[2:] for ln in lines}


def test_redis_acl_separates_accounts():
    # Day 19: 기본 계정 끔, 실행기는 영수증을 읽기만, 배포 담당은 읽기만. 각 프로세스는 자기 계정만 쓴다
    users = _acl_users()
    assert users["default"] == ["off"] and "requirepass" not in COMPOSE["configs"]["redis_conf"]["content"]
    runner, deployer, api = users["runner"], users["deployer"], users["api"]
    assert "%R~receipt:*" in runner and "~receipt:*" not in runner and "~*" not in runner
    assert all(p.startswith("%R~") for p in deployer if "~" in p) and "+@write" not in deployer and "+@all" not in deployer
    for u in (runner, deployer, api):
        assert "-@admin" in u and "-@dangerous" in u and "-@scripting" in u and "~*" not in u   # 스크립트 무한 루프로 서버 정지 (Day 19 검토)
    src = PROJECT_ROOT / "src" / "secure_fin_agent"
    assert 'username="runner"' in (src / "orchestrator" / "runner.py").read_text(encoding="utf-8")
    assert 'username="deployer"' in (src / "e2e" / "deployer.py").read_text(encoding="utf-8")
    assert "redis://api:${REDIS_API_PASSWORD" in COMPOSE["services"]["api"]["environment"]["REDIS_URL"]


def test_receipts_live_outside_the_runner_writable_prefix():
    from secure_fin_agent.orchestrator.audit import receipts_key
    assert not receipts_key("abc123abc123").startswith("incident:")


def test_runner_holds_no_button_secret_or_bot_token():
    # Day 19 검토 2-1: 실행기가 버튼 토큰 서명 키를 가지면 콜백을 직접 불러 결정을 만들 수 있었다 → 접수 API만 가진다
    src = PROJECT_ROOT / "src" / "secure_fin_agent" / "orchestrator" / "runner.py"
    text = src.read_text(encoding="utf-8")
    assert "ACTION_SECRET" not in text and "MM_BOT_TOKEN" not in text
    wrapper = (PROJECT_ROOT / "scripts" / "run_runner_isolated.sh").read_text(encoding="utf-8")
    assert "ACTION_SECRET" not in wrapper and "MM_BOT_TOKEN" not in wrapper
    env = COMPOSE["services"]["api"]["environment"]
    assert {"MM_URL", "MM_BOT_TOKEN", "MM_CHANNEL_ID", "SFA_CALLBACK_FROM"} <= set(env)


def test_isolated_deployer_gets_only_its_three_keys_and_no_docker():
    # Day 24: 배포 담당 격리. 래퍼가 붙이는 키 = 배포 담당 코드가 읽는 키, API 토큰·감사 봉인 키·버튼 서명 키·봇 토큰·운영자 Redis 없음
    from secure_fin_agent.e2e.deployer import DEPLOYER_KEYS
    wrapper = (PROJECT_ROOT / "scripts" / "run_deployer_isolated.sh").read_text(encoding="utf-8")
    m = re.search(r"grep -E '\^\(([A-Z_|]+)\)=' \"\$ROOT/\.env\.pipeline\"", wrapper)
    assert m and set(m.group(1).split("|")) == set(DEPLOYER_KEYS) and len(DEPLOYER_KEYS) == 3
    assert '-eq 3 ]' in wrapper
    for secret in ("API_TOKEN", "AUDIT_SECRET", "ACTION_SECRET", "MM_BOT_TOKEN", "REDIS_PASSWORD", "REDIS_RUNNER_PASSWORD",
                   "REDIS_API_PASSWORD"):
        assert not re.search(rf"(?<![A-Z_]){secret}(?![A-Z_])", wrapper), secret
    # 가리는 것: docker 소켓(/run), 홈, 다른 사용자 홈, .env.pipeline 전체. PID 분리, 환경 변수 비움
    for part in ("--tmpfs /run", '--tmpfs "$HOME"', "--tmpfs /home", '--ro-bind /dev/null "$ROOT/.env.pipeline"',
                 "--unshare-pid", "--clearenv", '--ro-bind "$ROOT" "$ROOT"'):
        assert part in wrapper, part
    # 실행기 래퍼와 경로가 겹치지 않는다 (실행기 래퍼가 끝날 때 자기 소켓을 지운다)
    runner = (PROJECT_ROOT / "scripts" / "run_runner_isolated.sh").read_text(encoding="utf-8")
    for var in ("BASE", "SOCKDIR", "ENVDIR"):
        mine = re.search(rf'^{var}="([^"]+)"', wrapper, re.MULTILINE).group(1)
        theirs = re.search(rf'^{var}="([^"]+)"', runner, re.MULTILINE).group(1)
        assert mine != theirs, var
    # docker는 래퍼(운영자 쪽)에서 주소 조회에만 쓰고, 격리 안의 명령에는 없다
    inside = wrapper.split("bwrap --ro-bind / /", 1)[1]
    assert "docker" not in inside


def test_e2e_demo_isolates_the_deployer_too():
    demo = (PROJECT_ROOT / "scripts" / "e2e_demo.py").read_text(encoding="utf-8")
    assert "run_deployer_isolated.sh" in demo and '"deployer_isolated": isolated' in demo


def test_deployer_wrapper_sets_traps_before_the_key_file_and_checks_writable_dirs():
    # Day 24 검토: 키 파일을 만든 뒤 트랩 전에 끝나면 키 파일이 남았다. --record ~/x면 가린 홈 전체가 쓰기 가능으로 다시 붙었다.
    wrapper = (PROJECT_ROOT / "scripts" / "run_deployer_isolated.sh").read_text(encoding="utf-8")
    assert wrapper.index("trap cleanup EXIT") < wrapper.index("> \"$ENVF\"")
    assert wrapper.index("trap 'exit 143' TERM INT") < wrapper.index("> \"$ENVF\"")
    assert 'writable_ok "$deployed" ||' in wrapper and 'writable_ok "$recdir" ||' in wrapper
    assert wrapper.index('writable_ok "$recdir" ||') < wrapper.index("bwrap --ro-bind / /")
    for name in ("run_deployer_isolated.sh", "run_runner_isolated.sh"):
        text = (PROJECT_ROOT / "scripts" / name).read_text(encoding="utf-8")
        # 대리 샌드박스가 홈을 가려 .env.pipeline을 숨기는 전제. 실제 경로로 비교 (재검토: 링크로 홈 밖을 가리키는 경우)
        assert 'case "$(cd "$ROOT" && pwd -P)/" in "$(cd "$HOME" && pwd -P)"/*) ;;' in text, name


def test_deployer_wrapper_refuses_dangerous_writable_dirs(tmp_path):
    # 래퍼의 경로 검사만 실행한다 (.env.pipeline이 없는 곳에서는 그 다음 단계에서 멈춘다. 키 파일은 남지 않는다)
    import os
    import subprocess
    wrapper = PROJECT_ROOT / "scripts" / "run_deployer_isolated.sh"
    dep = tmp_path / "dep"
    dep.mkdir()
    # 래퍼는 프로젝트가 홈 아래에 있어야 시작한다. 홈 밖에 내려받은 복제본(예: /tmp)에서도 경로 검사를 시험하도록
    # 그때는 프로젝트의 상위 폴더를 홈으로 넘긴다 (2026-12-02: 새 복제본에서 이 테스트가 홈 검사에 먼저 걸려 실패)
    real_home = Path(os.path.expanduser("~")).resolve()
    root = PROJECT_ROOT.resolve()
    home = real_home if root.is_relative_to(real_home) else root.parent
    env = {**os.environ, "HOME": str(home)}

    def run(*args, env=env):
        return subprocess.run(["bash", str(wrapper), *args], capture_output=True, text=True, timeout=60, check=False, env=env)

    outside = tmp_path / "other-home"
    outside.mkdir()
    out = run("--deployed", str(dep), "--record", str(tmp_path / "r" / "x.jsonl"), env={**os.environ, "HOME": str(outside)})
    assert out.returncode != 0 and "프로젝트가 홈 아래에 있어야 함" in out.stderr

    for rec in (home / "x.jsonl", home / ".ssh" / "x.jsonl", PROJECT_ROOT / "x.jsonl", Path("/x.jsonl"), PROJECT_ROOT.parent / "x.jsonl"):
        if not rec.parent.exists():
            continue
        out = run("--deployed", str(dep), "--record", str(rec))
        assert out.returncode != 0 and "--record 폴더를 쓰기 가능으로 붙일 수 없음" in out.stderr, rec
    for deployed in (home, PROJECT_ROOT / "src", PROJECT_ROOT / "scripts"):
        out = run("--deployed", str(deployed), "--record", str(tmp_path / "r" / "x.jsonl"))
        assert out.returncode != 0 and "--deployed 폴더를" in out.stderr, deployed   # 프로젝트 아래는 data/만 (재검토)
    out = run("--deployed", str(dep), "--record", str(PROJECT_ROOT / "scripts" / "x.jsonl"))
    assert out.returncode != 0 and "--record 폴더를" in out.stderr


def test_no_tracked_file_contains_the_server_identity():
    # Day 24: 커밋된 기록 10개(서버 홈 경로)와 옛 Makefile(SERVER := 사용자@주소)에 서버 신원이 들어가 있었다.
    # .server.mk가 있는 곳(Mac)에서만 확인한다. 값은 실패 문구에 넣지 않는다 (파일 이름만)
    import subprocess
    mk = PROJECT_ROOT / ".server.mk"
    if not mk.exists():
        pytest.skip(".server.mk 없음 (서버·CI)")
    server = next((ln.split(":=", 1)[1].strip() for ln in mk.read_text(encoding="utf-8").splitlines()
                   if ln.startswith("SERVER") and ":=" in ln and not ln.startswith("SERVER_PORT")), "")
    user, _, host = server.partition("@")
    hits = set()
    for needle in {x for x in (user, host, server) if len(x) >= 4}:
        out = subprocess.run(["git", "grep", "-l", "-F", "-e", needle], cwd=PROJECT_ROOT, capture_output=True, text=True,
                             check=False)
        hits |= set(out.stdout.split())
    assert not hits, f"서버 신원이 들어간 추적 파일: {sorted(hits)}"
