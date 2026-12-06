-- +goose NO TRANSACTION
-- +goose Up
CREATE TABLE IF NOT EXISTS alertflow_system.services (
    service_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    service_key VARCHAR(100) NOT NULL,
    name VARCHAR(200) NOT NULL,
    description LONGTEXT,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    monitor_aggregation_mode VARCHAR(30) NOT NULL,
    authority_producer_id VARCHAR(100) NOT NULL,
    created_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    CONSTRAINT services_aggregation_chk CHECK (monitor_aggregation_mode = 'ANY_REQUIRED'),
    deleted_at DATETIME(6),
    live_key TINYINT GENERATED ALWAYS AS (IF(deleted_at IS NULL, 1, NULL)) VIRTUAL,
    UNIQUE KEY uniq_services_service_key_active (service_key, live_key)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.service_monitor_targets (
    target_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    service_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    target_key VARCHAR(100) NOT NULL,
    target_name VARCHAR(200) NOT NULL,
    target_type VARCHAR(30) NOT NULL,
    address LONGTEXT NOT NULL,
    config JSON NOT NULL DEFAULT (JSON_OBJECT()),
    interval_ms INTEGER NOT NULL,
    timeout_ms INTEGER NOT NULL,
    failure_threshold INTEGER NOT NULL,
    recovery_threshold INTEGER NOT NULL,
    is_required BOOLEAN NOT NULL DEFAULT TRUE,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    CONSTRAINT targets_type_chk CHECK (target_type IN ('HTTP', 'TCP', 'KUBERNETES')),
    CONSTRAINT targets_threshold_chk CHECK (failure_threshold > 0 AND recovery_threshold > 0),
    FOREIGN KEY (service_id) REFERENCES alertflow_system.services(service_id),
    file_managed BOOLEAN NOT NULL DEFAULT FALSE,
    deleted_at DATETIME(6),
    live_key TINYINT GENERATED ALWAYS AS (IF(deleted_at IS NULL, 1, NULL)) VIRTUAL,
    UNIQUE KEY uniq_targets_service_key_active (service_id, target_key, live_key)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.service_monitor_target_states (
    target_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    status VARCHAR(20) NOT NULL,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    consecutive_successes INTEGER NOT NULL DEFAULT 0,
    last_check_at DATETIME(6),
    last_success_at DATETIME(6),
    last_failure_at DATETIME(6),
    last_point_seq BIGINT,
    updated_at DATETIME(6) NOT NULL,
    CONSTRAINT target_status_chk CHECK (status IN ('UNKNOWN', 'NORMAL', 'ABNORMAL')),
    FOREIGN KEY (target_id) REFERENCES alertflow_system.service_monitor_targets(target_id)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.service_source_states (
    service_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    source VARCHAR(20) NOT NULL,
    status VARCHAR(20) NOT NULL,
    last_event_id VARCHAR(128),
    last_event_time DATETIME(6),
    last_received_at DATETIME(6),
    last_source_revision BIGINT,
    updated_at DATETIME(6) NOT NULL,
    PRIMARY KEY (service_id, source),
    CONSTRAINT source_kind_chk CHECK (source IN ('MONITOR', 'APP')),
    CONSTRAINT source_status_chk CHECK (status IN ('UNKNOWN', 'NORMAL', 'ABNORMAL')),
    FOREIGN KEY (service_id) REFERENCES alertflow_system.services(service_id)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.service_monitor_points (
    point_seq BIGINT AUTO_INCREMENT PRIMARY KEY,
    point_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin UNIQUE NOT NULL,
    service_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    target_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    observed_at DATETIME(6) NOT NULL,
    received_at DATETIME(6) NOT NULL,
    check_status VARCHAR(20) NOT NULL,
    raw_result JSON NOT NULL,
    diagnostic_fields JSON NOT NULL,
    FOREIGN KEY (service_id) REFERENCES alertflow_system.services(service_id),
    FOREIGN KEY (target_id) REFERENCES alertflow_system.service_monitor_targets(target_id),
    INDEX service_monitor_points_service_seq (service_id, point_seq),
    INDEX service_monitor_points_target_time (target_id, observed_at DESC),
    INDEX service_monitor_points_target_seq (target_id, point_seq DESC)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.episodes (
    episode_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    service_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    status VARCHAR(20) NOT NULL,
    resolution_pending BOOLEAN NOT NULL DEFAULT FALSE,
    started_by VARCHAR(20) NOT NULL,
    started_at DATETIME(6) NOT NULL,
    resolved_at DATETIME(6),
    archived_at DATETIME(6),
    monitor_start_point_seq BIGINT,
    monitor_point_watermark BIGINT,
    current_monitor_projection JSON NOT NULL DEFAULT (JSON_ARRAY()),
    input_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    input_version BIGINT NOT NULL DEFAULT 0,
    processed_input_version BIGINT NOT NULL DEFAULT 0,
    final_input_version BIGINT,
    resolution_pending_at DATETIME(6),
    created_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    CONSTRAINT episode_status_chk CHECK (status IN ('ACTIVE', 'RESOLVED', 'ARCHIVED')),
    CONSTRAINT episode_started_by_chk CHECK (started_by IN ('MONITOR', 'APP')),
    FOREIGN KEY (service_id) REFERENCES alertflow_system.services(service_id),
    active_key TINYINT GENERATED ALWAYS AS (IF(status = 'ACTIVE', 1, NULL)) VIRTUAL,
    UNIQUE KEY uniq_active_episode_per_service (service_id, active_key)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.application_event_receipts (
    receipt_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    service_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    producer_id VARCHAR(100) NOT NULL,
    event_id VARCHAR(128) NOT NULL,
    request_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    episode_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin,
    response_status INTEGER NOT NULL,
    response_body JSON NOT NULL,
    created_at DATETIME(6) NOT NULL,
    UNIQUE (service_id, producer_id, event_id),
    FOREIGN KEY (service_id) REFERENCES alertflow_system.services(service_id)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.episode_app_events (
    event_seq BIGINT AUTO_INCREMENT PRIMARY KEY,
    event_record_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin UNIQUE NOT NULL,
    episode_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    service_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    producer_id VARCHAR(100) NOT NULL,
    event_id VARCHAR(128) NOT NULL,
    event_kind VARCHAR(30) NOT NULL,
    health_status VARCHAR(20),
    event_time DATETIME(6) NOT NULL,
    received_at DATETIME(6) NOT NULL,
    source_revision BIGINT,
    schema_version INTEGER NOT NULL,
    payload LONGTEXT NOT NULL CHECK (JSON_VALID(payload)),
    CONSTRAINT app_event_kind_chk CHECK (event_kind IN ('HEALTH_STATUS', 'DIAGNOSTIC_INFO')),
    UNIQUE (service_id, producer_id, event_id),
    FOREIGN KEY (episode_id) REFERENCES alertflow_system.episodes(episode_id),
    FOREIGN KEY (service_id) REFERENCES alertflow_system.services(service_id),
    INDEX episode_event_seq (episode_id,event_seq)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.agent_tasks (
    task_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    episode_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    task_type VARCHAR(20) NOT NULL,
    status VARCHAR(20) NOT NULL,
    input_version_from BIGINT,
    input_version_to BIGINT,
    final_input_version BIGINT,
    execution_generation BIGINT NOT NULL DEFAULT 1,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL,
    lease_until DATETIME(6),
    next_retry_at DATETIME(6),
    started_at DATETIME(6),
    finished_at DATETIME(6),
    last_error_code VARCHAR(100),
    last_error_message LONGTEXT,
    created_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    CONSTRAINT task_type_chk CHECK (task_type IN ('DIAGNOSIS', 'ARCHIVE')),
    CONSTRAINT task_status_chk CHECK (status IN ('PENDING', 'DISPATCHED', 'RUNNING', 'RETRY_WAIT', 'SUCCEEDED', 'FAILED')),
    FOREIGN KEY (episode_id) REFERENCES alertflow_system.episodes(episode_id),
    active_key TINYINT GENERATED ALWAYS AS (IF(status IN ('PENDING','DISPATCHED','RUNNING','RETRY_WAIT'), 1, NULL)) VIRTUAL,
    UNIQUE KEY uniq_active_agent_task_per_episode (episode_id, active_key)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.episode_input_versions (
    episode_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    input_version BIGINT NOT NULL,
    input_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    monitor_projection JSON NOT NULL,
    monitor_point_watermark BIGINT,
    app_event_watermark BIGINT,
    trigger_sources JSON NOT NULL,
    changed_refs JSON NOT NULL,
    assigned_task_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin,
    queue_status VARCHAR(20) NOT NULL,
    created_at DATETIME(6) NOT NULL,
    processed_at DATETIME(6),
    PRIMARY KEY (episode_id, input_version),
    CONSTRAINT input_queue_status_chk CHECK (queue_status IN ('PENDING', 'ASSIGNED', 'PROCESSED')),
    FOREIGN KEY (episode_id) REFERENCES alertflow_system.episodes(episode_id),
    FOREIGN KEY (assigned_task_id) REFERENCES alertflow_system.agent_tasks(task_id)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.episode_artifact_refs (
    episode_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    artifact_type VARCHAR(30) NOT NULL,
    artifact_version BIGINT NOT NULL,
    storage_key VARCHAR(500) NOT NULL,
    content_type VARCHAR(30) NOT NULL,
    content_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_by_task_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin,
    execution_generation BIGINT,
    updated_at DATETIME(6) NOT NULL,
    PRIMARY KEY (episode_id, artifact_type),
    CONSTRAINT artifact_type_chk CHECK (artifact_type IN ('INVESTIGATION', 'DIAGNOSIS_REPORT')),
    FOREIGN KEY (episode_id) REFERENCES alertflow_system.episodes(episode_id)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.outbox_events (
    outbox_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    event_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin UNIQUE NOT NULL,
    aggregate_type VARCHAR(30) NOT NULL,
    aggregate_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    event_type VARCHAR(100) NOT NULL,
    schema_version INTEGER NOT NULL,
    payload JSON NOT NULL,
    publish_attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at DATETIME(6) NOT NULL,
    created_at DATETIME(6) NOT NULL,
    published_at DATETIME(6),
    INDEX outbox_unpublished (published_at, next_retry_at, created_at)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_cognitive.agent_task_receipts (
    task_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    episode_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    task_type VARCHAR(20) NOT NULL,
    execution_generation BIGINT NOT NULL,
    thread_id VARCHAR(200) NOT NULL,
    status VARCHAR(20) NOT NULL,
    input_version_from BIGINT,
    input_version_to BIGINT,
    final_input_version BIGINT,
    accepted_at DATETIME(6) NOT NULL,
    started_at DATETIME(6),
    completed_at DATETIME(6),
    result_json JSON,
    callback_state VARCHAR(20) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    CONSTRAINT receipt_status_chk CHECK (status IN ('ACCEPTED', 'RUNNING', 'COMPLETED', 'FAILED')),
    CONSTRAINT receipt_callback_chk CHECK (callback_state IN ('NOT_SENT', 'SENT', 'CONFIRMED'))
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_cognitive.episode_artifacts (
    episode_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    artifact_type VARCHAR(30) NOT NULL,
    version BIGINT NOT NULL,
    content_type VARCHAR(30) NOT NULL,
    content_text LONGTEXT,
    content_json JSON,
    content_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_by_task_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin,
    execution_generation BIGINT,
    updated_at DATETIME(6) NOT NULL,
    PRIMARY KEY (episode_id, artifact_type),
    CONSTRAINT cog_artifact_type_chk CHECK (artifact_type IN ('INVESTIGATION', 'DIAGNOSIS_REPORT'))
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.episode_fault_document_refs (
    episode_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    fd_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    task_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    execution_generation BIGINT NOT NULL,
    content_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    registered_at DATETIME(6) NOT NULL,
    PRIMARY KEY (task_id, execution_generation),
    FOREIGN KEY (episode_id) REFERENCES alertflow_system.episodes(episode_id),
    FOREIGN KEY (task_id) REFERENCES alertflow_system.agent_tasks(task_id),
    index_revision CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_system.manifest_lock (
    id TINYINT PRIMARY KEY
) ENGINE=InnoDB;
INSERT INTO alertflow_system.manifest_lock (id) VALUES (1) ON DUPLICATE KEY UPDATE id=1;

CREATE TABLE IF NOT EXISTS alertflow_cognitive.fault_documents (
    fd_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    episode_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL UNIQUE,
    service_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    archived_at DATETIME(6) NOT NULL,
    published_revision CHAR(64) CHARACTER SET ascii COLLATE ascii_bin,
    index_status VARCHAR(20) NOT NULL DEFAULT 'BUILDING',
    created_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    CHECK (index_status IN ('BUILDING','READY','FAILED')),
    INDEX fault_documents_service_status (service_id,index_status),
    INDEX fault_documents_service_time (service_id,archived_at DESC)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_cognitive.fault_document_revisions (
    index_revision CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    fd_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    content_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    investigation_content LONGTEXT NOT NULL,
    diagnosis_report JSON NOT NULL,
    search_index JSON NOT NULL,
    search_text LONGTEXT NOT NULL,
    search_tokens LONGTEXT NOT NULL,
    embedding_model VARCHAR(100) NOT NULL,
    created_at DATETIME(6) NOT NULL,
    FOREIGN KEY (fd_id) REFERENCES alertflow_cognitive.fault_documents(fd_id),
    FULLTEXT KEY fault_search_tokens (search_tokens)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS alertflow_cognitive.fault_index_jobs (
    task_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    execution_generation BIGINT NOT NULL,
    fd_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    index_revision CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    status VARCHAR(20) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    PRIMARY KEY (task_id, execution_generation),
    FOREIGN KEY (index_revision) REFERENCES alertflow_cognitive.fault_document_revisions(index_revision),
    CHECK (status IN ('PENDING','INDEXED')),
    INDEX fault_index_jobs_pending (status,updated_at)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

-- +goose Down
DROP TABLE IF EXISTS alertflow_cognitive.fault_index_jobs;
DROP TABLE IF EXISTS alertflow_cognitive.fault_document_revisions;
DROP TABLE IF EXISTS alertflow_cognitive.fault_documents;
DROP TABLE IF EXISTS alertflow_system.manifest_lock;
DROP TABLE IF EXISTS alertflow_system.episode_fault_document_refs;
DROP TABLE IF EXISTS alertflow_cognitive.episode_artifacts;
DROP TABLE IF EXISTS alertflow_cognitive.agent_task_receipts;
DROP TABLE IF EXISTS alertflow_system.outbox_events;
DROP TABLE IF EXISTS alertflow_system.episode_artifact_refs;
DROP TABLE IF EXISTS alertflow_system.episode_input_versions;
DROP TABLE IF EXISTS alertflow_system.agent_tasks;
DROP TABLE IF EXISTS alertflow_system.episode_app_events;
DROP TABLE IF EXISTS alertflow_system.application_event_receipts;
DROP TABLE IF EXISTS alertflow_system.episodes;
DROP TABLE IF EXISTS alertflow_system.service_monitor_points;
DROP TABLE IF EXISTS alertflow_system.service_source_states;
DROP TABLE IF EXISTS alertflow_system.service_monitor_target_states;
DROP TABLE IF EXISTS alertflow_system.service_monitor_targets;
DROP TABLE IF EXISTS alertflow_system.services;
