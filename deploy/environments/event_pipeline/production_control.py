"""Fixed local maintenance for the Production instruction-audit read model."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .business_bridge import PRODUCTION_TASK_CONSUMER_GROUP
from .flink_submission import FlinkRest, validate_runtime
from .identity import validate_identity
from .production_compose import DEPENDENCIES, IMAGE_KEYS, KAFKA_CLI_HEAP
from .production_compose import bridge_environment, compose, pipeline_sql, runtime_environment
from .production_redis import (
    APPLICATION_NETWORK, BRIDGE_USER, FLINK_USER, PIPELINE_NETWORK, PIPELINE_PROJECT, REDIS_HOST, REDIS_NETWORK,
    STREAM_KEY, acl_file, verify_access_network,
)


PRODUCTION = Path("/root/binhu")
RELEASE = Path("/var/lib/binhu-deploy/current.json")
STAGING = Path("/srv/binhu-environments/staging-event-pipeline")
STAGING_EVIDENCE = Path("/srv/deploy-backups/environment-triad/staging-task-read-model")
RUNTIME = Path("/srv/binhu-environments/production-task-read-model")
OVERRIDE = PRODUCTION / "docker-compose.override.yml"
REDIS_IMAGE = "sha256:fbdbaea47b9ae4ecc2082ecdb4e1cea81e32176ffb1dcf643d422ad07427e5d9"
DEPENDENCY_HASHES = dict(zip(DEPENDENCIES, (
    "1086f3eee73d727e234860fcd03adafc0d76f2fc70a25d39c36427693fff749d",
    "50d243cf0e1aac67c2c81c9fb2e9b32bb7d7124b9594df009efa8122e3df1c75",
    "d77962877d010777cff997015da90ee689f0f4bb76848340e1488f2b83332af5",
), strict=True))
BACKEND = "binhu-backend"
REDIS = "binhu-redis"
KAFKA = f"{PIPELINE_PROJECT}-production-kafka-1"
JM = f"{PIPELINE_PROJECT}-jobmanager-1"
TM = f"{PIPELINE_PROJECT}-taskmanager-1"
BRIDGE = f"{PIPELINE_PROJECT}-production-bridge-1"
TOPIC = "production.task.read-model.v4"


class Refused(RuntimeError):
    pass


def require(condition, code):
    if not condition:
        raise Refused(code)


def trusted(path: Path) -> Path:
    require(path.resolve() == path and path.is_file() and path.stat().st_uid == 0
            and not path.stat().st_mode & 0o022, "untrusted_production_input")
    return path


def digest(path):
    with trusted(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def read(path):
    return json.loads(trusted(path).read_text(encoding="utf-8"))


def dump(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.write("\n")


def command(*args, timeout=45, data=None):
    result = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout,
                            env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                                 "HOME": "/root"})
    require(result.returncode == 0, "production_command_" + re.sub(r"[^a-z0-9]+", "_", args[1]))
    return result.stdout.strip()


def docker(*args, **kwargs):
    return command("docker", *args, **kwargs)


def inspect(name, kind="container"):
    result, = json.loads(docker("inspect", "--type", kind, name))
    return result


def env(item):
    return dict(value.split("=", 1) for value in item["Config"]["Env"])


def wait(check, code, seconds=120):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if result := check():
                return result
        except (Refused, ValueError, subprocess.TimeoutExpired):
            pass
        time.sleep(3)
    raise Refused(code)


def accepted_staging(release):
    app_run = release["staging_run_id"]
    artifact = release["artifact_id"]
    matches = []
    for path in STAGING_EVIDENCE.glob("STG-*-http-acceptance-*/result.json"):
        result = read(path)
        run = result.get("run_id", "")
        if (result.get("environment") == "staging" and result.get("pass") is True
                and result.get("production_modified") is False
                and result.get("application_run_id") == app_run and result.get("artifact_id") == artifact):
            validate_identity("staging", run)
            matches.append((path.parent, run))
    require(len(matches) == 1, "production_staging_acceptance_not_unique")
    evidence, run = matches[0]
    for phase, code in (("redis_reads", "200"), ("redis_unavailable", "503"),
                        ("mysql_fallback", "200"), ("redis_restored", "200")):
        report = read(evidence / f"{phase}.json")
        require(report.get("http_status_counts") == {code: 6}, "production_staging_http_evidence_invalid")
    for phase in ("measure-before", "measure-after"):
        report = read(evidence / f"{phase}.json")
        require(report.get("run_id") == run and report.get("mismatch_count") == 0
                and report.get("flink_checkpoint_live") is True, "production_staging_reconcile_invalid")
    root = STAGING / run
    manifest = read(root / "manifest.json")
    require(manifest.get("run_id") == run and manifest.get("environment") == "staging"
            and manifest.get("started") is True, "production_staging_pipeline_invalid")
    return root, manifest, evidence.name


def selected_release():
    release = read(RELEASE)
    require(release.get("status") == "success" and release.get("release_kind") == "staging-promotion"
            and re.fullmatch(r"[0-9a-f]{40}", release.get("commit", ""))
            and re.fullmatch(r"sha256:[0-9a-f]{64}", release.get("image_id", ""))
            and digest(PRODUCTION / "docker-compose.yml") == release.get("production_compose_sha256"),
            "production_application_release_mismatch")
    return release


def redis_probe(script):
    return json.loads(docker("exec", BACKEND, "python", "-c", """
