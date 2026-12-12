"""Redis access contract for the Production task read model transport."""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from urllib.parse import quote, urlsplit

from .identity import validate_identity

# Use the existing Flink artifact's fixed DNS name on the dedicated network.
REDIS_HOST = "redis"
REDIS_NETWORK = "binhu-production-task-read-model-redis"
PIPELINE_PROJECT = "binhu-production-event-pipeline"
PIPELINE_NETWORK = PIPELINE_PROJECT + "_internal"
APPLICATION_NETWORK = "binhu_default"
BRIDGE_USER = "binhu-task-bridge"
FLINK_USER = "binhu-task-flink"
STREAM_KEY = "binhu:events"


def verify_access_network(run_id: str, network: dict, containers: Mapping[str, dict]) -> dict:
    """Verify a fully attached network from Docker inspect results without returning secrets."""
    validate_identity("production", run_id)
    expected = {
        "binhu-redis": ("binhu", "redis", {APPLICATION_NETWORK, REDIS_NETWORK}),
        **{f"{PIPELINE_PROJECT}-{service}-1": (PIPELINE_PROJECT, service, {PIPELINE_NETWORK, REDIS_NETWORK})
           for service in ("production-bridge", "taskmanager")},
    }
    labels = network.get("Labels") or {}
    if (network.get("Name") != REDIS_NETWORK or network.get("Driver") != "bridge"
            or network.get("Internal") is not True or labels.get("binhu.environment") != "production"
            or labels.get("binhu.role") != "task-read-model-redis"):
        raise ValueError("Production pipeline Redis network identity mismatch")
    ids = {entry.get("Name"): container_id for container_id, entry in (network.get("Containers") or {}).items()}
    if set(ids) != set(expected) or len(network.get("Containers") or {}) != len(expected) or set(containers) != set(expected):
        raise ValueError("Production pipeline Redis network membership mismatch")
    for name, (project, service, targets) in expected.items():
        item = containers[name]
        metadata = (item.get("Config") or {}).get("Labels") or {}
        networks = (item.get("NetworkSettings") or {}).get("Networks") or {}
        if (item.get("Id") != ids[name] or item.get("Name") != "/" + name
                or metadata.get("com.docker.compose.project") != project
                or metadata.get("com.docker.compose.service") != service
                or (project == PIPELINE_PROJECT and (metadata.get("binhu.environment") != "production"
                                                      or metadata.get("binhu.run_id") != run_id))
                or set(networks) != targets or (item.get("State") or {}).get("Running") is not True):
            raise ValueError("Production pipeline Redis network container mismatch")
        if service == "redis" and REDIS_HOST not in (networks[REDIS_NETWORK].get("Aliases") or []):
            raise ValueError("Production pipeline Redis network alias missing")
    return {"environment": "production", "run_id": run_id, "network": REDIS_NETWORK,
            "internal": True, "members": sorted(expected)}


def acl_file(run_id: str, application_rule: str, bridge_password: str, flink_password: str) -> str:
    """Preserve the sole existing application rule exactly and add two users."""
    if (not application_rule.startswith("user default on ") or "\n" in application_rule
            or "\r" in application_rule or "\x00" in application_rule
            or not any(is_password_hash(word) for word in application_rule.split())
            or "nopass" in application_rule.split()):
        raise ValueError("Production Redis default user rule invalid")
    if bridge_password == flink_password:
        raise ValueError("Production pipeline roles require distinct credentials")
    rules = [application_rule]
    for user, password in ((BRIDGE_USER, bridge_password), (FLINK_USER, flink_password)):
        rule = acl_rules(run_id, user, password)[1:]
        if rule[1] in application_rule.split():
            raise ValueError("Production pipeline credential must differ from the application credential")
        rules.append(" ".join(("user", user, *rule)))
    return "\n".join(rules) + "\n"


def is_password_hash(value: str) -> bool:
    return len(value) == 65 and value.startswith("#") and all(c in "0123456789abcdef" for c in value[1:])


def connection_url(user: str, password: str) -> str:
    if user not in {BRIDGE_USER, FLINK_USER} or not password or any(c in password for c in "\r\n\x00"):
        raise ValueError("Production pipeline Redis credentials are incomplete")
    return f"redis://{user}:{quote(password, safe='')}@{REDIS_HOST}:6379/0"


def valid_connection_url(url: str, *, user: str) -> bool:
    try:
        target = urlsplit(url)
        return (target.scheme == "redis" and target.hostname == REDIS_HOST
                and target.port == 6379 and target.path == "/0"
                and target.username == user and bool(target.password)
                and not target.query and not target.fragment)
    except ValueError:
        return False


def acl_rules(run_id: str, user: str, password: str) -> tuple[str, ...]:
    """Return arguments for ACL SETUSER, excluding the application account."""
    validate_identity("production", run_id)
    connection_url(user, password)
    prefix = f"binhu:task-rm:v4:production:{run_id}"
    base = ("reset", "on", "#" + hashlib.sha256(password.encode()).hexdigest(),
            "+ping", "+client|setinfo")
    if user == BRIDGE_USER:
        # Redis authorizes by Stream key, not by consumer group.
        return (*base,
                f"(~{STREAM_KEY} +xgroup|create +xautoclaim +xreadgroup +xack)",
                f"(~{prefix}:transport-quarantine +lpush +ltrim)",
                f"(~{prefix}:transport-state +hset)")
    projection_keys = (
        f"~binhu:task-rm:v1:production:{run_id}:view-state:*",
        *(f"~{prefix}:{keyspace}:*" for keyspace in (
            "task", "indexes", "idx", "group", "gidx", "gidx-community", "gidx-state", "stateidx",
        )),
        f"~{prefix}:community-tokens", f"~{prefix}:watermark",
    )
    commands = ("eval", "hget", "hmget", "hset", "del", "incr", "sadd", "scard",
                "sismember", "smembers", "srem", "zadd", "zcard", "zrange", "zrem")
    projection = " ".join((*projection_keys, *(f"+{command}" for command in commands)))
    return (*base, f"({projection})", f"(~{prefix}:flink-checkpoint +setex)")
