#!/usr/bin/env python3
"""Root-side fixed gateway for the isolated Staging event pipeline."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from datetime import datetime, timezone

try:
    from deploy.environments.event_pipeline.staging_compose import (
        validate_pipeline_containers, validate_runtime_compose,
    )
except ImportError:
    from staging_compose import validate_pipeline_containers, validate_runtime_compose


STATE = Path("/var/lib/binhu-staging-event-pipeline")
CANDIDATES = STATE / "candidates"
PIPELINE_RUNTIME_ROOT = Path("/srv/binhu-environments/staging-event-pipeline")
RUN_RE = re.compile(r"^STG-[0-9]{8}-[0-9]{2}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SAFE_EXCEPTION_TYPES = frozenset({
    "ModuleNotFoundError", "ImportError", "SyntaxError", "FileNotFoundError",
    "PermissionError", "TimeoutExpired", "CalledProcessError", "ValueError",
    "RuntimeError", "OSError", "KeyError", "TypeError", "ChildProcessError",
    "SystemExit", "TarError",
})
MAX_BYTES = 128 * 1024 * 1024
MEMBERS = frozenset({"source.tar.gz", "pipeline-job.jar", "manifest.json", "SHA256SUMS"})
# Retirement is deliberately limited to the two stale, approved Staging runs.
# Retiring either run must leave the other run's backend connectors intact.
# Keep this allowlist closed; the SSH wrapper may accept the generic run-id
# shape, but the root gateway must enforce the actual authorization boundary.
RETIRE_TARGETS = frozenset({"STG-20261027-07", "STG-20261028-03"})
RETIRE_SUCCESSOR = "STG-20261027-02"
FAILED_RETIRE_TARGETS = frozenset({"STG-20261027-04", "STG-20261027-05"})
FAILED_RETIRE_SUCCESSOR = "STG-20261027-02"
MEASURE_DIAGNOSTIC_RUN_ID = "STG-20261028-01"
MEASURE_EVIDENCE_RE = re.compile(r"^measure-[0-9a-f]{16}\.json$")
PREPARE_DIAGNOSTIC_RUN_ID = "STG-20261028-02"
PREPARE_EVIDENCE_RE = re.compile(r"^prepare-(?:gateway-)?[0-9a-f]{16}\.json$")
BACKEND_NETWORK = "binhu-staging-pipeline-backend"
STAGING_CORE = (
    "binhu-staging-backend-1", "binhu-staging-environment-mysql-1", "binhu-staging-redis-1",
)
PRODUCTION_CORE = ("binhu-backend", "binhu-mysql", "binhu-ops-agent")
EVIDENCE_MEMBERS = frozenset({
    "load-report.json", "resource-samples.json", "rollback-report.json", "manual-report.json",
})


def fail(message: str) -> None:
    raise SystemExit("Staging event-pipeline gateway refused: " + message)


def _child_error_code(stdout: str, stderr: str) -> str:
    """Classify child failure text without exposing command output."""
    text = f"{stdout}\n{stderr}".lower()
    markers = (
        ("modulenotfounderror", "staging_module_import_failed"),
        ("importerror", "staging_module_import_failed"),
        ("syntaxerror", "staging_source_syntax_invalid"),
        ("filenotfounderror", "staging_required_file_missing"),
        ("permissionerror", "staging_permission_denied"),
        ("no such image", "staging_image_missing"),
        ("manifest unknown", "staging_image_missing"),
        ("credential", "staging_credentials_missing"),
        ("password", "staging_credentials_invalid"),
        ("no space left", "staging_insufficient_disk"),
        ("address pool", "staging_network_address_pool_exhausted"),
        ("cannot connect to the docker daemon", "staging_docker_unavailable"),
        ("error response from daemon", "staging_docker_daemon_error"),
        ("snapshot", "staging_snapshot_invalid"),
        ("redis", "staging_redis_configuration_invalid"),
        ("mysql", "staging_mysql_configuration_invalid"),
        ("backend", "staging_backend_configuration_invalid"),
        ("isolated", "staging_isolation_configuration_invalid"),
        ("identity", "staging_identity_invalid"),
        ("required", "staging_required_configuration_missing"),
        ("configuration", "staging_configuration_invalid"),
    )
    for marker, code in markers:
        if marker in text:
            return code
    return "staging_child_process_failed"


def _child_error_type(stdout: str, stderr: str) -> str:
    """Return only a fixed exception category from child diagnostics."""
    text = f"{stdout}\n{stderr}"
    for exception_type in (
        "ModuleNotFoundError", "ImportError", "SyntaxError", "FileNotFoundError",
        "PermissionError", "TimeoutExpired", "CalledProcessError", "ValueError",
        "RuntimeError", "OSError", "KeyError", "TypeError",
    ):
        if exception_type in text:
            return exception_type
    return "ChildProcessError"


def _child_payloads(stdout: str, stderr: str) -> list[dict]:
    """Extract bounded JSON diagnostics without forwarding child output."""
    payloads: list[dict] = []
    for line in (stdout + "\n" + stderr).splitlines():
        candidate = line.strip()
        if not candidate.startswith("{"):
            start, end = candidate.find("{"), candidate.rfind("}")
            if start < 0 or end <= start:
                continue
            candidate = candidate[start:end + 1]
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            payloads.append(value)
    return payloads


def _record_child_failure(run_id: str, phase: str, payload: dict,
                          stdout: str, stderr: str, *, return_code: int | None = None,
                          diagnostic_code: str | None = None) -> None:
    """Persist only redacted failure metadata and output hashes."""
    try:
        digest = hashlib.sha256((stdout + "\0" + stderr).encode("utf-8", "replace")).hexdigest()
        evidence = STATE / "evidence" / run_id
        evidence.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = evidence / f"{phase}-{digest[:16]}.json"
        if target.exists() or target.is_symlink():
            return
        error_type = payload.get("error_type", "CalledProcessError")
        if not isinstance(error_type, str) or error_type not in SAFE_EXCEPTION_TYPES:
            error_type = "ChildProcessError"
        error_code = payload.get("error_code", "staging_child_process_failed")
        if not isinstance(error_code, str) or not re.fullmatch(r"staging_[a-z0-9_]{1,72}", error_code):
            error_code = "staging_child_process_failed"
        safe = {
            "environment": "staging", "run_id": run_id, "phase": phase,
            "status": "failed", "error_type": error_type, "error_code": error_code,
            "stdout_sha256": hashlib.sha256(stdout.encode("utf-8", "replace")).hexdigest(),
            "stderr_sha256": hashlib.sha256(stderr.encode("utf-8", "replace")).hexdigest(),
            "stdout_bytes": len(stdout.encode("utf-8", "replace")),
            "stderr_bytes": len(stderr.encode("utf-8", "replace")),
        }
        if isinstance(return_code, int) and -255 <= return_code <= 255:
            safe["child_return_code"] = return_code
        if isinstance(diagnostic_code, str) and re.fullmatch(
                r"staging_[a-z0-9_]{1,72}", diagnostic_code):
            safe["diagnostic_code"] = diagnostic_code
        if isinstance(payload.get("image_key"), str) and re.fullmatch(r"[a-z_]{1,40}", payload["image_key"]):
            safe["image_key"] = payload["image_key"]
        target.write_text(json.dumps(safe, sort_keys=True) + "\n", encoding="utf-8")
        target.chmod(0o600)
    except (OSError, ValueError):
        # Failure evidence must never hide the original deployment failure.
        return


def read_bundle(size: int, expected: str, destination: Path) -> None:
    if size <= 0 or size > MAX_BYTES or not SHA_RE.fullmatch(expected):
        fail("candidate size or digest invalid")
    digest = hashlib.sha256()
    remaining = size
    with destination.open("xb") as stream:
        while remaining:
            block = sys.stdin.buffer.read(min(1024 * 1024, remaining))
            if not block:
                fail("candidate upload truncated")
            stream.write(block)
            digest.update(block)
            remaining -= len(block)
    if digest.hexdigest() != expected:
        fail("candidate bundle hash mismatch")


def _safe(member: tarfile.TarInfo) -> bool:
    return member.isfile() and not member.issym() and not member.islnk() and member.name in MEMBERS


def extract_candidate(bundle: Path, target: Path, run_id: str, commit: str) -> dict:
    with tarfile.open(bundle, "r:gz") as archive:
        members = archive.getmembers()
        if {item.name for item in members} != MEMBERS or any(not _safe(item) for item in members):
            fail("candidate contents are not fixed")
        payload = {item.name: archive.extractfile(item).read() for item in members}
    try:
        manifest = json.loads(payload["manifest.json"])
    except (UnicodeDecodeError, json.JSONDecodeError):
        fail("candidate manifest invalid")
    if (manifest.get("environment") != "staging" or manifest.get("run_id") != run_id
            or manifest.get("commit") != commit or manifest.get("ready_for_staging") is not True
            or manifest.get("production_data") not in (None, False)):
        fail("candidate identity mismatch")
    expected = {name: hashlib.sha256(payload[name]).hexdigest()
                for name in ("source.tar.gz", "pipeline-job.jar", "manifest.json")}
    actual = {line.split("  ", 1)[1]: line.split("  ", 1)[0]
              for line in payload["SHA256SUMS"].decode("ascii").splitlines() if "  " in line}
    if actual != expected:
        fail("candidate checksums invalid")
    source = target / "source"
    source.mkdir(mode=0o700)
    source_archive = target / "source.tar.gz"
    source_archive.write_bytes(payload["source.tar.gz"])
    with tarfile.open(source_archive, "r:gz") as archive:
        for item in archive.getmembers():
            path = Path(item.name)
            if (not item.isfile() or item.issym() or item.islnk() or path.is_absolute()
                    or ".." in path.parts or not (
                        item.name.startswith("deploy/environments/event_pipeline/")
                        or item.name.startswith("load-tests/staging/")
                        or item.name == "load-tests/requirements.txt")):
                fail("candidate source entry invalid")
        archive.extractall(source)
    jar = target / "pipeline-job.jar"
    jar.write_bytes(payload["pipeline-job.jar"])
    (target / "manifest.json").write_bytes(payload["manifest.json"])
    for path in (source_archive, jar, target / "manifest.json"):
        path.chmod(0o600)
    return manifest


def environment() -> dict[str, str]:
    result = os.environ.copy()
    config = Path("/etc/binhu-staging-event-pipeline.conf")
    if not config.is_file() or config.is_symlink():
        fail("private Staging configuration missing")
    for line in config.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            if re.fullmatch(r"[A-Z0-9_]+", key):
                result[key] = value
    return result


def run_module(run_id: str, module: str, manifest: dict | None = None,
               production_since_unix: int | None = None,
               production_mode: str = "running",
               production_pause_run_id: str | None = None,
               load_run_id: str | None = None) -> dict:
    candidate = CANDIDATES / run_id
    source = candidate / "source"
    env = environment()
    env.update({"APP_ENVIRONMENT": "staging", "STAGING_RUN_ID": run_id,
                "PIPELINE_RUN_ID": run_id,
                "PYTHONPATH": str(source / "deploy" / "environments")})
    if module == "prepare":
        if manifest is None:
            fail("candidate manifest missing")
        args = [sys.executable, "-m", "event_pipeline.staging_prepare", "--run-id", run_id,
                "--source", str(source / "deploy" / "environments" / "event_pipeline"),
                "--pipeline-jar", str(candidate / "pipeline-job.jar"),
                "--staging-snapshot-id", str(manifest["staging_snapshot_id"])]
        for name in sorted(manifest["images"]):
            args += [f"--{name.replace('_', '-')}-image", manifest["images"][name]]
    else:
        args = [sys.executable, "-m", "event_pipeline.staging_control", module, "--run-id", run_id]
        if module == "sample":
            if production_since_unix is None:
                fail("Production monitor start time required")
            if not isinstance(load_run_id, str) or not RUN_RE.fullmatch(load_run_id) or load_run_id == run_id:
                fail("load evidence run id invalid")
            args += ["--load-run-id", load_run_id]
            args += ["--production-since", str(production_since_unix)]
            if production_mode == "production_paused":
                if not production_pause_run_id:
                    fail("Production pause run id required")
                args += ["--production-mode", production_mode,
                         "--production-pause-run-id", production_pause_run_id]
            elif production_pause_run_id is not None or production_mode != "running":
                fail("Production monitor mode invalid")
    try:
        result = subprocess.run(
            args, cwd=source, env=env, check=True, capture_output=True, text=True,
            timeout=900 if module == "apply" else 300,
        )
    except subprocess.CalledProcessError as error:
        child_stdout = error.stdout or ""
        child_stderr = error.stderr or ""
        diagnostic_code = _child_error_code(child_stdout, child_stderr)
        allowed_phases = {
            "prepare", "measure", "apply", "sample", "rollback",
            "compose_brokers", "create_topics", "start_schema_dependencies",
            "apply_schema_registry", "migrate_delivery_schema", "start_pipeline_services",
            "start_flink_job", "prepare_flink_checkpoint_volume",
        }
        payload = next((item for item in _child_payloads(child_stdout, child_stderr)
                        if item.get("environment") == "staging" and item.get("run_id") == run_id
                        and item.get("status") == "failed" and item.get("phase") in allowed_phases
                        and isinstance(item.get("error_code"), str)
                        and re.fullmatch(r"staging_[a-z0-9_]{1,72}", item["error_code"])), None)
        bounded = {
            "environment": "staging", "run_id": run_id, "status": "failed",
            "phase": payload["phase"] if payload else module,
            "error_type": (payload.get("error_type") if payload
                           and isinstance(payload.get("error_type"), str)
                           and payload.get("error_type") in SAFE_EXCEPTION_TYPES
                           else _child_error_type(child_stdout, child_stderr)),
            "error_code": payload["error_code"] if payload else diagnostic_code,
            "child_return_code": error.returncode,
        }
        if payload and isinstance(payload.get("image_key"), str) and re.fullmatch(r"[a-z_]{1,40}", payload["image_key"]):
            bounded["image_key"] = payload["image_key"]
        _record_child_failure(run_id, module, bounded, child_stdout, child_stderr,
                              return_code=error.returncode, diagnostic_code=bounded["error_code"])
        print(json.dumps(bounded, sort_keys=True))
        raise
    except (OSError, subprocess.TimeoutExpired) as error:
        error_type = "TimeoutExpired" if isinstance(error, subprocess.TimeoutExpired) else type(error).__name__
        diagnostic_code = ("staging_child_timeout" if isinstance(error, subprocess.TimeoutExpired)
                           else "staging_child_launch_failed")
        bounded = {"environment": "staging", "run_id": run_id, "status": "failed",
                   "phase": module, "error_type": error_type, "error_code": diagnostic_code}
        _record_child_failure(run_id, module, bounded, "", "", diagnostic_code=diagnostic_code)
        print(json.dumps(bounded, sort_keys=True))
        raise
    lines = [line for line in result.stdout.splitlines() if line.strip().startswith("{")]
    if not lines:
        fail("fixed control result missing")
    try:
        payload = json.loads(lines[-1])
    except json.JSONDecodeError:
        fail("fixed control result invalid")
    if payload.get("environment") != "staging" or payload.get("run_id") != run_id:
        fail("fixed control result identity mismatch")
    return payload


def status() -> None:
    current = STATE / "current.json"
    if current.is_file() and not current.is_symlink():
        print(current.read_text(encoding="utf-8"))
    else:
        print(json.dumps({"environment": "staging", "status": "empty"}))


def diagnose_measure_failure(run_id: str) -> None:
    """Read the one approved measure failure and emit only its safe fields."""
    if run_id != MEASURE_DIAGNOSTIC_RUN_ID:
        fail("measure diagnostic target is not approved")
    evidence_root = STATE / "evidence" / run_id
    if (STATE.is_symlink() or (STATE / "evidence").is_symlink()
            or evidence_root.is_symlink() or not evidence_root.is_dir()):
        fail("measure failure evidence is unavailable")
    paths = sorted(evidence_root.glob("measure-*.json"))
    if not paths or len(paths) > 16:
        fail("measure failure evidence count is invalid")

    records = []
    for path in paths:
        if (not MEASURE_EVIDENCE_RE.fullmatch(path.name) or path.is_symlink()
                or not path.is_file() or path.stat().st_size > 4096):
            fail("measure failure evidence file is invalid")
        raw = path.read_bytes()
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            fail("measure failure evidence is invalid")
        if (not isinstance(payload, dict) or payload.get("environment") != "staging"
                or payload.get("run_id") != run_id or payload.get("phase") != "measure"
                or payload.get("status") != "failed"):
            fail("measure failure evidence identity is invalid")

        error_type = payload.get("error_type")
        error_code = payload.get("error_code")
        if (not isinstance(error_type, str) or error_type not in SAFE_EXCEPTION_TYPES
                or not isinstance(error_code, str)
                or not re.fullmatch(r"staging_[a-z0-9_]{1,72}", error_code)):
            fail("measure failure evidence fields are invalid")
        record = {
            "evidence_file": path.name,
            "evidence_sha256": hashlib.sha256(raw).hexdigest(),
            "error_type": error_type, "error_code": error_code,
        }
        code = payload.get("diagnostic_code")
        if code is not None:
            if not isinstance(code, str) or not re.fullmatch(r"staging_[a-z0-9_]{1,72}", code):
                fail("measure failure evidence fields are invalid")
            record["diagnostic_code"] = code
        for key in ("child_return_code", "stdout_bytes", "stderr_bytes"):
            value = payload.get(key)
            if value is not None:
                if not isinstance(value, int) or isinstance(value, bool):
                    fail("measure failure evidence fields are invalid")
                if key.endswith("_bytes") and not 0 <= value <= 10_000_000:
                    fail("measure failure evidence fields are invalid")
                if key == "child_return_code" and not -255 <= value <= 255:
                    fail("measure failure evidence fields are invalid")
                record[key] = value
        for key in ("stdout_sha256", "stderr_sha256"):
            value = payload.get(key)
            if value is not None:
                if not isinstance(value, str) or not SHA_RE.fullmatch(value):
                    fail("measure failure evidence fields are invalid")
                record[key] = value
        records.append(record)

    print(json.dumps({
        "environment": "staging", "run_id": run_id, "phase": "measure",
        "status": "failed", "failures": records,
    }, sort_keys=True))


def diagnose_prepare_failure(run_id: str) -> None:
    """Read only the approved run's fixed prepare failure metadata."""
    if run_id != PREPARE_DIAGNOSTIC_RUN_ID:
        fail("prepare diagnostic target is not approved")

    candidate = CANDIDATES / run_id
    if (STATE.is_symlink() or CANDIDATES.is_symlink() or candidate.is_symlink()):
        fail("prepare diagnostic target is unsafe")
    if not candidate.exists():
        candidate_entry = "missing"
    elif candidate.is_dir():
        candidate_entry = "directory"
    elif candidate.is_file():
        candidate_entry = "file"
    else:
        candidate_entry = "other"
    candidate_present = candidate_entry == "directory"

    evidence_root = STATE / "evidence" / run_id
    if (STATE.is_symlink() or (STATE / "evidence").is_symlink()
            or evidence_root.is_symlink()):
        fail("prepare failure evidence is unsafe")
    paths = sorted(evidence_root.glob("prepare-*.json")) if evidence_root.is_dir() else []
    if len(paths) > 16:
        fail("prepare failure evidence count is invalid")

    records = []
    for path in paths:
        if (not PREPARE_EVIDENCE_RE.fullmatch(path.name) or path.is_symlink()
                or not path.is_file() or path.stat().st_size > 4096):
            fail("prepare failure evidence file is invalid")
        raw = path.read_bytes()
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            fail("prepare failure evidence is invalid")
        if (not isinstance(payload, dict) or payload.get("environment") != "staging"
                or payload.get("run_id") != run_id or payload.get("phase") != "prepare"
                or payload.get("status") != "failed"):
            fail("prepare failure evidence identity is invalid")

        error_type = payload.get("error_type")
        error_code = payload.get("error_code")
        if (not isinstance(error_type, str) or error_type not in SAFE_EXCEPTION_TYPES
                or not isinstance(error_code, str)
                or not re.fullmatch(r"staging_[a-z0-9_]{1,72}", error_code)):
            fail("prepare failure evidence fields are invalid")
        failure_stage = payload.get("failure_stage", "child" if "child_return_code" in payload else "gateway")
        if failure_stage not in {"gateway", "child"}:
            fail("prepare failure evidence fields are invalid")
        record = {
            "evidence_file": path.name,
            "evidence_sha256": hashlib.sha256(raw).hexdigest(),
            "failure_stage": failure_stage,
            "error_type": error_type,
            "error_code": error_code,
        }
        exit_code = payload.get("exit_code", payload.get("child_return_code", 1))
        if (not isinstance(exit_code, int) or isinstance(exit_code, bool)
                or not -255 <= exit_code <= 255):
            fail("prepare failure evidence fields are invalid")
        record["exit_code"] = exit_code
        for key in ("stdout_sha256", "stderr_sha256"):
            value = payload.get(key)
            if value is not None:
                if not isinstance(value, str) or not SHA_RE.fullmatch(value):
                    fail("prepare failure evidence fields are invalid")
                record[key] = value
        for key in ("stdout_bytes", "stderr_bytes"):
            value = payload.get(key)
            if value is not None:
                if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 10_000_000:
                    fail("prepare failure evidence fields are invalid")
                record[key] = value
        records.append(record)

    status_value = "failed" if records else ("no_failure_evidence" if candidate_present else "evidence_missing")
    print(json.dumps({
        "environment": "staging", "run_id": run_id, "phase": "prepare",
        "status": status_value, "candidate_present": candidate_present,
        "candidate_entry": candidate_entry,
        "failure_count": len(records), "failures": records,
    }, sort_keys=True))