from config import settings
from redis import Redis
import json
assert settings.APP_ENVIRONMENT == 'production'
r=Redis.from_url(settings.REDIS_URL,decode_responses=True,socket_timeout=5)
""" + script))


def verify_redis_volume(image, volume, *, acl=None):
    redis = inspect(REDIS)
    mount_list = redis["Mounts"]
    mounts = {m.get("Destination"): m for m in mount_list}
    acl_path = "/etc/redis/task-read-model.acl"
    expected_mounts = {"/data"} if acl is None else {"/data", acl_path}
    data = mounts.get("/data", {})
    networks = redis["NetworkSettings"]["Networks"]
    expected_networks = {APPLICATION_NETWORK} if acl is None else {APPLICATION_NETWORK, REDIS_NETWORK}
    require(redis["Image"] == image and len(mount_list) == len(expected_mounts) and set(mounts) == expected_mounts
            and data.get("Type") == "volume" and data.get("Name") == volume and data.get("RW") is True
            and set(networks) == expected_networks and redis["State"]["Health"]["Status"] == "healthy",
            "production_redis_identity_mismatch")
    if acl is not None:
        auth = mounts[acl_path]
        require(auth.get("Type") == "bind" and auth.get("Source") == str(acl) and auth.get("RW") is False,
                "production_redis_acl_mount_mismatch")


def validate_redis_headroom(memory):
    ceiling = memory.get("maxmemory")
    used = memory.get("used_memory")
    require(type(ceiling) is int and ceiling == 1024 ** 3 and type(used) is int
            and 0 < used <= ceiling * 3 // 4 and memory.get("maxmemory_policy") == "noeviction",
            "production_redis_headroom_insufficient")
    return {"used_memory_bytes": used, "maxmemory_bytes": ceiling}


class ProductionPipeline:
    def __init__(self, service, run_id):
        validate_identity("production", run_id)
        self.service, self.run = service, run_id
        self.root = RUNTIME / run_id
        self.config = self.root / "compose.json"
        self.release = selected_release()
        self.image = self.release["image_id"]

    def app(self, selected, enabled):
        backend = inspect(BACKEND)
        config = env(backend)
        labels = backend["Config"]["Labels"]
        require(backend["Image"] == self.image and backend["State"]["Running"] is True
                and labels.get("com.docker.compose.project") == "binhu"
                and labels.get("com.docker.compose.service") == "backend"
                and config.get("APP_ENVIRONMENT") == "production"
                and config.get("MYSQL_ONLINE_DATA_DB") == "OnlineData"
                and config.get("MYSQL_PLATFORM_DB") == "PlatformData"
                and config.get("ONLINE_SUMMARY_FACT_OUTBOX_ENABLED") == "false"
                and config.get("TASK_READ_MODEL_RUN_ID", "") == selected
                and config.get("TASK_READ_MODEL_ENABLED") == str(enabled).lower(),
                "production_backend_identity_mismatch")
        require(json.loads(self.service.request_status("/api/health")[1]).get("version") == self.release["version"],
                "production_backend_version_mismatch")
        return config

    def stack(self, *args, timeout=150):
        return docker("compose", "--project-directory", str(self.root), "-f", str(self.config),
                      "-p", PIPELINE_PROJECT, *args, timeout=timeout)

    def redis_compose(self, *args, use_override=True):
        files = ["-f", str(PRODUCTION / "docker-compose.yml")]
        if use_override:
            files += ["-f", str(OVERRIDE)]
        return docker("compose", "--project-directory", str(PRODUCTION), "--env-file", str(PRODUCTION / ".env"),
                      "-p", "binhu", *files, *args, timeout=150)

    def network(self):
        return verify_access_network(self.run, inspect(REDIS_NETWORK, "network"),
                                     {name: inspect(name) for name in (REDIS, BRIDGE, TM)})

    def backend_command(self, module, action):
        timeout = 900
        return json.loads(docker("exec", "-e", f"TASK_READ_MODEL_RUN_ID={self.run}", BACKEND,
                                 "timeout", "--kill-after=5", str(timeout), "python", "-B",
                                 "-m", "migrations." + module, action, timeout=timeout + 15))

    def kafka(self, utility, *args):
        return docker("exec", "-e", f"KAFKA_HEAP_OPTS={KAFKA_CLI_HEAP}", KAFKA,
                      f"/opt/kafka/bin/kafka-{utility}.sh", "--bootstrap-server", "127.0.0.1:9092", *args)

    def audit_topics(self):
        for topic in (TOPIC, "production.task.read-model.dlq.v4", "production.registry.storage.v1"):
            definition = self.kafka("topics", "--describe", "--topic", topic)
            require(re.search(r"\bPartitionCount: 3\s+ReplicationFactor: 1\b", definition)
                    and len(re.findall(r"\bLeader: 1\s+Replicas: 1\s+Isr: 1\b", definition)) == 3,
                    "production_kafka_topic_mismatch")

    def install(self):
        config = self.app("", False)
        self.service.probe_application()
        staging, manifest, acceptance = accepted_staging(self.release)
        images = {name: manifest["images"][name] for name in IMAGE_KEYS}
        require(all(inspect(image, "image")["Id"] == image for image in (*images.values(), self.image, REDIS_IMAGE)),
                "production_immutable_image_missing")
        jar = staging / "pipeline-job.jar"
        jar_sha = digest(jar)
        require(jar_sha == manifest["hashes"]["pipeline-job.jar"], "production_flink_jar_hash_mismatch")
        dependencies = STAGING.with_name("staging-event-pipeline-dependencies")
        for name, expected in DEPENDENCY_HASHES.items():
            require(digest(dependencies / name) == expected, "production_flink_dependency_hash_mismatch")
        require(not OVERRIDE.exists() and not OVERRIDE.is_symlink()
                and not docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={PIPELINE_PROJECT}")
                and not docker("network", "ls", "-q", "--filter", f"name=^{REDIS_NETWORK}$")
                and not docker("network", "ls", "-q", "--filter", f"name=^{PIPELINE_NETWORK}$")
                and not docker("volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={PIPELINE_PROJECT}"),
                "production_pipeline_or_override_already_exists")
        require(shutil.disk_usage(RUNTIME.parent).free >= 10 * 1024**3
                and int(re.search(r"(?m)^MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) >= 8 * 1024**2,
                "production_pipeline_capacity_insufficient")
        for module in ("task_command_read_model", "task_view_state_revisions"):
            require(self.backend_command(module, "verify").get("consistent") is True, "production_task_schema_not_ready")
        existing = inspect(REDIS)
        (mount,) = existing["Mounts"]
        require(existing["Image"] == REDIS_IMAGE and set(existing["NetworkSettings"]["Networks"]) == {APPLICATION_NETWORK}
                and mount["Type"] == "volume" and mount["Destination"] == "/data"
                and existing["Config"]["Labels"].get("com.docker.compose.service") == "redis",
                "production_redis_baseline_invalid")
        volume = mount["Name"]
        baseline = redis_probe("""
