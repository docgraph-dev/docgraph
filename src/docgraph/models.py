from datetime import date
from pydantic import BaseModel, Field


class DocMeta(BaseModel):
    title: str | None = None
    doc_type: str = "other"
    reference: str | None = None
    version_label: str | None = None
    issuing_org: str | None = None
    authors: list[str] = Field(default_factory=list)
    published: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    status: str | None = None
    classification: str | None = None
    supersedes: list[str] = Field(default_factory=list)
    topics: list[str] = Field(default_factory=list)


class Entity(BaseModel):
    name: str
    type: str


class Relation(BaseModel):
    subject: str
    predicate: str
    object: str
    evidence: str  # verbatim quote — mandatory


class ChunkExtraction(BaseModel):
    entities: list[Entity] = Field(default_factory=list)
    relations: list[Relation] = Field(default_factory=list)