def _prepare_failure_code(error: BaseException) -> str:
    if isinstance(error, SystemExit):
        message = str(error)
        prefix = "Staging event-pipeline gateway refused: "
        if message.startswith(prefix):
            message = message[len(prefix):]
        return {
            "prepare identity invalid": "staging_prepare_identity_invalid",
            "run id already exists": "staging_prepare_run_id_exists",
            "candidate size or digest invalid": "staging_candidate_size_or_digest_invalid",
            "candidate upload truncated": "staging_candidate_upload_truncated",
            "candidate bundle hash mismatch": "staging_candidate_bundle_hash_mismatch",
            "candidate contents are not fixed": "staging_candidate_contents_invalid",
            "candidate manifest invalid": "staging_candidate_manifest_invalid",
            "candidate identity mismatch": "staging_candidate_identity_mismatch",
            "candidate checksums invalid": "staging_candidate_checksums_invalid",
            "candidate source entry invalid": "staging_candidate_source_invalid",
        }.get(message, "staging_prepare_gateway_rejected")
    if isinstance(error, tarfile.TarError):
        return "staging_candidate_archive_invalid"
    if isinstance(error, (OSError, PermissionError)):
        return "staging_prepare_io_failed"
    if isinstance(error, subprocess.CalledProcessError):
        return "staging_prepare_child_failed"
    if isinstance(error, subprocess.TimeoutExpired):
        return "staging_prepare_child_timeout"
    return "staging_prepare_internal_error"