assert r.acl_users()==['default'] and r.ping()
assert r.config_get('aclfile')['aclfile']==''
assert r.config_get('dir')['dir']=='/data' and r.config_get('dbfilename')['dbfilename']=='dump.rdb'
assert r.config_get('maxmemory-policy')['maxmemory-policy']=='noeviction'
assert int(r.config_get('maxmemory')['maxmemory'])==1073741824 and r.info('persistence')['aof_enabled']==1
print(json.dumps(r.acl_list()[0]))
""")
        self.root.mkdir(parents=True, mode=0o711)
        self.root.chmod(0o711)
        evidence = self.root / "evidence"
        evidence.mkdir(mode=0o700)
        dump(evidence / "identity.json", {"environment": "production", "run_id": self.run, "release": self.release,
             "staging_acceptance": acceptance, "images": images, "jar_sha256": jar_sha, "dependencies": DEPENDENCY_HASHES})
        dump(evidence / "mysql-backup.json", [self.service.backup_database(evidence, db) for db in ("OnlineData", "PlatformData")])
        redis_probe("""
import time
previous = r.lastsave()
while int(time.time()) <= int(previous.timestamp()): time.sleep(.1)
r.bgsave()
end = time.monotonic()+15
while int(r.lastsave().timestamp()) <= int(previous.timestamp()):
    assert time.monotonic()<end
    time.sleep(.2)
