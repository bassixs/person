"""Select approved dossier claims and matching knowledge excerpts for internal analysis."""

import re
from collections import Counter
from datetime import date
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import Text, column, func, literal_column, select, values
from sqlalchemy.orm import Session

from app.ai.paid_steps import PaidStepStopped
from app.deps import Principal
from app.errors import not_found
from app.models import KnowledgeItem, Topic, TopicVersion
from app.rbac import Perm
from app.services import semantic, topics
from app.topic_dossier import ClaimSource, safe_to_use

_STOP = frozenset(
    (
        "or это этот эта быть было были который которая которые также какой какая "
        "когда почему после очень можно нужно такой"
    ).split()
)

ContextStatus = Literal["ready", "no_topic", "topic_selection_required", "insufficient_evidence"]


class TopicReference(BaseModel):
    topic_id: UUID
    version_id: UUID
    content_hash: str
    title: str


class ClaimEvidence(BaseModel):
    claim_id: UUID
    text: str
    effective_status: str
    flag_id: UUID | None
    sources: list[ClaimSource]


class KnowledgeEvidence(BaseModel):
    item_id: UUID
    title: str
    content_hash: str
    url: str | None
    excerpt: str
    page: int | None
    match: str


class ContextSnapshot(BaseModel):
    status: ContextStatus
    as_of: date
    topic: TopicReference | None
    candidates: list[TopicReference]
    confirmed: list[ClaimEvidence]
    hypotheses: list[ClaimEvidence]
    contradictions: list[ClaimEvidence]
    unknown: list[str]
    unavailable_claims: list[ClaimEvidence]
    dossier_conflicts: list[str]
    knowledge: list[KnowledgeEvidence]
    semantic_used: bool


def search_terms(value: str) -> str:
    """Bound the query and pass only words, never input-provided search operators."""
    words = re.findall(r"[^\W\d_]{4,40}", value[:12_000].casefold())
    counts = Counter(word for word in words if word not in _STOP)
    return " OR ".join(f'"{word}"' for word, _ in counts.most_common(12))


def _reference(topic: Topic, version: TopicVersion) -> TopicReference:
    return TopicReference(
        topic_id=topic.id,
        version_id=version.id,
        content_hash=version.content_hash,
        title=topic.title,
    )


def require_access(p: Principal) -> None:
    if not (p.has(Perm.TOPIC_READ_ACTIVE) or p.has(Perm.TOPIC_READ_ALL)):
        p.require(Perm.TOPIC_READ_ACTIVE)


def approved_topics():
    return (
        select(Topic, TopicVersion)
        .join(TopicVersion, Topic.active_version_id == TopicVersion.id)
        .where(
            TopicVersion.topic_id == Topic.id,
            TopicVersion.state == "active",
            Topic.status.not_in(("archived", "suspended")),
        )
    )


def require_approved_topic(db: Session, topic_id: UUID) -> None:
    if db.execute(approved_topics().where(Topic.id == topic_id)).first() is None:
        raise not_found("Утверждённая тема")