def _record_prepare_failure(run_id: str, error: BaseException) -> None:
    if not RUN_RE.fullmatch(run_id):
        return
    try:
        evidence = STATE / "evidence" / run_id
        evidence.mkdir(mode=0o700, parents=True, exist_ok=True)
        error_code = _prepare_failure_code(error)
        material = f"staging\0{run_id}\0prepare\0{type(error).__name__}\0{error_code}"
        digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
        target = evidence / f"prepare-gateway-{digest}.json"
        if target.exists() or target.is_symlink():
            return
        error_type = type(error).__name__
        if error_type not in SAFE_EXCEPTION_TYPES:
            error_type = "RuntimeError"
        empty_hash = hashlib.sha256(b"").hexdigest()
        payload = {
            "environment": "staging", "run_id": run_id, "phase": "prepare",
            "status": "failed", "failure_stage": "gateway",
            "error_type": error_type, "error_code": error_code, "exit_code": 1,
            "stdout_sha256": empty_hash, "stderr_sha256": empty_hash,
            "stdout_bytes": 0, "stderr_bytes": 0,
        }
        target.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        target.chmod(0o600)
    except (OSError, ValueError):
        return


def prepare(run_id: str, commit: str, size_text: str, digest: str) -> None:
    target = CANDIDATES / run_id
    created_target = False
    try:
        if not RUN_RE.fullmatch(run_id) or not COMMIT_RE.fullmatch(commit):
            fail("prepare identity invalid")
        if target.exists() or target.is_symlink():
            fail("run id already exists")
        target.mkdir(mode=0o700, parents=True)
        created_target = True
        bundle = target / "candidate.tar.gz"
        read_bundle(int(size_text), digest, bundle)
        manifest = extract_candidate(bundle, target, run_id, commit)
        run_module(run_id, "prepare", manifest)
        print(json.dumps({"environment": "staging", "run_id": run_id, "prepared": True}))
    except BaseException as error:
        _record_prepare_failure(run_id, error)
        if created_target:
            shutil.rmtree(target, ignore_errors=True)
        raise


def control(run_id: str, action: str, production_since_unix: int | None = None,
            production_mode: str = "running",
            production_pause_run_id: str | None = None,
            load_run_id: str | None = None) -> None:
    if not RUN_RE.fullmatch(run_id) or not (CANDIDATES / run_id).is_dir():
        fail("prepared Staging candidate required")
    result = run_module(
        run_id, action, production_since_unix=production_since_unix,
        production_mode=production_mode, production_pause_run_id=production_pause_run_id,
        load_run_id=load_run_id,
    )
    manifest = json.loads(((CANDIDATES / run_id) / "manifest.json").read_text(encoding="utf-8"))
    if action in {"apply", "switch"}:
        if action == "apply":
            manifest.update({"started": True, "acceptance": "pending"})
        else:
            manifest.update({"acceptance": "pending"})
        current = STATE / "current.json"
        current.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        current.chmod(0o600)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


