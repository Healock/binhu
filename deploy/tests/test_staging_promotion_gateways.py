import io
import json
import sys
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

from deploy.environments import staging_application_gateway as application
from deploy.environments import staging_data_gateway as data
from deploy.environments import staging_task_read_model as read_model
from deploy.environments.staging_data import switch_control
from deploy.environments.staging_data.codec import SnapshotError


ROOT = Path(__file__).resolve().parents[2]
ENVIRONMENTS = ROOT / 'deploy/environments'


class StagingApplicationGatewayTests(unittest.TestCase):
    def test_identity_returns_only_live_identity_and_exact_acceptance_matches(self):
        image_id = 'sha256:' + 'b' * 64
        identity = {'artifact_id': 'a' * 64, 'image_id': image_id,
                    'commit': 'c' * 40, 'version': '0.32.0'}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staging_root = root / 'environment'
            staging_root.mkdir(mode=0o700)
            (staging_root / 'manifest.json').write_text(json.dumps({
                'environment': 'staging', 'project': 'binhu-staging',
                'artifact_id': identity['artifact_id'], 'commit': identity['commit'],
                'version': identity['version'], 'images': {'backend': image_id},
                'backend_env': 'must not escape',
            }))
            evidence = root / 'evidence'
            evidence.mkdir(mode=0o700)
            dev_run = 'dev-update-' + 'd' * 16
            dev_dir = evidence / dev_run
            dev_dir.mkdir(mode=0o700)
            (dev_dir / 'result.json').write_text(json.dumps({
                **identity, 'run_id': dev_run, 'environment': 'development',
                'accepted': True, 'health': True, 'secret': 'must not escape',
            }))
            wrong_dev_run = 'dev-update-' + 'e' * 16
            wrong_dev_dir = evidence / wrong_dev_run
            wrong_dev_dir.mkdir(mode=0o700)
            (wrong_dev_dir / 'result.json').write_text(json.dumps({
                **identity, 'run_id': wrong_dev_run, 'environment': 'development',
                'accepted': True, 'health': True, 'image_id': 'sha256:' + 'f' * 64,
            }))
            candidates = root / 'candidates'
            candidates.mkdir(mode=0o700)
            staging_run = 'staging-app-' + '1' * 16
            stage_dir = candidates / staging_run
            stage_dir.mkdir(mode=0o700)
            (stage_dir / 'promotion.json').write_text(json.dumps({
                **identity, 'run_id': staging_run, 'environment': 'staging',
                'state': 'accepted', 'dev_acceptance_run_id': dev_run,
            }))
            (stage_dir / 'accept.json').write_text(json.dumps({
                **identity, 'run_id': staging_run, 'environment': 'staging',
                'accepted': True, 'production_modified': False,
                'dev_acceptance_run_id': dev_run,
            }))
            unlinked_run = 'staging-app-' + '2' * 16
            unlinked_dir = candidates / unlinked_run
            unlinked_dir.mkdir(mode=0o700)
            (unlinked_dir / 'promotion.json').write_text(json.dumps({
                **identity, 'run_id': unlinked_run, 'environment': 'staging',
                'state': 'accepted', 'dev_acceptance_run_id': 'dev-update-' + 'f' * 16,
            }))
            (unlinked_dir / 'accept.json').write_text(json.dumps({
                **identity, 'run_id': unlinked_run, 'environment': 'staging',
                'accepted': True, 'production_modified': False,
                'dev_acceptance_run_id': 'dev-update-' + 'f' * 16,
            }))
            with patch.object(application, 'root_for', return_value=staging_root), \
                    patch.object(application, 'EVIDENCE_ROOT', evidence), \
                    patch.object(application, 'BASE', root), \
                    patch.object(application, '_audit', side_effect=AssertionError('identity must not audit')):
                result = application.identity()
        self.assertEqual(result, {
            'gateway': 'staging-application', 'environment': 'staging',
            'project': 'binhu-staging', 'backend_digest': image_id,
            'artifact_id': identity['artifact_id'], 'commit': identity['commit'],
            'version': identity['version'],
            'matching_dev_acceptances': [{'run_id': dev_run}],
            'matching_staging_acceptances': [{
                'run_id': staging_run, 'dev_acceptance_run_id': dev_run,
            }],
        })
        serialized = json.dumps(result)
        self.assertNotIn('must not escape', serialized)
        self.assertNotIn(str(root), serialized)

    def test_identity_rejects_invalid_staging_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            environment = Path(directory) / 'environment'
            environment.mkdir(mode=0o700)
            (environment / 'manifest.json').write_text(json.dumps({
                'environment': 'production', 'project': 'binhu-production',
                'artifact_id': 'a' * 64, 'commit': 'b' * 40, 'version': '0.32.0',
                'images': {'backend': 'sha256:' + 'c' * 64},
            }))
            with patch.object(application, 'root_for', return_value=environment), \
                    self.assertRaisesRegex(ValueError, 'manifest fields invalid'):
                application.identity()

    def test_identity_command_is_fixed_and_skips_lock_and_audit(self):
        payload = {'environment': 'staging', 'backend_digest': 'sha256:' + 'a' * 64}
        output = io.StringIO()
        with patch.object(application.os, 'geteuid', return_value=0, create=True), \
                patch.object(application.os, 'name', 'posix'), \
                patch.object(application.os, 'umask'), \
                patch.object(application.sys, 'argv', ['gateway', 'identity']), \
                patch.object(application.sys, 'stdout', output), \
                patch.object(application, 'identity', return_value=payload), \
                patch.object(application, '_safe_root', side_effect=AssertionError('identity must not create roots')), \
                patch.object(application, '_audit', side_effect=AssertionError('identity must not audit')):
            application.main()
        self.assertEqual(json.loads(output.getvalue()), payload)

    def test_reconcile_retry_allocates_new_evidence_without_overwriting(self):
        run_id = 'staging-app-' + 'a' * 16
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / ('staging-reconcile-' + 'a' * 16)
            base.mkdir()
            with patch.object(application, 'EVIDENCE_ROOT', root), \
                    patch.object(application.time, 'time', return_value=123), \
                    patch.object(application.os, 'getpid', return_value=456):
                retry = application._reconcile_evidence_path(run_id)
            self.assertNotEqual(retry, base)
            self.assertIn('retry-123-456-0', retry.name)
            self.assertTrue(base.is_dir())

    def test_artifact_archive_has_exact_fixed_members(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = io.BytesIO()
            with tarfile.open(fileobj=payload, mode='w:gz') as archive:
                for name in application.ARCHIVE_MEMBERS:
                    source = root / name
                    source.write_bytes(b'x')
                    archive.add(source, arcname=name)
            target = root / 'out'
            target.mkdir()
            application._extract_artifact(payload.getvalue(), target)
            self.assertEqual({path.name for path in target.iterdir()}, application.ARCHIVE_MEMBERS)

            payload = io.BytesIO()
            with tarfile.open(fileobj=payload, mode='w:gz') as archive:
                source = root / 'extra'
                source.write_bytes(b'x')
                archive.add(source, arcname='arbitrary-command')
            with self.assertRaisesRegex(ValueError, 'contents invalid'):
                application._extract_artifact(payload.getvalue(), target)

    def test_only_fixed_staging_run_and_immutable_identities_are_accepted(self):
        for value in ('production', 'development', 'shadow', '../../staging-app-' + 'a' * 16):
            with self.subTest(value=value), self.assertRaises(ValueError):
                application._run_root(value)
        self.assertEqual(application._run_root('staging-app-' + 'a' * 16).name,
                         'staging-app-' + 'a' * 16)

    def test_accept_requires_matching_live_dev_and_evidence(self):
        manifest = {'artifact_id': 'a' * 64, 'image_id': 'sha256:' + 'b' * 64,
                    'commit': 'c' * 40, 'version': '1.2.3'}
        report = {'environment': 'development', 'health': True, **manifest}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(application, 'EVIDENCE_ROOT', Path(directory)), \
                patch.object(application, 'root_for', return_value=Path(directory)), \
                patch.object(application, 'read_configuration', return_value=(
                    {'artifact_id': manifest['artifact_id'], 'images': {'backend': manifest['image_id']},
                     'commit': manifest['commit'], 'version': manifest['version']}, {}, '')):
            run = 'dev-update-' + 'd' * 16
            path = Path(directory) / run
            path.mkdir()
            (path / 'result.json').write_text(json.dumps(report))
            self.assertTrue(application._dev_acceptance(run, manifest)['health'])
            report['image_id'] = 'sha256:' + 'e' * 64
            (path / 'result.json').write_text(json.dumps(report))
            with self.assertRaisesRegex(ValueError, 'same immutable candidate'):
                application._dev_acceptance(run, manifest)

    def test_wrapper_and_sudo_contract_have_no_environment_selector(self):
        wrapper = (ENVIRONMENTS / 'binhu-staging-application-gateway').read_text(encoding='utf-8')
        installer = (ENVIRONMENTS / 'install-staging-promotion-gateways.sh').read_text(encoding='utf-8')
        for action in ('identity)', 'prepare)', 'measure|reconcile|apply)', 'accept)'):
            self.assertIn(action, wrapper)
        self.assertNotIn('--environment', wrapper)
        self.assertNotIn('production-deploy', installer)
        self.assertIn('binhu-staging-app-deploy', installer)
        self.assertIn('/usr/local/libexec/binhu-staging-application-gateway apply *', installer)
        self.assertIn('/usr/local/libexec/binhu-staging-application-gateway identity\n', installer)
        self.assertIn('/usr/local/libexec/binhu-staging-application-gateway migrate *', installer)
        self.assertIn('/usr/local/libexec/binhu-staging-application-gateway reconcile *', installer)
        self.assertIn('staging_gateway_authorization_boundary_installed', installer)
        self.assertIn('gateway-revision', installer)
        self.assertIn(
            'if [[ "$installation_complete" -ne 1 && "$gateway_revision_replaced" -eq 1 ]]',
            installer,
        )
        self.assertIn(
            'if [[ "$installation_complete" -ne 1 && "$deploy_init_replaced" -eq 1 ]]',
            installer,
        )
        self.assertIn('mktemp -d "$deploy_root/.environments.new.', installer)
        self.assertIn('python3 -m compileall -q "$staged_environments"', installer)
        self.assertIn('mv "$staged_environments" "$deploy_root/environments"', installer)
        self.assertIn(
            'install -d -o root -g root -m 0700 /var/lib/binhu-staging-application\n',
            installer,
        )
        source = (ENVIRONMENTS / 'staging_application_gateway.py').read_text(encoding='utf-8')
        self.assertNotIn('build_image(', source)
        self.assertIn('_adopt_dev_image(', source)
        self.assertIn('_dev_acceptance(manifest["dev_acceptance_run_id"], manifest)', source)
        self.assertIn('def migrate(run_id: str, artifact_id: str, phase: str)', source)

    def test_staging_reconcile_is_explicitly_staging_only(self):
        source = (ENVIRONMENTS / 'staging_application_gateway.py').read_text(encoding='utf-8')
        wrapper = (ENVIRONMENTS / 'binhu-staging-application-gateway').read_text(encoding='utf-8')
        workflow = (ROOT / '.github/workflows/promote-staging-application.yml').read_text(encoding='utf-8')
        self.assertIn('def reconcile(run_id: str, artifact_id: str)', source)
        self.assertIn('measure|reconcile|apply', wrapper)
        self.assertIn('options: [prepare, reconcile, measure, apply, accept, migrate, task-read-model]', workflow)

    def test_reconcile_preflight_failure_writes_redacted_diagnostic(self):
        source = (ENVIRONMENTS / 'staging_application_gateway.py').read_text(encoding='utf-8')
        self.assertIn('def _reconcile_failure_diagnostic', source)
        self.assertIn("'error_type': type(exc).__name__", source)
        self.assertIn("'evidence_preserved': True", source)
        self.assertIn('only\npermits Staging', source)


class StagingTaskReadModelTests(unittest.TestCase):
    def setUp(self):
        lock = Mock(LOCK_EX=1, LOCK_NB=2)
        override = patch.dict(sys.modules, {"fcntl": lock})
        override.start()
        self.addCleanup(override.stop)

    def test_backfill_capacity_plan_changes_only_staging_redis_memory(self):
        compose = {
            "services": {"redis": {"labels": {"binhu.environment": "staging"},
                                   "networks": ["internal"], "volumes": ["redis:/data"],
                                   "mem_limit": "192m", "command": ["redis-server", "--maxmemory", "96mb",
                                   "--maxmemory-policy", "noeviction", "--appendonly", "yes"]},
                         "backend": {"image": "application"}},
            "volumes": {"redis": {"name": "binhu-staging_redis"}},
        }
        candidate = read_model._redis_capacity_compose(compose)
        self.assertEqual(candidate["services"]["redis"]["mem_limit"], "6144m")
        self.assertEqual(candidate["services"]["redis"]["command"][2], "3072mb")
        self.assertEqual(candidate["services"]["backend"], compose["services"]["backend"])
        self.assertEqual(candidate["volumes"], compose["volumes"])
        self.assertEqual(compose["services"]["redis"]["command"][2], "96mb")
        self.assertIsNone(read_model._redis_capacity_compose(candidate))
        compose["services"]["redis"].update(mem_limit="1024m")
        compose["services"]["redis"]["command"][2] = "512mb"
        self.assertEqual(read_model._redis_capacity_compose(compose), candidate)
        compose["volumes"]["redis"]["name"] = "foreign"
        with self.assertRaisesRegex(ValueError, "staging_task_redis_capacity_contract_invalid"):
            read_model._redis_capacity_compose(compose)

    def test_backfill_preserves_and_verifies_an_already_expanded_staging_redis(self):
        redis = {"labels": {"binhu.environment": "staging"}, "networks": ["internal"],
                 "volumes": ["redis:/data"], "mem_limit": "8192m",
                 "command": ["redis-server", "--maxmemory", "5120mb", "--maxmemory-policy",
                             "noeviction", "--appendonly", "yes"]}
        compose = {"services": {"redis": redis}, "volumes": {"redis": {"name": "binhu-staging_redis"}}}
        manifest = {"environment": "staging"}
        with (patch.object(read_model, "_verify_redis_capacity") as verify,
              patch.object(read_model, "_run") as run,
              patch.object(read_model, "write_json") as record):
            run.return_value = f"staging binhu-staging redis true {8192 * 1024 ** 2}"
            self.assertIs(read_model._prepare_redis_capacity(Path("staging"), manifest, compose,
                                                             Path("evidence"), "staging-backend"), manifest)
            verify.assert_called_once_with("staging-backend", 5120)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][:2], ["docker", "inspect"])
            record.assert_called_once_with(Path("evidence") / "redis-capacity.json", {
                "redis_capacity_mib": 5120, "container_limit_mib": 8192, "action": "preserved",
            })
            run.return_value = f"staging binhu-staging redis true {6144 * 1024 ** 2}"
            with self.assertRaisesRegex(ValueError, "staging_task_redis_container_limit_unverified"):
                read_model._prepare_redis_capacity(Path("staging"), manifest, compose,
                                                    Path("evidence"), "staging-backend")
        redis["mem_limit"] = "6144m"
        with self.assertRaisesRegex(ValueError, "staging_task_redis_capacity_unreviewed"):
            read_model._redis_capacity_compose(compose)

    def test_backfill_recovers_only_the_current_bridge_with_an_existing_cursor(self):
        run = "STG-20261126-04"
        project = "binhu-staging-event-pipeline-stg-20261126-04"
        name = project + "-business-bridge-1"
        cid = "a" * 64
        image = "sha256:" + "b" * 64
        identity = [
            cid, "/" + name, image,
            {"binhu.environment": "staging", "binhu.run_id": run,
             "com.docker.compose.project": project, "com.docker.compose.service": "business-bridge"},
            ["python", "-m", "event_pipeline.runtime", "business-bridge"],
            "exited", False, {project + "_internal": {}, "binhu-staging-pipeline-backend": {}},
        ]
        running = [*identity[:5], "running", *identity[6:]]
        with (patch.object(read_model.staging_backend_network, "verify"),
              patch.object(read_model.time, "sleep"),
              patch.object(read_model, "_run") as docker):
            docker.side_effect = [json.dumps(identity), "1", cid, json.dumps(running)]
            self.assertTrue(read_model._restore_business_bridge("backend", run, image))
            commands = [args.args[0] for args in docker.call_args_list]
            self.assertEqual(commands[0][-1], name)
            self.assertEqual(commands[1][-1], run + "-business-bridge")
            self.assertEqual(commands[2], ["docker", "start", cid])
            self.assertEqual(commands[3][-1], cid)

            docker.reset_mock(side_effect=True)
            docker.side_effect = [json.dumps(identity), "0"]
            with self.assertRaisesRegex(ValueError, "staging_task_business_bridge_cursor_missing"):
                read_model._restore_business_bridge("backend", run, image)
            self.assertEqual(docker.call_count, 2)

            docker.reset_mock(side_effect=True)
            docker.side_effect = [json.dumps(running), "1"]
            self.assertFalse(read_model._restore_business_bridge("backend", run, image))
            self.assertEqual(docker.call_count, 2)

            docker.reset_mock(side_effect=True)
            docker.side_effect = [json.dumps(identity)]
            with self.assertRaisesRegex(ValueError, "staging_task_business_bridge_identity_mismatch"):
                read_model._restore_business_bridge("backend", run, "sha256:" + "c" * 64)
            docker.assert_called_once()

    def test_backfill_retries_mysql_locks_and_preserves_only_fixed_evidence(self):
        run = "STG-20261126-04"
        payload = {"environment": "staging", "run_id": run, "total": 500,
                   "emitted": 250, "already_emitted": 250}
        lock_error = Mock(returncode=1, stderr="pymysql.err.OperationalError: (1205, 'private message')\n")
        success = Mock(returncode=0, stdout=json.dumps(payload))
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(read_model.subprocess, "run", side_effect=[lock_error, success]) as execute,
              patch.object(read_model.time, "sleep") as sleep):
            evidence = Path(directory)
            self.assertEqual(read_model._backfill("backend", run, evidence), payload)
            self.assertEqual(execute.call_count, 2)
            first, second = (call.args[0] for call in execute.call_args_list)
            self.assertEqual(first[:8], second[:8])
            self.assertEqual(first[9:], second[9:])
            self.assertLessEqual(int(second[8]), int(first[8]))
            sleep.assert_called_once_with(2)
            self.assertEqual(json.loads((evidence / "backfill-attempt-02.json").read_text()),
                             {"lock_errors": [1205], "result": "completed"})

            evidence /= "unexpected"
            evidence.mkdir()
            execute.reset_mock(side_effect=True)
            sleep.reset_mock()
            execute.return_value = Mock(returncode=1, stderr="ValueError: private data (1205, 'message')")
            with self.assertRaisesRegex(ValueError, "staging_task_backfill_command_failed"):
                read_model._backfill("backend", run, evidence)
            execute.assert_called_once()
            sleep.assert_not_called()
            self.assertEqual(json.loads((evidence / "backfill-attempt-01.json").read_text()),
                             {"lock_errors": [], "result": "failed"})

            evidence = evidence.parent / "exhausted"
            evidence.mkdir()
            execute.reset_mock()
            execute.return_value = Mock(returncode=1, stderr="pymysql.err.OperationalError: (1213, 'deadlock')\n")
            with self.assertRaisesRegex(ValueError, "staging_task_backfill_lock_retry_exhausted"):
                read_model._backfill("backend", run, evidence)
            self.assertEqual(execute.call_count, 4)
            self.assertEqual(json.loads((evidence / "backfill-attempt-04.json").read_text()),
                             {"lock_errors": [1213, 1213, 1213, 1213], "result": "lock_retry_exhausted"})

    def test_backfill_process_is_bounded_inside_the_backend_container(self):
        run = "STG-20261127-03"
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(read_model, "BACKFILL_TIMEOUT_SECONDS", 42),
              patch.object(read_model.time, "monotonic", return_value=100),
              patch.object(read_model.subprocess, "run", return_value=Mock(returncode=124)) as execute):
            evidence = Path(directory)
            with self.assertRaisesRegex(ValueError, "staging_task_backfill_timeout"):
                read_model._backfill("backend", run, evidence)
            command = execute.call_args.args[0]
            self.assertEqual(command[4:10], ["backend", "timeout", "--kill-after", "15", "42", "python"])
            self.assertEqual(execute.call_args.kwargs["timeout"], 72)
            self.assertEqual(json.loads((evidence / "backfill-attempt-01.json").read_text()),
                             {"lock_errors": [], "result": "timeout"})

    def test_backfill_restores_original_relays_on_interrupted_write(self):
        run_a, run_b = "STG-20261126-01", "STG-20261126-04"
        relay_a, relay_b = "a" * 64, "b" * 64
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(read_model.time, "sleep"),
              patch.object(read_model, "_run", return_value="running") as docker):
            evidence = Path(directory)
            with self.assertRaisesRegex(ValueError, "synthetic_backfill_failed"):
                with read_model._quiesce_backfill_relays({run_a: relay_a, run_b: relay_b}, evidence):
                    raise ValueError("synthetic_backfill_failed")
            self.assertEqual([call.args[0] for call in docker.call_args_list], [
                ["docker", "stop", "--time", "15", relay_a],
                ["docker", "stop", "--time", "15", relay_b],
                ["docker", "start", relay_b], ["docker", "start", relay_a],
                ["docker", "inspect", "--type", "container", "--format", "{{.State.Status}}", relay_a],
                ["docker", "inspect", "--type", "container", "--format", "{{.State.Status}}", relay_b],
            ])
            self.assertEqual(json.loads((evidence / "backfill-relays-after.json").read_text()),
                             {"restarted": [run_a, run_b], "failed": []})

    def test_backfill_scopes_relays_to_the_same_snapshot_database(self):
        database = "Staging_sexample_OnlineData"
        worker_image = "sha256:" + "d" * 64
        current, old, other = "STG-20261126-04", "STG-20261126-03", "STG-20261125-01"
        ids = ("a" * 64, "b" * 64, "c" * 64)
        records = []
        for cid, run, db in zip(ids, (current, old, other), (database, database, "Staging_other_OnlineData")):
            project = "binhu-staging-event-pipeline-" + run.lower()
            records.append(json.dumps([
                cid, f"/{project}-backend-outbox-relay-1", worker_image,
                {"binhu.environment": "staging", "binhu.run_id": run,
                 "com.docker.compose.project": project, "com.docker.compose.service": "backend-outbox-relay"},
                ["python", "-m", "event_pipeline.runtime", "backend-outbox-relay"],
                ["APP_ENVIRONMENT=staging", f"STAGING_RUN_ID={run}",
                 f"BACKEND_MYSQL_DATABASE={db}", "BACKEND_MYSQL_HOST=environment-mysql",
                 "BACKEND_MYSQL_USER=environment_app", "BACKEND_MYSQL_PASSWORD=" + "x" * 48,
                 "BACKEND_REDIS_URL=redis://:render-only@environment-redis:6379/0"],
                "running", {"binhu-staging-pipeline-backend": {}},
            ]))
        with patch.object(read_model, "_run", side_effect=["\n".join(ids), *records]):
            self.assertEqual(read_model._active_backfill_relays(current, worker_image, database),
                             {current: ids[0], old: ids[1]})

    def test_switch_refuses_configuration_from_a_different_candidate(self):
        candidate = {"artifact_id": "a" * 64, "commit": "b" * 40, "image_id": "sha256:" + "c" * 64}
        with tempfile.TemporaryDirectory() as directory:
            with (patch.object(read_model, "root_for", return_value=Path(directory)),
                  patch.object(read_model, "read_configuration", return_value=(
                      {"environment": "staging", "artifact_id": "unrelated"},
                      {"name": "binhu-staging"}, "APP_ENVIRONMENT=staging\n",
                  )), patch.object(read_model, "_run") as docker):
                with self.assertRaisesRegex(ValueError, "staging_task_application_candidate_mismatch"):
                    read_model.run(candidate, "STG-20261126-01", "activate")
                docker.assert_not_called()

    def test_activate_keeps_current_backend_when_reconciliation_is_incomplete(self):
        apply_run = "STG-20261126-01"
        candidate = {"artifact_id": "a" * 64, "commit": "b" * 40, "image_id": "sha256:" + "c" * 64}
        manifest = {"environment": "staging", "artifact_id": candidate["artifact_id"],
                    "commit": candidate["commit"], "images": {"backend": candidate["image_id"]}}
        env = f"APP_ENVIRONMENT=staging\nTASK_READ_MODEL_RUN_ID={apply_run}\n"
        with tempfile.TemporaryDirectory() as directory:
            with (patch.object(read_model, "root_for", return_value=Path(directory)),
                  patch.object(read_model, "read_configuration", return_value=(manifest, {"name": "binhu-staging"}, env)),
                  patch.object(read_model, "_backend_id", return_value="d" * 64),
                  patch.object(read_model, "_verify_pipeline"),
                  patch.object(read_model, "_read_model_command", return_value={"ready": False}),
                  patch.object(read_model, "_configure") as switch):
                with self.assertRaisesRegex(ValueError, "staging_task_read_model_not_ready"):
                    read_model.run(candidate, apply_run, "activate")
                switch.assert_not_called()


