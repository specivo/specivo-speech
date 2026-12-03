"""Speakers & Persons API — manage speaker samples and identity mapping."""

import os
import uuid
from pathlib import Path
from typing import Annotated

import aiofiles
from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo_speech.api.auth import require_read_batch
from specivo_speech.api.database import get_db
from specivo_speech.api.models import (
    AssignPersonRequest,
    File,
    FileSpeakersResponse,
    Person,
    PersonCreate,
    PersonResponse,
    PersonUpdate,
    PersonWithSamplesResponse,
    SpeakerSample,
    SpeakerSampleResponse,
    SpeakerWithSamples,
)

router = APIRouter(
    tags=["speakers"],
    dependencies=[Depends(require_read_batch)],
)


# ---------------------------------------------------------------------------
# File speakers
# ---------------------------------------------------------------------------


@router.get("/files/{file_id}/speakers", response_model=FileSpeakersResponse)
async def get_file_speakers(
    file_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> FileSpeakersResponse:
    """List all speakers and their samples for a file."""
    # Verify file exists
    file_result = await db.execute(select(File.id).where(File.id == file_id))
    if file_result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="File not found")

    samples_result = await db.execute(
        select(SpeakerSample)
        .where(SpeakerSample.file_id == file_id)
        .order_by(SpeakerSample.speaker_label, SpeakerSample.sample_index)
    )
    samples = list(samples_result.scalars())

    # Group by speaker label
    by_speaker: dict[str, list[SpeakerSample]] = {}
    for s in samples:
        by_speaker.setdefault(s.speaker_label, []).append(s)

    speakers: list[SpeakerWithSamples] = []
    for label, spk_samples in sorted(by_speaker.items()):
        # Check if any sample has a linked person
        person = None
        for s in spk_samples:
            if s.person_id:
                person_result = await db.execute(select(Person).where(Person.id == s.person_id))
                person_obj = person_result.scalar_one_or_none()
                if person_obj:
                    person = PersonResponse.model_validate(person_obj)
                break

        speakers.append(
            SpeakerWithSamples(
                speaker_label=label,
                samples=[SpeakerSampleResponse.model_validate(s) for s in spk_samples],
                person=person,
            )
        )

    return FileSpeakersResponse(file_id=file_id, speakers=speakers)


# ---------------------------------------------------------------------------
# Sample audio streaming
# ---------------------------------------------------------------------------


def _parse_range(range_header: str, file_size: int) -> tuple[int, int]:
    """Parse Range header, return (start, end) inclusive byte offsets."""
    if not range_header.startswith("bytes="):
        raise ValueError("Invalid range")
    range_spec = range_header[6:]
    parts = range_spec.split("-", 1)
    start = int(parts[0]) if parts[0] else 0
    end = int(parts[1]) if parts[1] else file_size - 1
    end = min(end, file_size - 1)
    if start > end or start < 0:
        raise ValueError("Invalid range")
    return start, end


@router.get("/speakers/samples/{sample_id}/audio")
async def get_sample_audio(
    sample_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    range: str | None = Header(default=None),
) -> Response:
    """Stream MP3 audio for a speaker sample.  Supports Range requests."""
    result = await db.execute(select(SpeakerSample).where(SpeakerSample.id == sample_id))
    sample = result.scalar_one_or_none()
    if sample is None:
        raise HTTPException(status_code=404, detail="Sample not found")

    path = Path(sample.stored_path)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Sample file missing from disk")

    file_size = path.stat().st_size

    if range:
        try:
            start, end = _parse_range(range, file_size)
        except ValueError:
            raise HTTPException(status_code=416, detail="Invalid range")

        length = end - start + 1
        async with aiofiles.open(path, "rb") as f:
            await f.seek(start)
            data = await f.read(length)

        return Response(
            content=data,
            status_code=206,
            media_type="audio/mpeg",
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Content-Length": str(length),
                "Accept-Ranges": "bytes",
            },
        )

    async with aiofiles.open(path, "rb") as f:
        data = await f.read()

    return Response(
        content=data,
        media_type="audio/mpeg",
        headers={
            "Content-Length": str(file_size),
            "Accept-Ranges": "bytes",
        },
    )


