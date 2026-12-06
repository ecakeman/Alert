CREATE TABLE IF NOT EXISTS knowledge_space (
    id VARCHAR(255) PRIMARY KEY,
    name TEXT NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS document (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    space_id VARCHAR(255) NOT NULL,
    title LONGTEXT NOT NULL,
    current_version_id BIGINT,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (space_id) REFERENCES knowledge_space(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS document_version (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    document_id BIGINT NOT NULL,
    version INT NOT NULL,
    checksum CHAR(64) NOT NULL,
    storage_path TEXT NOT NULL,
    status VARCHAR(24) NOT NULL,
    UNIQUE (document_id, version),
    FOREIGN KEY (document_id) REFERENCES document(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS doc_chunk (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    doc_id BIGINT NOT NULL,
    document_version_id BIGINT NOT NULL,
    parent_id BIGINT,
    ordinal_index INT NOT NULL,
    embedding_collection VARCHAR(255),
    is_parent BOOLEAN NOT NULL,
    content LONGTEXT NOT NULL,
    section_path VARCHAR(512),
    page INT,
    token_count INT,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE (document_version_id, ordinal_index),
    KEY idx_chunk_parent (parent_id),
    FOREIGN KEY (doc_id) REFERENCES document(id),
    FOREIGN KEY (document_version_id) REFERENCES document_version(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS ingestion_job (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    document_version_id BIGINT NOT NULL UNIQUE,
    status VARCHAR(24) NOT NULL,
    attempts INT NOT NULL DEFAULT 0,
    lease_owner VARCHAR(128),
    lease_until DATETIME(6),
    fencing_token BIGINT NOT NULL DEFAULT 0,
    last_error TEXT,
    next_retry_at DATETIME(6),
    chunks_prepared BOOLEAN NOT NULL DEFAULT FALSE,
    KEY idx_job_claim (status, next_retry_at, id),
    FOREIGN KEY (document_version_id) REFERENCES document_version(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS knowledge_embedding_outbox (
    chunk_id BIGINT PRIMARY KEY,
    payload MEDIUMBLOB NOT NULL,
    FOREIGN KEY (chunk_id) REFERENCES doc_chunk(id) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS knowledge_invocation (
    caller_id VARCHAR(128) NOT NULL,
    invocation_id VARCHAR(512) NOT NULL,
    request_hash CHAR(64) NOT NULL,
    status VARCHAR(24) NOT NULL,
    result_json JSON,
    safe_message TEXT,
    lease_owner VARCHAR(128),
    lease_until DATETIME(6),
    attempts INT NOT NULL DEFAULT 0,
    fencing_token BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (caller_id, invocation_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS llm_call (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    ts DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    session_id BIGINT,
    message_id BIGINT,
    node VARCHAR(32) NOT NULL,
    model VARCHAR(64) NOT NULL,
    prompt_id VARCHAR(32),
    prompt_pack VARCHAR(16),
    input_tokens INT,
    output_tokens INT,
    latency_ms INT,
    status VARCHAR(16) NOT NULL,
    error_snippet VARCHAR(500)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS system_config (
    `key` VARCHAR(191) PRIMARY KEY,
    `value` LONGTEXT NOT NULL,
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS knowledge_index_state (
    id TINYINT PRIMARY KEY,
    epoch BIGINT NOT NULL
) ENGINE=InnoDB;

INSERT INTO knowledge_index_state (id, epoch) VALUES (1, 0) ON DUPLICATE KEY UPDATE id=1;
