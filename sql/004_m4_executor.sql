-- M4: executor state, per-step execution records and audit chain head state
-- MySQL 8.0 dialect; the migration runner records this file in schema_migrations.
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS audit_chain_state (
    id TINYINT NOT NULL,
    last_hash CHAR(64) NOT NULL,
    last_id INT NOT NULL DEFAULT 0,
    entries INT NOT NULL DEFAULT 0,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 为 M4 之前已有的审计记录回填链头状态行；空库也写一行（entries=0，创世哈希），
-- 之后 verify_audit_chain 才能把「状态行缺失」判定为异常而不是兼容旧库。
INSERT INTO audit_chain_state (id, last_hash, last_id, entries, updated_at)
SELECT 1,
       COALESCE((SELECT entry_hash FROM audit_logs ORDER BY id DESC LIMIT 1), REPEAT('0', 64)),
       COALESCE((SELECT id FROM audit_logs ORDER BY id DESC LIMIT 1), 0),
       (SELECT COUNT(*) FROM audit_logs),
       COALESCE((SELECT created_at FROM audit_logs ORDER BY id DESC LIMIT 1), UTC_TIMESTAMP())
FROM DUAL
WHERE NOT EXISTS (SELECT 1 FROM audit_chain_state WHERE id = 1);

CREATE TABLE IF NOT EXISTS runbook_run_steps (
    id INT NOT NULL AUTO_INCREMENT,
    run_id INT NOT NULL,
    seq INT NOT NULL DEFAULT 0,
    phase VARCHAR(16) NOT NULL DEFAULT 'step',
    step_id VARCHAR(64) NOT NULL,
    title VARCHAR(128) NOT NULL DEFAULT '',
    action VARCHAR(64) NOT NULL DEFAULT '',
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    target VARCHAR(255) NULL,
    params_json JSON NULL,
    result_json JSON NULL,
    duration_ms INT NULL,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    error TEXT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uk_runbook_run_steps_run_phase_seq (run_id, phase, seq),
    KEY ix_runbook_run_steps_run_id (run_id),
    CONSTRAINT fk_runbook_run_steps_run FOREIGN KEY (run_id) REFERENCES runbook_runs (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

ALTER TABLE runbook_runs
    ADD COLUMN execution_started_at DATETIME NULL,
    ADD COLUMN execution_finished_at DATETIME NULL,
    ADD COLUMN execution_attempts INT NOT NULL DEFAULT 0,
    ADD COLUMN executed_by VARCHAR(64) NULL,
    ADD COLUMN execution_error TEXT NULL,
    ADD COLUMN verification_passed TINYINT(1) NULL,
    ADD COLUMN rolled_back_at DATETIME NULL,
    ADD COLUMN rollback_reason VARCHAR(300) NULL;
