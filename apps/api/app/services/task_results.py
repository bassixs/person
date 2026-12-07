"""Build a checked editorial draft from immutable task evidence."""

from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.ai import persona_analyst, task_editor
from app.ai.skill_registry import PreviewInput, RunResult, RunSnapshot
from app.errors import ApiError
from app.services import skills, task_context, task_materials

OutputStatus = Literal[
    "done",
    "insufficient_evidence",
    "topic_selection_required",
    "no_readable_material",
    "model_unavailable",
    "context_no_longer_current",
]


class Plan(BaseModel):
    editor: RunSnapshot
    checker: RunSnapshot


class Excerpt(BaseModel):
    ref: str
    material_id: UUID
    text: str
    text_sha256: str
    truncated: bool


class VerifiedRecord(BaseModel):
    ref: str
    evidence: task_context.ClaimEvidence


class Variant(BaseModel):
    style: task_editor.Style
    text: str
    confirmed_refs: list[str]
    generated_by: Literal["ai"] = "ai"
    publication_status: Literal["editorial_review_required"] = "editorial_review_required"
    public_author: str | None = None


class Warning(BaseModel):
    code: Literal[
        "ambiguous_topic",
        "insufficient_evidence",
        "source_conflict",
        "unverified_information",
        "checker_rejected_record",
        "unreadable_material",
        "model_unavailable",
        "partial_material",
    ]
    claim_ids: list[UUID] = []


class Output(BaseModel):
    rules_version: str
    context_digest: str
    input_digest: str
    requested_by_id: UUID
    skills: list[task_editor.SkillTrace]
    short_understanding: list[Excerpt]
    questions: list[str]
    gaps: list[str]
    confirmed: list[VerifiedRecord]
    variants: list[Variant]
    warnings: list[Warning]
    review: list[task_editor.Judgement]


def snapshot(db: Session) -> Plan | None:
    try:
        return Plan(
            editor=skills.snapshot_for(db, task_editor.EDITOR, None),
            checker=skills.snapshot_for(db, task_editor.CHECKER, None),
        )
    except ApiError as exc:
        if exc.code != "llm_not_configured":
            raise
        return None


def preview_input(
    title: str, inputs: tuple[task_materials.TaskMaterial, ...], plan: Plan | None
) -> PreviewInput | None:
    if plan is None:
        return task_materials.preview_input(title, inputs)
    editor = plan.editor.definition.input_schema
    checker = plan.checker.definition.input_schema
    constraints = editor.model_copy(
        update={
            "max_material_chars": min(editor.max_material_chars, checker.max_material_chars),
            "max_total_chars": min(editor.max_total_chars, checker.max_total_chars),
        }
    )
    preview = task_materials.preview_input(title, inputs, constraints)
    if preview is not None:
        editor.validate_input(preview)
        checker.validate_input(preview)
    return preview


def _excerpts(
    preview: PreviewInput | None,
    bound: int,
    material_lengths: dict[UUID, int],
) -> dict[str, Excerpt]:
    if preview is None:
        return {}
    result = {}
    for index, material in enumerate(preview.materials, 1):
        ref = f"M{index}"
        text = material.text.strip()
        snippet = text[: min(900, bound)]
        if not snippet:
            continue
        result[ref] = Excerpt(
            ref=ref,
            material_id=material.id,
            text=snippet,
            text_sha256=sha256(snippet.encode()).hexdigest(),
            truncated=len(snippet) < material_lengths[material.id],
        )
    return result


def _variant(
    selection: task_editor.VariantSelection, verified: dict[str, VerifiedRecord]
) -> Variant | None:
    # Reject the complete variant if the independent checker rejected a dependency.
    if not set(selection.claims) <= verified.keys():
        return None
    sentences = [f"{verified[ref].evidence.text} [{ref}]" for ref in selection.claims]
    text = (
        "\n".join(f"• {sentence}" for sentence in sentences)
        if selection.style == "detailed"
        else " ".join(sentences)
    )
    return Variant(style=selection.style, text=text, confirmed_refs=selection.claims)


