from pathlib import Path

import pytest

from deploy.environments.event_pipeline import production_control as control


def test_redis_identity_accepts_only_the_preserved_data_volume_and_readonly_acl(monkeypatch):
    image = "sha256:" + "a" * 64
    acl = Path("/runtime/redis.acl")
    baseline = {"Type": "volume", "Name": "binhu_redis_data", "Destination": "/data", "RW": True}
    auth = {"Type": "bind", "Source": str(acl), "Destination": "/etc/redis/task-read-model.acl", "RW": False}
    current = {"Image": image, "Mounts": [baseline, auth], "State": {"Health": {"Status": "healthy"}},
               "NetworkSettings": {"Networks": {control.APPLICATION_NETWORK: {}, control.REDIS_NETWORK: {}}}}
    monkeypatch.setattr(control, "inspect", lambda name: current)

    control.verify_redis_volume(image, "binhu_redis_data", acl=acl)
    with pytest.raises(control.Refused, match="production_redis_identity_mismatch"):
        control.verify_redis_volume(image, "other_redis_data", acl=acl)
    with pytest.raises(control.Refused, match="production_redis_acl_mount_mismatch"):
        control.verify_redis_volume(image, "binhu_redis_data", acl=acl.with_name("other.acl"))
    auth["RW"] = True
    with pytest.raises(control.Refused, match="production_redis_acl_mount_mismatch"):
        control.verify_redis_volume(image, "binhu_redis_data", acl=acl)

    current["Mounts"] = [baseline]
    del current["NetworkSettings"]["Networks"][control.REDIS_NETWORK]
    control.verify_redis_volume(image, "binhu_redis_data")


def test_redis_headroom_preserves_quarter_of_verified_ceiling():
    ceiling = 1024 ** 3
    memory = {"used_memory": ceiling * 3 // 4, "maxmemory": ceiling, "maxmemory_policy": "noeviction"}
    assert control.validate_redis_headroom(memory) == {
        "used_memory_bytes": memory["used_memory"], "maxmemory_bytes": ceiling,
    }
    for invalid in ({"used_memory": memory["used_memory"] + 1}, {"maxmemory": 0},
                    {"maxmemory_policy": "allkeys-lru"}):
        with pytest.raises(control.Refused, match="production_redis_headroom_insufficient"):
            control.validate_redis_headroom({**memory, **invalid})


def test_activate_requires_fresh_reconciliation_and_a_second_transport_check(tmp_path, monkeypatch):
    run = "PRD-test"
    monkeypatch.setattr(control, "selected_release", lambda: {"image_id": "sha256:" + "a" * 64})
    pipeline = control.ProductionPipeline(None, run)
    monkeypatch.setattr(pipeline, "bind_installed", lambda: tmp_path)
    monkeypatch.setattr(control, "read", lambda path: {"run_id": run})
    monkeypatch.setattr(pipeline, "app", lambda selected, enabled: None)
    report = {"environment": "production", "run_id": run, "ready": True, "mismatch_count": 0,
              "flink_checkpoint_live": True, "readiness_marked": True}
    monkeypatch.setattr(pipeline, "backend_command", lambda module, action: report)
    checks, settings = [], []

    def transport():
        checks.append("checked")
        if len(checks) == 2:
            raise control.Refused("production_kafka_lag_not_zero")
        return {}

    monkeypatch.setattr(pipeline, "transport", transport)
    monkeypatch.setattr(pipeline, "write_backend_settings", lambda *args: settings.append(args))
    with pytest.raises(control.Refused, match="production_kafka_lag_not_zero"):
        pipeline.reconcile(activate=True)
    assert settings == []

    checks.clear()
    report["mismatch_count"] = 1
    with pytest.raises(control.Refused, match="production_model_reconciliation_failed"):
        pipeline.reconcile(activate=True)
    assert settings == [] and len(checks) == 1

    report["mismatch_count"] = 0
    monkeypatch.setattr(pipeline, "transport", lambda: {})
    assert pipeline.reconcile(activate=True)["read_model_enabled"] is True
    assert settings == [(run, True)]