class StagingDataGatewayTests(unittest.TestCase):
    def test_failure_reason_preserves_only_fixed_snapshot_code(self):
        self.assertEqual(data._safe_failure_reason(SnapshotError('source_recovery_ledger_not_unique')),
                         'source_recovery_ledger_not_unique')
        self.assertEqual(data._safe_failure_reason(ValueError('private database details')),
                         'staging_data_operation_failed')
        self.assertEqual(data._safe_failure_reason(SnapshotError('bad reason; secret')),
                         'staging_data_operation_failed')

    def test_gateway_exposes_only_fixed_snapshot_contract(self):
        wrapper = (ENVIRONMENTS / 'binhu-staging-data-gateway').read_text(encoding='utf-8')
        installer = (ENVIRONMENTS / 'install-staging-promotion-gateways.sh').read_text(encoding='utf-8')
        self.assertIn('approved-sanitized-scope-v1', wrapper)
        self.assertIn('create|import|verify|reverify|switch', wrapper)
        self.assertIn('switch|diagnose', wrapper)
        self.assertNotIn('--path', wrapper)
        self.assertNotIn('--database', wrapper)
        self.assertIn('binhu-staging-data-deploy', installer)
        self.assertNotIn('ON *.*', installer)

    def test_failure_diagnostics_only_expose_fixed_codes_and_allowlisted_aggregates(self):
        snapshot = 'staging-' + 'a' * 16
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / snapshot
            root.mkdir()
            attempt = root / ('candidate-create-' + 'b' * 12)
            attempt.mkdir()
            (attempt / 'code-hashes.json').write_text('{}')
            (attempt / 'failure.json').write_text(json.dumps({
                'reason': 'staging_candidate_job_timeout',
                'diagnostics': {
                    'domain': 'OnlineData',
                    'missing_tables': ['_safe_table'],
                    'expected_row_count': 150,
                    'actual_row_count': 149,
                    'private_detail': 'must not escape',
                },
            }))
            with patch.object(data, 'ROOT', base), patch.object(data, '_snapshot', return_value=root):
                result = data.failure_diagnostics(snapshot)
        self.assertEqual(result['snapshot_id'], snapshot)
        self.assertEqual(result['failures'], [{
            'action': 'create',
            'reason': 'staging_candidate_job_timeout',
            'phase': 'candidate_creation',
            'diagnostics': {'domain': 'OnlineData', 'missing_tables': ['_safe_table'],
                            'expected_row_count': 150, 'actual_row_count': 149},
        }])

    def test_timeout_diagnostic_distinguishes_precreate_schema_measure(self):
        snapshot = 'staging-' + 'c' * 16
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / snapshot
            root.mkdir()
            attempt = root / ('candidate-create-' + 'd' * 12)
            attempt.mkdir()
            (attempt / 'failure.json').write_text(json.dumps({'reason': 'staging_candidate_job_timeout'}))
            with patch.object(data, 'ROOT', base), patch.object(data, '_snapshot', return_value=root):
                result = data.failure_diagnostics(snapshot)
        self.assertEqual(result['failures'][0]['phase'], 'pre_create_schema_measure')

    def test_switch_diagnostics_report_only_fixed_failure_and_rollback_fields(self):
        snapshot = 'staging-' + 'e' * 16
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / snapshot).mkdir()
            evidence_root = base / 'switches'
            evidence = evidence_root / snapshot
            evidence.mkdir(parents=True)
            (evidence / 'failure.json').write_text(json.dumps({
                'environment': 'staging', 'snapshot_id': snapshot,
                'reason': 'staging_snapshot_switch_failed',
                'rollback': 'previous_staging_application_restored',
                'production_modified': False, 'phase': 'health_probe',
                'exception_type': 'SnapshotError',
                'private_path': '/not/exposed',
            }))
            (evidence / 'backup.json').write_text('{}')
            (evidence / 'verification.json').write_text('{}')
            (evidence / 'candidate').mkdir()
            (evidence / 'previous-config-sha256.json').write_text('{}')
            audit_root = base / 'audit'
            audit_root.mkdir()
            (audit_root / f'data-alert-{snapshot}-123.json').write_text(json.dumps({
                'action': 'switch', 'snapshot_id': snapshot,
                'reason': 'staging_snapshot_switch_failed', 'private_detail': 'not exposed',
            }))
            with patch.object(data, 'ROOT', base), \
                    patch.object(data, '_snapshot', return_value=base / snapshot), \
                    patch.object(data.switch_control, 'EVIDENCE_ROOT', evidence_root), \
                    patch.object(data, 'AUDIT_ROOT', audit_root), \
                    patch.object(data, 'safe_directory'), \
                    patch.object(data, '_safe_root'):
                result = data.failure_diagnostics(snapshot)
        self.assertEqual(result['switch'], {
            'reason': 'staging_snapshot_switch_failed',
            'rollback': 'previous_staging_application_restored',
            'production_modified': False,
            'gateway_reason': 'staging_snapshot_switch_failed',
            'phase': 'health_probe',
            'exception_type': 'SnapshotError',
            'milestones': {
                'database_backup_complete': True,
                'verification_evidence_saved': True,
                'candidate_configuration_prepared': True,
                'previous_configuration_saved': True,
            },
        })

    def test_switch_failure_code_is_fixed_and_excludes_exception_text(self):
        self.assertEqual(switch_control._failure_code(SnapshotError('staging_health_failed_three_times')),
                         'staging_health_failed_three_times')
        self.assertEqual(switch_control._failure_code(RuntimeError('private path /srv/secret')),
                         'staging_snapshot_switch_failed')

    def test_switch_retry_allocates_child_evidence_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = 'staging-' + 'f' * 16
            with patch.object(switch_control, 'EVIDENCE_ROOT', root):
                root.mkdir(exist_ok=True)
                first = switch_control._new_evidence_path(snapshot)
                (first / 'failure.json').write_text('{}')
                with patch.object(switch_control, 'safe_directory'):
                    second = switch_control._new_evidence_path(snapshot)
            self.assertEqual(first, root / snapshot)
            self.assertTrue(second.name.startswith('retry-'))
            self.assertNotEqual(first, second)
            self.assertTrue((first / 'failure.json').is_file())

    def test_probe_records_allowlisted_success_statuses(self):
        bootstrap = {'environment': 'staging', 'server_version': '0.30.25',
                     'api_entry': '/staging/api'}
        with patch.object(switch_control, '_http_status_and_json', side_effect=[
            (200, bootstrap), (200, None), (401, None),
        ]):
            result = switch_control._probe('0.30.25')
        self.assertEqual(result['environment'], 'staging')
        self.assertEqual(result['version'], '0.30.25')
        self.assertEqual(result['bootstrap_status_code'], 200)
        self.assertTrue(result['bootstrap_environment_match'])
        self.assertTrue(result['bootstrap_version_match'])
        self.assertTrue(result['bootstrap_api_entry_match'])
        self.assertEqual(result['health_status_code'], 200)
        self.assertEqual(result['critical_query_status_code'], 401)
        self.assertEqual(result['error_code'], '')

    def test_probe_reports_bootstrap_identity_mismatch_without_payload(self):
        with patch.object(switch_control, '_http_status_and_json', return_value=(200, {
                'environment': 'development', 'server_version': '0.28.17',
                'api_entry': '/dev/api', 'secret': 'must not escape'})):
            with self.assertRaises(SnapshotError) as raised:
                switch_control._probe('0.30.25')
        self.assertEqual(raised.exception.reason, 'staging_bootstrap_identity_mismatch')
        self.assertEqual(raised.exception.diagnostics, {
            'stage': 'bootstrap', 'bootstrap_status_code': 200,
            'bootstrap_environment_match': False,
            'bootstrap_version_match': False,
            'bootstrap_api_entry_match': False,
            'health_status_code': None, 'critical_query_status_code': None,
            'error_code': 'staging_bootstrap_identity_mismatch',
        })
        self.assertNotIn('secret', json.dumps(raised.exception.diagnostics))

    def test_probe_reports_health_and_query_failure_stages(self):
        bootstrap = {'environment': 'staging', 'server_version': '0.30.25',
                     'api_entry': '/staging/api'}
        with patch.object(switch_control, '_http_status_and_json', side_effect=[
            (200, bootstrap), (503, None),
        ]):
            with self.assertRaises(SnapshotError) as raised:
                switch_control._probe('0.30.25')
        self.assertEqual(raised.exception.reason, 'staging_health_http_error')
        self.assertEqual(raised.exception.diagnostics['stage'], 'health')
        self.assertEqual(raised.exception.diagnostics['health_status_code'], 503)

        with patch.object(switch_control, '_http_status_and_json', side_effect=[
            (200, bootstrap), (200, None), (500, None),
        ]):
            with self.assertRaises(SnapshotError) as raised:
                switch_control._probe('0.30.25')
        self.assertEqual(raised.exception.reason, 'staging_critical_endpoint_failed')
        self.assertEqual(raised.exception.diagnostics['stage'], 'query')
        self.assertEqual(raised.exception.diagnostics['critical_query_status_code'], 500)

    def test_wait_stable_retains_bounded_probe_diagnostics(self):
        diagnostic = {'stage': 'health', 'bootstrap_status_code': 200,
                      'bootstrap_environment_match': True,
                      'bootstrap_version_match': True,
                      'bootstrap_api_entry_match': True,
                      'health_status_code': 503,
                      'critical_query_status_code': None,
                      'error_code': 'staging_health_http_error'}
        with patch.object(switch_control, 'STARTUP_ATTEMPTS', 3), \
                patch.object(switch_control.time, 'sleep'), \
                patch.object(switch_control, '_probe', side_effect=SnapshotError(
                    'staging_health_http_error', diagnostics=diagnostic)):
            with self.assertRaises(SnapshotError) as raised:
                switch_control._wait_stable('0.30.25')
        self.assertEqual(raised.exception.reason, 'staging_health_failed_three_times')
        self.assertEqual(raised.exception.diagnostics['probe'], diagnostic)
        self.assertEqual(len(raised.exception.diagnostics['probe_attempts']), 3)

    def test_switch_diagnostics_exposes_only_fixed_probe_fields(self):
        snapshot = 'staging-' + '9' * 16
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / snapshot).mkdir()
            evidence_root = base / 'switches'
            evidence = evidence_root / snapshot
            evidence.mkdir(parents=True)
            (evidence / 'failure.json').write_text(json.dumps({
                'environment': 'staging', 'snapshot_id': snapshot,
                'reason': 'staging_snapshot_switch_failed',
                'rollback': 'previous_staging_application_restored',
                'production_modified': False, 'phase': 'health_probe',
                'exception_type': 'SnapshotError',
                'probe': {
                    'stage': 'health', 'bootstrap_status_code': 200,
                    'bootstrap_environment_match': True,
                    'bootstrap_version_match': True,
                    'bootstrap_api_entry_match': True,
                    'health_status_code': 503,
                    'critical_query_status_code': None,
                    'error_code': 'staging_health_http_error',
                    'response_body': 'private-body-do-not-expose',
                },
            }))
            with patch.object(data, 'ROOT', base), \
                    patch.object(data, '_snapshot', return_value=base / snapshot), \
                    patch.object(data.switch_control, 'EVIDENCE_ROOT', evidence_root), \
                    patch.object(data, 'AUDIT_ROOT', base / 'audit'), \
                    patch.object(data, 'safe_directory'), \
                    patch.object(data, '_safe_root'):
                result = data.failure_diagnostics(snapshot)
        self.assertEqual(result['switch']['probe'], {
            'stage': 'health', 'bootstrap_status_code': 200,
            'bootstrap_environment_match': True,
            'bootstrap_version_match': True,
            'bootstrap_api_entry_match': True,
            'health_status_code': 503,
            'critical_query_status_code': None,
            'error_code': 'staging_health_http_error',
        })
        self.assertNotIn('response_body', json.dumps(result))

    def test_failure_diagnostics_contract_is_fixed_and_snapshot_scoped(self):
        wrapper = (ENVIRONMENTS / 'binhu-staging-data-gateway').read_text(encoding='utf-8')
        installer = (ENVIRONMENTS / 'install-staging-promotion-gateways.sh').read_text(encoding='utf-8')
        workflow = (ROOT / '.github/workflows/manage-staging-sanitized-snapshot.yml').read_text(encoding='utf-8')
        self.assertIn('create|import|verify|reverify|switch|diagnose', wrapper)
        self.assertIn('staging-data-gateway diagnose *', installer)
        self.assertIn('switch, diagnose', workflow)
        self.assertIn('reverify', workflow)
        self.assertIn('switch|diagnose', workflow)

    def test_export_enables_only_two_reviewed_recovery_policies(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(data, 'ROOT', Path(directory)), \
                patch.object(data, '_snapshot', return_value=Path(directory)), \
                patch.object(data, '_record'), patch.object(data, '_audit'), \
                patch.object(data, 'source_execute', return_value={'snapshot_id': 'staging-' + 'a' * 16}) as execute:
            (Path(directory) / 'report.json').write_text(json.dumps({
                'sensitive_value_matches': 0, 'reference_integrity': True}))
            data.export(data.POLICY)
        execute.assert_called_once_with('export', exclude_orphan_property_links=True,
                                        recover_model_three_sources=True,
                                        staging_sample_mode=True, staging_sample_limit=150)
        with self.assertRaises(SnapshotError):
            data.export('arbitrary')

    def test_import_replay_returns_existing_record_without_second_write(self):
        snapshot = 'staging-' + 'a' * 16
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'gateway-export.json').write_text('{}')
            (root / 'gateway-create.json').write_text('{}')
            expected = {'snapshot_id': snapshot, 'idempotent_replay': True}
            (root / 'gateway-import.json').write_text(json.dumps(expected))
            with patch.object(data, '_snapshot', return_value=root), \
                    patch.object(data, 'candidate_execute') as execute:
                self.assertEqual(data.candidate('import', snapshot), expected)
                execute.assert_not_called()

    def test_reverify_bypasses_cached_verify_record_and_keeps_new_evidence(self):
        snapshot = 'staging-' + '7' * 16
        expected = {'snapshot_id': snapshot, 'ready_for_application_switch': True}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'gateway-export.json').write_text('{}')
            (root / 'gateway-verify.json').write_text(json.dumps({'stale': True}))
            with patch.object(data, '_snapshot', return_value=root), \
                    patch.object(data, 'candidate_execute', return_value=expected), \
                    patch.object(data, '_audit'):
                result = data.reverify(snapshot)
            self.assertEqual(result, expected)
            records = list(root.glob('gateway-reverify-*.json'))
            self.assertEqual(len(records), 1)
            self.assertEqual(json.loads(records[0].read_text()), expected)

    def test_switch_refuses_before_verification(self):
        snapshot = 'staging-' + 'a' * 16
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(data, '_snapshot', return_value=Path(directory)), \
                patch.object(data, 'switch_snapshot') as switch:
            with self.assertRaises(SnapshotError):
                data.switch(snapshot)
            switch.assert_not_called()

    def test_workflows_use_separate_staging_keys_and_fixed_users(self):
        install = (ROOT / '.github/workflows/install-staging-promotion-gateways.yml').read_text(encoding='utf-8')
        application_flow = (ROOT / '.github/workflows/promote-staging-application.yml').read_text(encoding='utf-8')
        data_flow = (ROOT / '.github/workflows/manage-staging-sanitized-snapshot.yml').read_text(encoding='utf-8')
        self.assertIn('BINHU_STAGING_APP_SSH_KEY', install + application_flow)
        self.assertIn('BINHU_STAGING_DATA_SSH_KEY', install + data_flow)
        self.assertIn('bash ./deploy/environments/install-staging-promotion-gateways.sh', install)
        self.assertIn('workflow_run:', install)
        self.assertIn('workflows: [CI]', install)
        self.assertIn('Run Staging gateway contract tests', install)
        self.assertIn('github.event.workflow_run.conclusion == \'success\'', install)
        self.assertEqual(install.count('BINHU_STAGING_PORT'), 2)
        self.assertEqual(application_flow.count('PORT: ${{ secrets.BINHU_STAGING_PORT }}'), 1)
        self.assertEqual(data_flow.count('BINHU_STAGING_PORT'), 1)
        self.assertIn('ssh -p "$PORT"', install)
        self.assertIn('ssh_command=(ssh -p "$PORT"', application_flow)
        self.assertIn('ssh_command=(ssh -p "$PORT"', data_flow)
        self.assertIn('binhu-staging-app-deploy@', application_flow)
        self.assertIn('binhu-staging-data-deploy@', data_flow)
        self.assertNotIn('binhu-deploy@', install + application_flow + data_flow)
        self.assertIn('tar -C "$package"', install)
        self.assertNotIn('/tmp/staging-app.pub', install)

    def test_one_click_staging_builds_candidate_before_running_all_phases(self):
        dev = (ROOT / '.github/workflows/promote-dev-application.yml').read_text(encoding='utf-8')
        staging = (ROOT / '.github/workflows/promote-staging-application.yml').read_text(encoding='utf-8')
        self.assertIn('promote-staging-application.yml\n    with:\n      release_chain: true', dev)
        self.assertIn('release_chain:\n', staging.split('workflow_call:', 1)[1].split('permissions:', 1)[0])
        self.assertIn("- name: Require successful main CI for candidate\n        if: inputs.action == 'prepare' || inputs.release_chain", staging)
        self.assertIn("- name: Build exact immutable artifact\n        if: inputs.action == 'prepare' || inputs.release_chain", staging)
        self.assertIn("ACTION: ${{ inputs.release_chain && 'release' || inputs.action }}", staging)

    def test_staging_candidate_does_not_require_gateway_revision_match(self):
        source = (ENVIRONMENTS / 'staging_application_gateway.py').read_text(encoding='utf-8')
        workflow = (ROOT / '.github/workflows/promote-staging-application.yml').read_text(encoding='utf-8')
        self.assertNotIn('CONTROL_COMMIT', source)
        self.assertNotIn('candidate commit is not the independently installed main revision', source)
        self.assertIn('actions: read', workflow)
        self.assertIn('gh run list --workflow ci.yml --commit "$COMMIT"', workflow)

    def test_install_status_probe_has_bounded_retry_without_wrapping_mutations(self):
        install = (ROOT / '.github/workflows/install-staging-promotion-gateways.yml').read_text(encoding='utf-8')
        self.assertIn('status_retry_delays=(2 4 8 12 20)', install)
        self.assertIn('run_status_with_retry() {', install)
        self.assertIn('run_status_with_retry app "${app[@]}" status', install)
        self.assertIn('run_status_with_retry data "${data[@]}" status', install)
        self.assertNotIn('run_status_with_retry app "${app[@]}" \'apply', install)
        self.assertNotIn('run_status_with_retry data "${data[@]}" \'switch', install)
        self.assertIn('-o ConnectionAttempts=1', install)
        self.assertIn('-o ConnectTimeout=15', install)


if __name__ == '__main__':
    unittest.main()