def build(
    db: Session,
    p: Principal,
    *,
    content: str,
    today: date,
    selected_topic: UUID | None = None,
    use_semantic: bool = True,
) -> ContextSnapshot:
    require_access(p)
    query_text = search_terms(content)
    tsquery = func.websearch_to_tsquery("russian", query_text)
    vector = func.setweight(func.to_tsvector("russian", Topic.title), literal_column("'A'")).op(
        "||"
    )(func.to_tsvector("russian", func.coalesce(TopicVersion.dossier["summary"].as_string(), "")))
    available = approved_topics()
    if selected_topic is not None:
        row = db.execute(available.where(Topic.id == selected_topic)).one_or_none()
        if row is None:
            raise not_found("Утверждённая тема")
        candidates = [row]
    elif query_text:
        candidates = db.execute(
            available.where(vector.op("@@")(tsquery))
            .order_by(func.ts_rank_cd(vector, tsquery).desc(), Topic.id)
            .limit(5)
        ).all()
    else:
        candidates = []

    topic_ref = None
    confirmed: list[ClaimEvidence] = []
    hypotheses: list[ClaimEvidence] = []
    contradictions: list[ClaimEvidence] = []
    unknown: list[str] = []
    unavailable_claims: list[ClaimEvidence] = []
    dossier_conflicts: list[str] = []
    evidence: list[KnowledgeEvidence] = []
    used_semantic = False
    state: ContextStatus = "no_topic"
    if len(candidates) > 1:
        state = "topic_selection_required"
    if len(candidates) == 1:
        topic, version = candidates[0]
        topic_ref = _reference(topic, version)
        dossier = topics.dossier_of(version)
        flags = topics.current_flags(db, topic.id)
        claims = topics.effective_claims(dossier, flags, today)
        source_ids = {
            source.knowledge_item_id
            for claim, _, _ in claims
            for source in claim.sources
            if source.knowledge_item_id is not None
        }
        available_sources = (
            set(
                db.scalars(
                    select(KnowledgeItem.id).where(
                        KnowledgeItem.id.in_(source_ids), KnowledgeItem.archived_at.is_(None)
                    )
                )
            )
            if source_ids and p.has(Perm.KNOWLEDGE_READ)
            else set()
        )
        # Compare lexemes with PostgreSQL's configured morphology in a single query.
        passages = [(str(claim.id), claim.text) for claim, _, _ in claims]
        passages += [(f"unknown:{i}", text) for i, text in enumerate(dossier.unknowns)]
        passages += [(f"conflict:{i}", text) for i, text in enumerate(dossier.conflicts)]
        if query_text and passages:
            rows = (
                values(column("claim_id", Text), column("claim_text", Text))
                .data(passages)
                .alias("claim_texts")
            )
            matched = set(
                db.scalars(
                    select(rows.c.claim_id).where(
                        func.to_tsvector("russian", rows.c.claim_text).op("@@")(tsquery)
                    )
                )
            )
        else:
            matched = set()
        unknown.extend(text for i, text in enumerate(dossier.unknowns) if f"unknown:{i}" in matched)
        dossier_conflicts.extend(
            text for i, text in enumerate(dossier.conflicts) if f"conflict:{i}" in matched
        )
        for claim, status, flag in claims:
            if str(claim.id) not in matched:
                continue
            entry = ClaimEvidence(
                claim_id=claim.id,
                text=claim.text,
                effective_status=status,
                flag_id=flag.id if flag else None,
                sources=[
                    source
                    for source in claim.sources
                    if source.knowledge_item_id is None
                    or source.knowledge_item_id in available_sources
                ],
            )
            if safe_to_use(status) and any(source.is_concrete for source in entry.sources):
                confirmed.append(entry)
            elif status in {"disputed", "refuted"}:
                contradictions.append(entry)
            elif status == "unverified":
                hypotheses.append(entry)
            else:
                unavailable_claims.append(entry)
                unknown.append(claim.text)
        if confirmed:
            state = "ready"
        else:
            state = "insufficient_evidence"

    if query_text and p.has(Perm.KNOWLEDGE_READ):
        linked = (
            semantic.hybrid_search(
                db, query_text, topic_id=topic_ref.topic_id, layer="topic", limit=4, semantic=False
            )[0]
            if topic_ref is not None
            else []
        )
        hits, used_semantic = semantic.hybrid_search(
            db,
            query_text,
            layer="global",
            limit=8,
            semantic=use_semantic,
            semantic_query=content[:3000],
        )
        evidence = [
            KnowledgeEvidence(
                item_id=hit.item.id,
                title=hit.item.title,
                content_hash=sha256(hit.item.text.encode()).hexdigest(),
                url=hit.item.final_url or hit.item.url,
                excerpt=hit.excerpt,
                page=hit.page,
                match=hit.match,
            )
            for hit in (*linked, *hits[: 8 - len(linked)])
            if hit.excerpt.strip()
        ]
    return ContextSnapshot(
        status=state,
        as_of=today,
        topic=topic_ref,
        candidates=[_reference(topic, version) for topic, version in candidates],
        confirmed=confirmed,
        hypotheses=hypotheses,
        contradictions=contradictions,
        unknown=unknown,
        unavailable_claims=unavailable_claims,
        dossier_conflicts=dossier_conflicts,
        knowledge=evidence,
        semantic_used=used_semantic,
    )


