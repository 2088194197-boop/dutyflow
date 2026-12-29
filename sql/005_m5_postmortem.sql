-- M5: incident postmortems and evidence export records
-- MySQL 8.0 dialect; the migration runner records this file in schema_migrations.
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS incident_postmortems (
    id INT NOT NULL AUTO_INCREMENT,
    incident_id INT NOT NULL,
    impact_note TEXT NULL,
    root_cause TEXT NULL,
    response_review TEXT NULL,
    action_items TEXT NULL,
    owner VARCHAR(64) NULL,
    created_by VARCHAR(64) NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL,
    updated_by VARCHAR(64) NOT NULL DEFAULT '',
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uk_incident_postmortems_incident_id (incident_id),
    CONSTRAINT fk_incident_postmortems_incident FOREIGN KEY (incident_id) REFERENCES incidents (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS evidence_exports (
    id INT NOT NULL AUTO_INCREMENT,
    export_no VARCHAR(40) NOT NULL,
    incident_id INT NOT NULL,
    incident_no VARCHAR(32) NOT NULL,
    generated_by VARCHAR(64) NOT NULL,
    generated_at DATETIME NOT NULL,
    format VARCHAR(8) NOT NULL DEFAULT 'json',
    file_count INT NOT NULL DEFAULT 0,
    bundle_bytes INT NOT NULL DEFAULT 0,
    bundle_sha256 CHAR(64) NOT NULL DEFAULT '',
    manifest_sha256 CHAR(64) NOT NULL DEFAULT '',
    manifest_json JSON NULL,
    audit_valid TINYINT(1) NOT NULL DEFAULT 0,
    audit_entries INT NOT NULL DEFAULT 0,
    audit_broken_at INT NULL,
    audit_checked_at DATETIME NOT NULL,
    audit_append_skipped TINYINT(1) NOT NULL DEFAULT 0,
    missing_fields_json JSON NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uk_evidence_exports_export_no (export_no),
    KEY ix_evidence_exports_incident_id (incident_id),
    KEY ix_evidence_exports_generated_at (generated_at),
    CONSTRAINT fk_evidence_exports_incident FOREIGN KEY (incident_id) REFERENCES incidents (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
