"""Generation models. Phase 1a covers `type == "text"` (LinkedIn posts);
`card` is added in Phase 1b. Each generation snapshots its retrieval so the
debug panel survives later asset deletes/re-ingests (DATA_MODEL.md)."""
from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator

_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


class GenerationType(str, Enum):
    text = "text"
    card = "card"
    document = "document"
    post_pack = "post_pack"  # Phase 3: a LinkedIn post caption + a matching card


class GenerationStatus(str, Enum):
    complete = "complete"
    error = "error"


class Tone(str, Enum):
    default = "default"
    confident = "confident"
    warm = "warm"
    technical = "technical"
    provocative = "provocative"


class Length(str, Enum):
    short = "short"
    medium = "medium"
    long = "long"


class CardTemplate(str, Enum):
    """The three card archetypes (DESIGN §4 template picker). The user picks one
    explicitly: there is no auto-select."""

    photo_led = "photo-led"
    statement = "statement"
    quote = "quote"


class DocumentArchetype(str, Enum):
    """Document archetypes (Phase 2). One-pager drives the .docx + PDF (slice 2a);
    short-deck drives the .pptx (slice 2b). One shared `DocumentModel` renders to
    every format, so the formats match by construction."""

    one_pager = "one-pager"
    short_deck = "short-deck"


class TextGenerateRequest(BaseModel):
    brief: str = Field(min_length=3, max_length=2000)
    tone: Tone = Tone.default
    length: Length = Length.medium


class CardGenerateRequest(BaseModel):
    brief: str = Field(min_length=3, max_length=2000)
    template_id: CardTemplate = CardTemplate.photo_led
    tone: Tone = Tone.default


class DocumentGenerateRequest(BaseModel):
    brief: str = Field(min_length=3, max_length=2000)
    archetype: DocumentArchetype = DocumentArchetype.one_pager
    tone: Tone = Tone.default


class PostPackGenerateRequest(BaseModel):
    """Phase 3, the "LinkedIn Post" objective: one brief yields the post caption
    AND a matching photo-led card, built together from one retrieval."""

    brief: str = Field(min_length=3, max_length=2000)
    tone: Tone = Tone.default
    template_id: CardTemplate = CardTemplate.photo_led


class TextOutput(BaseModel):
    post_text: str
    hashtags: list[str] = Field(default_factory=list)
    char_count: int = 0


class CardFields(BaseModel):
    """The structured card copy, obtained via structured output (not parsed from
    the stream: ARCHITECTURE gotcha #8)."""

    eyebrow: str = ""
    headline: str = ""
    body: str = ""
    cta: str = ""
    hashtag: str = ""


# Where a card image may point. An Unsplash photo is shown from Unsplash's image CDNs (the
# same hosts the CSP's img-src allows); an upload is an app-relative, auth-gated path. The
# client and the CSP already refuse anything else; this keeps a stored card from holding a
# `javascript:` or third-party tracking URL in the first place.
UNSPLASH_IMAGE_HOSTS = frozenset({"images.unsplash.com", "plus.unsplash.com"})
UNSPLASH_LINK_HOST = "unsplash.com"
UPLOAD_URL_PREFIX = "/api/workspaces/"


def _is_https_on(url: str, hosts: frozenset[str]) -> bool:
    """https on one of `hosts`, read the same way a browser would: a backslash or a
    `user@` before the host makes Python and browsers disagree on the host, so both are
    refused. (An `@` in the path, as in an Unsplash profile link, is fine.)"""
    if "\\" in url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    try:
        port = parts.port
    except ValueError:  # a port that isn't a number
        return False
    return (
        parts.scheme == "https"
        and parts.username is None
        and parts.password is None
        and port in (None, 443)  # the CSP's host sources allow only the default port
        and parts.hostname in hosts
    )


def is_plain_path(path: str) -> bool:
    """No `.` or `..` segments, no percent-encoding, no backslashes, no empty segments: a
    path that means exactly what its prefix says, so a prefix check on it can be trusted."""
    if "%" in path or "\\" in path:
        return False
    return all(seg not in ("", ".", "..") for seg in path.strip("/").split("/"))


def _is_app_path(url: str) -> bool:
    """An app-relative path under the upload prefix: no scheme, no host, and plain."""
    parts = urlsplit(url)
    return (
        not parts.scheme
        and not parts.netloc
        and url.startswith(UPLOAD_URL_PREFIX)
        and is_plain_path(url)
    )


class ImageAttribution(BaseModel):
    """Required when an image's source is Unsplash: rendered on the card AND in
    the picker (license requirement, ARCHITECTURE gotcha #4)."""

    author: str
    author_url: str
    source_url: str

    @field_validator("author_url", "source_url")
    @classmethod
    def _unsplash_link(cls, v: str) -> str:
        if not _is_https_on(v, frozenset({UNSPLASH_LINK_HOST})):
            raise ValueError("attribution links must be https://unsplash.com links")
        return v