# ---------------------------------------------------------------------------
# Sample management
# ---------------------------------------------------------------------------


@router.post("/speakers/samples/{sample_id}/assign", response_model=SpeakerSampleResponse)
async def assign_sample_to_person(
    sample_id: uuid.UUID,
    body: AssignPersonRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SpeakerSampleResponse:
    """Link a speaker sample to a person."""
    result = await db.execute(select(SpeakerSample).where(SpeakerSample.id == sample_id))
    sample = result.scalar_one_or_none()
    if sample is None:
        raise HTTPException(status_code=404, detail="Sample not found")

    # Verify person exists
    person_result = await db.execute(select(Person.id).where(Person.id == body.person_id))
    if person_result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Person not found")

    sample.person_id = body.person_id
    await db.commit()
    await db.refresh(sample)
    return SpeakerSampleResponse.model_validate(sample)


@router.delete("/speakers/samples/{sample_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sample(
    sample_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Delete a single speaker sample (file + DB row)."""
    result = await db.execute(select(SpeakerSample).where(SpeakerSample.id == sample_id))
    sample = result.scalar_one_or_none()
    if sample is None:
        raise HTTPException(status_code=404, detail="Sample not found")

    stored_path = sample.stored_path
    await db.delete(sample)
    await db.commit()

    try:
        if os.path.exists(stored_path):
            os.unlink(stored_path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Persons (address book)
# ---------------------------------------------------------------------------


@router.get("/persons", response_model=list[PersonResponse])
async def list_persons(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[PersonResponse]:
    result = await db.execute(select(Person).order_by(Person.name))
    return [PersonResponse.model_validate(p) for p in result.scalars()]


@router.post("/persons", response_model=PersonResponse, status_code=status.HTTP_201_CREATED)
async def create_person(
    body: PersonCreate,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PersonResponse:
    # Check uniqueness
    existing = await db.execute(select(Person).where(Person.name == body.name))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="Person with this name already exists")

    person = Person(id=uuid.uuid4(), name=body.name, notes=body.notes)
    db.add(person)
    await db.commit()
    await db.refresh(person)
    return PersonResponse.model_validate(person)


@router.get("/persons/{person_id}", response_model=PersonWithSamplesResponse)
async def get_person(
    person_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PersonWithSamplesResponse:
    result = await db.execute(select(Person).where(Person.id == person_id))
    person = result.scalar_one_or_none()
    if person is None:
        raise HTTPException(status_code=404, detail="Person not found")

    samples_result = await db.execute(
        select(SpeakerSample).where(SpeakerSample.person_id == person_id).order_by(SpeakerSample.created_at)
    )
    samples = [SpeakerSampleResponse.model_validate(s) for s in samples_result.scalars()]

    person_data = PersonResponse.model_validate(person).model_dump()
    resp = PersonWithSamplesResponse(**person_data, samples=samples)
    return resp


@router.patch("/persons/{person_id}", response_model=PersonResponse)
async def update_person(
    person_id: uuid.UUID,
    body: PersonUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PersonResponse:
    result = await db.execute(select(Person).where(Person.id == person_id))
    person = result.scalar_one_or_none()
    if person is None:
        raise HTTPException(status_code=404, detail="Person not found")

    update_data = body.model_dump(exclude_unset=True)
    if "name" in update_data:
        # Check uniqueness of new name
        dup = await db.execute(select(Person).where(Person.name == update_data["name"], Person.id != person_id))
        if dup.scalar_one_or_none() is not None:
            raise HTTPException(status_code=409, detail="Person with this name already exists")

    for field, value in update_data.items():
        setattr(person, field, value)

    await db.commit()
    await db.refresh(person)
    return PersonResponse.model_validate(person)


@router.delete("/persons/{person_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_person(
    person_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Delete person.  Linked samples get person_id=NULL via ON DELETE SET NULL."""
    result = await db.execute(select(Person).where(Person.id == person_id))
    person = result.scalar_one_or_none()
    if person is None:
        raise HTTPException(status_code=404, detail="Person not found")

    await db.delete(person)
    await db.commit()
