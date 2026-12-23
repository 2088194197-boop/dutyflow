from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field


class AlertmanagerAlert(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str = "firing"
    labels: Dict[str, str] = Field(default_factory=dict)
    annotations: Dict[str, str] = Field(default_factory=dict)
    startsAt: Optional[datetime] = None
    endsAt: Optional[datetime] = None
    generatorURL: Optional[str] = None
    fingerprint: Optional[str] = None


class AlertmanagerWebhook(BaseModel):
    model_config = ConfigDict(extra="allow")

    version: str = "4"
    groupKey: Optional[str] = None
    status: str = "firing"
    receiver: Optional[str] = None
    groupLabels: Dict[str, str] = Field(default_factory=dict)
    commonLabels: Dict[str, str] = Field(default_factory=dict)
    commonAnnotations: Dict[str, str] = Field(default_factory=dict)
    externalURL: Optional[str] = None
    alerts: List[AlertmanagerAlert] = Field(default_factory=list)
    truncatedAlerts: int = 0


class WebhookResponse(BaseModel):
    status: str
    duplicate: bool
    incident_id: Optional[int] = None
    incident_no: Optional[str] = None
    alerts_created: int = 0
    alerts_resolved: int = 0
    message: Optional[str] = None


class IncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_no: str
    title: str
    summary: Optional[str] = None
    severity: str
    status: str
    service: Optional[str] = None
    source: str
    created_at: datetime
    updated_at: datetime
    acknowledged_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None


class AlertOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: int
    fingerprint: str
    status: str
    alertname: str
    severity: str
    labels_json: Dict[str, Any]
    annotations_json: Dict[str, Any]
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    received_at: datetime
    generator_url: Optional[str] = None


class IncidentEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: int
    event_type: str
    actor: str
    message: Optional[str] = None
    payload_json: Optional[Dict[str, Any]] = None
    created_at: datetime


class AuditOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: Optional[int] = None
    action: str
    actor: str
    payload_json: Dict[str, Any]
    prev_hash: str
    entry_hash: str
    created_at: datetime


class IncidentDetail(IncidentOut):
    alerts: List[AlertOut] = Field(default_factory=list)
    events: List[IncidentEventOut] = Field(default_factory=list)
    audit: List[AuditOut] = Field(default_factory=list)


class IncidentActionRequest(BaseModel):
    note: Optional[str] = Field(default=None, max_length=300)


class NotificationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event_key: str
    event_type: str
    incident_id: Optional[int] = None
    incident_no: Optional[str] = None
    channel: str
    message: Optional[str] = None
    payload_json: Optional[Dict[str, Any]] = None
    created_at: datetime


class AuditVerifyResponse(BaseModel):
    valid: bool
    entries: int
    broken_at: Optional[int] = None
    reason: Optional[str] = None


class HealthResponse(BaseModel):
    status: str
    app: str
    environment: str
    checks: Dict[str, str] = Field(default_factory=dict)
