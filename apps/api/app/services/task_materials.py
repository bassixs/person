"""Shared intake primitives for materials scoped to one analysis task."""

from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from app.ai.skill_registry import InputSchema, Material, PreviewInput
from app.errors import ApiError
from app.knowledge import storage
from app.knowledge.extract import UnsupportedFormat
from app.services.document_extract import extract_upload

MAX_ATTACHMENTS = 5
_TEXT_LIMIT = 40_000
MaterialRole = Literal["comment", "publication", "supplement"]


@dataclass(frozen=True)
class Attachment:
    filename: str
    data: bytes


@dataclass(frozen=True)
class TaskMaterial:
    id: UUID
    role: MaterialRole
    title: str
    text: str
    sha256: str
    extraction_status: str
    extraction_note: str = ""
    file_id: UUID | None = None


@dataclass(frozen=True)
class PreparedMaterial:
    material: TaskMaterial
    file: Attachment | None = None
    mime: str | None = None


def prepare(
    *,
    comment: str = "",
    publication: str = "",
    attachments: tuple[Attachment, ...] = (),
) -> tuple[PreparedMaterial, ...]:
    """Validate and parse before acquiring the queue's transaction locks."""
    comment, publication = comment.strip(), publication.strip()
    if not (comment or publication or attachments):
        raise ApiError(422, "material_required", "Добавьте материал для анализа")
    if max(len(comment), len(publication)) > _TEXT_LIMIT:
        raise ApiError(422, "task_text_too_large", "Текст материала превышает 40 000 символов")
    if len(attachments) > MAX_ATTACHMENTS:
        raise ApiError(422, "too_many_attachments", "Допускается до пяти вложений")
    if sum(len(file.data) for file in attachments) > storage.MAX_FILE_BYTES:
        raise ApiError(413, "file_too_large", "Общий размер вложений превышает 20 МБ")
    if any(not file.data for file in attachments):
        raise ApiError(422, "empty_file", "Вложение пустое")

    items: list[PreparedMaterial] = []
    inline: tuple[tuple[MaterialRole, str, str], ...] = (
        ("comment", "Анализируемый комментарий", comment),
        ("publication", "Исходная публикация", publication),
    )
    for role, title, value in inline:
        if value:
            items.append(
                PreparedMaterial(
                    TaskMaterial(
                        uuid4(), role, title, value, sha256(value.encode()).hexdigest(), "ok"
                    )
                )
            )

    for file in attachments:
        title = file.filename.replace(chr(92), "/").rsplit("/", 1)[-1][:480] or "Вложение"
        try:
            extracted = extract_upload(file.data, title)
        except UnsupportedFormat as exc:
            raise ApiError(415, "unsupported_format", str(exc)) from exc
        items.append(
            PreparedMaterial(
                TaskMaterial(
                    uuid4(),
                    "supplement",
                    title,
                    extracted.text,
                    sha256(file.data).hexdigest(),
                    extracted.status,
                    extracted.note,
                ),
                file,
                extracted.mime,
            )
        )
    return tuple(items)


def persist(db: Session, inputs: tuple[PreparedMaterial, ...]) -> tuple[TaskMaterial, ...]:
    items = []
    for item in inputs:
        material = item.material
        if item.file is not None:
            assert item.mime is not None
            stored = storage.put(db, item.file.data, item.mime)
            material = replace(material, file_id=stored.id)
        items.append(material)
    return tuple(items)


def preview_input(
    title: str, materials: tuple[TaskMaterial, ...], constraints: InputSchema | None = None
) -> PreviewInput | None:
    """Allocate the existing prompt budget across readable inputs and retain their roles."""
    labels = {"comment": "Комментарий", "publication": "Публикация", "supplement": "Дополнение"}
    readable = [item for item in materials if item.text.strip()]
    if not readable:
        return None
    schema = constraints or InputSchema()
    share = max(1, min(schema.max_material_chars, schema.max_total_chars // len(readable)))
    return PreviewInput(
        title=title,
        materials=tuple(
            Material(id=item.id, title=f"{labels[item.role]}: {item.title}", text=item.text[:share])
            for item in readable
        ),
    )
