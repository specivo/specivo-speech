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


class PostAction(str, enum.Enum):
    none = "none"
    shutdown = "shutdown"
    shutdown_delete = "shutdown_delete"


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
    post_action: Mapped[PostAction] = mapped_column(
        SAEnum(PostAction, name="post_action", create_type=False),
        nullable=False,
        default=PostAction.none,
        server_default="none",
    )
    chain_after_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("queues.id", ondelete="SET NULL"), nullable=True
    )
    language: Mapped[str | None] = mapped_column(Text, nullable=True)
    quality: Mapped[str | None] = mapped_column(Text, nullable=True)
    no_diarize: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    dual_lang: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    diarize_method: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ, nullable=True)

    # files.queue_id is NOT NULL ... ON DELETE CASCADE: let the database delete them (and
    # their segments, samples, annotations); never let the ORM null the column.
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
    dual_lang: Mapped[str | None] = mapped_column(Text, nullable=True)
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

    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)

    queue: Mapped["Queue"] = relationship("Queue", back_populates="files")
    # FK actions from the migrations: logs.file_id ON DELETE SET NULL, segments.file_id
    # NOT NULL ON DELETE CASCADE. passive_deletes leaves both to the database.
    logs: Mapped[list["Log"]] = relationship("Log", back_populates="file", lazy="select", passive_deletes=True)
    segments: Mapped[list["Segment"]] = relationship(
        "Segment",
        back_populates="file",
        lazy="select",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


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


class Person(Base):
    __tablename__ = "persons"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    samples: Mapped[list["SpeakerSample"]] = relationship(
        "SpeakerSample",
        back_populates="person",
        lazy="select",
        passive_deletes=True,  # speaker_samples.person_id ON DELETE SET NULL
    )


class SpeakerSample(Base):
    __tablename__ = "speaker_samples"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("files.id", ondelete="CASCADE"),
        nullable=False,
    )
    speaker_label: Mapped[str] = mapped_column(Text, nullable=False)
    sample_index: Mapped[int] = mapped_column(Integer, nullable=False)
    stored_path: Mapped[str] = mapped_column(Text, nullable=False)
    start_sec: Mapped[float] = mapped_column(Double, nullable=False)
    end_sec: Mapped[float] = mapped_column(Double, nullable=False)
    duration_sec: Mapped[float] = mapped_column(Double, nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("persons.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())

    file: Mapped["File"] = relationship("File", lazy="select")
    person: Mapped["Person | None"] = relationship("Person", back_populates="samples", lazy="select")


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class Segment(Base):
    __tablename__ = "segments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    start_sec: Mapped[float] = mapped_column(Double, nullable=False)
    end_sec: Mapped[float] = mapped_column(Double, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    word_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    language: Mapped[str | None] = mapped_column(Text, nullable=True)
    speaker: Mapped[str | None] = mapped_column(Text, nullable=True)
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("persons.id", ondelete="SET NULL"), nullable=True
    )
    avg_logprob: Mapped[float | None] = mapped_column(Double, nullable=True)
    no_speech_prob: Mapped[float | None] = mapped_column(Double, nullable=True)
    compression_ratio: Mapped[float | None] = mapped_column(Double, nullable=True)
    text_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    words: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    human_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    reviewed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    file: Mapped["File"] = relationship("File", back_populates="segments")
    person: Mapped["Person | None"] = relationship("Person", lazy="select")


class TagDefinition(Base):
    __tablename__ = "tag_definitions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    namespace: Mapped[str] = mapped_column(Text, nullable=False)
    key: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    color: Mapped[str | None] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())


class FileAnnotation(Base):
    __tablename__ = "file_annotations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), nullable=False
    )
    tag_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tag_definitions.id", ondelete="SET NULL"), nullable=True
    )
    tag_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    key: Mapped[str | None] = mapped_column(Text, nullable=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    attributes: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    source: Mapped[str] = mapped_column(Text, nullable=False, default="human", server_default="human")
    confidence: Mapped[float | None] = mapped_column(Double, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class SegmentAnnotation(Base):
    __tablename__ = "segment_annotations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    segment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("segments.id", ondelete="CASCADE"), nullable=False
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), nullable=False
    )
    tag_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tag_definitions.id", ondelete="SET NULL"), nullable=True
    )
    tag_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    key: Mapped[str | None] = mapped_column(Text, nullable=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    attributes: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    char_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    char_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(Text, nullable=False, default="human", server_default="human")
    confidence: Mapped[float | None] = mapped_column(Double, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class Collection(Base):
    __tablename__ = "collections"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    attributes: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class CollectionFile(Base):
    __tablename__ = "collection_files"

    collection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("collections.id", ondelete="CASCADE"), primary_key=True
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    added_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False, server_default=func.now())


# ---------------------------------------------------------------------------
# Pydantic v2 schemas
# ---------------------------------------------------------------------------


class QueueCreate(BaseModel):
    name: str
    priority: int = 100
    language: str | None = None
    quality: str | None = None
    no_diarize: bool | None = None
    dual_lang: str | None = None
    model: str | None = None
    diarize_method: str | None = None
    post_action: PostAction = PostAction.none


class QueueUpdate(BaseModel):
    status: QueueStatus | None = None
    priority: int | None = None
    post_action: PostAction | None = None
    chain_after_id: uuid.UUID | None = None
    language: str | None = None
    quality: str | None = None
    no_diarize: bool | None = None
    dual_lang: str | None = None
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
    post_action: PostAction
    chain_after_id: uuid.UUID | None
    language: str | None
    quality: str | None
    no_diarize: bool | None
    dual_lang: str | None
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
    dual_lang: str | None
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


class HealthResponse(BaseModel):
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


class ShutdownRequest(BaseModel):
    cancel: bool = False


class ShutdownResponse(BaseModel):
    status: str
    message: str


# ---------------------------------------------------------------------------
# Speaker / Person schemas
# ---------------------------------------------------------------------------


class PersonCreate(BaseModel):
    name: str
    notes: str | None = None


class PersonUpdate(BaseModel):
    name: str | None = None
    notes: str | None = None


class PersonResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    external_id: str | None
    notes: str | None
    created_at: datetime
    updated_at: datetime


class SpeakerSampleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    file_id: uuid.UUID
    speaker_label: str
    sample_index: int
    start_sec: float
    end_sec: float
    duration_sec: float
    file_size_bytes: int
    person_id: uuid.UUID | None
    created_at: datetime


class SpeakerWithSamples(BaseModel):
    speaker_label: str
    samples: list[SpeakerSampleResponse]
    person: PersonResponse | None = None


class FileSpeakersResponse(BaseModel):
    file_id: uuid.UUID
    speakers: list[SpeakerWithSamples]


class PersonWithSamplesResponse(PersonResponse):
    samples: list[SpeakerSampleResponse] = Field(default_factory=list)


class AssignPersonRequest(BaseModel):
    person_id: uuid.UUID


# ---------------------------------------------------------------------------
# Segment schemas
# ---------------------------------------------------------------------------


class SegmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    file_id: uuid.UUID
    position: int
    start_sec: float
    end_sec: float
    text: str
    word_count: int
    language: str | None
    speaker: str | None
    person_id: uuid.UUID | None
    avg_logprob: float | None
    no_speech_prob: float | None
    compression_ratio: float | None
    text_raw: str | None = None
    # [{"w", "start", "end", "conf"}]; returned only with ?words=true
    words: list[dict] | None = None
    human_text: str | None
    notes: str | None
    reviewed: bool
    reviewed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SegmentUpdate(BaseModel):
    human_text: str | None = None
    notes: str | None = None
    reviewed: bool | None = None
    person_id: uuid.UUID | None = None


class TagDefinitionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    namespace: str
    key: str
    label: str
    description: str | None
    color: str | None
    sort_order: int
    is_active: bool
    created_at: datetime


class FileAnnotationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    file_id: uuid.UUID
    tag_id: uuid.UUID | None
    tag_value: str | None
    key: str | None
    value: str | None
    attributes: dict[str, Any] | None
    source: str
    confidence: float | None
    created_at: datetime
    updated_at: datetime


class SegmentAnnotationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    segment_id: uuid.UUID
    file_id: uuid.UUID
    tag_id: uuid.UUID | None
    tag_value: str | None
    key: str | None
    value: str | None
    attributes: dict[str, Any] | None
    char_start: int | None
    char_end: int | None
    source: str
    confidence: float | None
    created_at: datetime
    updated_at: datetime


class CollectionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    description: str | None
    attributes: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime


class SettingUpdate(BaseModel):
    value: str


# Rebuild models that have forward references
QueueWithFilesResponse.model_rebuild()
PersonWithSamplesResponse.model_rebuild()
