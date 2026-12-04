from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


class MigrationInfrastructureContractTests(unittest.TestCase):
    def test_offsite_program_parses_as_python_36(self) -> None:
        program = (ROOT / "deploy/binhu_offsite_backup.py").read_text(
            encoding="utf-8"
        )
        ast.parse(program, feature_version=(3, 6))

    def test_linux_runtime_files_are_exported_with_lf_endings(self) -> None:
        attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
        for rule in (
            "*.py text eol=lf",
            "*.sh text eol=lf",
            "*.service text eol=lf",
            "*.timer text eol=lf",
            "*.conf text eol=lf",
            "deploy/binhu-nginx-profile text eol=lf",
            "deploy/binhu-deploy text eol=lf",
            "deploy/binhu-deploy-gateway text eol=lf",
        ):
            self.assertIn(rule, attributes)

    def test_wireguard_is_host_only_and_has_keepalive(self) -> None:
        script = (ROOT / "deploy/install-wireguard-link.sh").read_text(encoding="utf-8")
        self.assertIn("Address = 10.77.0.1/30", script)
        self.assertIn("Address = 10.77.0.2/30", script)
        self.assertIn("AllowedIPs = 10.77.0.2/32", script)
        self.assertIn("AllowedIPs = 10.77.0.1/32", script)
        self.assertIn("PersistentKeepalive = 25", script)
        self.assertNotIn("0.0.0.0/0", script)
        self.assertNotRegex(script, re.compile(r"sysctl.*ip_forward"))

    def test_offsite_receiver_has_fixed_command_and_source(self) -> None:
        installer = (ROOT / "deploy/install-offsite-backup.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn('restrict,from=\\"10.77.0.2\\",command=', installer)
        self.assertIn("receive --inbox", installer)
        self.assertIn("binhu-backup-shell", installer)
        self.assertIn("usermod --password", installer)
        self.assertIn('chmod 0711 "$state_dir"', installer)
        self.assertNotIn("passwd -l", installer)
        self.assertNotIn("NOPASSWD", installer)
        self.assertIn("--retention-days 7", (
            ROOT / "deploy/systemd/binhu-offsite-ingest.service"
        ).read_text(encoding="utf-8"))

    def test_offsite_sender_requires_wireguard_mount_and_strict_host_key(self) -> None:
        service = (ROOT / "deploy/systemd/binhu-offsite-push.service").read_text(
            encoding="utf-8"
        )
        program = (ROOT / "deploy/binhu_offsite_backup.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("wg-quick@wg0.service", service)
        self.assertIn("ConditionPathIsMountPoint=/backup", service)
        self.assertIn("10.77.0.1", service)
        self.assertIn("--port 51234", service)
        self.assertIn("\\[10\\.77\\.0\\.1\\]:51234", (
            ROOT / "deploy/install-offsite-backup.sh"
        ).read_text(encoding="utf-8"))
        self.assertIn("StrictHostKeyChecking=yes", program)
        self.assertIn("PasswordAuthentication=no", program)
        self.assertNotIn("StrictHostKeyChecking=no", program)

    def test_nginx_profiles_keep_single_backend_and_safe_rollback(self) -> None:
        new_profile = (ROOT / "nginx/migration/new-production.conf").read_text(
            encoding="utf-8"
        )
        old_profile = (ROOT / "nginx/migration/old-proxy.conf.template").read_text(
            encoding="utf-8"
        )
        switcher = (ROOT / "deploy/binhu-nginx-profile").read_text(encoding="utf-8")
        self.assertNotIn("listen 10.77.0.2:18080", new_profile)
        self.assertIn("proxy_pass http://10.77.0.2:18080", old_profile)
        self.assertNotIn("frp-cat.com", old_profile)
        self.assertIn("nginx -t", switcher)
        self.assertIn("restore_previous", switcher)
        self.assertIn("systemctl reload nginx", switcher)

    def test_environment_account_gateway_uses_unprefixed_runtime_variables(self) -> None:
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn(
            "ENVIRONMENT_ACCOUNT_GATEWAY_URLS: ${ENVIRONMENT_ACCOUNT_GATEWAY_URLS:-}",
            compose,
        )
        self.assertIn(
            "ENVIRONMENT_ACCOUNT_GATEWAY_TOKENS: ${ENVIRONMENT_ACCOUNT_GATEWAY_TOKENS:-}",
            compose,
        )
        self.assertNotIn("${BINHU_ENVIRONMENT_ACCOUNT_GATEWAY_URLS:-}", compose)
        self.assertNotIn("${BINHU_ENVIRONMENT_ACCOUNT_GATEWAY_TOKENS:-}", compose)
    def test_environment_account_gateway_install_is_guarded(self) -> None:
        installer = (ROOT / "deploy/install-nginx-migration-profiles.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn("docker network inspect binhu_default", installer)
        self.assertIn('bridge_gateway" == "172.18.0.1"', installer)
        self.assertIn("Existing environment-account gateway differs", installer)
        self.assertIn("environment-account-gateway.conf", installer)
        self.assertIn("-m 0644", installer)

    def test_environment_prefix_routes_are_installed_before_app_fallback(self) -> None:
        installer = (ROOT / "deploy/install-nginx-migration-profiles.sh").read_text(
            encoding="utf-8"
        )
        profile = (ROOT / "nginx/migration/new-production.conf").read_text(
            encoding="utf-8"
        )
        prefixes = (ROOT / "nginx/migration/environment-prefixes.conf").read_text(
            encoding="utf-8"
        )
        self.assertIn('"$template_dir/environment-prefixes.conf"', installer)
        self.assertIn("/etc/nginx/snippets/binhu-env-prefixes.conf", installer)
        self.assertIn("include /etc/nginx/snippets/binhu-env-prefixes.conf;", profile)
        staging = (ROOT / "nginx/migration/staging-prefixes.conf").read_text(encoding="utf-8")
        self.assertIn('"$template_dir/staging-prefixes.conf"', installer)
        self.assertIn("include /etc/nginx/snippets/binhu-staging-prefixes.conf;", prefixes)
        self.assertIn("location /staging/api/", staging)
        self.assertIn("proxy_pass http://127.0.0.1:48126/api/;", staging)
        self.assertIn("location ^~ /staging/api/internal/ { return 404; }", staging)
        self.assertIn('proxy_set_header Upgrade $http_upgrade;', staging)
        self.assertIn('proxy_buffering off;', staging)
        self.assertEqual(set(re.findall(r"proxy_pass http://127\.0\.0\.1:(\d+)", staging)), {"48126"})
        self.assertIn("location /dev/api/", prefixes)
        self.assertIn("proxy_pass http://127.0.0.1:48125/api/;", prefixes)
        self.assertLess(
            profile.index("binhu-env-prefixes.conf"),
            profile.index("binhu-app-locations.conf"),
        )

    def test_long_photo_import_timeout_is_https_only(self) -> None:
        config = (ROOT / "nginx/binhu.conf").read_text(encoding="utf-8")
        first_server = config.index("server {")
        second_server = config.index("server {", first_server + 1)
        http_block = config[first_server:second_server]
        https_block = config[second_server:]
        route = "location = /api/workflow/photo-sheet/import"
        self.assertNotIn(route, http_block)
        self.assertIn(route, https_block)
        self.assertIn("proxy_read_timeout 1h", https_block)

    def test_photo_batch_preview_accepts_backend_limit(self) -> None:
        configs = [
            (ROOT / "nginx/binhu.conf").read_text(encoding="utf-8"),
            (ROOT / "nginx/migration/new-app-locations.conf").read_text(
                encoding="utf-8"
            ),
        ]
        route = "location = /api/workflow/photo-imports/preview"
        for config in configs:
            start = config.index(route)
            end = config.index("\n}", start)
            block = config[start:end]
            self.assertIn("client_max_body_size 201m", block)
            self.assertIn("client_body_timeout 300s", block)
            self.assertIn("proxy_read_timeout 300s", block)
            self.assertIn("proxy_send_timeout 300s", block)

    def test_self_owned_roster_import_accepts_backend_limit(self) -> None:
        configs = [
            (
                (ROOT / "nginx/binhu.conf").read_text(encoding="utf-8"),
                "\n    }",
            ),
            (
                (ROOT / "nginx/migration/new-app-locations.conf").read_text(
                    encoding="utf-8"
                ),
                "\n}",
            ),
        ]
        route = "location = /api/qmf-source/self-owned/import"
        for config, block_end in configs:
            start = config.index(route)
            end = config.index(block_end, start)
            block = config[start:end]
            self.assertIn("client_max_body_size 101m", block)
            self.assertIn("client_body_timeout 300s", block)
            self.assertIn("proxy_read_timeout 300s", block)
            self.assertIn("proxy_send_timeout 300s", block)

    def test_photo_batch_confirm_allows_large_batches_to_finish(self) -> None:
        configs = [
            (ROOT / "nginx/binhu.conf").read_text(encoding="utf-8"),
            (ROOT / "nginx/migration/new-app-locations.conf").read_text(
                encoding="utf-8"
            ),
        ]
        route = "location ~ ^/api/workflow/photo-imports/[0-9]+/confirm$"
        for config in configs:
            start = config.index(route)
            block = config[start : start + 800]
            self.assertIn("proxy_read_timeout 300s", block)
            self.assertIn("proxy_send_timeout 300s", block)

    def test_avatar_upload_accepts_backend_limit(self) -> None:
        configs = [
            (ROOT / "nginx/binhu.conf").read_text(encoding="utf-8"),
            (ROOT / "nginx/migration/new-app-locations.conf").read_text(
                encoding="utf-8"
            ),
        ]
        route = "location = /api/auth/avatar"
        for config in configs:
            start = config.index(route)
            end = config.index("\n}", start)
            block = config[start:end]
            self.assertIn("client_max_body_size 6m", block)

    def test_property_annotation_preview_accepts_100mb_workbook_limit(self) -> None:
        configs = [
            (ROOT / "nginx/binhu.conf").read_text(encoding="utf-8"),
            (ROOT / "nginx/migration/new-app-locations.conf").read_text(encoding="utf-8"),
        ]
        route = "location = /api/registry/properties/small-community-annotations/preview"
        for config in configs:
            start = config.index(route)
            end = config.index("\n}", start)
            block = config[start:end]
            self.assertIn("client_max_body_size 101m", block)
            self.assertIn("client_body_timeout 300s", block)
            self.assertIn("proxy_read_timeout 300s", block)
            self.assertIn("proxy_send_timeout 300s", block)

    def test_templates_do_not_contain_real_public_hosts_or_secrets(self) -> None:
        paths = [
            ROOT / "deploy/install-offsite-backup.sh",
            ROOT / "deploy/install-wireguard-link.sh",
            ROOT / "deploy/install-nginx-migration-profiles.sh",
            ROOT / "nginx/migration/old-maintenance.conf.template",
            ROOT / "nginx/migration/old-proxy.conf.template",
            ROOT / "nginx/migration/environment-prefixes.conf",
            ROOT / "nginx/migration/environment-account-gateway.conf",
        ]
        combined = "\n".join(path.read_text(encoding="utf-8") for path in paths)
        self.assertNotRegex(combined, re.compile(r"(?i)(password|token|secret)\s*="))
        self.assertNotRegex(combined, re.compile(r"\b(?:47|221)\.\d+\.\d+\.\d+\b"))


if __name__ == "__main__":
    unittest.main()