class CardImage(BaseModel):
    source: Literal["unsplash", "upload"]
    url: str | None = None
    storage_key: str | None = None
    unsplash_id: str | None = None
    attribution: ImageAttribution | None = None  # required when source == "unsplash"

    @model_validator(mode="after")
    def _url_matches_source(self) -> CardImage:
        # An upload's storage key and URL must also be this workspace's; the PATCH route
        # checks that, since it has the workspace.
        if self.source == "unsplash":
            if not self.url or not _is_https_on(self.url, UNSPLASH_IMAGE_HOSTS):
                raise ValueError("an Unsplash image must be an https Unsplash CDN URL")
            if self.attribution is None:
                raise ValueError("an Unsplash image needs its attribution")
            if self.storage_key is not None:
                # A key would keep some upload from being deleted while the card shows a photo.
                raise ValueError("an Unsplash image has no storage key")
        else:
            if not self.url or not _is_app_path(self.url):
                raise ValueError("an uploaded image must use its app URL")
            if self.attribution is not None or self.unsplash_id is not None:
                # The card would show a photo credit for a picture Unsplash never supplied.
                raise ValueError("an uploaded image has no Unsplash attribution or id")
        return self


class CardOutput(BaseModel):
    template_id: CardTemplate = CardTemplate.photo_led
    fields: CardFields = Field(default_factory=CardFields)
    image: CardImage | None = None
    suggested_keywords: list[str] = Field(default_factory=list)
    # Phase 1.5: which brand-palette color this card uses as its accent. Null =
    # fall back to the brand's default accent role. Validated against the
    # workspace palette in the PATCH route (membership needs the workspace).
    accent_hex: str | None = None


class PostPackOutput(BaseModel):
    """Persisted `output` when `type == "post_pack"`: the LinkedIn caption (same
    shape as `TextOutput`) plus the matching card (same shape as `CardOutput`).
    The card's image is attached later via PATCH, which targets `output.card`
    for a post_pack (the card is nested), not the top-level output."""

    post_text: str = ""
    hashtags: list[str] = Field(default_factory=list)
    char_count: int = 0
    card: CardOutput = Field(default_factory=CardOutput)


class DocumentSection(BaseModel):
    """One section of a document: a heading, a prose body, and optional bullets.
    Bounded in length/count when shaped server-side so a runaway model response
    can't balloon the built file (ARCHITECTURE gotcha #9)."""

    heading: str = ""
    body: str = ""
    bullets: list[str] = Field(default_factory=list)


class DocumentModel(BaseModel):
    """The single structured source of truth a document is rendered from. The
    same model drives the .docx and the PDF (and, in slice 2b, the .pptx), so the
    formats match by construction: there is no docx→PDF conversion."""

    archetype: DocumentArchetype = DocumentArchetype.one_pager
    title: str = ""
    eyebrow: str = ""
    lede: str = ""
    sections: list[DocumentSection] = Field(default_factory=list)
    footer: str = ""


class DocumentFormatRef(BaseModel):
    """Pointer to a built file in storage. The key is server-derived
    (`build_document_key`), never client-supplied."""

    storage_key: str


class DocumentOutput(BaseModel):
    """Persisted `output` when `type == "document"`: the structured model plus a
    per-format map of storage keys (`docx`/`pdf`; `pptx` added in slice 2b). The
    files are downloaded through an auth-gated route, never served by raw key."""

    document: DocumentModel = Field(default_factory=DocumentModel)
    formats: dict[str, DocumentFormatRef] = Field(default_factory=dict)


class GenerationUpdate(BaseModel):
    """Partial update applied to a card generation's `output`. Phase 1b attaches
    the selected image; Phase 1.5 adds inline field/template edits + the per-card
    accent. Every field is client-side customization: no `/generate` call. An
    explicit `image: null` clears the image; other nulls are ignored."""

    template_id: CardTemplate | None = None
    fields: CardFields | None = None
    image: CardImage | None = None
    accent_hex: str | None = None

    @field_validator("accent_hex")
    @classmethod
    def _valid_hex(cls, v: str | None) -> str | None:
        # Shape-check only here; palette membership is enforced in the route,
        # which has the workspace's brand colors.
        if v is not None and not _HEX_RE.match(v):
            raise ValueError("accent_hex must be a hex color like #1C3A2E")
        return v


class RetrievalMetaItem(BaseModel):
    """Per-chunk snapshot for the retrieval debug panel."""

    chunk_id: str
    asset_id: str
    filename: str
    asset_kind: str
    score: float
    preview: str  # ~240 chars of the matched text
    chunk_index: int
    page: int | None = None
    pinned: bool = False  # always-injected brand fundamental (voice/pillars)


class GenerationResponse(BaseModel):
    id: str
    workspace_id: str
    owner_id: str
    type: GenerationType
    brief: str
    status: GenerationStatus
    output: dict[str, Any]  # discriminated by `type`; TextOutput for text
    retrieved_chunk_ids: list[str] = Field(default_factory=list)
    retrieval_meta: list[RetrievalMetaItem] = Field(default_factory=list)
    model: str
    embedding_query_model: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # A ready-made example: readable by everyone, edited or deleted by no one. A visitor's
    # session ID and expiry stay on the document and are never returned.
    is_example: bool = False


# The ready-made examples, in display order (seed/fixtures/examples.json must match).
EXAMPLE_KEYS = ("text-post", "card", "post-pack", "document")


class GenerationPage(BaseModel):
    items: list[GenerationResponse]
    next_offset: int | None = None


class GenerationCount(BaseModel):
    count: int