def _load_pipeline_candidate(run_id: str) -> dict:
    if not RUN_RE.fullmatch(run_id):
        fail("Staging candidate identity invalid")
    candidate_root = CANDIDATES / run_id
    manifest_path = candidate_root / "manifest.json"
    current_path = STATE / "current.json"
    if (candidate_root.is_symlink() or not candidate_root.is_dir()
            or manifest_path.is_symlink() or not manifest_path.is_file()
            or current_path.is_symlink() or not current_path.is_file()):
        fail("applied Staging pipeline candidate required")
    candidate = json.loads(manifest_path.read_text(encoding="utf-8"))
    current = json.loads(current_path.read_text(encoding="utf-8"))
    images = candidate.get("images")
    runtime_root = PIPELINE_RUNTIME_ROOT / run_id
    runtime_manifest_path = runtime_root / "manifest.json"
    if (runtime_root.is_symlink() or not runtime_root.is_dir()
            or runtime_manifest_path.is_symlink() or not runtime_manifest_path.is_file()):
        fail("Staging pipeline runtime manifest missing")
    runtime_manifest = json.loads(runtime_manifest_path.read_text(encoding="utf-8"))
    if not isinstance(images, dict) or set(images) != {
        "kafka", "schema_registry", "mysql", "redis", "worker", "flink",
    }:
        fail("Staging candidate image set invalid")
    hashes = runtime_manifest.get("hashes")
    if not isinstance(hashes, dict) or "compose.json" not in hashes:
        fail("Staging runtime file hashes missing")
    for relative_name, expected_hash in hashes.items():
        relative = Path(str(relative_name))
        path = runtime_root / relative
        if (relative.is_absolute() or ".." in relative.parts or path.is_symlink()
                or not path.is_file() or runtime_root.resolve() not in path.resolve().parents
                or not SHA_RE.fullmatch(str(expected_hash or ""))
                or hashlib.sha256(path.read_bytes()).hexdigest() != expected_hash):
            fail("Staging runtime file hash mismatch")
    try:
        validate_runtime_compose(runtime_root, runtime_manifest, images, run_id)
    except (OSError, ValueError, json.JSONDecodeError):
        fail("Staging Compose differs from controlled model")
    if (candidate.get("environment") != "staging" or candidate.get("run_id") != run_id
            or candidate.get("project") != "binhu-staging-event-pipeline-" + run_id.lower()
            or candidate.get("ready_for_staging") is not True
            or candidate.get("fictional_only") is not True
            or candidate.get("production_data") is not False
            or candidate.get("started") is not True
            or candidate.get("acceptance") not in {"pending", "accepted"}
            or current.get("environment") != "staging" or current.get("run_id") != run_id
            or current.get("project") != candidate.get("project")
            or current.get("fictional_only") is not True
            or current.get("production_data") is not False
            or current.get("started") is not True
            or current.get("acceptance") not in {"pending", "accepted"}
            or current.get("candidate_image_digest") != candidate.get("candidate_image_digest")
            or current.get("images") != images
            or current.get("event_pipeline_image_digests") != images
            or not isinstance(images, dict) or set(images) != {
                "kafka", "schema_registry", "mysql", "redis", "worker", "flink",
            }
            or candidate.get("event_pipeline_image_digests") != images
            or candidate.get("dev_acceptance", {}).get("event_pipeline_image_digests") != images
            or runtime_manifest.get("environment") != "staging"
            or runtime_manifest.get("run_id") != run_id
            or runtime_manifest.get("project") != candidate.get("project")
            or runtime_manifest.get("images") != images
            or runtime_manifest.get("started") is not True
            or runtime_manifest.get("acceptance") not in {"pending", "accepted"}
            or not DIGEST_RE.fullmatch(str(candidate.get("candidate_image_digest") or ""))
            or any(not DIGEST_RE.fullmatch(str(value or "")) for value in images.values())):
        fail("Staging candidate manifest or applied state mismatch")
    return candidate


