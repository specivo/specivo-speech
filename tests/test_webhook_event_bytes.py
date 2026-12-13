"""The bytes of every webhook body and outbox payload, fixed.

Receivers parse these and check signatures over them, and a redelivery sends stored ones: a
change here is a change of the ``/v1`` contract, never a side effect of moving code.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from specivo_speech.core import webhook_events as events
from specivo_speech.store.rows import JobRow

EVENT = uuid.UUID("0190a1b2-c3d4-7e5f-8a6b-112233445566")
SUBJECT = uuid.UUID("0190a1b2-c3d4-7e5f-8a6b-665544332211")
RECEIPT = uuid.UUID("0190a1b2-c3d4-7e5f-8a6b-aabbccddeeff")
JOB = uuid.UUID("0190a1b2-c3d4-7e5f-8a6b-010203040506")
AT = datetime(2026, 5, 1, 8, 30, tzinfo=UTC)

HEAD = (
    '"id":"0190a1b2-c3d4-7e5f-8a6b-112233445566","timestamp":"2024-07-11T12:09:25.716Z",'
    '"created_at":"2024-07-11T12:09:25.716Z"'
)


def _body(event_type: str, data: str) -> str:
    return f'{{"type":"{event_type}",{HEAD},"data":{data}}}'


IDS = f'"id":"{SUBJECT}"'
DELETED_AT = '"deleted_at":"2026-05-01T08:30:00.000Z"'


@pytest.mark.parametrize(
    ("event_type", "data", "wire"),
    [
        (
            events.FILE_EXPIRING,
            events.expiring(SUBJECT, AT),
            f'{{"file":{{{IDS},"expires_at":"2026-05-01T08:30:00.000Z"}}}}',
        ),
        (
            events.FILE_DELETED,
            events.deleted(events.FILE_DELETED, SUBJECT, cause="expiry", at=AT, receipt_id=RECEIPT),
            f'{{"file":{{{IDS},"cause":"expiry",{DELETED_AT},"receipt_id":"{RECEIPT}"}}}}',
        ),
        (
            events.JOB_DELETED,
            events.deleted(events.JOB_DELETED, SUBJECT, cause="api", at=AT, receipt_id=None),
            f'{{"job":{{{IDS},"cause":"api",{DELETED_AT},"receipt_id":null}}}}',
        ),
        (
            events.TRANSCRIPT_DELETED,
            events.transcript_deleted(SUBJECT, JOB, cause="job_delete", at=AT, receipt_id=RECEIPT),
            f'{{"transcript":{{{IDS},"cause":"job_delete",{DELETED_AT},"receipt_id":"{RECEIPT}","job_id":"{JOB}"}}}}',
        ),
    ],
)
def test_a_retention_event_on_the_wire(event_type: str, data: dict[str, Any], wire: str) -> None:
    assert events.data_body(event_type, EVENT, data) == _body(event_type, wire)
    # From the outbox (JSON in the database) it is the same: PostgreSQL's jsonb orders keys by
    # length, then bytes, so a body's field order is not part of the contract, its values are.
    assert json.loads(events.data_body(event_type, EVENT, json.loads(json.dumps(data)))) == json.loads(
        _body(event_type, wire)
    )


def test_a_time_in_another_zone_is_sent_in_utc() -> None:
    elsewhere = AT.astimezone(timezone(timedelta(hours=7)))
    assert events.expiring(SUBJECT, elsewhere) == events.expiring(SUBJECT, AT)


def test_a_ping_on_the_wire() -> None:
    assert events.ping_body(EVENT, SUBJECT) == _body("ping", f'{{"endpoint_id":"{SUBJECT}"}}')


@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled"])
def test_a_job_that_is_gone_on_the_wire(status: str) -> None:
    body = events.job_body(f"job.{status}", EVENT, SUBJECT, None)
    assert body == _body(f"job.{status}", f'{{"job":{{{IDS},"status":"{status}"}}}}')


def test_a_job_on_the_wire() -> None:
    """The job as the API renders it; text outside ASCII is sent as it is, not escaped."""
    from specivo_speech.api.v1.render import job_resource

    job = JobRow(
        id=SUBJECT,
        tenant_id=RECEIPT,
        key_id=None,
        type="transcription",
        status="succeeded",
        stage=None,
        pool="gpu",
        priority=5,
        request={"file_id": str(RECEIPT), "model": "auto", "language": "th"},
        plan=None,
        stages=None,
        progress=None,
        primary_model_id=None,
        input_file_id=RECEIPT,
        attempts=1,
        max_attempts=3,
        run_after=AT,
        claimed_by=None,
        lease_expires_at=None,
        handbacks=0,
        lease_losses=0,
        handovers=0,
        cancel_requested=False,
        result={"transcript_id": str(RECEIPT)},
        error=None,
        warnings=None,
        client_ref="ref-1",
        metadata={"note": "café"},
        created_at=AT,
        updated_at=AT,
        started_at=AT,
        finished_at=AT,
    )
    rendered = job_resource(job, {RECEIPT: AT}).model_dump(mode="json")
    wire = (
        f'{{"job":{{{IDS},"type":"transcription","status":"succeeded","stage":null,"progress":null,"stages":[],'
        '"priority":5,"request":{"transcription":null,"conversion":null,"edit":null,"expiry":null},"plan":null,'
        f'"input_file_id":"{RECEIPT}","attempt":1,"max_attempts":3,"cancel_requested":false,'
        '"created_at":"2026-05-01T08:30:00Z","started_at":"2026-05-01T08:30:00Z","finished_at":"2026-05-01T08:30:00Z",'
        f'"expires_at":null,"result":{{"transcript_id":"{RECEIPT}","transcript_expires_at":"2026-05-01T08:30:00Z",'
        '"remote_usage":null,"output_file_ids":null,"outputs":null,"time_map":null,"applied":null,'
        '"verification":null,"source_deleted":null,"deletion_receipt":null,"retimed_transcript_id":null},'
        '"error":null,"warnings":[],'
        '"client_ref":"ref-1","metadata":{"note":"café"},"webhook_endpoint_id":null}}'
    )
    assert events.job_body(events.JOB_SUCCEEDED, EVENT, SUBJECT, rendered) == _body("job.succeeded", wire)


def test_what_the_writers_put_into_the_outbox() -> None:
    job = {"job_id": str(SUBJECT)}
    assert events.transcribed(SUBJECT, RECEIPT) == {**job, "transcript_id": str(RECEIPT)}
    assert events.outputs_made(SUBJECT, [str(RECEIPT)]) == {**job, "output_file_ids": [str(RECEIPT)]}
    assert events.cancelled(SUBJECT) == job
    error = {"code": "media_failed", "message": "The audio could not be read.", "stage": "probe", "retryable": False}
    assert events.failed(SUBJECT, error) == {
        **job,
        "error": {"code": "media_failed", "message": "The audio could not be read."},
    }


def test_no_other_module_spells_an_event_name_for_the_outbox() -> None:
    """Every ``outbox.add`` and ``outbox.write`` names its event through ``core.webhook_events``."""
    import ast
    from pathlib import Path

    import specivo_speech

    root = Path(specivo_speech.__file__).parent
    literal = []
    for source in root.rglob("*.py"):
        if source.name == "webhook_events.py":
            continue
        for node in ast.walk(ast.parse(source.read_text())):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            values = [k.value for k in node.keywords if k.arg in ("event_type", "type")] + node.args[:1]
            if name in ("add", "write", "NewEvent", "NewDelivery") and any(
                isinstance(v, ast.Constant) and v.value in (*events.SUBSCRIBABLE, events.PING) for v in values
            ):
                literal.append(f"{source.relative_to(root)}:{node.lineno}")
    assert literal == []
