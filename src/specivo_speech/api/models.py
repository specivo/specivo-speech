import enum
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Double,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

TIMESTAMPTZ = DateTime(timezone=True)

# ---------------------------------------------------------------------------
# Python enums (mirror the PostgreSQL enum types)
# ---------------------------------------------------------------------------


class QueueStatus(str, enum.Enum):
    active = "active"
    paused = "paused"
    completed = "completed"
    archived = "archived"


class FileStatus(str, enum.Enum):
    pending = "pending"
    converting = "converting"
    transcribing = "transcribing"
    aligning = "aligning"
    diarizing = "diarizing"
    completed = "completed"
    failed = "failed"


class LogLevel(str, enum.Enum):
    info = "info"
    warning = "warning"
    error = "error"


# ---------------------------------------------------------------------------
# SQLAlchemy ORM models
# ---------------------------------------------------------------------------


class Base(DeclarativeBase):
    pass


class Queue(Base):
    __tablename__ = "queues"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    status: Mapped[QueueStatus] = mapped_column(
        SAEnum(QueueStatus, name="queue_status", create_type=False),
        nullable=False,
        default=QueueStatus.active,
        server_default="active",
    )
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100, server_default="100")
    chain_after_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("queues.id", ondelete="SET NULL"), nullable=True
    )
    language: Mapped[str | None] = mapped_column(Text, nullable=True)
    quality: Mapped[str | None] = mapped_column(Text, nullable=True)
    no_diarize: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    diarize_method: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ, nullable=True)

    # files.queue_id is NOT NULL ... ON DELETE CASCADE: let the database delete them (and
    # their logs); never let the ORM null the column.
    files: Mapped[list["File"]] = relationship(
        "File",
        back_populates="queue",
        lazy="select",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class File(Base):
    __tablename__ = "files"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    queue_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("queues.id", ondelete="CASCADE"),
        nullable=False,
    )
    original_name: Mapped[str] = mapped_column(Text, nullable=False)
    stored_path: Mapped[str] = mapped_column(Text, nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    language: Mapped[str | None] = mapped_column(Text, nullable=True)
    quality: Mapped[str | None] = mapped_column(Text, nullable=True)
    no_diarize: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    diarize_method: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[FileStatus] = mapped_column(
        SAEnum(FileStatus, name="file_status", create_type=False),
        nullable=False,
        default=FileStatus.pending,
        server_default="pending",
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    transcript_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_secs: Mapped[float | None] = mapped_column(Double, nullable=True)
    transcribe_secs: Mapped[float | None] = mapped_column(Double, nullable=True)
    recording_datetime: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ, nullable=True)
    # Claim of the daemon working on the file, and when a retry may start (008).
    claimed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ, nullable=True)

    queue: Mapped["Queue"] = relationship("Queue", back_populates="files")
    # logs.file_id is ON DELETE SET NULL; passive_deletes leaves it to the database.
    logs: Mapped[list["Log"]] = relationship("Log", back_populates="file", lazy="select", passive_deletes=True)


class Log(Base):
    __tablename__ = "logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="SET NULL"), nullable=True
    )
    queue_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("queues.id", ondelete="SET NULL"), nullable=True
    )
    event: Mapped[str] = mapped_column(Text, nullable=False)
    level: Mapped[LogLevel] = mapped_column(
        SAEnum(LogLevel, name="log_level", create_type=False),
        nullable=False,
        default=LogLevel.info,
        server_default="info",
    )
    data: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())

    file: Mapped["File | None"] = relationship("File", back_populates="logs")


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


# ---------------------------------------------------------------------------
# Pydantic v2 schemas
# ---------------------------------------------------------------------------


class QueueCreate(BaseModel):
    name: str
    priority: int = 100
    language: str | None = None
    quality: str | None = None
    no_diarize: bool | None = None
    model: str | None = None
    diarize_method: str | None = None


class QueueUpdate(BaseModel):
    status: QueueStatus | None = None
    priority: int | None = None
    chain_after_id: uuid.UUID | None = None
    language: str | None = None
    quality: str | None = None
    no_diarize: bool | None = None
    model: str | None = None
    diarize_method: str | None = None


class FileStatusCount(BaseModel):
    pending: int = 0
    converting: int = 0
    transcribing: int = 0
    aligning: int = 0
    diarizing: int = 0
    completed: int = 0
    failed: int = 0


class QueueResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    status: QueueStatus
    priority: int
    chain_after_id: uuid.UUID | None
    language: str | None
    quality: str | None
    no_diarize: bool | None
    model: str | None
    diarize_method: str | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


class QueueWithFilesResponse(QueueResponse):
    files: list["FileResponse"] = Field(default_factory=list)
    file_counts: FileStatusCount = Field(default_factory=FileStatusCount)


class QueueListItem(QueueResponse):
    file_counts: FileStatusCount = Field(default_factory=FileStatusCount)


class QueueListResponse(BaseModel):
    queues: list[QueueListItem]
    total: int


class FileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    queue_id: uuid.UUID
    original_name: str
    stored_path: str
    file_size_bytes: int
    language: str | None
    quality: str | None
    no_diarize: bool | None
    model: str | None
    diarize_method: str | None
    status: FileStatus
    position: int
    error_message: str | None
    retry_count: int
    transcript_path: str | None
    duration_secs: float | None
    transcribe_secs: float | None
    recording_datetime: datetime | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    # Last sign of life of the daemon working on the file (working statuses only).
    heartbeat_at: datetime | None = None
    # A pending file waiting for an automatic retry starts no earlier than this.
    next_attempt_at: datetime | None = None


class FileUploadResponse(BaseModel):
    file_id: uuid.UUID
    status: FileStatus
    position: int
    queue_id: uuid.UUID
    queue_name: str
    queue_status: QueueStatus
    original_name: str
    file_size_bytes: int


class LogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    file_id: uuid.UUID | None
    queue_id: uuid.UUID | None
    event: str
    level: LogLevel
    data: dict[str, Any] | None
    created_at: datetime


class LogQueryParams(BaseModel):
    level: LogLevel | None = None
    event: str | None = None
    file_id: uuid.UUID | None = None
    queue_id: uuid.UUID | None = None
    since: datetime | None = None
    limit: int = Field(default=100, ge=1, le=1000)


class GpuInfo(BaseModel):
    available: bool
    info: str | None = None


class DiskUsage(BaseModel):
    total_gb: float
    used_gb: float
    free_gb: float
    percent: float


class QueueSummary(BaseModel):
    active: int = 0
    paused: int = 0
    completed: int = 0
    archived: int = 0


class LivenessResponse(BaseModel):
    status: str = "ok"


class AdminStatusResponse(BaseModel):
    daemon_status: str
    models_loaded: bool
    current_file_id: str | None
    gpu_info: GpuInfo
    disk_usage: DiskUsage | None
    queue_summary: QueueSummary
    file_summary: FileStatusCount


class ModelInfo(BaseModel):
    id: str
    label: str
    engine: str
    languages: list[str]
    default_language: str | None
    diarization_methods: list[str]
    available: bool
    capabilities: dict[str, bool] = {}


class ModelsListResponse(BaseModel):
    models: list[ModelInfo]
    diarization_methods: list[str]
    default_model: str


class SettingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str
    value: str
    updated_at: datetime


class SettingUpdate(BaseModel):
    value: str


# Rebuild models that have forward references
QueueWithFilesResponse.model_rebuild()