def build(
    plan: Plan | None,
    task_id: UUID,
    actor_id: UUID,
    preview: PreviewInput | None,
    context: task_context.ContextSnapshot,
    analysis: RunResult | None,
    perspectives: persona_analyst.Result | None,
    material_lengths: dict[UUID, int],
    *,
    topic_selected_explicitly: bool,
) -> tuple[OutputStatus, Output]:
    from app.jobs import digest

    bound = plan.editor.definition.output_schema.max_summary_chars if plan else 900
    excerpts = _excerpts(preview, bound, material_lengths)
    originals = {ref: excerpt.text for ref, excerpt in excerpts.items()}
    confirmed = {
        f"C{index}": VerifiedRecord(ref=f"C{index}", evidence=item)
        for index, item in enumerate(context.confirmed[:8], 1)
    }
    approved_topic: dict[str, str | bool] | None = (
        {"title": context.topic.title, "selected_explicitly": topic_selected_explicitly}
        if context.topic is not None
        else None
    )
    # Preserve complete citations in the result, while bounding the provider's context.
    records = {ref: item.evidence.text for ref, item in confirmed.items()}
    review_payload = {}
    for ref, item in confirmed.items():
        concrete = sorted(
            (source for source in item.evidence.sources if source.is_concrete),
            key=lambda source: not bool(source.quote),
        )
        review_payload[ref] = {
            "text": item.evidence.text,
            "sources": [
                {
                    "title": source.title[:200],
                    "url": source.url,
                    "knowledge_item_id": str(source.knowledge_item_id)
                    if source.knowledge_item_id
                    else None,
                    "quote": source.quote[:600] if source.quote else None,
                    "location": source.location,
                }
                for source in concrete[:2]
            ],
        }
    caveats = [
        item.text[:1000] for item in (*context.contradictions[:6], *context.unavailable_claims[:4])
    ] + [text[:1000] for text in context.dossier_conflicts[:6]]
    if analysis is not None:
        caveats += [item.text[:1000] for item in analysis.card.conflicts[:6]]

    trace: list[task_editor.SkillTrace] = []
    review: list[task_editor.Judgement] = []
    variants: list[Variant] = []
    supported: dict[str, VerifiedRecord] = {}
    understanding = list(excerpts.values())[:1]
    questions: list[persona_analyst.Focus] = []
    gaps: list[persona_analyst.Focus] = []
    warnings: list[Warning] = []
    conflict_ids = [item.claim_id for item in context.contradictions]
    truncated = [ref for ref, item in excerpts.items() if item.truncated]

    status: OutputStatus
    if not excerpts:
        status = "no_readable_material"
        warnings.append(Warning(code="unreadable_material"))
    elif context.status == "topic_selection_required":
        status = "topic_selection_required"
        warnings.append(Warning(code="ambiguous_topic"))
    elif not confirmed:
        status = "insufficient_evidence"
        questions.extend(("timing", "responsibility"))
    elif plan is None:
        status = "model_unavailable"
        warnings.append(Warning(code="model_unavailable"))
    else:
        selection, editor = task_editor.select(plan.editor, task_id, originals, records)
        trace.append(editor)
        understanding = [excerpts[ref] for ref in selection.summary]
        questions.extend(selection.question_focuses)
        gaps.extend(selection.gap_focuses)
        if review_payload:
            judgement, checker = task_editor.verify(
                plan.checker,
                task_id,
                originals,
                review_payload,
                caveats,
                truncated,
                approved_topic=approved_topic,
            )
            trace.append(checker)
            review = judgement.judgements
            supported = {
                item.ref: confirmed[item.ref] for item in review if item.verdict == "supported"
            }
            rejected = [
                confirmed[item.ref].evidence.claim_id
                for item in review
                if item.ref not in supported
            ]
            if rejected:
                warnings.append(Warning(code="checker_rejected_record", claim_ids=rejected))
            conflict_ids.extend(
                confirmed[item.ref].evidence.claim_id
                for item in review
                if item.verdict == "conflict"
            )
            variants = [
                candidate
                for selected in selection.variants
                if (candidate := _variant(selected, supported)) is not None
            ]
        status = "done" if variants else "insufficient_evidence"

    if perspectives is not None:
        for perspective in perspectives.perspectives:
            questions.extend(item.focus for item in perspective.attention)
            gaps.extend(item.focus for item in perspective.attention if item.information_gap)
    if status != "done":
        warnings.append(Warning(code="insufficient_evidence"))
        gaps.append("evidence")
    if conflict_ids or context.dossier_conflicts or (analysis and analysis.card.conflicts):
        warnings.append(Warning(code="source_conflict", claim_ids=conflict_ids))
    if context.hypotheses or context.unknown or (analysis and analysis.card.unverified_claims):
        warnings.append(Warning(code="unverified_information"))
    if truncated:
        warnings.append(Warning(code="partial_material"))
    if not questions:
        questions.append("evidence")
    return status, Output(
        rules_version=task_editor.RULES_VERSION,
        context_digest=digest(context.model_dump(mode="json")),
        input_digest=digest(
            {
                "original_excerpts": [item.model_dump(mode="json") for item in excerpts.values()],
                "confirmed_records": review_payload,
                "approved_topic": approved_topic,
                "context_caveats": caveats,
                "perspective_digest": digest(perspectives.model_dump(mode="json"))
                if perspectives
                else None,
            }
        ),
        requested_by_id=actor_id,
        skills=trace,
        short_understanding=understanding,
        questions=[persona_analyst.QUESTIONS[x] for x in dict.fromkeys(questions)],
        gaps=[persona_analyst.GAPS[x] for x in dict.fromkeys(gaps)],
        confirmed=list(supported.values()),
        variants=variants,
        warnings=warnings,
        review=review,
    )