def visible_snapshot(db: Session, p: Principal, snapshot: ContextSnapshot) -> ContextSnapshot:
    """Filter historical references using the current reader's permissions."""
    require_access(p)
    current_versions = dict(
        db.execute(
            approved_topics()
            .with_only_columns(Topic.id, TopicVersion.id)
            .where(Topic.id.in_([ref.topic_id for ref in snapshot.candidates]))
        )
        .tuples()
        .all()
    )

    def visible(ref: TopicReference) -> bool:
        active = current_versions.get(ref.topic_id)
        return active is not None and (active == ref.version_id or p.has(Perm.TOPIC_READ_ALL))

    snapshot.candidates = [ref for ref in snapshot.candidates if visible(ref)]
    if snapshot.topic is not None and not visible(snapshot.topic):
        snapshot.topic = None
        snapshot.unavailable_claims = []
        snapshot.dossier_conflicts = []
        snapshot.status = "no_topic"
        snapshot.confirmed, snapshot.hypotheses, snapshot.contradictions, snapshot.unknown = (
            [],
            [],
            [],
            [],
        )
    ids = {evidence.item_id for evidence in snapshot.knowledge}
    for claim in (
        *snapshot.confirmed,
        *snapshot.hypotheses,
        *snapshot.contradictions,
        *snapshot.unavailable_claims,
    ):
        ids.update(source.knowledge_item_id for source in claim.sources if source.knowledge_item_id)
    readable = (
        set(
            db.scalars(
                select(KnowledgeItem.id).where(
                    KnowledgeItem.id.in_(ids), KnowledgeItem.archived_at.is_(None)
                )
            )
        )
        if ids and p.has(Perm.KNOWLEDGE_READ)
        else set()
    )
    snapshot.knowledge = [item for item in snapshot.knowledge if item.item_id in readable]
    for claim in (
        *snapshot.confirmed,
        *snapshot.hypotheses,
        *snapshot.contradictions,
        *snapshot.unavailable_claims,
    ):
        claim.sources = [
            source
            for source in claim.sources
            if source.knowledge_item_id is None or source.knowledge_item_id in readable
        ]
    snapshot.confirmed = [
        claim for claim in snapshot.confirmed if any(source.is_concrete for source in claim.sources)
    ]
    if snapshot.status == "ready" and not snapshot.confirmed:
        snapshot.status = "insufficient_evidence"
    if snapshot.status == "topic_selection_required" and not snapshot.candidates:
        snapshot.status = "no_topic"
    return snapshot


def require_current_snapshot(
    db: Session, p: Principal, snapshot: ContextSnapshot, *, lock: bool = False
) -> None:
    """A previously staged context may be reused only while its evidence is still current."""
    if visible_snapshot(db, p, snapshot.model_copy(deep=True)) != snapshot:
        raise PaidStepStopped("input_changed")
    if snapshot.topic is not None:
        stmt = approved_topics().where(Topic.id == snapshot.topic.topic_id)
        if lock:
            stmt = stmt.with_for_update(read=True, of=Topic)
        row = db.execute(stmt).one_or_none()
        if row is None:
            raise PaidStepStopped("input_changed")
        topic, version = row
        if _reference(topic, version) != snapshot.topic:
            raise PaidStepStopped("input_changed")
        from app.job_queue import db_now

        current = {
            claim.id: (state, flag.id if flag else None)
            for claim, state, flag in topics.effective_claims(
                topics.dossier_of(version), topics.current_flags(db, topic.id), db_now(db).date()
            )
        }
        for item in (
            *snapshot.confirmed,
            *snapshot.hypotheses,
            *snapshot.contradictions,
            *snapshot.unavailable_claims,
        ):
            if current.get(item.claim_id) != (item.effective_status, item.flag_id):
                raise PaidStepStopped("input_changed")

    expected = {item.item_id: item.content_hash for item in snapshot.knowledge}
    if expected:
        stmt = (
            select(KnowledgeItem.id, KnowledgeItem.text)
            .where(KnowledgeItem.id.in_(expected), KnowledgeItem.archived_at.is_(None))
            .order_by(KnowledgeItem.id)
        )
        if lock:
            stmt = stmt.with_for_update(read=True, of=KnowledgeItem)
        if {
            item_id: sha256(text.encode()).hexdigest() for item_id, text in db.execute(stmt)
        } != expected:
            raise PaidStepStopped("input_changed")