assert r.info('persistence')['rdb_last_bgsave_status']=='ok'
print(json.dumps(True))
""")
        redis_rdb = evidence / "redis-before.rdb"
        docker("cp", f"{REDIS}:/data/dump.rdb", str(redis_rdb))
        redis_rdb.chmod(0o600)
        dump(evidence / "redis-backup.json", {"redis_image": REDIS_IMAGE, "volume": volume, "sha256": digest(redis_rdb)})
        bridge_password, flink_password = (secrets.token_hex(32) for _ in range(2))
        acl = self.root / "redis.acl"
        acl.write_text(acl_file(self.run, baseline, bridge_password, flink_password), encoding="utf-8")
        os.chown(acl, 999, 999)
        acl.chmod(0o400)
        for name, values in (("bridge.env", bridge_environment(self.run, bridge_password)),
                             ("runtime.env", runtime_environment(self.run, flink_password, config["TASK_EVENT_ENCRYPTION_KEY"]))):
            (self.root / name).write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
        artifacts = self.root / "artifacts"
        (artifacts / "dependencies").mkdir(parents=True, mode=0o755)
        for folder in (artifacts, artifacts / "dependencies"):
            folder.chmod(0o755)
        (artifacts / "pipeline.sql").write_text(pipeline_sql(self.run), encoding="utf-8")
        shutil.copyfile(jar, artifacts / "pipeline-job.jar")
        for name in DEPENDENCIES:
            shutil.copyfile(dependencies / name, artifacts / "dependencies" / name)
        for file in artifacts.rglob("*"):
            if file.is_file():
                file.chmod(0o644)
        # Container code comes from this installed revision; only code, never the Staging env files.
        shutil.copytree(Path(__file__).resolve().parent, self.root / "code", ignore=shutil.ignore_patterns("__pycache__"))
        dump(self.config, compose(images, self.run))
        require(digest(artifacts / "pipeline-job.jar") == jar_sha
                and all(digest(artifacts / "dependencies" / n) == h for n, h in DEPENDENCY_HASHES.items()),
                "production_runtime_copy_mismatch")
        model = {"services": {"redis": {
            "image": REDIS_IMAGE, "pull_policy": "never",
            "command": ["redis-server", "--aclfile", "/etc/redis/task-read-model.acl", "--appendonly", "yes",
                        "--appendfsync", "everysec", "--maxmemory", "1gb", "--maxmemory-policy", "noeviction"],
            "volumes": [f"{acl}:/etc/redis/task-read-model.acl:ro"],
            "networks": {"default": {}, "task-read-model": {"aliases": [REDIS_HOST]}}}},
            "networks": {"task-read-model": {"name": REDIS_NETWORK, "external": True}}}
        redis_switched = False
        try:
            docker("network", "create", "--internal", "--driver", "bridge", "--label", "binhu.environment=production",
                   "--label", "binhu.role=task-read-model-redis", REDIS_NETWORK)
            self.stack("config", "--quiet")
            self.stack("up", "-d", "production-kafka")
            wait(lambda: inspect(KAFKA)["State"]["Health"]["Status"] == "healthy", "production_kafka_unhealthy", 240)
            self.stack("run", "--rm", "--no-deps", "provision-production-topics")
            self.audit_topics()
            self.stack("up", "-d", "--no-deps", "schema-registry")
            wait(lambda: self.stack("run", "--rm", "--no-deps", "register-production-schema"),
                 "production_schema_registry_not_ready")
            dump(OVERRIDE, model)
            settings = json.loads(self.redis_compose("config", "--format", "json"))["services"]["redis"]
            require(settings.get("image") == REDIS_IMAGE and set(settings["networks"]) == {"default", "task-read-model"}
                    and any(m.get("type") == "volume" and m.get("target") == "/data" for m in settings["volumes"]),
                    "production_redis_compose_invalid")
            redis_switched = True
            self.redis_compose("up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate", "redis")
            wait(lambda: redis_probe("print(json.dumps(r.ping() and len(r.acl_users())==3))"), "production_redis_acl_not_ready")
            verify_redis_volume(REDIS_IMAGE, volume, acl=acl)
            self.service.probe_application()
            self.stack("up", "-d", "--no-deps", "jobmanager", "taskmanager", "production-bridge")
            checkpoint_volume = inspect(f"{PIPELINE_PROJECT}_flink-checkpoints", "volume")
            require(checkpoint_volume["Labels"].get("com.docker.compose.project") == PIPELINE_PROJECT,
                    "production_flink_checkpoint_volume_wrong")
            mountpoint = Path(checkpoint_volume["Mountpoint"])
            require(mountpoint.is_dir() and mountpoint.resolve() == mountpoint, "production_flink_checkpoint_mount_wrong")
            os.chown(mountpoint, 9999, 9999)
            wait(lambda: inspect(TM)["State"]["Health"]["Status"] == "healthy", "production_flink_slots_missing")
            self.stack("run", "--rm", "--no-deps", "submit-production-flink-job")
            dump(evidence / "network.json", self.network())
            wait(lambda: self.stream_status()["checkpoint"], "production_flink_checkpoint_missing")
            dump(evidence / "installed.json", {"run_id": self.run, "override_sha256": digest(OVERRIDE),
                 "compose_sha256": digest(self.config), "read_model_enabled": False})
        except Exception:
            # Preserve the candidate, topics, volumes and checkpoint for diagnosis.
            if OVERRIDE.is_file():
                OVERRIDE.rename(evidence / "redis-override.failed.json")
            if redis_switched:
                self.redis_compose("up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate", "redis",
                                   use_override=False)
                wait(lambda: redis_probe("print(json.dumps(r.ping() and r.acl_users()==['default']))"),
                     "production_redis_install_rollback_failed")
                verify_redis_volume(REDIS_IMAGE, volume)
                self.service.probe_application()
            raise
        return {"run_id": self.run, "environment": "production", "installed": True, "read_model_enabled": False}

    def stream_status(self):
        prefix = f"binhu:task-rm:v4:production:{self.run}"
        return redis_probe(f"""
