-- DutyFlow M1 schema (MySQL 8.0 / utf8mb4)
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS incidents (
  id INT NOT NULL AUTO_INCREMENT,
  incident_no VARCHAR(32) NOT NULL,
  title VARCHAR(255) NOT NULL,
  summary TEXT NULL,
  severity VARCHAR(16) NOT NULL DEFAULT 'warning',
  status VARCHAR(32) NOT NULL DEFAULT 'open',
  service VARCHAR(128) NULL,
  source VARCHAR(64) NOT NULL DEFAULT 'alertmanager',
  source_key VARCHAR(64) NOT NULL,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL,
  acknowledged_at DATETIME NULL,
  resolved_at DATETIME NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_incidents_incident_no (incident_no),
  UNIQUE KEY uk_incidents_source_key (source_key),
  KEY ix_incidents_status (status),
  KEY ix_incidents_service (service),
  KEY ix_incidents_created_at (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS alerts (
  id INT NOT NULL AUTO_INCREMENT,
  incident_id INT NOT NULL,
  fingerprint VARCHAR(128) NOT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'firing',
  alertname VARCHAR(128) NOT NULL,
  severity VARCHAR(16) NOT NULL DEFAULT 'warning',
  labels_json JSON NOT NULL,
  annotations_json JSON NOT NULL,
  starts_at DATETIME NULL,
  ends_at DATETIME NULL,
  received_at DATETIME NOT NULL,
  generator_url TEXT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_alerts_incident_fingerprint (incident_id, fingerprint),
  KEY ix_alerts_incident_id (incident_id),
  KEY ix_alerts_alertname (alertname),
  CONSTRAINT fk_alerts_incident FOREIGN KEY (incident_id) REFERENCES incidents (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS incident_events (
  id INT NOT NULL AUTO_INCREMENT,
  incident_id INT NOT NULL,
  event_type VARCHAR(64) NOT NULL,
  actor VARCHAR(64) NOT NULL DEFAULT 'system',
  message VARCHAR(500) NULL,
  payload_json JSON NULL,
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  KEY ix_events_incident_id (incident_id),
  KEY ix_events_event_type (event_type),
  CONSTRAINT fk_events_incident FOREIGN KEY (incident_id) REFERENCES incidents (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS audit_logs (
  id INT NOT NULL AUTO_INCREMENT,
  incident_id INT NULL,
  action VARCHAR(64) NOT NULL,
  actor VARCHAR(64) NOT NULL,
  payload_json JSON NOT NULL,
  prev_hash CHAR(64) NOT NULL,
  entry_hash CHAR(64) NOT NULL,
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_audit_entry_hash (entry_hash),
  KEY ix_audit_incident_id (incident_id),
  KEY ix_audit_action (action),
  CONSTRAINT fk_audit_incident FOREIGN KEY (incident_id) REFERENCES incidents (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