def _staging_backend(run_id: str) -> tuple[str, Path]:
    environment_root = Path("/srv/binhu-environments/staging")
    manifest_path = environment_root / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        fail("Staging application manifest missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    candidate = _load_pipeline_candidate(run_id)
    if (manifest.get("environment") != "staging" or manifest.get("project") != "binhu-staging"
            or manifest.get("images", {}).get("backend") != candidate.get("candidate_image_digest")
            or manifest.get("event_pipeline_image_digests") != candidate.get("images")):
        fail("Staging application is not the Dev-accepted immutable candidate")
    ids = subprocess.run(
        ["docker", "ps", "-q", "--filter", "name=^/binhu-staging-backend-1$"],
        check=True, capture_output=True, text=True, timeout=30,
    ).stdout.split()
    if len(ids) != 1:
        fail("isolated Staging backend container missing")
    inspected = json.loads(subprocess.run(
        ["docker", "inspect", ids[0]], check=True, capture_output=True, text=True, timeout=30,
    ).stdout)[0]
    labels = inspected.get("Config", {}).get("Labels", {}) or {}
    if (labels.get("binhu.environment") != "staging"
            or labels.get("com.docker.compose.project") != "binhu-staging"
            or labels.get("com.docker.compose.service") != "backend"
            or inspected.get("Image") != candidate["candidate_image_digest"]):
        fail("Staging backend identity mismatch")
    pipeline_ids = subprocess.run(
        ["docker", "ps", "-aq", "--filter",
         f"label=com.docker.compose.project={candidate['project']}"],
        check=True, capture_output=True, text=True, timeout=30,
    ).stdout.split()
    pipeline_containers = json.loads(subprocess.run(
        ["docker", "inspect", *pipeline_ids], check=True, capture_output=True,
        text=True, timeout=30,
    ).stdout) if pipeline_ids else []
    try:
        validate_pipeline_containers(pipeline_containers, candidate["images"], run_id)
    except ValueError as error:
        fail(str(error))
    return candidate["candidate_image_digest"], environment_root


def seed(candidate_run_id: str, load_run_id: str) -> None:
    if (not RUN_RE.fullmatch(load_run_id)
            or candidate_run_id == load_run_id
            or not RUN_RE.fullmatch(candidate_run_id)):
        fail("prepared Staging candidate required")
    evidence = STATE / "evidence" / load_run_id
    index = evidence / "runtime-index.json"
    seed_evidence = evidence / "seed.json"
    if (evidence.is_symlink() or index.exists() or index.is_symlink()
            or seed_evidence.exists() or seed_evidence.is_symlink()):
        fail("Staging fixture run already exists")
    image, environment_root = _staging_backend(candidate_run_id)
    env = environment()
    password = env.get("STAGING_LOAD_TEST_PASSWORD", "")
    if len(password) < 16:
        fail("private Staging load-test password missing")
    source = (CANDIDATES / candidate_run_id) / "source" / "load-tests" / "staging"
    if source.is_symlink() or not (source / "seed.py").is_file():
        fail("fixed Staging seeder missing")
    command = [
        "docker", "run", "--rm", "-i", "--network", "binhu-staging_internal",
        "--label", "binhu.environment=staging", "--label", f"binhu.run_id={load_run_id}",
        "--memory", "768m", "--cpus", "1", "--pids-limit", "128", "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true",
        "--env-file", str(environment_root / "backend.env"),
        "--env", f"STAGING_LOAD_TEST_RUN_ID={load_run_id}",
        "--volume", f"{source}:/staging-load:ro",
        "--entrypoint", "python", image, "/staging-load/seed.py",
        "--candidate-run-id", candidate_run_id,
        "--run-id", load_run_id, "--password-stdin",
    ]
    try:
        result = subprocess.run(
            command, input=password + "\n", capture_output=True, text=True, timeout=900,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        password = ""
        evidence.mkdir(parents=True, mode=0o700, exist_ok=True)
        failure_record = {
            "environment": "staging", "phase": "seed", "status": "failed",
            "candidate_run_id": candidate_run_id, "load_run_id": load_run_id,
            "committed_task_count": None, "committed_expectation_count": None,
            "online_data_status": "unknown", "projection_status": "unknown",
            "projection_statuses": {}, "conflict_detected": None,
            "conflict_count": None, "conflict_count_unknown": True,
            "platform_side_effects": {"status": "unknown"},
            "error_type": "TimeoutExpired" if isinstance(error, subprocess.TimeoutExpired) else "OSError",
            "error_code": "staging_seed_runtime_unknown",
        }
        seed_evidence.write_text(json.dumps(failure_record, sort_keys=True) + "\n", encoding="utf-8")
        seed_evidence.chmod(0o600)
        fail("Staging fixture seed ended without a complete result; side effects are unknown")
    password = ""
    if result.returncode:
        failure_lines = [line for line in result.stdout.splitlines() if line.strip().startswith("{")]
        failure = {}
        if failure_lines:
            try:
                failure = json.loads(failure_lines[-1])
            except json.JSONDecodeError:
                failure = {}
        evidence.mkdir(parents=True, mode=0o700, exist_ok=True)
        error_code = failure.get("error_code")
        if error_code not in {
            "local_business_key_conflict", "staging_seed_failed", "staging_seed_runtime_unknown",
        }:
            error_code = "staging_seed_failed"
        failure_record = {
            "environment": "staging", "phase": "seed", "status": "failed",
            "candidate_run_id": candidate_run_id, "load_run_id": load_run_id,
            "committed_task_count": failure.get("committed_task_count")
            if type(failure.get("committed_task_count")) is int else None,
            "committed_expectation_count": failure.get("committed_expectation_count")
            if type(failure.get("committed_expectation_count")) is int else None,
            "online_data_status": failure.get("online_data_status", "unknown"),
            "projection_status": failure.get("projection_status", "unknown"),
            "projection_statuses": failure.get("projection_statuses", {}),
            "conflict_detected": failure.get("conflict_detected"),
            "conflict_count": failure.get("conflict_count") if type(failure.get("conflict_count")) is int else None,
            "conflict_count_unknown": failure.get("conflict_count_unknown", True),
            "platform_side_effects": failure.get("platform_side_effects", {"status": "unknown"}),
            "error_type": failure.get("error_type", "StagingSeedFailed"),
            "error_code": error_code,
        }
        seed_evidence.write_text(json.dumps(failure_record, sort_keys=True) + "\n", encoding="utf-8")
        seed_evidence.chmod(0o600)
        fail("Staging fixture seed failed; inspect private server evidence")
    lines = [line for line in result.stdout.splitlines() if line.strip().startswith("{")]
    if len(lines) != 1:
        fail("Staging fixture runtime index missing")
    try:
        payload = json.loads(lines[0])
    except json.JSONDecodeError:
        fail("Staging fixture runtime index invalid")
    if (payload.get("run_id") != load_run_id or payload.get("load_run_id") != load_run_id
            or payload.get("candidate_run_id") != candidate_run_id
            or payload.get("environment") != "staging"
            or payload.get("production_data") is not False or payload.get("fictional_only") is not True
            or len(payload.get("accounts") or []) < 75
            or len(payload.get("tasks") or []) != 1440
            or len({item.get("row_key") for item in payload.get("tasks", [])}) != 1440
            or len({item.get("source_id") for item in payload.get("tasks", [])}) != 1440):
        fail("Staging fixture runtime identity mismatch")
    seed_report = payload.get("seed")
    if (not isinstance(seed_report, dict) or seed_report.get("phase") != "seed"
            or seed_report.get("status") != "passed" or seed_report.get("task_count") != 1440
            or seed_report.get("expectation_count") != 1440
            or seed_report.get("conflict_count") != 0):
        fail("Staging fixture seed evidence invalid")
    evidence.mkdir(parents=True, mode=0o700, exist_ok=True)
    seed_evidence.write_text(json.dumps(seed_report, sort_keys=True) + "\n", encoding="utf-8")
    seed_evidence.chmod(0o600)
    index.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    index.chmod(0o600)
    # stdout is designed to be redirected directly to a private runner file.
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def verify(candidate_run_id: str, load_run_id: str, size_text: str, digest: str) -> None:
    if (not RUN_RE.fullmatch(candidate_run_id)
            or not RUN_RE.fullmatch(load_run_id)
            or candidate_run_id == load_run_id
            or not (CANDIDATES / candidate_run_id).is_dir()):
        fail("prepared Staging candidate required")
    _load_pipeline_candidate(candidate_run_id)
    size = int(size_text)
    if size <= 0 or size > 32 * 1024 * 1024 or not SHA_RE.fullmatch(digest):
        fail("evidence bundle identity invalid")
    evidence = STATE / "evidence" / load_run_id
    evidence.mkdir(parents=True, mode=0o700, exist_ok=True)
    bundle = evidence / "acceptance-evidence.tar.gz"
    if bundle.exists() or bundle.is_symlink():
        fail("acceptance evidence already exists")
    read_bundle(size, digest, bundle)
    target = evidence / "acceptance"
    target.mkdir(mode=0o700)
    with tarfile.open(bundle, "r:gz") as archive:
        members = archive.getmembers()
        if ({item.name for item in members} != EVIDENCE_MEMBERS
                or any(not item.isfile() or item.issym() or item.islnk() for item in members)):
            fail("acceptance evidence contents are not fixed")
        archive.extractall(target)
    source = (CANDIDATES / candidate_run_id) / "source"
    env = environment()
    env.update({"APP_ENVIRONMENT": "staging", "STAGING_LOAD_TEST_RUN_ID": load_run_id,
                "COMPOSE_PROJECT_NAME": f"binhu-staging-load-{load_run_id.lower()}",
                "PYTHONPATH": str(source / "load-tests")})
    args = [sys.executable, "-m", "staging.control", "verify", "--run-id", load_run_id,
            "--candidate-run-id", candidate_run_id,
            "--manifest", str(CANDIDATES / candidate_run_id / "manifest.json"),
            "--load-report", str(target / "load-report.json"),
            "--resource-samples", str(target / "resource-samples.json"),
            "--rollback-report", str(target / "rollback-report.json"),
            "--manual-report", str(target / "manual-report.json")]
    result = subprocess.run(args, cwd=source, env=env, capture_output=True, text=True, timeout=120)
    if result.returncode:
        fail("Staging acceptance verification failed")
    lines = [line for line in result.stdout.splitlines() if line.strip().startswith("{")]
    if len(lines) != 1:
        fail("Staging acceptance result missing")
    report = json.loads(lines[0])
    final = evidence / "final-report.json"
    final.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    final.chmod(0o600)
    print(json.dumps({"environment": "staging", "run_id": load_run_id,
                      "candidate_run_id": candidate_run_id,
                      "acceptance": report.get("acceptance", "failed")}))


def _retirement_command(root: Path) -> list[str]:
    return ["docker", "compose", "-f", str(root / "compose.json"), "down", "--remove-orphans"]


def _retirement_run(command: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise ValueError("staging_retirement_compose_failed")
    return result


def _retirement_json(command: list[str]) -> object:
    result = _retirement_run(command)
    try:
        return json.loads(result.stdout or "null")
    except json.JSONDecodeError:
        raise ValueError("staging_retirement_docker_contract_invalid") from None


def _retirement_file(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError("staging_retirement_identity_file_missing")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("staging_retirement_identity_file_invalid") from None
    if not isinstance(value, dict):
        raise ValueError("staging_retirement_identity_file_invalid")
    return value


def _retirement_identity(manifest: dict, current: dict, spec: dict, run_id: str) -> tuple[Path, str]:
    project = "binhu-staging-event-pipeline-" + run_id.lower()
    root = Path("/srv/binhu-environments/staging-event-pipeline") / run_id
    current_run = current.get("run_id")
    if (run_id not in RETIRE_TARGETS or manifest.get("environment") != "staging"
            or manifest.get("run_id") != run_id or manifest.get("project") != project
            or manifest.get("production_data") not in (None, False)
            or current.get("environment") != "staging" or current_run not in RETIRE_TARGETS
            or (current_run == run_id and current.get("project") != project)
            or current.get("started") is not True
            or current.get("acceptance") == "passed"):
        raise ValueError("staging_retirement_run_identity_mismatch")
    architecture = current.get("architecture", manifest.get("architecture"))
    if isinstance(architecture, dict) and architecture.get("active") is True:
        raise ValueError("staging_retirement_architecture_active")
    if (root.is_symlink() or not root.is_dir() or spec.get("name") != project
            or set(spec.get("services", {})) != set(manifest.get("images", {}).get("services", []))):
        # Older manifests do not keep a service list; their compose model is
        # still bounded by the fixed run-scoped project name and labels below.
        if (root.is_symlink() or not root.is_dir() or spec.get("name") != project
                or not isinstance(spec.get("services"), dict) or not spec.get("services")):
            raise ValueError("staging_retirement_compose_identity_mismatch")
    backend = spec.get("networks", {}).get("backend", {})
    if backend != {"external": True, "name": BACKEND_NETWORK}:
        raise ValueError("staging_retirement_network_contract_mismatch")
    forbidden = json.dumps(spec, sort_keys=True).lower()
    production_identity = "binhu-" + "production"
    if production_identity in forbidden or "production_data\": true" in forbidden:
        raise ValueError("staging_retirement_production_reference")
    compose_path = root / "compose.json"
    expected_hash = (manifest.get("hashes") or {}).get("compose.json")
    if (compose_path.is_symlink() or not compose_path.is_file() or not isinstance(expected_hash, str)
            or hashlib.sha256(compose_path.read_bytes()).hexdigest() != expected_hash):
        raise ValueError("staging_retirement_compose_hash_mismatch")
    return root, project


def _failed_retirement_identity(manifest: dict, spec: dict, run_id: str) -> tuple[Path, str]:
    project = "binhu-staging-event-pipeline-" + run_id.lower()
    root = Path("/srv/binhu-environments/staging-event-pipeline") / run_id
    if (run_id not in FAILED_RETIRE_TARGETS or manifest.get("environment") != "staging"
            or manifest.get("run_id") != run_id or manifest.get("project") != project
            or manifest.get("production_data") not in (None, False)):
        raise ValueError("staging_retirement_run_identity_mismatch")
    if (root.is_symlink() or not root.is_dir() or spec.get("name") != project
            or not isinstance(spec.get("services"), dict) or not spec.get("services")):
        raise ValueError("staging_retirement_compose_identity_mismatch")
    backend = spec.get("networks", {}).get("backend", {})
    if backend != {"external": True, "name": BACKEND_NETWORK}:
        raise ValueError("staging_retirement_network_contract_mismatch")
    forbidden = json.dumps(spec, sort_keys=True).lower()
    production_identity = "binhu-" + "production"
    if production_identity in forbidden or 'production_data": true' in forbidden:
        raise ValueError("staging_retirement_production_reference")
    compose_path = root / "compose.json"
    expected_hash = (manifest.get("hashes") or {}).get("compose.json")
    if (compose_path.is_symlink() or not compose_path.is_file() or not isinstance(expected_hash, str)
            or hashlib.sha256(compose_path.read_bytes()).hexdigest() != expected_hash):
        raise ValueError("staging_retirement_compose_hash_mismatch")
    return root, project


def _failed_retirement_evidence(run_id: str) -> list[dict[str, str]]:
    """Require an existing, redacted failure record for the exact run."""
    root = STATE / "evidence" / run_id
    if root.is_symlink() or not root.is_dir():
        raise ValueError("staging_retirement_failure_evidence_missing")
    result: list[dict[str, str]] = []
    for path in sorted(root.rglob("failure.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if (not isinstance(payload, dict) or payload.get("environment") != "staging"
                or payload.get("run_id") != run_id
                or payload.get("status") != "failed" and payload.get("acceptance") != "failed"):
            continue
        result.append({
            "path": path.relative_to(root).as_posix(),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        })
    if not result:
        raise ValueError("staging_retirement_failure_evidence_missing")
    return result


def _retirement_inspect(names: list[str]) -> dict[str, dict]:
    if not names:
        return {}
    payload = _retirement_json(["docker", "inspect", *names])
    if not isinstance(payload, list) or len(payload) != len(names):
        raise ValueError("staging_retirement_container_identity_invalid")
    result = {}
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("staging_retirement_container_identity_invalid")
        name = str(item.get("Name", "")).lstrip("/")
        state = item.get("State") or {}
        labels = (item.get("Config") or {}).get("Labels") or {}
        networks = item.get("NetworkSettings", {}).get("Networks", {}) or {}
        result[name] = {
            "id": str(item.get("Id", "")), "image": str(item.get("Image", "")),
            "status": state.get("Status"), "started_at": state.get("StartedAt"),
            "restart_count": item.get("RestartCount"),
            "environment": labels.get("binhu.environment"), "run_id": labels.get("binhu.run_id"),
            "project": labels.get("com.docker.compose.project"),
            "service": labels.get("com.docker.compose.service"),
            "networks": sorted(networks),
        }
    return result


def _retirement_jobs(jobmanager: str, run_id: str) -> list[dict]:
    result = subprocess.run(
        ["docker", "exec", jobmanager, "/bin/sh", "-c",
         "wget -qO- http://127.0.0.1:8081/jobs/overview"],
        check=False, capture_output=True, text=True, timeout=15,
    )
    if result.returncode:
        raise ValueError("staging_retirement_flink_probe_failed")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise ValueError("staging_retirement_flink_probe_invalid") from None
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        raise ValueError("staging_retirement_flink_probe_invalid")
    safe = []
    terminal_states = {"CANCELED", "FAILED", "FINISHED", "SUSPENDED"}
    for job in jobs:
        if not isinstance(job, dict):
            raise ValueError("staging_retirement_foreign_flink_job")
        state = str(job.get("state", "")).upper()
        if job.get("name") != run_id and state not in terminal_states:
            raise ValueError("staging_retirement_foreign_flink_job")
        safe.append({
            "jid": job.get("jid"),
            "name": job.get("name") if job.get("name") == run_id else "terminal-job",
            "state": state,
        })
    return safe


def _retirement_snapshot(run_id: str, project: str, *, successor: str = RETIRE_SUCCESSOR) -> dict:
    ids = _retirement_run([
        "docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}",
    ]).stdout.split()
    old = _retirement_inspect(ids)
    if not old:
        raise ValueError("staging_retirement_target_containers_missing")
    for name, item in old.items():
        if (item["environment"] != "staging" or item["run_id"] != run_id
                or item["project"] != project or item["status"] != "running"):
            raise ValueError("staging_retirement_target_container_identity_mismatch")

    core = _retirement_inspect([*STAGING_CORE, *PRODUCTION_CORE])
    if set(core) != set((*STAGING_CORE, *PRODUCTION_CORE)) or any(
            core[name]["status"] != "running" for name in (*STAGING_CORE, *PRODUCTION_CORE)):
        raise ValueError("staging_retirement_core_service_unhealthy")

    network_payload = _retirement_json(["docker", "network", "inspect", BACKEND_NETWORK])
    if not isinstance(network_payload, list) or len(network_payload) != 1:
        raise ValueError("staging_retirement_backend_network_invalid")
    network = network_payload[0]
    labels = network.get("Labels") or {}
    members = {entry.get("Name") for entry in (network.get("Containers") or {}).values()}
    expected_members = {
        "binhu-staging-environment-mysql-1", "binhu-staging-redis-1",
    }
    if run_id in RETIRE_TARGETS:
        # The two approved runs may be retired in either order. Require both
        # connectors for every live approved peer and reject foreign members.
        for approved_run in RETIRE_TARGETS:
            peer = {
                f"binhu-staging-event-pipeline-{approved_run.lower()}-business-bridge-1",
                f"binhu-staging-event-pipeline-{approved_run.lower()}-backend-outbox-relay-1",
            }
            present = peer & members
            if approved_run == run_id and present != peer:
                raise ValueError("staging_retirement_backend_network_membership_mismatch")
            if approved_run != run_id and present not in (set(), peer):
                raise ValueError("staging_retirement_backend_network_membership_mismatch")
            expected_members.update(present)
    else:
        expected_members.update({
            f"binhu-staging-event-pipeline-{run_id.lower()}-business-bridge-1",
            f"binhu-staging-event-pipeline-{run_id.lower()}-backend-outbox-relay-1",
            f"binhu-staging-event-pipeline-{successor.lower()}-business-bridge-1",
            f"binhu-staging-event-pipeline-{successor.lower()}-backend-outbox-relay-1",
        })
    if (network.get("Name") != BACKEND_NETWORK or network.get("Driver") != "bridge"
            or network.get("Internal") is not True or labels.get("binhu.environment") != "staging"
            or labels.get("binhu.role") != "pipeline-backend-access" or members != expected_members):
        raise ValueError("staging_retirement_backend_network_membership_mismatch")
    connectors = _retirement_inspect(sorted(expected_members - {
        "binhu-staging-environment-mysql-1", "binhu-staging-redis-1",
    }))
    for name, item in connectors.items():
        expected_run = next(
            (approved_run for approved_run in RETIRE_TARGETS
             if f"-{approved_run.lower()}-" in name),
            successor if successor.lower() in name else run_id,
        )
        expected_service = "business-bridge" if name.endswith("business-bridge-1") else "backend-outbox-relay"
        if (item["status"] != "running" or item["environment"] != "staging"
                or item["run_id"] != expected_run or item["project"] != "binhu-staging-event-pipeline-" + expected_run.lower()
                or item["service"] != expected_service or BACKEND_NETWORK not in item["networks"]):
            raise ValueError("staging_retirement_replacement_connector_invalid")

    volumes = _retirement_run([
        "docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}",
    ]).stdout.split()
    volume_details = _retirement_json(["docker", "volume", "inspect", *volumes]) if volumes else []
    if not isinstance(volume_details, list) or len(volume_details) != len(volumes):
        raise ValueError("staging_retirement_volume_identity_invalid")
    safe_volumes = sorted(str(item.get("Name", "")) for item in volume_details if isinstance(item, dict))
    if safe_volumes != sorted(volumes):
        raise ValueError("staging_retirement_volume_identity_invalid")

    jobs = _retirement_jobs(
        f"binhu-staging-event-pipeline-{run_id.lower()}-jobmanager-1", run_id,
    )
    available = None
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        if line.startswith("MemAvailable:"):
            available = int(line.split()[1])
            break
    if available is None:
        raise ValueError("staging_retirement_memory_probe_failed")
    return {
        "target_containers": old, "volumes": safe_volumes,
        "backend_network_id": network.get("Id"), "backend_members": sorted(members),
        "replacement_connectors": connectors, "core_services": core,
        "active_flink_jobs": jobs, "mem_available_kib": available,
    }



def _project_containers(project: str) -> dict[str, dict]:
    ids = _retirement_run([
        "docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}",
    ]).stdout.split()
    return _retirement_inspect(ids)


def _project_volumes(project: str) -> list[str]:
    return sorted(_retirement_run([
        "docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}",
    ]).stdout.split())


def _verify_active_task_generation(active_run: str) -> None:
    _retirement_run([
        "docker", "exec", "binhu-staging-backend-1", "python", "-B", "-c",
        "import sys; from config import settings as s; from redis import Redis; "
        "run=sys.argv[1]; assert s.APP_ENVIRONMENT == 'staging' and "
        "s.TASK_READ_MODEL_ENABLED and s.TASK_READ_MODEL_RUN_ID == run; "
        "r=Redis.from_url(s.REDIS_URL, decode_responses=True, socket_connect_timeout=3, socket_timeout=5); "
        "p='binhu:task-rm:v4:staging:'+run; "
        "assert r.mget(p+':state', p+':flink-checkpoint') == ['ready:'+run, run]",
        active_run,
    ], timeout=15)


def retire_superseded(run_id: str) -> None:
    """Remove only containers from a selected older Staging project."""
    if os.environ.get("SUDO_USER") or not RUN_RE.fullmatch(run_id):
        fail("root operator and exact Staging run required")
    current_path = STATE / "current.json"
    current = _retirement_file(current_path)
    active_run = str(current.get("run_id") or "")
    active_project = "binhu-staging-event-pipeline-" + active_run.lower()
    if (not RUN_RE.fullmatch(active_run) or run_id >= active_run
            or current.get("environment") != "staging" or current.get("started") is not True
            or current.get("project") != active_project or current.get("lifecycle_status") == "retired"):
        raise ValueError("staging_retirement_run_identity_mismatch")
    root = PIPELINE_RUNTIME_ROOT / run_id
    if root.resolve() != root:
        raise ValueError("staging_retirement_compose_identity_mismatch")
    manifest = _retirement_file(root / "manifest.json")
    compose_path = root / "compose.json"
    spec = _retirement_file(compose_path)
    project = "binhu-staging-event-pipeline-" + run_id.lower()
    services = spec.get("services", {})
    if (manifest.get("environment") != "staging" or manifest.get("run_id") != run_id
            or manifest.get("project") != project or manifest.get("production_data") not in (None, False)
            or spec.get("name") != project or not isinstance(services, dict) or not services
            or hashlib.sha256(compose_path.read_bytes()).hexdigest() != manifest.get("hashes", {}).get("compose.json")):
        raise ValueError("staging_retirement_compose_identity_mismatch")
    _verify_active_task_generation(active_run)
    targets = _project_containers(project)
    if not targets:
        print(json.dumps({"environment": "staging", "run_id": run_id, "status": "already_absent"}))
        return
    for name, item in targets.items():
        if (item["environment"] != "staging" or item["run_id"] != run_id or item["project"] != project
                or item["service"] not in services or not name.startswith(project + "-")
                or not SHA_RE.fullmatch(item["id"]) or item["status"] not in {"running", "exited", "created"}):
            raise ValueError("staging_retirement_target_container_identity_mismatch")
    protected_names = [*STAGING_CORE, *PRODUCTION_CORE, "binhu-redis", "binhu-event-relay"]
    core = _retirement_inspect(protected_names)
    active = _project_containers(active_project)
    required_services = {"jobmanager", "taskmanager", "business-bridge", "backend-outbox-relay"}
    if (set(core) != set(protected_names) or any(c["status"] != "running" for c in core.values())
            or not required_services.issubset({c["service"] for c in active.values() if c["status"] == "running"})):
        raise ValueError("staging_retirement_core_service_unhealthy")
    volumes = _project_volumes(project)
    evidence_root = STATE / "evidence" / run_id
    if evidence_root.resolve() != evidence_root:
        raise ValueError("staging_retirement_evidence_path_invalid")
    evidence_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    evidence = evidence_root / datetime.now(timezone.utc).strftime("superseded-%Y%m%dT%H%M%S%fZ")
    evidence.mkdir(mode=0o700)
    _write_private_evidence(evidence, "before.json", {
        "target": run_id, "active": active_run, "containers": targets, "volumes": volumes,
        "core": core, "active_containers": active,
    })
    try:
        if _retirement_file(current_path) != current:
            raise ValueError("staging_retirement_run_identity_mismatch")
        _verify_active_task_generation(active_run)
        running = [item["id"] for item in targets.values() if item["status"] == "running"]
        if running:
            _retirement_run(["docker", "stop", "--time", "30", *running], timeout=180)
        _retirement_run(["docker", "rm", *(item["id"] for item in targets.values())], timeout=120)
        if _project_containers(project) or _project_volumes(project) != volumes:
            raise ValueError("staging_retirement_target_or_volume_state_invalid")
        if _retirement_inspect(protected_names) != core or _project_containers(active_project) != active:
            raise ValueError("staging_retirement_core_service_changed")
        _verify_active_task_generation(active_run)
        result = {"environment": "staging", "run_id": run_id, "active_run_id": active_run,
                  "status": "retired", "containers_removed": len(targets),
                  "running_containers_stopped": len(running), "volumes_preserved": len(volumes)}
        _write_private_evidence(evidence, "result.json", result)
        print(json.dumps(result, sort_keys=True))
    except Exception:
        _write_private_evidence(evidence, "failure.json", {
            "run_id": run_id, "status": "failed", "reason": "staging_retirement_superseded_failed",
        })
        raise
    finally:
        _write_retirement_hashes(evidence)


def retire(run_id: str) -> None:
    if run_id not in RETIRE_TARGETS:
        fail("retirement target is not approved")
    candidate = Path("/srv/binhu-environments/staging-event-pipeline") / run_id
    current_path = STATE / "current.json"
    manifest_path = candidate / "manifest.json"
    compose_path = candidate / "compose.json"
    manifest = _retirement_file(manifest_path)
    current = _retirement_file(current_path)
    spec = _retirement_file(compose_path)
    root, project = _retirement_identity(manifest, current, spec, run_id)
    evidence_root = STATE / "evidence" / run_id
    if evidence_root.is_symlink() or evidence_root.parent.is_symlink():
        fail("retirement evidence path invalid")
    evidence_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    evidence = evidence_root / f"retirement-{stamp}"
    evidence.mkdir(mode=0o700)
    before = _retirement_snapshot(run_id, project)
    before.update({
        "environment": "staging", "run_id": run_id, "project": project,
        "current_sha256": hashlib.sha256(current_path.read_bytes()).hexdigest(),
        "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        "compose_sha256": hashlib.sha256(compose_path.read_bytes()).hexdigest(),
        "event_projection_paused_until_successor_apply": bool(before["active_flink_jobs"]),
    })
    _write_private_evidence(evidence, "before.json", before)
    try:
        _retirement_run(_retirement_command(root), timeout=300)
        after = _retirement_snapshot_after(run_id, project, before)
        if current.get("run_id") == run_id:
            current.update({
                "lifecycle_status": "retired", "retired_at": datetime.now(timezone.utc).isoformat(),
                "retirement_evidence": str(evidence),
            })
            staged = current_path.with_name("current.json.retirement-new")
            if staged.exists() or staged.is_symlink():
                raise ValueError("staging_retirement_state_temp_exists")
            staged.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            staged.chmod(0o600)
            os.replace(staged, current_path)
        result = {
            "environment": "staging", "run_id": run_id, "status": "retired",
            "containers_stopped": len(before["target_containers"]),
            "volumes_preserved": before["volumes"], "active_flink_jobs_stopped": before["active_flink_jobs"],
            "replacement_connectors_verified": sorted(before["replacement_connectors"]),
            "backend_network_preserved": before["backend_network_id"] == after["backend_network_id"],
            "production_and_staging_core_unchanged": before["core_services"] == after["core_services"],
            "mem_available_kib": after["mem_available_kib"],
            "production_data": False, "evidence": str(evidence),
        }
        _write_private_evidence(evidence, "result.json", result)
        _write_retirement_hashes(evidence)
        print(json.dumps(result, sort_keys=True))
    except BaseException as error:
        safe_code = str(error) if isinstance(error, ValueError) and re.fullmatch(r"staging_retirement_[a-z_]+", str(error)) else "staging_retirement_failed"
        _write_private_evidence(evidence, "failure.json", {
            "environment": "staging", "run_id": run_id, "status": "failed",
            "error_code": safe_code,
        })
        _write_retirement_hashes(evidence)
        raise


def retire_failed(run_id: str) -> None:
    """Retire one failed, non-current run without changing the active pointer."""
    if run_id not in FAILED_RETIRE_TARGETS:
        fail("failed retirement target is not approved")
    candidate = Path("/srv/binhu-environments/staging-event-pipeline") / run_id
    manifest_path = candidate / "manifest.json"
    compose_path = candidate / "compose.json"
    manifest = _retirement_file(manifest_path)
    spec = _retirement_file(compose_path)
    root, project = _failed_retirement_identity(manifest, spec, run_id)
    failure_evidence = _failed_retirement_evidence(run_id)
    evidence_root = STATE / "evidence" / run_id
    if evidence_root.is_symlink() or evidence_root.parent.is_symlink():
        fail("retirement evidence path invalid")
    evidence_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    evidence = evidence_root / f"retirement-{stamp}"
    evidence.mkdir(mode=0o700)
    before = _retirement_snapshot(run_id, project, successor=FAILED_RETIRE_SUCCESSOR)
    if before["active_flink_jobs"]:
        raise ValueError("staging_retirement_active_flink_job")
    before.update({
        "environment": "staging", "run_id": run_id, "project": project,
        "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        "compose_sha256": hashlib.sha256(compose_path.read_bytes()).hexdigest(),
        "failure_evidence": failure_evidence,
        "active_pointer_unchanged": True,
    })
    _write_private_evidence(evidence, "before.json", before)
    try:
        _retirement_run(_retirement_command(root), timeout=300)
        after = _retirement_snapshot_after(
            run_id, project, before, successor=FAILED_RETIRE_SUCCESSOR,
        )
        result = {
            "environment": "staging", "run_id": run_id, "status": "retired",
            "containers_stopped": len(before["target_containers"]),
            "volumes_preserved": before["volumes"],
            "active_flink_jobs_stopped": before["active_flink_jobs"],
            "backend_network_preserved": before["backend_network_id"] == after["backend_network_id"],
            "production_and_staging_core_unchanged": before["core_services"] == after["core_services"],
            "active_pointer_unchanged": True,
            "mem_available_kib": after["mem_available_kib"],
            "production_data": False, "evidence": str(evidence),
        }
        _write_private_evidence(evidence, "result.json", result)
        _write_retirement_hashes(evidence)
        print(json.dumps(result, sort_keys=True))
    except BaseException as error:
        safe_code = str(error) if isinstance(error, ValueError) and re.fullmatch(
            r"staging_retirement_[a-z_]+", str(error)
        ) else "staging_retirement_failed"
        _write_private_evidence(evidence, "failure.json", {
            "environment": "staging", "run_id": run_id, "status": "failed",
            "error_code": safe_code,
        })
        _write_retirement_hashes(evidence)
        raise


def _write_private_evidence(directory: Path, name: str, payload: dict) -> None:
    target = directory / name
    with target.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, sort_keys=True)
        stream.write("\n")
    target.chmod(0o600)


def _write_retirement_hashes(directory: Path) -> None:
    hashes = {item.name: hashlib.sha256(item.read_bytes()).hexdigest()
              for item in directory.iterdir() if item.is_file() and item.name != "sha256.json"}
    _write_private_evidence(directory, "sha256.json", hashes)


def _retirement_snapshot_after(
    run_id: str, project: str, before: dict, *, successor: str = RETIRE_SUCCESSOR,
) -> dict:
    ids = _retirement_run([
        "docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}",
    ]).stdout.split()
    if ids:
        raise ValueError("staging_retirement_target_containers_remain")
    volumes = _retirement_run([
        "docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}",
    ]).stdout.split()
    if sorted(volumes) != before["volumes"]:
        raise ValueError("staging_retirement_volume_set_changed")
    core = _retirement_inspect([*STAGING_CORE, *PRODUCTION_CORE])
    if core != before["core_services"]:
        raise ValueError("staging_retirement_core_service_changed")
    network_payload = _retirement_json(["docker", "network", "inspect", BACKEND_NETWORK])
    if not isinstance(network_payload, list) or len(network_payload) != 1:
        raise ValueError("staging_retirement_backend_network_changed")
    network = network_payload[0]
    members = {entry.get("Name") for entry in (network.get("Containers") or {}).values()}
    expected_members = set(before["backend_members"]) - {
        f"binhu-staging-event-pipeline-{run_id.lower()}-business-bridge-1",
        f"binhu-staging-event-pipeline-{run_id.lower()}-backend-outbox-relay-1",
    }
    if (network.get("Id") != before["backend_network_id"] or members != expected_members):
        raise ValueError("staging_retirement_backend_network_changed")
    available = None
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        if line.startswith("MemAvailable:"):
            available = int(line.split()[1])
            break
    if available is None:
        raise ValueError("staging_retirement_memory_probe_failed")
    return {
        "backend_network_id": network.get("Id"),
        "backend_members": sorted(members),
        "core_services": core,
        "mem_available_kib": available,
    }


def main() -> None:
    if os.geteuid() != 0:
        fail("root execution required")
    if len(sys.argv) == 2 and sys.argv[1] == "status":
        status(); return
    if len(sys.argv) == 3 and sys.argv[1] == "diagnose-measure":
        diagnose_measure_failure(sys.argv[2]); return
    if len(sys.argv) == 3 and sys.argv[1] == "diagnose-prepare":
        diagnose_prepare_failure(sys.argv[2]); return
    if len(sys.argv) == 6 and sys.argv[1] == "prepare":
        prepare(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]); return
    if len(sys.argv) == 3 and sys.argv[1] in {"measure", "apply", "switch", "rollback"}:
        control(sys.argv[2], sys.argv[1]); return
    if len(sys.argv) == 3 and sys.argv[1] == "retire":
        retire(sys.argv[2]); return
    if len(sys.argv) == 3 and sys.argv[1] == "retire-superseded":
        retire_superseded(sys.argv[2]); return
    if len(sys.argv) == 3 and sys.argv[1] == "retire-failed":
        retire_failed(sys.argv[2]); return
    if (len(sys.argv) == 5 and sys.argv[1] == "sample"
            and re.fullmatch(r"[1-9][0-9]{9}", sys.argv[3])
            and re.fullmatch(r"STG-[0-9]{8}-[0-9]{2}", sys.argv[2])):
        control(sys.argv[2], "sample", int(sys.argv[4]), load_run_id=sys.argv[3]); return
    if (len(sys.argv) == 7 and sys.argv[1] == "sample"
            and re.fullmatch(r"[1-9][0-9]{9}", sys.argv[4])
            and sys.argv[5] == "production_paused"
            and re.fullmatch(r"PROD-PAUSE-[0-9]{8}-[0-9]{2}", sys.argv[6])):
        control(sys.argv[2], "sample", int(sys.argv[4]),
                "production_paused", sys.argv[6], load_run_id=sys.argv[3]); return
    if (len(sys.argv) == 4 and sys.argv[1] == "run"
            and re.fullmatch(r"STG-[0-9]{8}-[0-9]{2}", sys.argv[2])
            and re.fullmatch(r"STG-[0-9]{8}-[0-9]{2}", sys.argv[3])):
        seed(sys.argv[2], sys.argv[3]); return
    if (len(sys.argv) == 6 and sys.argv[1] == "verify"
            and re.fullmatch(r"STG-[0-9]{8}-[0-9]{2}", sys.argv[2])
            and re.fullmatch(r"STG-[0-9]{8}-[0-9]{2}", sys.argv[3])):
        verify(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]); return
    fail("fixed command required")


if __name__ == "__main__":
    main()
