-- DutyFlow M3 schema: users / runbook_runs / runbook_approvals / freeze_overrides
-- 说明：MySQL 8.0 / utf8mb4。
-- 设计要点：
--   1) users 是控制台角色账号（requester/approver/admin）；环境管理员 opsadmin 仍走 ADMIN_* 环境变量，不落本表。
--   2) runbook_runs 保存预案快照 + dry-run 计划 + 审批/执行请求状态机；快照 SHA-256 用于发现预案文件被改动。
--   3) runbook_approvals 是四眼审批票据，同一 run 每个审批人只能投一票（唯一约束兜底）。
--   4) freeze_overrides 是交易时段冻结的人工覆盖（force_frozen 全天冻结 / force_open 不冻结），按 CST 日期生效。
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS users (
  id INT NOT NULL AUTO_INCREMENT,
  username VARCHAR(64) NOT NULL,
  display_name VARCHAR(128) NOT NULL DEFAULT '',
  role VARCHAR(16) NOT NULL DEFAULT 'requester',
  password_hash VARCHAR(255) NOT NULL,
  is_active TINYINT(1) NOT NULL DEFAULT 1,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_users_username (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS runbook_runs (
  id INT NOT NULL AUTO_INCREMENT,
  run_no VARCHAR(40) NOT NULL,
  incident_id INT NOT NULL,
  incident_no VARCHAR(32) NOT NULL,
  runbook_name VARCHAR(64) NOT NULL,
  runbook_title VARCHAR(128) NOT NULL DEFAULT '',
  runbook_version VARCHAR(16) NOT NULL DEFAULT '1.0',
  risk VARCHAR(16) NOT NULL DEFAULT 'medium',
  destructive TINYINT(1) NOT NULL DEFAULT 0,
  break_glass TINYINT(1) NOT NULL DEFAULT 0,
  break_glass_reason VARCHAR(300) NULL,
  status VARCHAR(32) NOT NULL DEFAULT 'planned',
  snapshot_json JSON NOT NULL,
  snapshot_sha256 VARCHAR(64) NOT NULL,
  plan_json JSON NOT NULL,
  created_by VARCHAR(64) NOT NULL,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL,
  requested_by VARCHAR(64) NULL,
  requested_at DATETIME NULL,
  approval_expires_at DATETIME NULL,
  approved_at DATETIME NULL,
  execution_expires_at DATETIME NULL,
  rejected_by VARCHAR(64) NULL,
  rejected_at DATETIME NULL,
  reject_reason VARCHAR(300) NULL,
  execution_requested_by VARCHAR(64) NULL,
  execution_requested_at DATETIME NULL,
  execution_note VARCHAR(300) NULL,
  expired_at DATETIME NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_runbook_runs_run_no (run_no),
  KEY ix_runbook_runs_incident_id (incident_id),
  KEY ix_runbook_runs_runbook_name (runbook_name),
  KEY ix_runbook_runs_status (status),
  KEY ix_runbook_runs_created_at (created_at),
  CONSTRAINT fk_runbook_runs_incident FOREIGN KEY (incident_id) REFERENCES incidents (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS runbook_approvals (
  id INT NOT NULL AUTO_INCREMENT,
  run_id INT NOT NULL,
  approver VARCHAR(64) NOT NULL,
  decision VARCHAR(16) NOT NULL DEFAULT 'approved',
  note VARCHAR(300) NULL,
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_runbook_approvals_run_approver (run_id, approver),
  KEY ix_runbook_approvals_run_id (run_id),
  CONSTRAINT fk_runbook_approvals_run FOREIGN KEY (run_id) REFERENCES runbook_runs (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS freeze_overrides (
  effective_date DATE NOT NULL,
  mode VARCHAR(16) NOT NULL,
  note VARCHAR(255) NULL,
  updated_by VARCHAR(64) NOT NULL DEFAULT '',
  updated_at DATETIME NOT NULL,
  PRIMARY KEY (effective_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
