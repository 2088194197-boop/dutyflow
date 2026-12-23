-- DutyFlow M2 schema: notifications（MQ 消费幂等账本）
-- 说明：MySQL 8.0 / utf8mb4；event_key 唯一，保证同一条事件重复投递时只落一条通知。
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS notifications (
  id INT NOT NULL AUTO_INCREMENT,
  event_key VARCHAR(64) NOT NULL,
  event_type VARCHAR(64) NOT NULL,
  incident_id INT NULL,
  incident_no VARCHAR(32) NULL,
  channel VARCHAR(32) NOT NULL DEFAULT 'simulated-oncall',
  message VARCHAR(500) NULL,
  payload_json JSON NULL,
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_notifications_event_key (event_key),
  KEY ix_notifications_event_type (event_type),
  KEY ix_notifications_incident_id (incident_id),
  KEY ix_notifications_created_at (created_at),
  CONSTRAINT fk_notifications_incident FOREIGN KEY (incident_id) REFERENCES incidents (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
