"""初始化新业务域数据库。

这些表只保存领域数据和稳定引用，不建立跨数据库外键。新库缺失时由
``DatabaseManager`` 记录并让旧业务继续启动，迁移窗口创建数据库后即可启用。
"""


async def _ensure_column(cur, table: str, column: str, definition: str) -> None:
    await cur.execute(f"SHOW COLUMNS FROM `{table}` LIKE %s", (column,))
    if not await cur.fetchone():
        await cur.execute(f"ALTER TABLE `{table}` ADD COLUMN `{column}` {definition}")


async def _ensure_index(cur, table: str, index_name: str, definition: str) -> None:
    await cur.execute(f"SHOW INDEX FROM `{table}` WHERE Key_name=%s", (index_name,))
    if not await cur.fetchone():
        await cur.execute(f"ALTER TABLE `{table}` ADD {definition}")


async def _ensure_nullable_column(cur, table: str, column: str, definition: str) -> None:
    await cur.execute(f"SHOW COLUMNS FROM `{table}` LIKE %s", (column,))
    row = await cur.fetchone()
    if row and str(row[2]).upper() == "NO":
        await cur.execute(f"ALTER TABLE `{table}` MODIFY COLUMN `{column}` {definition}")


async def ensure_registry_schema(cur) -> None:
    from services.watch_import import CORE_WATCH_CATEGORIES

    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_property_annotation_exports (
            id CHAR(36) NOT NULL PRIMARY KEY,
            requested_by BIGINT NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'queued',
            phase VARCHAR(30) NOT NULL DEFAULT 'queued',
            row_count INT UNSIGNED NOT NULL DEFAULT 0,
            file_size BIGINT UNSIGNED NOT NULL DEFAULT 0,
            error_code VARCHAR(60) NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            started_at DATETIME DEFAULT NULL,
            finished_at DATETIME DEFAULT NULL,
            expires_at DATETIME NOT NULL,
            INDEX idx_registry_annotation_export_owner (requested_by, created_at),
            INDEX idx_registry_annotation_export_state (status, created_at),
            INDEX idx_registry_annotation_export_expiry (expires_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_properties (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            street VARCHAR(200) NOT NULL DEFAULT '',
            community_id BIGINT DEFAULT NULL,
            community_name_snapshot VARCHAR(200) NOT NULL DEFAULT '',
            natural_address VARCHAR(500) NOT NULL DEFAULT '',
            building VARCHAR(100) NOT NULL DEFAULT '',
            room VARCHAR(100) NOT NULL DEFAULT '',
            normalized_address VARCHAR(1000) NOT NULL DEFAULT '',
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            current_version INT UNSIGNED NOT NULL DEFAULT 1,
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_registry_property_community (community_id, status),
            INDEX idx_registry_property_address (normalized_address(255), status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    # The identity graph is intentionally separate from registry_merge_history,
    # which is reserved for person merges. Mapping writes are restricted to the
    # fixed, one-shot production maintenance command.
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_property_identity_mappings (
            old_property_id BIGINT NOT NULL PRIMARY KEY,
            canonical_property_id BIGINT NOT NULL,
            community_id BIGINT NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'active',
            version INT UNSIGNED NOT NULL DEFAULT 1,
            maintenance_run_id VARCHAR(80) NOT NULL,
            migration_measurement_hash CHAR(64) NOT NULL DEFAULT '',
            post_apply_measurement_hash CHAR(64) NOT NULL DEFAULT '',
            post_rollback_measurement_hash CHAR(64) NOT NULL DEFAULT '',
            candidate_class VARCHAR(40) NOT NULL DEFAULT '',
            maintenance_actor VARCHAR(100) NOT NULL DEFAULT '',
            active_canonical_property_id BIGINT
                GENERATED ALWAYS AS (IF(status='active', canonical_property_id, NULL)) STORED,
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_registry_identity_status_old (status, old_property_id),
            INDEX idx_registry_identity_canonical (canonical_property_id, status),
            INDEX idx_registry_identity_community (community_id, status),
            UNIQUE KEY uq_registry_identity_active_canonical (active_canonical_property_id),
            CONSTRAINT chk_registry_identity_not_self
                CHECK (old_property_id <> canonical_property_id),
            CONSTRAINT chk_registry_identity_positive
                CHECK (old_property_id > 0 AND canonical_property_id > 0 AND community_id > 0 AND version > 0),
            CONSTRAINT chk_registry_identity_status
                CHECK (status IN ('active','revoked'))
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_column(
        cur, "registry_property_identity_mappings", "migration_measurement_hash",
        "CHAR(64) NOT NULL DEFAULT '' AFTER maintenance_run_id",
    )
    await _ensure_column(
        cur, "registry_property_identity_mappings", "post_apply_measurement_hash",
        "CHAR(64) NOT NULL DEFAULT '' AFTER migration_measurement_hash",
    )
    await _ensure_column(
        cur, "registry_property_identity_mappings", "post_rollback_measurement_hash",
        "CHAR(64) NOT NULL DEFAULT '' AFTER post_apply_measurement_hash",
    )
    await _ensure_column(
        cur, "registry_property_identity_mappings", "candidate_class",
        "VARCHAR(40) NOT NULL DEFAULT '' AFTER post_rollback_measurement_hash",
    )
    await _ensure_column(
        cur, "registry_property_identity_mappings", "maintenance_actor",
        "VARCHAR(100) NOT NULL DEFAULT '' AFTER candidate_class",
    )
    await _ensure_column(
        cur, "registry_property_identity_mappings", "active_canonical_property_id",
        "BIGINT GENERATED ALWAYS AS (IF(status='active', canonical_property_id, NULL)) STORED "
        "AFTER maintenance_actor",
    )
    await _ensure_index(
        cur, "registry_property_identity_mappings", "uq_registry_identity_active_canonical",
        "UNIQUE INDEX uq_registry_identity_active_canonical (active_canonical_property_id)",
    )
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_property_identity_events (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            old_property_id BIGINT NOT NULL,
            canonical_property_id BIGINT NOT NULL,
            community_id BIGINT NOT NULL,
            event_type VARCHAR(24) NOT NULL,
            mapping_version INT UNSIGNED NOT NULL,
            maintenance_run_id VARCHAR(80) NOT NULL,
            maintenance_actor VARCHAR(100) NOT NULL DEFAULT '',
            reason_code VARCHAR(60) NOT NULL DEFAULT '',
            actor_user_id BIGINT DEFAULT NULL,
            occurred_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_registry_identity_event_old (old_property_id, occurred_at),
            INDEX idx_registry_identity_event_run (maintenance_run_id, occurred_at),
            INDEX idx_registry_identity_event_canonical (canonical_property_id, occurred_at),
            CONSTRAINT chk_registry_identity_event_not_self
                CHECK (old_property_id <> canonical_property_id),
            CONSTRAINT chk_registry_identity_event_positive
                CHECK (old_property_id > 0 AND canonical_property_id > 0 AND community_id > 0 AND mapping_version > 0)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_column(
        cur, "registry_property_identity_events", "maintenance_actor",
        "VARCHAR(100) NOT NULL DEFAULT '' AFTER maintenance_run_id",
    )
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_property_identity_reference_events (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            maintenance_run_id VARCHAR(80) NOT NULL,
            old_property_id BIGINT NOT NULL,
            canonical_property_id BIGINT NOT NULL,
            table_name VARCHAR(64) NOT NULL,
            column_name VARCHAR(64) NOT NULL,
            record_id BIGINT UNSIGNED NOT NULL,
            record_hash CHAR(64) NOT NULL,
            occurred_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uq_registry_identity_reference_run_record (
                maintenance_run_id, table_name, column_name, record_id
            ),
            INDEX idx_registry_identity_reference_old (old_property_id, occurred_at),
            INDEX idx_registry_identity_reference_canonical (canonical_property_id, occurred_at),
            CONSTRAINT chk_registry_identity_reference_not_self
                CHECK (old_property_id <> canonical_property_id),
            CONSTRAINT chk_registry_identity_reference_positive
                CHECK (old_property_id > 0 AND canonical_property_id > 0 AND record_id > 0)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    # 来源导入字段采用幂等补列，兼容 0.20.0 以前已经创建的房屋档案库。
    await _ensure_column(cur, "registry_properties", "housing_type", "VARCHAR(50) NOT NULL DEFAULT '' AFTER room")
    await _ensure_column(cur, "registry_properties", "residence_type", "VARCHAR(100) NOT NULL DEFAULT '' AFTER housing_type")
    await _ensure_column(cur, "registry_properties", "source_house_no", "VARCHAR(100) NOT NULL DEFAULT '' AFTER residence_type")
    await _ensure_index(cur, "registry_properties", "idx_registry_property_household", "INDEX idx_registry_property_household (source_house_no, community_id)")
    await _ensure_column(cur, "registry_properties", "source_updated_at", "DATETIME DEFAULT NULL AFTER source_house_no")
    await _ensure_column(cur, "registry_properties", "source_type", "VARCHAR(30) NOT NULL DEFAULT 'manual' AFTER source_updated_at")
    await _ensure_column(cur, "registry_properties", "source_ref", "VARCHAR(190) NOT NULL DEFAULT '' AFTER source_type")
    await _ensure_column(cur, "registry_properties", "household_status", "VARCHAR(50) NOT NULL DEFAULT '' AFTER source_ref")
    await _ensure_column(cur, "registry_properties", "household_snapshot_missing", "TINYINT(1) NOT NULL DEFAULT 0")
    await _ensure_index(cur, "registry_properties", "idx_registry_property_household_status", "INDEX idx_registry_property_household_status (household_status, id)")
    await _ensure_index(cur, "registry_properties", "idx_registry_property_housing_type", "INDEX idx_registry_property_housing_type (housing_type, status)")
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_property_small_community_links (
            property_id BIGINT NOT NULL PRIMARY KEY,
            small_community_id BIGINT DEFAULT NULL,
            small_community_name VARCHAR(300) NOT NULL DEFAULT '',
            community_id BIGINT DEFAULT NULL,
            community_name_snapshot VARCHAR(200) NOT NULL DEFAULT '',
            match_status VARCHAR(30) NOT NULL DEFAULT 'unmatched',
            match_score DECIMAL(6,4) NOT NULL DEFAULT 0,
            match_method VARCHAR(100) NOT NULL DEFAULT '',
            match_reason VARCHAR(500) NOT NULL DEFAULT '',
            match_evidence JSON DEFAULT NULL,
            matcher_version VARCHAR(40) NOT NULL DEFAULT '',
            confirmed_by BIGINT DEFAULT NULL,
            confirmed_at DATETIME DEFAULT NULL,
            property_version INT UNSIGNED NOT NULL DEFAULT 1,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_registry_property_small_community_status (match_status),
            INDEX idx_registry_property_small_community_id (small_community_id),
            INDEX idx_registry_property_small_community_community (community_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_column(
        cur,
        "registry_property_small_community_links",
        "small_community_name",
        "VARCHAR(300) NOT NULL DEFAULT '' AFTER small_community_id",
    )
    await _ensure_column(
        cur,
        "registry_property_small_community_links",
        "community_name_snapshot",
        "VARCHAR(200) NOT NULL DEFAULT '' AFTER community_id",
    )
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_property_units (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            property_id BIGINT NOT NULL,
            unit_code VARCHAR(100) NOT NULL,
            unit_type VARCHAR(30) NOT NULL DEFAULT 'room',
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_registry_property_unit (property_id, unit_code),
            INDEX idx_registry_unit_status (status, property_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_property_address_versions (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            property_id BIGINT NOT NULL,
            version_no INT UNSIGNED NOT NULL,
            street VARCHAR(200) NOT NULL DEFAULT '',
            natural_address VARCHAR(500) NOT NULL DEFAULT '',
            building VARCHAR(100) NOT NULL DEFAULT '',
            room VARCHAR(100) NOT NULL DEFAULT '',
            normalized_address VARCHAR(1000) NOT NULL DEFAULT '',
            effective_from DATETIME NOT NULL,
            effective_to DATETIME DEFAULT NULL,
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            change_reason VARCHAR(500) NOT NULL DEFAULT '',
            changed_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_registry_property_version (property_id, version_no),
            INDEX idx_registry_property_version_time (property_id, effective_from)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_address_aliases (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            property_id BIGINT DEFAULT NULL,
            alias VARCHAR(500) NOT NULL,
            normalized_alias VARCHAR(500) NOT NULL,
            community_id BIGINT DEFAULT NULL,
            enabled TINYINT(1) NOT NULL DEFAULT 1,
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_registry_alias (normalized_alias, community_id),
            INDEX idx_registry_alias_property (property_id, enabled),
            INDEX idx_registry_alias_community (community_id, enabled)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_housing_people (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(100) NOT NULL,
            identity_number VARCHAR(50) DEFAULT NULL,
            identity_hmac CHAR(64) DEFAULT NULL,
            identity_hmac_version SMALLINT UNSIGNED DEFAULT NULL,
            is_temporary TINYINT(1) NOT NULL DEFAULT 0,
            verification_status VARCHAR(20) NOT NULL DEFAULT 'unverified',
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            merged_into_id BIGINT DEFAULT NULL,
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_registry_housing_identity (identity_hmac),
            INDEX idx_registry_housing_name (name),
            INDEX idx_registry_housing_status (status, is_temporary),
            INDEX idx_registry_housing_merged (merged_into_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_person_phones (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            person_id BIGINT NOT NULL,
            phone VARCHAR(200) NOT NULL,
            phone_hmac CHAR(64) NOT NULL,
            hmac_version SMALLINT UNSIGNED NOT NULL DEFAULT 1,
            is_primary TINYINT(1) NOT NULL DEFAULT 0,
            verified TINYINT(1) NOT NULL DEFAULT 0,
            valid_from DATETIME DEFAULT NULL,
            valid_to DATETIME DEFAULT NULL,
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_registry_person_phone (person_id, valid_to, is_primary),
            INDEX idx_registry_phone_hmac (phone_hmac),
            INDEX idx_registry_phone_valid (phone_hmac, valid_from, valid_to)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_organizations (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(200) NOT NULL,
            organization_type VARCHAR(30) NOT NULL DEFAULT 'other',
            license_number VARCHAR(100) NOT NULL DEFAULT '',
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            notes VARCHAR(1000) NOT NULL DEFAULT '',
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_registry_org_name (name),
            INDEX idx_registry_org_type_status (organization_type, status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_organization_memberships (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            organization_id BIGINT NOT NULL,
            person_id BIGINT NOT NULL,
            title VARCHAR(100) NOT NULL DEFAULT '',
            valid_from DATETIME DEFAULT NULL,
            valid_to DATETIME DEFAULT NULL,
            verified TINYINT(1) NOT NULL DEFAULT 0,
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_registry_membership_org (organization_id, valid_to),
            INDEX idx_registry_membership_person (person_id, valid_to)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_role_types (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            code VARCHAR(50) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL UNIQUE,
            subject_type VARCHAR(20) NOT NULL DEFAULT 'person',
            is_active TINYINT(1) NOT NULL DEFAULT 1,
            sort_order INT NOT NULL DEFAULT 100,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    roles = [
        ("owner", "业主", "person"),
        ("landlord", "房东", "person"),
        ("sub_landlord", "二房东", "person"),
        ("agent", "中介经办人", "person"),
        ("platform_contact", "租房平台联系人", "person"),
        ("manager", "实际管理人", "person"),
        ("property_manager", "物业管理人", "organization"),
    ]
    for code, name, subject_type in roles:
        await cur.execute(
            "INSERT IGNORE INTO registry_role_types "
            "(code, name, subject_type) VALUES (%s, %s, %s)",
            (code, name, subject_type),
        )
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_property_person_roles (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            property_id BIGINT NOT NULL,
            person_id BIGINT NOT NULL,
            role_type_id BIGINT NOT NULL,
            valid_from DATETIME DEFAULT NULL,
            valid_to DATETIME DEFAULT NULL,
            verified TINYINT(1) NOT NULL DEFAULT 0,
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_registry_property_person (property_id, role_type_id, valid_to),
            INDEX idx_registry_person_property (person_id, role_type_id, valid_to)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_property_organization_roles (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            property_id BIGINT NOT NULL,
            organization_id BIGINT NOT NULL,
            role_type_id BIGINT NOT NULL,
            valid_from DATETIME DEFAULT NULL,
            valid_to DATETIME DEFAULT NULL,
            verified TINYINT(1) NOT NULL DEFAULT 0,
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_registry_property_org (property_id, role_type_id, valid_to),
            INDEX idx_registry_org_property (organization_id, role_type_id, valid_to)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_source_batches (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            source_type VARCHAR(30) NOT NULL,
            file_name VARCHAR(255) NOT NULL DEFAULT '',
            file_sha256 CHAR(64) NOT NULL DEFAULT '',
            status VARCHAR(20) NOT NULL DEFAULT 'preview',
            imported_count INT UNSIGNED NOT NULL DEFAULT 0,
            candidate_count INT UNSIGNED NOT NULL DEFAULT 0,
            conflict_count INT UNSIGNED NOT NULL DEFAULT 0,
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_registry_source_hash (source_type, file_sha256),
            INDEX idx_registry_source_status (status, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_column(
        cur, "registry_source_batches", "certificate_full_snapshot",
        "TINYINT(1) NOT NULL DEFAULT 0",
    )
    await _ensure_column(cur, "registry_source_batches", "household_replace_confirmed", "TINYINT(1) NOT NULL DEFAULT 0")
    await _ensure_column(cur, "registry_source_batches", "confirm_status", "VARCHAR(20) NOT NULL DEFAULT ''")
    await _ensure_column(cur, "registry_source_batches", "confirm_phase", "VARCHAR(30) NOT NULL DEFAULT ''")
    await _ensure_column(cur, "registry_source_batches", "confirm_requested_by", "BIGINT DEFAULT NULL")
    await _ensure_column(cur, "registry_source_batches", "confirm_processed_count", "INT UNSIGNED NOT NULL DEFAULT 0")
    await _ensure_column(cur, "registry_source_batches", "confirm_total_count", "INT UNSIGNED NOT NULL DEFAULT 0")
    await _ensure_column(cur, "registry_source_batches", "confirm_error_code", "VARCHAR(60) NOT NULL DEFAULT ''")
    await _ensure_column(cur, "registry_source_batches", "confirm_error_message", "VARCHAR(255) NOT NULL DEFAULT ''")
    await _ensure_column(cur, "registry_source_batches", "confirm_result_json", "JSON DEFAULT NULL")
    await _ensure_column(cur, "registry_source_batches", "confirm_started_at", "DATETIME DEFAULT NULL")
    await _ensure_column(cur, "registry_source_batches", "confirm_finished_at", "DATETIME DEFAULT NULL")
    await _ensure_column(cur, "registry_source_batches", "confirm_updated_at", "DATETIME DEFAULT NULL")
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_source_records (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            batch_id BIGINT NOT NULL,
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            entity_type VARCHAR(30) NOT NULL,
            entity_id BIGINT DEFAULT NULL,
            payload_json JSON NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_registry_source_record_batch (batch_id, id),
            INDEX idx_registry_source_record_entity (entity_type, entity_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_index(cur, "registry_source_records", "idx_registry_source_record_snapshot",
                        "INDEX idx_registry_source_record_snapshot (batch_id, entity_type, entity_id)")
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_certificate_source_runs (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            phase VARCHAR(30) NOT NULL DEFAULT 'queued',
            requested_by BIGINT DEFAULT NULL,
            current_page INT UNSIGNED NOT NULL DEFAULT 0,
            total_pages INT UNSIGNED DEFAULT NULL,
            fetched_count INT UNSIGNED NOT NULL DEFAULT 0,
            accepted_count INT UNSIGNED NOT NULL DEFAULT 0,
            rejected_count INT UNSIGNED NOT NULL DEFAULT 0,
            batch_id BIGINT DEFAULT NULL,
            summary_json JSON DEFAULT NULL,
            error_code VARCHAR(60) DEFAULT NULL,
            error_message VARCHAR(500) DEFAULT NULL,
            started_at DATETIME DEFAULT NULL,
            finished_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_registry_certificate_run_status (status, created_at),
            INDEX idx_registry_certificate_run_requester (requested_by, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_column(
        cur,
        "registry_certificate_source_runs",
        "total_pages",
        "INT UNSIGNED DEFAULT NULL AFTER current_page",
    )
    await _ensure_column(
        cur,
        "registry_certificate_source_runs",
        "trigger_source",
        "VARCHAR(20) NOT NULL DEFAULT 'manual' AFTER requested_by",
    )
    await _ensure_column(
        cur,
        "registry_certificate_source_runs",
        "business_date",
        "DATE DEFAULT NULL AFTER trigger_source",
    )
    await _ensure_index(
        cur,
        "registry_certificate_source_runs",
        "idx_registry_certificate_run_schedule",
        "INDEX idx_registry_certificate_run_schedule (trigger_source, business_date, status)",
    )
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_certificate_source_pages (
            run_id BIGINT NOT NULL,
            page_no INT UNSIGNED NOT NULL,
            row_count INT UNSIGNED NOT NULL DEFAULT 0,
            accepted_count INT UNSIGNED NOT NULL DEFAULT 0,
            rejected_count INT UNSIGNED NOT NULL DEFAULT 0,
            fingerprint CHAR(64) NOT NULL,
            payload_json JSON NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (run_id, page_no),
            INDEX idx_registry_certificate_page_fingerprint (run_id, fingerprint)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_change_candidates (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            batch_id BIGINT DEFAULT NULL,
            entity_type VARCHAR(30) NOT NULL,
            entity_id BIGINT DEFAULT NULL,
            change_type VARCHAR(30) NOT NULL,
            payload_json JSON NOT NULL,
            reason VARCHAR(500) NOT NULL DEFAULT '',
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            reviewed_by BIGINT DEFAULT NULL,
            reviewed_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_registry_candidate_status (status, entity_type, created_at),
            INDEX idx_registry_candidate_entity (entity_type, entity_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_conflicts (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            batch_id BIGINT DEFAULT NULL,
            entity_type VARCHAR(30) NOT NULL,
            entity_key VARCHAR(190) NOT NULL,
            conflict_type VARCHAR(50) NOT NULL,
            details_json JSON NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            resolved_by BIGINT DEFAULT NULL,
            resolved_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_registry_conflict_status (status, created_at),
            INDEX idx_registry_conflict_key (entity_type, entity_key)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_import_issues (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            batch_id BIGINT DEFAULT NULL,
            issue_type VARCHAR(60) NOT NULL,
            source_type VARCHAR(30) NOT NULL DEFAULT 'household',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            entity_key VARCHAR(500) NOT NULL DEFAULT '',
            payload_json JSON NOT NULL,
            reason VARCHAR(500) NOT NULL DEFAULT '',
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            review_note VARCHAR(500) NOT NULL DEFAULT '',
            reviewed_by BIGINT DEFAULT NULL,
            reviewed_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_registry_import_issue_status (status, issue_type, created_at),
            INDEX idx_registry_import_issue_batch (batch_id, id),
            INDEX idx_registry_import_issue_key (issue_type, entity_key(190))
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_property_certificates (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            property_id BIGINT NOT NULL,
            source_type VARCHAR(30) NOT NULL DEFAULT 'certificate',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            source_row VARCHAR(100) NOT NULL DEFAULT '',
            community_snapshot VARCHAR(200) NOT NULL DEFAULT '',
            address_snapshot VARCHAR(500) NOT NULL DEFAULT '',
            landlord_name VARCHAR(100) NOT NULL DEFAULT '',
            landlord_identity_number VARCHAR(50) NOT NULL DEFAULT '',
            actual_renter_name VARCHAR(100) NOT NULL DEFAULT '',
            actual_renter_identity_number VARCHAR(50) NOT NULL DEFAULT '',
            signed_status VARCHAR(50) NOT NULL DEFAULT '',
            sign_type VARCHAR(100) NOT NULL DEFAULT '',
            sign_time DATETIME DEFAULT NULL,
            document_ref VARCHAR(500) NOT NULL DEFAULT '',
            payload_json JSON NOT NULL,
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_registry_property_certificate_source (source_type, source_ref),
            INDEX idx_registry_property_certificate_property (property_id, created_at),
            INDEX idx_registry_property_certificate_address (address_snapshot(190))
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_column(
        cur,
        "registry_property_certificates",
        "source_content_hash",
        "CHAR(64) NOT NULL DEFAULT '' AFTER source_ref",
    )
    await _ensure_column(
        cur,
        "registry_property_certificates",
        "source_first_seen_at",
        "DATETIME DEFAULT NULL AFTER payload_json",
    )
    await _ensure_column(
        cur,
        "registry_property_certificates",
        "source_last_seen_at",
        "DATETIME DEFAULT NULL AFTER source_first_seen_at",
    )
    await _ensure_column(
        cur,
        "registry_property_certificates",
        "source_missing_since",
        "DATETIME DEFAULT NULL AFTER source_last_seen_at",
    )
    await _ensure_index(
        cur,
        "registry_property_certificates",
        "idx_registry_property_certificate_seen",
        "INDEX idx_registry_property_certificate_seen (source_last_seen_at, source_missing_since)",
    )
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS registry_merge_history (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            source_person_id BIGINT NOT NULL,
            target_person_id BIGINT NOT NULL,
            action VARCHAR(20) NOT NULL,
            relation_snapshot JSON NOT NULL,
            reason VARCHAR(500) NOT NULL DEFAULT '',
            changed_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_registry_merge_source (source_person_id, created_at),
            INDEX idx_registry_merge_target (target_person_id, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS watch_people (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(100) NOT NULL,
            identity_number VARCHAR(50) DEFAULT NULL,
            identity_hmac CHAR(64) DEFAULT NULL,
            identity_hmac_version SMALLINT UNSIGNED DEFAULT NULL,
            registry_person_id BIGINT DEFAULT NULL,
            is_temporary TINYINT(1) NOT NULL DEFAULT 0,
            verification_status VARCHAR(20) NOT NULL DEFAULT 'unverified',
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_watch_identity (identity_hmac),
            INDEX idx_watch_name (name),
            INDEX idx_watch_status (status, is_temporary),
            INDEX idx_watch_registry_person (registry_person_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_column(cur, "watch_people", "registry_person_id", "BIGINT DEFAULT NULL AFTER identity_hmac_version")
    await _ensure_index(cur, "watch_people", "idx_watch_registry_person", "INDEX idx_watch_registry_person (registry_person_id)")
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS watch_person_phones (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            person_id BIGINT NOT NULL,
            phone VARCHAR(200) NOT NULL,
            phone_hmac CHAR(64) NOT NULL,
            hmac_version SMALLINT UNSIGNED NOT NULL DEFAULT 1,
            is_primary TINYINT(1) NOT NULL DEFAULT 0,
            valid_from DATETIME DEFAULT NULL,
            valid_to DATETIME DEFAULT NULL,
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_watch_phone_hmac (phone_hmac),
            INDEX idx_watch_person_phone (person_id, valid_to, is_primary)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS watch_categories (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            code VARCHAR(60) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL,
            parent_id BIGINT DEFAULT NULL,
            color VARCHAR(20) NOT NULL DEFAULT '#1677ff',
            alert_level VARCHAR(20) NOT NULL DEFAULT 'normal',
            description VARCHAR(1000) NOT NULL DEFAULT '',
            is_active TINYINT(1) NOT NULL DEFAULT 1,
            sort_order INT NOT NULL DEFAULT 100,
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_watch_category_parent (parent_id, is_active)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    for code, name, color, alert_level, sort_order in CORE_WATCH_CATEGORIES:
        await cur.execute(
            "INSERT IGNORE INTO watch_categories "
            "(code, name, color, alert_level, sort_order) VALUES (%s, %s, %s, %s, %s)",
            (code, name, color, alert_level, sort_order),
        )
        await cur.execute(
            "UPDATE watch_categories SET name=%s, sort_order=%s WHERE code=%s",
            (name, sort_order, code),
        )
    await _ensure_column(
        cur,
        "watch_categories",
        "description",
        "VARCHAR(1000) NOT NULL DEFAULT '' AFTER alert_level",
    )
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS watch_assignments (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            person_id BIGINT NOT NULL,
            category_id BIGINT NOT NULL,
            valid_from DATETIME NOT NULL,
            valid_to DATETIME DEFAULT NULL,
            released_at DATETIME DEFAULT NULL,
            source_type VARCHAR(30) NOT NULL DEFAULT 'manual',
            source_ref VARCHAR(190) NOT NULL DEFAULT '',
            basis VARCHAR(1000) NOT NULL DEFAULT '',
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_watch_assignment_person (person_id, status, valid_from, valid_to),
            INDEX idx_watch_assignment_category (category_id, status, valid_from, valid_to)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS watch_assignment_versions (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            assignment_id BIGINT NOT NULL,
            version_no INT UNSIGNED NOT NULL,
            snapshot_json JSON NOT NULL,
            changed_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_watch_assignment_version (assignment_id, version_no),
            INDEX idx_watch_assignment_version_time (assignment_id, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS online_task_watch_snapshots (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            parser_type VARCHAR(50) NOT NULL,
            row_key VARCHAR(200) NOT NULL,
            identity_hmac CHAR(64) NOT NULL,
            first_dispatch_at DATETIME NOT NULL,
            assignment_id BIGINT NOT NULL,
            assignment_version INT UNSIGNED NOT NULL,
            snapshot_status VARCHAR(20) NOT NULL DEFAULT 'active',
            snapshot_reason VARCHAR(30) NOT NULL DEFAULT 'initial_match',
            captured_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_watch_task_assignment (parser_type, row_key, assignment_id),
            INDEX idx_watch_task (parser_type, row_key),
            INDEX idx_watch_task_identity_date (identity_hmac, first_dispatch_at),
            INDEX idx_watch_task_date (first_dispatch_at, snapshot_status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _custom_qr_forms (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            title VARCHAR(100) NOT NULL,
            draft_json JSON NOT NULL,
            revision INT UNSIGNED NOT NULL DEFAULT 1,
            published_version INT UNSIGNED DEFAULT NULL,
            enabled BOOLEAN NOT NULL DEFAULT FALSE,
            token_hmac CHAR(64) NOT NULL,
            encrypted_token TEXT NOT NULL,
            created_by BIGINT NOT NULL,
            UNIQUE KEY uk_custom_qr_token (token_hmac)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _custom_qr_form_versions (
            form_id BIGINT NOT NULL,
            version INT UNSIGNED NOT NULL,
            schema_json JSON NOT NULL,
            published_by BIGINT NOT NULL,
            published_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (form_id,version)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _custom_qr_form_submissions (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            form_id BIGINT NOT NULL,
            version INT UNSIGNED NOT NULL,
            submission_key CHAR(32) NOT NULL,
            encrypted_answers MEDIUMTEXT NOT NULL,
            submitted_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_custom_qr_submission (form_id,submission_key),
            INDEX idx_custom_qr_submission_page (form_id,id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _workflow_qr_codes (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            title VARCHAR(100) NOT NULL,
            process_definition_id BIGINT NOT NULL,
            token CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL UNIQUE,
            enabled BOOLEAN NOT NULL DEFAULT TRUE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _custom_qr_submission_photos (
            submission_id BIGINT NOT NULL,
            field_id VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
            photo_type VARCHAR(8) NOT NULL,
            encrypted_content LONGTEXT NOT NULL,
            PRIMARY KEY (submission_id,field_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _venue_codes (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(200) NOT NULL,
            venue_type VARCHAR(80) NOT NULL DEFAULT '',
            address VARCHAR(500) NOT NULL DEFAULT '',
            community_id BIGINT DEFAULT NULL,
            community_name_snapshot VARCHAR(200) NOT NULL DEFAULT '',
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            token_hmac CHAR(64) NOT NULL,
            encrypted_token TEXT NOT NULL,
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_venue_token_hmac (token_hmac),
            INDEX idx_venue_status (status),
            INDEX idx_venue_community (community_id, status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    for column, definition in [
        ("config_revision", "BIGINT UNSIGNED NOT NULL DEFAULT 1 AFTER encrypted_token"),
        ("token_version", "BIGINT UNSIGNED NOT NULL DEFAULT 1 AFTER config_revision"),
        ("cloud_sync_status", "VARCHAR(20) NOT NULL DEFAULT 'local_only' AFTER token_version"),
        ("cloud_synced_revision", "BIGINT UNSIGNED DEFAULT NULL AFTER cloud_sync_status"),
        ("cloud_synced_at", "DATETIME DEFAULT NULL AFTER cloud_synced_revision"),
        ("cloud_sync_error_code", "VARCHAR(100) DEFAULT NULL AFTER cloud_synced_at"),
        ("pending_token_hmac", "CHAR(64) DEFAULT NULL AFTER cloud_sync_error_code"),
        ("pending_encrypted_token", "TEXT DEFAULT NULL AFTER pending_token_hmac"),
        ("pending_token_version", "BIGINT UNSIGNED DEFAULT NULL AFTER pending_encrypted_token"),
    ]:
        await _ensure_column(cur, "_venue_codes", column, definition)
    await _ensure_index(cur, "_venue_codes", "idx_venue_cloud_sync", "INDEX idx_venue_cloud_sync (cloud_sync_status,config_revision)")
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _venue_visits (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            venue_id BIGINT NOT NULL,
            encrypted_name TEXT NOT NULL,
            encrypted_identity TEXT NOT NULL,
            identity_hmac CHAR(64) NOT NULL,
            encrypted_phone TEXT NOT NULL,
            phone_hmac CHAR(64) NOT NULL,
            encrypted_address TEXT NOT NULL,
            submitted_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            source VARCHAR(30) NOT NULL DEFAULT 'public_qr',
            source_ip_hash CHAR(64) NOT NULL DEFAULT '',
            retention_until DATETIME NOT NULL,
            deleted_at DATETIME DEFAULT NULL,
            INDEX idx_venue_visit_venue_time (venue_id, submitted_at),
            INDEX idx_venue_visit_identity (identity_hmac),
            INDEX idx_venue_visit_retention (retention_until, deleted_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_column(cur, "_venue_visits", "cloud_submission_id", "CHAR(36) DEFAULT NULL AFTER source")
    await _ensure_column(cur, "_venue_visits", "cloud_received_at", "DATETIME DEFAULT NULL AFTER cloud_submission_id")
    await _ensure_column(cur, "_venue_visits", "cloud_key_id", "VARCHAR(100) DEFAULT NULL AFTER cloud_received_at")
    await _ensure_index(cur, "_venue_visits", "uk_venue_cloud_submission", "UNIQUE KEY uk_venue_cloud_submission (cloud_submission_id)")
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _venue_visit_photos (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            visit_id BIGINT NOT NULL,
            storage_key VARCHAR(500) NOT NULL,
            mime_type VARCHAR(100) NOT NULL,
            size_bytes BIGINT UNSIGNED NOT NULL DEFAULT 0,
            sha256 CHAR(64) NOT NULL,
            retention_until DATETIME NOT NULL,
            deleted_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_venue_visit_photo (visit_id),
            INDEX idx_venue_photo_retention (retention_until, deleted_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _venue_form_tokens (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            venue_id BIGINT NOT NULL,
            token_hmac CHAR(64) NOT NULL,
            issued_at DATETIME NOT NULL,
            consumed_at DATETIME DEFAULT NULL,
            UNIQUE KEY uk_venue_form_token (token_hmac),
            INDEX idx_venue_form_token_expiry (issued_at, consumed_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _venue_cloud_outbox (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            venue_id BIGINT NOT NULL,
            config_revision BIGINT UNSIGNED NOT NULL,
            action VARCHAR(20) NOT NULL,
            request_id CHAR(36) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            attempt_count INT UNSIGNED NOT NULL DEFAULT 0,
            next_attempt_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_error_code VARCHAR(100) DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_venue_cloud_outbox_request (request_id),
            UNIQUE KEY uk_venue_cloud_outbox_revision (venue_id,config_revision),
            INDEX idx_venue_cloud_outbox_pending (status,next_attempt_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _venue_cloud_ingest_events (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            cloud_submission_id CHAR(36) NOT NULL,
            venue_id BIGINT DEFAULT NULL,
            result_status VARCHAR(20) NOT NULL,
            safe_reason_code VARCHAR(100) DEFAULT NULL,
            key_id VARCHAR(100) DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_venue_cloud_ingest_result (cloud_submission_id,result_status),
            INDEX idx_venue_cloud_ingest_created (created_at),
            INDEX idx_venue_cloud_ingest_result_status (result_status,created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _public_form_codes (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            form_key VARCHAR(80) NOT NULL,
            display_name VARCHAR(200) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'inactive',
            token_hmac CHAR(64) NOT NULL,
            encrypted_token TEXT NOT NULL,
            config_revision BIGINT UNSIGNED NOT NULL DEFAULT 1,
            token_version BIGINT UNSIGNED NOT NULL DEFAULT 1,
            cloud_sync_status VARCHAR(20) NOT NULL DEFAULT 'pending',
            cloud_synced_revision BIGINT UNSIGNED DEFAULT NULL,
            cloud_synced_at DATETIME DEFAULT NULL,
            cloud_sync_error_code VARCHAR(100) DEFAULT NULL,
            pending_token_hmac CHAR(64) DEFAULT NULL,
            pending_encrypted_token TEXT DEFAULT NULL,
            pending_token_version BIGINT UNSIGNED DEFAULT NULL,
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_public_form_key (form_key),
            UNIQUE KEY uk_public_form_token (token_hmac),
            INDEX idx_public_form_status (status, cloud_sync_status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _public_form_cloud_outbox (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            form_key VARCHAR(80) NOT NULL,
            config_revision BIGINT UNSIGNED NOT NULL,
            action VARCHAR(20) NOT NULL,
            request_id CHAR(36) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            attempt_count INT UNSIGNED NOT NULL DEFAULT 0,
            next_attempt_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_error_code VARCHAR(100) DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_public_form_outbox_request (request_id),
            UNIQUE KEY uk_public_form_outbox_revision (form_key, config_revision),
            INDEX idx_public_form_outbox_pending (status, next_attempt_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS _drinking_reports (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            cloud_submission_id CHAR(36) NOT NULL,
            form_key VARCHAR(80) NOT NULL,
            encrypted_name TEXT NOT NULL,
            name_hmac CHAR(64) NOT NULL,
            encrypted_unit_position TEXT NOT NULL,
            encrypted_drinking_at TEXT NOT NULL,
            drinking_at DATETIME NOT NULL,
            encrypted_drinking_place TEXT NOT NULL,
            encrypted_reason TEXT NOT NULL,
            encrypted_inviter TEXT NOT NULL,
            encrypted_travel_method TEXT NOT NULL,
            encrypted_notes TEXT NOT NULL,
            encrypted_responsible_leader_name TEXT NOT NULL,
            responsible_leader_hmac CHAR(64) NOT NULL,
            encrypted_reporter_signature TEXT NOT NULL,
            encrypted_leader_signature TEXT NOT NULL,
            rules_version VARCHAR(40) NOT NULL,
            rules_acknowledged_at DATETIME NOT NULL,
            submitted_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            cloud_received_at DATETIME DEFAULT NULL,
            cloud_key_id VARCHAR(100) DEFAULT NULL,
            INDEX idx_drinking_report_time (drinking_at, id),
            INDEX idx_drinking_report_name (name_hmac),
            INDEX idx_drinking_report_leader (responsible_leader_hmac),
            UNIQUE KEY uk_drinking_report_submission (cloud_submission_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)


async def ensure_workflow_schema(cur) -> None:
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS task_graph_nodes (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            node_key VARCHAR(100) NOT NULL UNIQUE,
            task_type VARCHAR(40) NOT NULL,
            provider VARCHAR(40) NOT NULL,
            parser_type VARCHAR(80) NOT NULL DEFAULT '',
            source_ref VARCHAR(190) NOT NULL,
            owner_type VARCHAR(20) NOT NULL DEFAULT 'queue',
            owner_ref VARCHAR(190) NOT NULL DEFAULT '',
            status VARCHAR(30) NOT NULL DEFAULT 'ready',
            reason_code VARCHAR(60) NOT NULL DEFAULT '',
            completed_at DATETIME DEFAULT NULL,
            archived_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_task_graph_source (
                task_type, provider, parser_type, source_ref
            ),
            INDEX idx_task_graph_owner (owner_type, owner_ref, status),
            INDEX idx_task_graph_archive (archived_at, updated_at),
            INDEX idx_task_graph_source_ref (provider, parser_type, source_ref)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS task_graph_dependencies (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            predecessor_node_id BIGINT NOT NULL,
            successor_node_id BIGINT NOT NULL,
            state VARCHAR(20) NOT NULL DEFAULT 'active',
            reason_code VARCHAR(60) NOT NULL,
            created_by_event VARCHAR(60) NOT NULL DEFAULT '',
            satisfied_at DATETIME DEFAULT NULL,
            cancelled_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_task_graph_dependency (
                predecessor_node_id, successor_node_id, reason_code
            ),
            INDEX idx_task_graph_predecessor (predecessor_node_id, state),
            INDEX idx_task_graph_successor (successor_node_id, state)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS task_graph_events (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            node_id BIGINT DEFAULT NULL,
            dependency_id BIGINT DEFAULT NULL,
            event_type VARCHAR(60) NOT NULL,
            actor_user_id BIGINT DEFAULT NULL,
            detail_json JSON NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_task_graph_event_node (node_id, created_at),
            INDEX idx_task_graph_event_dependency (dependency_id, created_at),
            INDEX idx_task_graph_event_type (event_type, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS workflow_types (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            code VARCHAR(60) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL,
            description VARCHAR(1000) NOT NULL DEFAULT '',
            form_schema JSON NOT NULL,
            default_due_hours INT UNSIGNED DEFAULT NULL,
            enabled TINYINT(1) NOT NULL DEFAULT 0,
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_workflow_type_enabled (enabled, code)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS workflow_type_versions (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            workflow_type_id BIGINT NOT NULL,
            version_no INT UNSIGNED NOT NULL,
            form_schema JSON NOT NULL,
            approval_mode VARCHAR(20) NOT NULL DEFAULT 'sequential',
            status VARCHAR(20) NOT NULL DEFAULT 'draft',
            published_by BIGINT DEFAULT NULL,
            published_at DATETIME DEFAULT NULL,
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_workflow_type_version (workflow_type_id, version_no),
            INDEX idx_workflow_version_status (workflow_type_id, status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS workflow_steps (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            workflow_version_id BIGINT NOT NULL,
            step_order INT UNSIGNED NOT NULL,
            step_group INT UNSIGNED NOT NULL DEFAULT 1,
            name VARCHAR(100) NOT NULL,
            step_type VARCHAR(30) NOT NULL DEFAULT 'approval',
            approval_mode VARCHAR(20) NOT NULL DEFAULT 'sequential',
            default_due_hours INT UNSIGNED DEFAULT NULL,
            config_json JSON NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_workflow_step_order (workflow_version_id, step_order),
            INDEX idx_workflow_step_group (workflow_version_id, step_group)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS workflow_step_assignee_rules (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            step_id BIGINT NOT NULL,
            assignee_type VARCHAR(30) NOT NULL,
            assignee_value VARCHAR(190) NOT NULL,
            priority INT NOT NULL DEFAULT 100,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_workflow_assignee_rule (step_id, assignee_type, priority)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS work_orders (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            ticket_no VARCHAR(40) NOT NULL UNIQUE,
            type_code VARCHAR(60) NOT NULL,
            workflow_version_id BIGINT NOT NULL,
            title VARCHAR(200) NOT NULL,
            description TEXT NOT NULL,
            requester_user_id BIGINT DEFAULT NULL,
            current_assignee_user_id BIGINT DEFAULT NULL,
            current_queue VARCHAR(100) NOT NULL DEFAULT '',
            status VARCHAR(30) NOT NULL DEFAULT 'draft',
            priority VARCHAR(20) NOT NULL DEFAULT 'normal',
            due_at DATETIME DEFAULT NULL,
            version_no INT UNSIGNED NOT NULL DEFAULT 1,
            submitted_at DATETIME DEFAULT NULL,
            completed_at DATETIME DEFAULT NULL,
            cancelled_at DATETIME DEFAULT NULL,
            cancel_reason VARCHAR(500) NOT NULL DEFAULT '',
            form_data JSON NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_work_order_queue (current_queue, status, due_at),
            INDEX idx_work_order_requester (requester_user_id, created_at),
            INDEX idx_work_order_assignee (current_assignee_user_id, status, updated_at),
            INDEX idx_work_order_type_status (type_code, status, updated_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_nullable_column(cur, "work_orders", "requester_user_id", "BIGINT DEFAULT NULL")
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS work_order_links (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            work_order_id BIGINT NOT NULL,
            object_type VARCHAR(40) NOT NULL,
            object_id VARCHAR(190) NOT NULL,
            object_ref VARCHAR(190) NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_work_order_link (work_order_id, object_type, object_id),
            INDEX idx_work_order_object (object_type, object_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS work_order_steps (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            work_order_id BIGINT NOT NULL,
            workflow_step_id BIGINT NOT NULL,
            step_order INT UNSIGNED NOT NULL,
            status VARCHAR(30) NOT NULL DEFAULT 'pending',
            assignee_user_id BIGINT DEFAULT NULL,
            queue VARCHAR(100) NOT NULL DEFAULT '',
            due_at DATETIME DEFAULT NULL,
            decision VARCHAR(30) NOT NULL DEFAULT '',
            decision_note VARCHAR(2000) NOT NULL DEFAULT '',
            decided_by BIGINT DEFAULT NULL,
            decided_at DATETIME DEFAULT NULL,
            version_no INT UNSIGNED NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_work_order_step (work_order_id, workflow_step_id),
            INDEX idx_work_order_step_queue (queue, status, due_at),
            INDEX idx_work_order_step_assignee (assignee_user_id, status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS work_order_claims (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            work_order_id BIGINT NOT NULL,
            step_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            claimed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            released_at DATETIME DEFAULT NULL,
            release_reason VARCHAR(500) NOT NULL DEFAULT '',
            INDEX idx_work_order_claim_active (step_id, released_at),
            INDEX idx_work_order_claim_user (user_id, claimed_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS work_order_events (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            work_order_id BIGINT NOT NULL,
            step_id BIGINT DEFAULT NULL,
            event_type VARCHAR(40) NOT NULL,
            actor_user_id BIGINT DEFAULT NULL,
            from_status VARCHAR(30) NOT NULL DEFAULT '',
            to_status VARCHAR(30) NOT NULL DEFAULT '',
            detail_json JSON NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_work_order_event (work_order_id, created_at),
            INDEX idx_work_order_event_actor (actor_user_id, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS work_order_comments (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            work_order_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            content TEXT NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_work_order_comment (work_order_id, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS work_order_attachments (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            work_order_id BIGINT NOT NULL,
            file_id CHAR(36) NOT NULL UNIQUE,
            original_name VARCHAR(255) NOT NULL DEFAULT '',
            mime_type VARCHAR(100) NOT NULL DEFAULT 'application/octet-stream',
            storage_key VARCHAR(500) NOT NULL,
            sha256 CHAR(64) NOT NULL,
            size_bytes BIGINT UNSIGNED NOT NULL DEFAULT 0,
            classification VARCHAR(20) NOT NULL DEFAULT 'sensitive',
            uploaded_by BIGINT NOT NULL,
            retention_until DATETIME DEFAULT NULL,
            deleted_at DATETIME DEFAULT NULL,
            deleted_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_work_order_attachment (work_order_id, deleted_at),
            INDEX idx_work_order_attachment_retention (retention_until, deleted_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS work_order_reminders (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            work_order_id BIGINT NOT NULL,
            reminder_type VARCHAR(30) NOT NULL,
            reminder_date DATE DEFAULT NULL,
            recipient_user_id BIGINT NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_work_order_reminder (
                work_order_id, reminder_type, reminder_date, recipient_user_id
            ),
            INDEX idx_work_order_reminder_time (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_column(
        cur,
        "work_order_attachments",
        "mime_type",
        "VARCHAR(100) NOT NULL DEFAULT 'application/octet-stream' AFTER original_name",
    )
    await _ensure_column(
        cur,
        "work_order_attachments",
        "deleted_by",
        "BIGINT DEFAULT NULL AFTER deleted_at",
    )
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS leave_request_details (
            work_order_id BIGINT PRIMARY KEY,
            member_id BIGINT NOT NULL,
            leave_type VARCHAR(50) NOT NULL,
            start_date DATE NOT NULL,
            end_date DATE NOT NULL,
            reason VARCHAR(1000) NOT NULL DEFAULT '',
            affects_weekend_duty TINYINT(1) NOT NULL DEFAULT 0,
            attendance_record_id BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_leave_member_dates (member_id, start_date, end_date)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS photo_request_details (
            work_order_id BIGINT PRIMARY KEY,
            subject_type VARCHAR(40) NOT NULL,
            subject_id VARCHAR(190) NOT NULL,
            subject_name VARCHAR(100) NOT NULL DEFAULT '',
            identity_number VARCHAR(50) DEFAULT NULL,
            identity_hmac CHAR(64) DEFAULT NULL,
            identity_hmac_version SMALLINT UNSIGNED DEFAULT NULL,
            source_parser_type VARCHAR(100) NOT NULL DEFAULT '',
            source_row_key VARCHAR(190) NOT NULL DEFAULT '',
            requested_from DATETIME DEFAULT NULL,
            requested_to DATETIME DEFAULT NULL,
            request_reason VARCHAR(1000) NOT NULL DEFAULT '',
            result_status VARCHAR(30) NOT NULL DEFAULT 'pending',
            result_note VARCHAR(2000) NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_photo_subject (subject_type, subject_id),
            INDEX idx_photo_identity (identity_hmac, result_status),
            INDEX idx_photo_result (result_status, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_column(cur, "photo_request_details", "subject_name", "VARCHAR(100) NOT NULL DEFAULT '' AFTER subject_id")
    await _ensure_column(cur, "photo_request_details", "identity_number", "VARCHAR(50) DEFAULT NULL AFTER subject_name")
    await _ensure_column(cur, "photo_request_details", "identity_hmac", "CHAR(64) DEFAULT NULL AFTER identity_number")
    await _ensure_column(cur, "photo_request_details", "identity_hmac_version", "SMALLINT UNSIGNED DEFAULT NULL AFTER identity_hmac")
    await _ensure_column(cur, "photo_request_details", "source_parser_type", "VARCHAR(100) NOT NULL DEFAULT '' AFTER identity_hmac_version")
    await _ensure_column(cur, "photo_request_details", "source_row_key", "VARCHAR(190) NOT NULL DEFAULT '' AFTER source_parser_type")
    await _ensure_column(cur, "photo_request_details", "community_name", "VARCHAR(200) NOT NULL DEFAULT '' AFTER source_row_key")
    await _ensure_column(cur, "photo_request_details", "source_label", "VARCHAR(200) NOT NULL DEFAULT '' AFTER community_name")
    await _ensure_column(cur, "photo_request_details", "requester_name_snapshot", "VARCHAR(100) NOT NULL DEFAULT '' AFTER source_label")
    await _ensure_column(cur, "photo_request_details", "requested_at", "DATETIME DEFAULT NULL AFTER requester_name_snapshot")
    await _ensure_column(cur, "photo_request_details", "external_origin", "VARCHAR(30) NOT NULL DEFAULT 'platform' AFTER requested_at")
    await _ensure_column(cur, "photo_request_details", "external_sync_status", "VARCHAR(30) NOT NULL DEFAULT 'not_linked' AFTER external_origin")
    await _ensure_column(cur, "photo_request_details", "legacy_result_note", "VARCHAR(2000) NOT NULL DEFAULT '' AFTER external_sync_status")
    await _ensure_column(cur, "photo_request_details", "data_issue", "VARCHAR(500) NOT NULL DEFAULT '' AFTER legacy_result_note")
    await _ensure_index(cur, "photo_request_details", "idx_photo_identity", "INDEX idx_photo_identity (identity_hmac, result_status)")
    await _ensure_index(cur, "photo_request_details", "idx_photo_external_status", "INDEX idx_photo_external_status (external_sync_status, created_at)")
    await _ensure_index(cur, "photo_request_details", "idx_photo_source_label", "INDEX idx_photo_source_label (source_label, external_sync_status, created_at)")

    await cur.execute("""
        CREATE TABLE IF NOT EXISTS photo_sheet_sources (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            source_code VARCHAR(60) NOT NULL UNIQUE,
            file_url VARCHAR(1000) NOT NULL DEFAULT '',
            file_id VARCHAR(100) NOT NULL DEFAULT '',
            sheet_id VARCHAR(100) NOT NULL DEFAULT '',
            header_row INT UNSIGNED NOT NULL DEFAULT 1,
            read_enabled TINYINT(1) NOT NULL DEFAULT 0,
            write_enabled TINYINT(1) NOT NULL DEFAULT 0,
            import_applied_at DATETIME DEFAULT NULL,
            legacy_cutoff_row INT UNSIGNED DEFAULT NULL,
            last_cursor_row INT UNSIGNED NOT NULL DEFAULT 1,
            last_full_sync_date DATE DEFAULT NULL,
            last_sync_at DATETIME DEFAULT NULL,
            last_sync_status VARCHAR(30) NOT NULL DEFAULT 'disabled',
            last_error VARCHAR(500) NOT NULL DEFAULT '',
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_photo_sheet_enabled (read_enabled, write_enabled),
            INDEX idx_photo_sheet_sync (last_sync_status, last_sync_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS photo_sheet_batches (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            source_id BIGINT NOT NULL,
            physical_row INT UNSIGNED DEFAULT NULL,
            marker_text VARCHAR(100) NOT NULL,
            marker_hash CHAR(64) NOT NULL,
            completed_at DATETIME DEFAULT NULL,
            time_inferred TINYINT(1) NOT NULL DEFAULT 0,
            is_legacy TINYINT(1) NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_photo_sheet_batch_row (source_id, physical_row),
            INDEX idx_photo_sheet_batch_hash (source_id, marker_hash),
            INDEX idx_photo_sheet_batch_time (source_id, completed_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await _ensure_nullable_column(cur, "photo_sheet_batches", "physical_row", "INT UNSIGNED DEFAULT NULL")
    await _ensure_index(cur, "photo_sheet_batches", "idx_photo_sheet_batch_hash", "INDEX idx_photo_sheet_batch_hash (source_id, marker_hash)")
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS photo_sheet_rows (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            source_id BIGINT NOT NULL,
            work_order_id BIGINT NOT NULL UNIQUE,
            physical_row INT UNSIGNED DEFAULT NULL,
            row_hash CHAR(64) NOT NULL DEFAULT '',
            row_fingerprint CHAR(64) NOT NULL DEFAULT '',
            origin VARCHAR(30) NOT NULL DEFAULT 'tencent',
            is_legacy TINYINT(1) NOT NULL DEFAULT 0,
            batch_id BIGINT DEFAULT NULL,
            sync_status VARCHAR(30) NOT NULL DEFAULT 'linked',
            g_value VARCHAR(2000) NOT NULL DEFAULT '',
            last_error VARCHAR(500) NOT NULL DEFAULT '',
            last_seen_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_photo_sheet_physical_row (source_id, physical_row),
            INDEX idx_photo_sheet_fingerprint (source_id, row_fingerprint),
            INDEX idx_photo_sheet_row_status (source_id, sync_status, updated_at),
            INDEX idx_photo_sheet_row_batch (batch_id, physical_row)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS photo_sheet_outbox (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            source_id BIGINT NOT NULL,
            work_order_id BIGINT NOT NULL,
            action VARCHAR(30) NOT NULL,
            status VARCHAR(30) NOT NULL DEFAULT 'pending',
            attempt_count INT UNSIGNED NOT NULL DEFAULT 0,
            next_attempt_at DATETIME DEFAULT NULL,
            error_code VARCHAR(100) NOT NULL DEFAULT '',
            last_error VARCHAR(500) NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_photo_sheet_outbox_action (work_order_id, action),
            INDEX idx_photo_sheet_outbox_due (status, next_attempt_at, updated_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS photo_sheet_sync_runs (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            source_id BIGINT NOT NULL,
            run_type VARCHAR(30) NOT NULL,
            status VARCHAR(30) NOT NULL DEFAULT 'running',
            rows_read INT UNSIGNED NOT NULL DEFAULT 0,
            requests_found INT UNSIGNED NOT NULL DEFAULT 0,
            markers_found INT UNSIGNED NOT NULL DEFAULT 0,
            created_tickets INT UNSIGNED NOT NULL DEFAULT 0,
            completed_tickets INT UNSIGNED NOT NULL DEFAULT 0,
            issue_count INT UNSIGNED NOT NULL DEFAULT 0,
            summary_json JSON NOT NULL,
            error_message VARCHAR(500) NOT NULL DEFAULT '',
            started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished_at DATETIME DEFAULT NULL,
            INDEX idx_photo_sheet_run_source (source_id, started_at),
            INDEX idx_photo_sheet_run_status (status, started_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS photo_sheet_conflicts (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            source_id BIGINT NOT NULL,
            work_order_id BIGINT DEFAULT NULL,
            physical_row INT UNSIGNED DEFAULT NULL,
            conflict_type VARCHAR(50) NOT NULL,
            safe_detail VARCHAR(500) NOT NULL DEFAULT '',
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            resolved_by BIGINT DEFAULT NULL,
            resolved_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_photo_sheet_conflict_status (status, created_at),
            INDEX idx_photo_sheet_conflict_ticket (work_order_id, status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS photo_request_import_batches (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            batch_no VARCHAR(50) NOT NULL UNIQUE,
            storage_key VARCHAR(500) NOT NULL,
            zip_sha256 CHAR(64) NOT NULL UNIQUE,
            uploaded_by BIGINT NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'preview',
            total_files INT UNSIGNED NOT NULL DEFAULT 0,
            matched_files INT UNSIGNED NOT NULL DEFAULT 0,
            unmatched_files INT UNSIGNED NOT NULL DEFAULT 0,
            conflict_files INT UNSIGNED NOT NULL DEFAULT 0,
            duplicate_files INT UNSIGNED NOT NULL DEFAULT 0,
            failed_files INT UNSIGNED NOT NULL DEFAULT 0,
            error_message VARCHAR(1000) NOT NULL DEFAULT '',
            previewed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            confirmed_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_photo_import_status (status, created_at),
            INDEX idx_photo_import_uploader (uploaded_by, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS photo_request_import_items (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            batch_id BIGINT NOT NULL,
            member_name VARCHAR(500) NOT NULL,
            safe_name VARCHAR(255) NOT NULL,
            person_name VARCHAR(100) NOT NULL DEFAULT '',
            identity_hmac CHAR(64) DEFAULT NULL,
            identity_hmac_version SMALLINT UNSIGNED DEFAULT NULL,
            file_sha256 CHAR(64) NOT NULL,
            size_bytes BIGINT UNSIGNED NOT NULL DEFAULT 0,
            match_status VARCHAR(20) NOT NULL DEFAULT 'unmatched',
            match_reason VARCHAR(500) NOT NULL DEFAULT '',
            matched_ticket_ids JSON NOT NULL,
            notification_sent TINYINT(1) NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_photo_import_item (batch_id, safe_name, file_sha256),
            INDEX idx_photo_import_item_batch (batch_id, match_status),
            INDEX idx_photo_import_item_identity (identity_hmac, match_status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    leave_form_schema = (
        '{"fields":['
        '{"name":"leave_type","label":"请假类型","type":"select","required":true,"options":["temporary_leave","sick_leave","annual_leave"]},'
        '{"name":"start_date","label":"开始日期","type":"date","required":true},'
        '{"name":"end_date","label":"结束日期","type":"date","required":true},'
        '{"name":"reason","label":"原因","type":"textarea","required":false},'
        '{"name":"affects_weekend_duty","label":"影响双休日备勤","type":"boolean","required":false}'
        ']}'
    )
    await cur.execute(
        "INSERT IGNORE INTO workflow_types "
        "(code, name, description, form_schema, default_due_hours, enabled) "
        "VALUES (%s,%s,%s,%s,%s,0)",
        (
            "leave_request",
            "请假申请",
            "网格员提交请假并按配置流程审批",
            leave_form_schema,
            24,
        ),
    )

    # PR-B1 通用流程内核。流程版本和运行时完全独立于旧 work_order_* 表；
    # nodes_json 是有序数组，执行器按数组顺序推进，不解析 edges。
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS form_definitions (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            code VARCHAR(80) NOT NULL UNIQUE,
            name VARCHAR(200) NOT NULL,
            description VARCHAR(1000) NOT NULL DEFAULT '',
            current_version_id BIGINT DEFAULT NULL,
            enabled TINYINT(1) NOT NULL DEFAULT 0,
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_form_definition_enabled (enabled, code)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS form_versions (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            form_definition_id BIGINT NOT NULL,
            version_no INT UNSIGNED NOT NULL,
            schema_json JSON NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'draft',
            published_by BIGINT DEFAULT NULL,
            published_at DATETIME DEFAULT NULL,
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_form_version (form_definition_id, version_no),
            INDEX idx_form_version_status (form_definition_id, status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS process_definitions (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            code VARCHAR(80) NOT NULL UNIQUE,
            name VARCHAR(200) NOT NULL,
            description VARCHAR(1000) NOT NULL DEFAULT '',
            form_definition_id BIGINT DEFAULT NULL,
            module_id VARCHAR(80) NOT NULL DEFAULT '',
            default_due_hours INT UNSIGNED DEFAULT NULL,
            enabled TINYINT(1) NOT NULL DEFAULT 0,
            current_version_id BIGINT DEFAULT NULL,
            created_by BIGINT DEFAULT NULL,
            updated_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_process_definition_enabled (enabled, code)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS process_versions (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            process_definition_id BIGINT NOT NULL,
            version_no INT UNSIGNED NOT NULL,
            nodes_json JSON NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'draft',
            published_by BIGINT DEFAULT NULL,
            published_at DATETIME DEFAULT NULL,
            created_by BIGINT DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_process_version (process_definition_id, version_no),
            INDEX idx_process_version_status (process_definition_id, status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS process_instances (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            instance_no VARCHAR(50) NOT NULL UNIQUE,
            process_definition_id BIGINT NOT NULL,
            process_version_id BIGINT NOT NULL,
            title VARCHAR(200) NOT NULL,
            description TEXT NOT NULL,
            requester_user_id BIGINT NOT NULL,
            status VARCHAR(30) NOT NULL DEFAULT 'running',
            current_node_key VARCHAR(100) NOT NULL DEFAULT '',
            form_data JSON NOT NULL,
            revision_no INT UNSIGNED NOT NULL DEFAULT 1,
            submitted_at DATETIME DEFAULT NULL,
            completed_at DATETIME DEFAULT NULL,
            cancelled_at DATETIME DEFAULT NULL,
            cancel_reason VARCHAR(500) NOT NULL DEFAULT '',
            version_no INT UNSIGNED NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_process_instance_requester (requester_user_id, created_at),
            INDEX idx_process_instance_status (status, updated_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS process_tasks (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            instance_id BIGINT NOT NULL,
            node_key VARCHAR(100) NOT NULL,
            node_name VARCHAR(200) NOT NULL,
            task_order INT UNSIGNED NOT NULL,
            status VARCHAR(30) NOT NULL DEFAULT 'pending',
            assignees JSON NOT NULL,
            primary_assignee_user_id BIGINT DEFAULT NULL,
            escalation_stage INT UNSIGNED NOT NULL DEFAULT 0,
            due_at DATETIME DEFAULT NULL,
            decision VARCHAR(30) NOT NULL DEFAULT '',
            decision_note VARCHAR(2000) NOT NULL DEFAULT '',
            decided_by BIGINT DEFAULT NULL,
            decided_at DATETIME DEFAULT NULL,
            returned_at DATETIME DEFAULT NULL,
            revision_no INT UNSIGNED NOT NULL DEFAULT 1,
            version_no INT UNSIGNED NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_process_task_queue (status, due_at, task_order),
            INDEX idx_process_task_instance (instance_id, task_order),
            INDEX idx_process_task_assignee (primary_assignee_user_id, status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS process_events (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            instance_id BIGINT NOT NULL,
            task_id BIGINT DEFAULT NULL,
            event_type VARCHAR(60) NOT NULL,
            actor_user_id BIGINT DEFAULT NULL,
            from_status VARCHAR(30) NOT NULL DEFAULT '',
            to_status VARCHAR(30) NOT NULL DEFAULT '',
            detail_json JSON NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_process_event_instance (instance_id, created_at),
            INDEX idx_process_event_task (task_id, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
    await cur.execute("""
        CREATE TABLE IF NOT EXISTS process_attachments (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            instance_id BIGINT NOT NULL,
            task_id BIGINT DEFAULT NULL,
            file_id CHAR(36) NOT NULL UNIQUE,
            storage_key VARCHAR(500) NOT NULL,
            sha256 CHAR(64) NOT NULL,
            classification VARCHAR(50) NOT NULL DEFAULT 'ordinary',
            retention_until DATETIME DEFAULT NULL,
            deleted_at DATETIME DEFAULT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_process_attachment_instance (instance_id, deleted_at),
            INDEX idx_process_attachment_retention (retention_until, deleted_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """)