g=[row for row in r.xinfo_groups({STREAM_KEY!r}) if row['name']=={PRODUCTION_TASK_CONSUMER_GROUP!r}]
print(json.dumps(dict(group=g[0] if len(g)==1 else {{}}, checkpoint=r.get({prefix!r}+':flink-checkpoint')=={self.run!r},
                      quarantined=r.llen({prefix!r}+':transport-quarantine'))))
""")

    def bind_installed(self):
        evidence = self.root / "evidence"
        identity = read(evidence / "identity.json")
        installed = read(evidence / "installed.json")
        require(identity.get("release") == self.release and installed.get("run_id") == self.run
                and installed.get("override_sha256") == digest(OVERRIDE)
                and installed.get("compose_sha256") == digest(self.config), "production_pipeline_install_evidence_mismatch")
        backup = read(evidence / "redis-backup.json")
        require(backup.get("redis_image") == REDIS_IMAGE and backup.get("volume"), "production_redis_backup_identity_mismatch")
        verify_redis_volume(REDIS_IMAGE, backup["volume"], acl=self.root / "redis.acl")
        self.network()
        self.verify_redis_acl()
        return evidence

    def verify_redis_acl(self):
        prefix = f"binhu:task-rm:v4:production:{self.run}"
        require(redis_probe(f"""
from redis.exceptions import ResponseError
assert set(r.acl_users()) == {{'default', {BRIDGE_USER!r}, {FLINK_USER!r}}}
assert r.config_get('aclfile')['aclfile'] == '/etc/redis/task-read-model.acl'
assert r.acl_dryrun({BRIDGE_USER!r}, 'XACK', {STREAM_KEY!r}, 'probe', '0-0') in (True, 'OK')
assert r.acl_dryrun({FLINK_USER!r}, 'SETEX', {prefix!r} + ':flink-checkpoint', 1, 'probe') in (True, 'OK')
for user, key in (({BRIDGE_USER!r}, 'unrelated'), ({FLINK_USER!r}, 'binhu:task-rm:v4:production:PRD-other:flink-checkpoint')):
    try:
        outcome = r.acl_dryrun(user, 'DEL', key)
    except ResponseError:
        continue
    assert outcome not in (True, 'OK')
print(json.dumps(True))
""") is True, "production_redis_acl_not_verified")

    def write_backend_settings(self, selected, enabled):
        path = trusted(PRODUCTION / ".env")
        initial = path.read_bytes()
        newline = b"\r\n" if b"\r\n" in initial else b"\n"
        data = initial
        for key, value in (("BINHU_TASK_READ_MODEL_RUN_ID", selected), ("BINHU_TASK_READ_MODEL_ENABLED", str(enabled).lower())):
            key = key.encode()
            marker = re.compile(rb"(?m)^[ \t]*(?:export[ \t]+)?" + key + rb"[ \t]*[=:][^\r\n]*")
            matches = marker.findall(data)
            require(len(matches) <= 1 and (not matches or re.fullmatch(key + rb"=[A-Za-z0-9_-]*", matches[0])),
                    "production_task_dotenv_ambiguous")
            assignment = key + b"=" + value.encode()
            data = marker.sub(assignment, data) if matches else data.rstrip(b"\r\n") + newline + assignment + newline
        require(inspect("binhu-backend", "image")["Id"] == self.image, "production_backend_tag_mismatch")
        recreate = ("up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate", "backend")

        def replace(content):
            fd, name = tempfile.mkstemp(prefix=".read-model-", dir=path.parent)
            p = Path(name)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                rendered = json.loads(self.service._rollback_compose("config", "--format", "json", env_path=p).stdout)
                backend = rendered["services"]["backend"]
                desired = {b"BINHU_" + key.encode(): v for key, v in (
                    ("TASK_READ_MODEL_RUN_ID", ""), ("TASK_READ_MODEL_ENABLED", "false"),
                )}
                for key in desired:
                    match = re.search(rb"(?m)^" + key + rb"=([^\r\n]*)", content)
                    if match:
                        desired[key] = match[1].decode()
                expected = {k.removeprefix(b"BINHU_").decode(): v for k, v in desired.items()}
                require(backend.get("container_name") == BACKEND and backend.get("image") == "binhu-backend"
                        and all(backend["environment"].get(k, "") == v for k, v in expected.items())
                        and backend["environment"].get("ONLINE_SUMMARY_FACT_OUTBOX_ENABLED") == "false",
                        "production_backend_compose_read_model_mismatch")
                os.replace(p, path)
            finally:
                p.unlink(missing_ok=True)

        replace(data)
        try:
            self.service._rollback_compose(*recreate)
            wait(self.probe, "production_backend_recreate_unhealthy")
            self.app(selected, enabled)
            if enabled:
                self.verify_live_readiness()
        except Exception:
            replace(initial)
            self.service._rollback_compose(*recreate)
            wait(self.probe, "production_backend_recreate_rollback_failed")
            raise

    def verify_live_readiness(self):
        result = redis_probe(f"""
from urllib.parse import urlsplit
assert settings.TASK_READ_MODEL_ENABLED and settings.TASK_READ_MODEL_RUN_ID == {self.run!r}
assert urlsplit(settings.REDIS_URL).hostname == 'redis'
prefix = 'binhu:task-rm:v4:production:' + settings.TASK_READ_MODEL_RUN_ID
assert r.mget(prefix + ':state', prefix + ':flink-checkpoint') == [
    'ready:' + settings.TASK_READ_MODEL_RUN_ID, settings.TASK_READ_MODEL_RUN_ID]
print(json.dumps(True))
""")
        require(result is True, "production_backend_projection_readiness_failed")

    def probe(self):
        try:
            return self.service.probe_application()
        except RuntimeError:
            return False

    def backfill(self):
        evidence = self.bind_installed()
        require(not (evidence / "backfill.json").exists(), "production_backfill_already_completed")
        selected = env(inspect(BACKEND)).get("TASK_READ_MODEL_RUN_ID", "")
        require(selected in {"", self.run}, "production_backend_bound_to_other_run")
        self.app(selected, False)
        if not selected:
            self.write_backend_settings(self.run, False)
        result = self.backend_command("task_read_model_backfill", "apply")
        require(result.get("idempotent") is True and result.get("run_id") == self.run
                and result.get("environment") == "production"
                and result["emitted"] + result["already_emitted"] == result["total"],
                "production_backfill_result_mismatch")
        dump(evidence / "backfill.json", result)
        return result

    def transport(self):
        memory = validate_redis_headroom(redis_probe("""
memory = r.info('memory')
print(json.dumps({key: memory[key] for key in ('used_memory', 'maxmemory', 'maxmemory_policy')}))
"""))
        status = self.stream_status()
        require(status["group"].get("lag") == 0 and status["group"].get("pending") == 0 and status["checkpoint"]
                and status["quarantined"] == 0, "production_stream_not_caught_up_or_quarantined")
        db = json.loads(docker("exec", BACKEND, "python", "-c", OUTBOX_STATUS))
        require(all(n == 0 for n in db.values()), "production_outbox_not_caught_up")
        group = self.run + "-flink-redis"
        data = self.kafka("consumer-groups", "--describe", "--group", group)
        rows = [line.split() for line in data.splitlines() if line.split()[:1] == [group]]
        require(len(rows) == 3 and {row[2] for row in rows if len(row) >= 6 and row[1] == TOPIC and row[5] == "0"}
                == {"0", "1", "2"}, "production_kafka_lag_not_zero")
        client = FlinkRest(JM)
        jobs = [job for job in client.overview() if job.get("state") == "RUNNING"]
        runtime = validate_runtime([client.details(job["jid"]) for job in jobs], [group], self.run)
        return {"outbox": db, "stream_lag": 0, "stream_pending": 0, "kafka_lag": 0,
                "runtime": runtime, "redis_memory": memory}

    def reconcile(self, activate):
        evidence = self.bind_installed()
        require(read(evidence / "backfill.json").get("run_id") == self.run, "production_backfill_evidence_mismatch")
        self.app(self.run, False)
        sample = self.transport()
        report = self.backend_command("task_read_model_activation", "verify" if activate else "measure")
        require(report.get("environment") == "production" and report.get("run_id") == self.run
                and report.get("ready") is True and report.get("mismatch_count") == 0
                and report.get("flink_checkpoint_live") is True, "production_model_reconciliation_failed")
        if activate:
            require(report.get("readiness_marked") is True, "production_model_readiness_missing")
            self.transport()
            self.write_backend_settings(self.run, True)
        result = {"environment": "production", "run_id": self.run, "read_model_enabled": activate,
                  "transport": sample, "reconciliation": report}
        dump(Path(tempfile.mkdtemp(prefix="activate-" if activate else "measure-", dir=evidence)) / "result.json", result)
        return result


OUTBOX_STATUS = """
import asyncio,json,aiomysql
from config import settings as s
assert s.APP_ENVIRONMENT=='production' and s.MYSQL_ONLINE_DATA_DB=='OnlineData' and s.MYSQL_PLATFORM_DB=='PlatformData'
async def count(db):
    c=await aiomysql.connect(host=s.MYSQL_HOST,port=s.MYSQL_PORT,user=s.MYSQL_USER,password=s.MYSQL_PASSWORD,
                            db=db,connect_timeout=5,autocommit=True)
    try:
        async with c.cursor() as cur:
            await cur.execute('''SELECT /*+ MAX_EXECUTION_TIME(7000) */ COUNT(*) FROM _domain_event_outbox
                FORCE INDEX (idx_domain_event_pending) WHERE status IN ('pending','publishing','retry','blocked','dead_letter')''')
            return (await cur.fetchone())[0]
    finally: c.close()
async def main():
    return {db:await count(db) for db in ('OnlineData','PlatformData')}
print(json.dumps(asyncio.run(main())))
"""
