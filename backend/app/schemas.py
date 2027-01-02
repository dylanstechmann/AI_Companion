"""
AI Companion – Pydantic Schemas
================================
Request / response models shared across routers and services. Every field
carries explicit types and constraints so FastAPI validates inputs cleanly
and generates accurate OpenAPI schemas.
"""

from __future__ import annotations

from datetime import datetime
import re
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

_DATA_IMAGE_URI_RE = re.compile(
    r"^data:image/(png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=\s]+$",
    re.IGNORECASE,
)
_EMAIL_FORBIDDEN_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\s,;<>\"\\:]")


def validate_single_email(value: str, *, lowercase: bool = False) -> str:
    """Validate and normalize a single email address, blocking header-injection characters."""
    if not isinstance(value, str):
        raise ValueError("Invalid email address.")
    cleaned = value.strip()
    if lowercase:
        cleaned = cleaned.lower()
    if not cleaned or len(cleaned) > 320 or _EMAIL_FORBIDDEN_CHARS_RE.search(cleaned):
        raise ValueError("Invalid email address.")
    if cleaned.count("@") != 1:
        raise ValueError("Invalid email address.")
    local, domain = cleaned.split("@", 1)
    if (
        not local
        or "." not in domain
        or domain.startswith(".")
        or domain.endswith(".")
        or ".." in domain
    ):
        raise ValueError("Invalid email address.")
    return cleaned


def _validate_non_empty_text(value: Optional[str], field_label: str) -> Optional[str]:
    """Strip surrounding whitespace and reject blank strings."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_label} cannot be blank.")
    return cleaned


# ---------------------------------------------------------------------------
# Generic / Shared
# ---------------------------------------------------------------------------

class DetailResponse(BaseModel):
    detail: str


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=320)
    password: str = Field(..., min_length=8, max_length=128)
    display_name: Optional[str] = Field("", max_length=100)

    @field_validator("display_name", mode="before")
    @classmethod
    def coerce_display_name(cls, value: object) -> object:
        if value is None:
            return ""
        return value

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return validate_single_email(value, lowercase=True)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=1, max_length=320)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=1, max_length=4096)


class AuthOptionsResponse(BaseModel):
    registration_enabled: bool
    demo_enabled: bool


class AuthUserResponse(BaseModel):
    id: int
    email: str
    display_name: Optional[str] = ""
    created_at: Optional[datetime | str] = None
    is_active: bool | int = True

    @field_validator("display_name", mode="before")
    @classmethod
    def coerce_display_name(cls, value: object) -> object:
        if value is None:
            return ""
        return value


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    user: AuthUserResponse


class MeResponse(BaseModel):
    user: AuthUserResponse


# ---------------------------------------------------------------------------
# Characters
# ---------------------------------------------------------------------------

class RelationshipResponse(BaseModel):
    """Per-account companion affection and streak snapshot for a character."""
    affection_score: int = Field(0, ge=0, le=100)
    affection_level: int = Field(1, ge=1, le=5)
    affection_label: str = "Acquaintance"
    next_level_score: Optional[int] = Field(20, ge=0, le=100)
    streak_days: int = Field(0, ge=0)
    interaction_count: int = Field(0, ge=0)
    last_interaction_at: Optional[datetime] = None
    level_perk: str = "Getting acquainted"


# A leading "~" marks an OpenRouter alias that follows a model family's newest release.
_MODEL_OVERRIDE_RE = re.compile(r"^~?[A-Za-z0-9._-]+/[A-Za-z0-9._:@/-]{1,120}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _validate_voice_id(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) > 128 or _CONTROL_CHAR_RE.search(cleaned):
        raise ValueError("Invalid voice identifier.")
    return cleaned


def _validate_model_override(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) > 128 or ".." in cleaned or not _MODEL_OVERRIDE_RE.match(cleaned):
        raise ValueError("Model override must look like 'provider/model-name'.")
    return cleaned


def _validate_starter_prompts(value: Optional[list[str]]) -> Optional[list[str]]:
    if value is None:
        return None
    if len(value) > 50:
        raise ValueError("Too many starter prompt lines submitted.")
    cleaned: list[str] = []
    for item in value:
        if len(item) > 500:
            raise ValueError("Each starter prompt must be 120 characters or fewer.")
        # The editor keeps one prompt per line, so a prompt cannot contain a line break.
        text = " ".join(item.split())
        if not text:
            continue
        if len(text) > 120:
            raise ValueError("Each starter prompt must be 120 characters or fewer.")
        cleaned.append(text)
    if len(cleaned) > 6:
        raise ValueError("At most 6 starter prompts are allowed.")
    return cleaned


class CharacterCreate(BaseModel):
    """Payload for creating a new character."""
    name: str = Field(..., min_length=1, max_length=100)
    description: str = Field("", max_length=500)
    system_prompt: str = Field(..., min_length=1, max_length=20_000)
    avatar_url: Optional[str] = Field(None, max_length=500)
    appearance_description: Optional[str] = Field(
        None,
        max_length=2000,
        description="Describe what this character should look like for AI avatar generation.",
    )
    avatar_3d_url: Optional[str] = Field(None, max_length=500)
    companion_mode: bool = Field(
        False,
        description="Opt-in companion mode that tracks affection progression per account.",
    )
    voice_id: str = Field(
        "",
        max_length=128,
        description="Optional per-character TTS voice override (empty uses global Settings voice).",
    )
    model_override: str = Field(
        "",
        max_length=128,
        description="Optional OpenRouter model ID override for this character (e.g. 'provider/model').",
    )
    greeting: str = Field(
        "",
        max_length=1000,
        description="Optional opening greeting displayed before the first message.",
    )
    starter_prompts: list[str] = Field(
        default_factory=list,
        description="Optional list of up to 6 quick-action prompt chips for this character.",
    )

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str) -> str:
        return _validate_non_empty_text(value, "Name") or ""

    @field_validator("system_prompt")
    @classmethod
    def check_system_prompt(cls, value: str) -> str:
        return _validate_non_empty_text(value, "System prompt") or ""

    @field_validator("voice_id")
    @classmethod
    def check_voice_id(cls, value: str) -> str:
        return _validate_voice_id(value) or ""

    @field_validator("model_override")
    @classmethod
    def check_model_override(cls, value: str) -> str:
        return _validate_model_override(value) or ""

    @field_validator("greeting")
    @classmethod
    def check_greeting(cls, value: str) -> str:
        return value.strip()

    @field_validator("starter_prompts")
    @classmethod
    def check_starter_prompts(cls, value: list[str]) -> list[str]:
        return _validate_starter_prompts(value) or []


class CharacterUpdate(BaseModel):
    """Payload for updating an existing character (all fields optional)."""
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    description: Optional[str] = Field(None, max_length=500)
    system_prompt: Optional[str] = Field(None, min_length=1, max_length=20_000)
    avatar_url: Optional[str] = Field(None, max_length=500)
    appearance_description: Optional[str] = Field(
        None,
        max_length=2000,
        description="Describe what this character should look like for AI avatar generation.",
    )
    avatar_3d_url: Optional[str] = Field(None, max_length=500)
    companion_mode: Optional[bool] = Field(
        None,
        description="Toggle opt-in companion affection progression for this character.",
    )
    voice_id: Optional[str] = Field(
        None,
        max_length=128,
        description="Optional per-character TTS voice override (empty clears override).",
    )
    model_override: Optional[str] = Field(
        None,
        max_length=128,
        description="Optional OpenRouter model ID override (empty clears override).",
    )
    greeting: Optional[str] = Field(
        None,
        max_length=1000,
        description="Optional opening greeting displayed before the first message.",
    )
    starter_prompts: Optional[list[str]] = Field(
        None,
        description="Optional list of up to 6 quick-action prompt chips.",
    )

    @field_validator("name")
    @classmethod
    def check_name(cls, value: Optional[str]) -> Optional[str]:
        return _validate_non_empty_text(value, "Name")

    @field_validator("system_prompt")
    @classmethod
    def check_system_prompt(cls, value: Optional[str]) -> Optional[str]:
        return _validate_non_empty_text(value, "System prompt")

    @field_validator("voice_id")
    @classmethod
    def check_voice_id(cls, value: Optional[str]) -> Optional[str]:
        return _validate_voice_id(value)

    @field_validator("model_override")
    @classmethod
    def check_model_override(cls, value: Optional[str]) -> Optional[str]:
        return _validate_model_override(value)

    @field_validator("greeting")
    @classmethod
    def check_greeting(cls, value: Optional[str]) -> Optional[str]:
        return value.strip() if value is not None else None

    @field_validator("starter_prompts")
    @classmethod
    def check_starter_prompts(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        return _validate_starter_prompts(value)


class CharacterResponse(BaseModel):
    """Serialised character returned by the API."""
    id: int
    name: str
    description: str
    system_prompt: str
    is_default: bool
    created_at: datetime
    avatar_url: Optional[str] = None
    appearance_description: Optional[str] = None
    avatar_3d_url: Optional[str] = None
    companion_mode: bool = False
    voice_id: str = ""
    model_override: str = ""
    greeting: str = ""
    starter_prompts: list[str] = Field(default_factory=list)
    relationship: Optional[RelationshipResponse] = None


class AvatarGenerateResponse(BaseModel):
    avatar_url: str


class Avatar3DGenerateRequest(BaseModel):
    """Optional body for the 3D avatar generation endpoint."""
    description: Optional[str] = Field(
        None,
        max_length=2000,
        description="Appearance description. Defaults to the character's appearance_description.",
    )
    gender: Optional[Literal["male", "female"]] = Field(
        None,
        description="'male' or 'female'. Auto-detected from the description if omitted.",
    )

    @field_validator("gender", mode="before")
    @classmethod
    def normalize_gender(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip().lower()
            return cleaned or None
        return value


class Avatar3DGenerateResponse(BaseModel):
    avatar_url: str
    thumbnail_url: str
    avatar_id: str


# ---------------------------------------------------------------------------
# Chat / Messages
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    """Body sent by the frontend to initiate a chat completion."""
    character_id: int
    message: str = Field(..., min_length=1, max_length=32_000)
    stream_format: Literal["legacy", "json"] = Field(
        "json",
        description="SSE text framing. 'json' is the default; 'legacy' opts into newline-safe raw text for older clients.",
    )
    image: Optional[str] = Field(
        None,
        max_length=14_000_000,
        description="Optional image URL (/api/uploads/... or https://...) or base64 data URI (PNG/JPEG/WEBP/GIF) for vision models.",
    )

    @field_validator("image")
    @classmethod
    def validate_image_field(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if cleaned.startswith("data:"):
            if not _DATA_IMAGE_URI_RE.match(cleaned):
                raise ValueError(
                    "Invalid image data URI. Allowed formats: PNG, JPEG, WEBP, GIF base64."
                )
            return cleaned
        if len(cleaned) > 2048:
            raise ValueError("Image URL exceeds maximum length of 2048 characters.")
        if cleaned.startswith(("http://", "https://", "/api/uploads/")):
            return cleaned
        raise ValueError("Image must be an HTTP(S) URL, /api/uploads/ path, or base64 image data URI.")


CHAT_PDF_ID_PATTERN = r"^[0-9a-f]{32}$"
ChatPdfId = Annotated[str, Field(strict=True, pattern=CHAT_PDF_ID_PATTERN)]


class ChatStreamEvent(BaseModel):
    """Common base for typed non-text SSE events emitted during chat streaming."""
    text: Literal[""] = ""  # Typed events are emitted only in JSON stream mode.


class ChatPdfEvent(ChatStreamEvent):
    """A chat stream event emitted after PDF attachments have been saved."""
    type: Literal["chat_pdfs"] = "chat_pdfs"
    pdf_ids: list[ChatPdfId]


class ChatAffectionEvent(ChatStreamEvent):
    """A chat stream event emitted after a companion reply updates affection."""
    type: Literal["chat_affection"] = "chat_affection"
    character_id: int
    affection_score: int = Field(..., ge=0, le=100)
    affection_level: int = Field(..., ge=1, le=5)
    affection_label: str
    next_level_score: Optional[int] = Field(None, ge=0, le=100)
    streak_days: int = Field(0, ge=0)
    interaction_count: int = Field(0, ge=0)
    delta: int = Field(0, ge=-100, le=100)
    leveled_up: bool = False
    level_perk: str = ""


class ChatEmotionEvent(ChatStreamEvent):
    """A chat stream event carrying a model-chosen avatar expression."""
    type: Literal["chat_emotion"] = "chat_emotion"
    character_id: int
    emotion: Literal["neutral", "happy", "warm", "playful", "excited", "thinking", "sad", "angry"]
    action: Optional[Literal["wave", "nod", "cheer", "blush", "spin"]] = None


class MessageResponse(BaseModel):
    """A single message in the conversation history."""
    id: int
    character_id: int
    role: str
    content: str
    image_url: Optional[str] = None
    created_at: datetime
    pdf_ids: list[ChatPdfId] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Speech-to-Text / Text-to-Speech
# ---------------------------------------------------------------------------

class STTResponse(BaseModel):
    """Transcription result."""
    text: str
    duration_seconds: Optional[float] = None


class TTSRequest(BaseModel):
    """Request to convert text to speech audio."""
    text: str = Field(..., min_length=1, max_length=4096)
    voice: Optional[str] = Field(
        "alloy",
        max_length=128,
        description="Voice ID: alloy, echo, fable, onyx, nova, shimmer (OpenAI) "
        "or any voice supported by the configured TTS provider. Blank or null falls back to server default.",
    )
    speed: float = Field(1.0, ge=0.25, le=4.0, description="Playback speed multiplier.")

    @field_validator("voice", mode="before")
    @classmethod
    def normalize_voice(cls, value: object) -> object:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value


# ---------------------------------------------------------------------------
# Health / Config
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    """Health-check payload."""
    status: str = "ok"
    database_status: Literal["ok", "error"] = "ok"
    gpu_available: bool
    stt_mode: str
    chromadb_status: Literal["ok", "degraded", "busy", "error", "uninitialised"] = Field(
        description="Chroma recall status. 'degraded' and 'busy' return HTTP 200; 'error' returns HTTP 503.",
    )
    memory_recall_available: bool = Field(
        default=True,
        description="True when ChromaDB semantic memory recall is operational ('ok' or 'busy').",
    )


class ConfigResponse(BaseModel):
    """Current runtime configuration (safe subset)."""
    stt_mode: str
    whisper_model: str
    whisper_device: str
    llm_model: str
    embedding_model: str
    sandbox_timeout_seconds: int


class ConfigUpdate(BaseModel):
    """Fields the user may update at runtime."""
    stt_mode: Optional[Literal["local", "cloud"]] = None


# ---------------------------------------------------------------------------
# Code Execution / Research / Memory / Agents
# ---------------------------------------------------------------------------

class CodeExecuteRequest(BaseModel):
    """Request to execute code in the sandbox."""
    language: Literal["python", "javascript"]
    code: str = Field(..., min_length=1, max_length=200_000)


class CodeExecuteResponse(BaseModel):
    """Sandbox execution result."""
    stdout: str
    stderr: str
    exit_code: int
    execution_time: float


class ResearchRequest(BaseModel):
    """Kick off a deep-research job."""
    query: str = Field(..., min_length=1, max_length=4000)
    email: Optional[str] = Field(
        None,
        max_length=320,
        description="If provided, the final PDF report will be emailed here.",
    )

    @field_validator("query")
    @classmethod
    def check_query(cls, value: str) -> str:
        return _validate_non_empty_text(value, "Research query") or ""

    @field_validator("email")
    @classmethod
    def check_email(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not value.strip():
            return None
        return validate_single_email(value)


class ResearchStartResponse(BaseModel):
    detail: str
    query: str
    email: Optional[str] = None
    job_id: Optional[str] = None


class ResearchJobSummary(BaseModel):
    """Progress of a deep-research job, without its report."""
    job_id: str
    status: Literal["queued", "running", "completed", "failed"]
    query: str
    error: Optional[str] = None
    email_sent: Optional[bool] = Field(None, description="Null when no email was requested.")
    created_at: str
    finished_at: Optional[str] = None


class ResearchJobResponse(ResearchJobSummary):
    """A deep-research job, including its report once completed."""
    report: Optional[str] = None


class ResearchJobListResponse(BaseModel):
    """The user's research jobs, newest first, and the price of a new one."""
    jobs: list[ResearchJobSummary]
    cost_credits: float
    has_more: bool = False


class MemorySearchRequest(BaseModel):
    """Search a character's long-term memory store."""
    character_id: int
    query: str = Field(..., min_length=1, max_length=4000)
    top_k: int = Field(5, ge=1, le=50)


class MemorySearchResponse(BaseModel):
    """Results from a memory search."""
    results: list[dict[str, Any]]


class OrchestrateRequest(BaseModel):
    """Start a multi-agent orchestration task."""
    query: str = Field(..., min_length=1, max_length=4000)


# ---------------------------------------------------------------------------
# Skills
# ---------------------------------------------------------------------------

class SkillFunctionSchema(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    description: str = Field("", max_length=500)
    parameters: dict[str, Any] = Field(default_factory=dict)


class SkillCreateRequest(BaseModel):
    name: str = Field(..., pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    description: str = Field("", max_length=500)
    code: str = Field(..., min_length=1, max_length=100_000)
    functions: list[SkillFunctionSchema] = Field(default_factory=list)


class SkillCreateResponse(BaseModel):
    name: str
    description: str = ""
    version: str = "1.0.0"
    author: str = "ai-companion"
    functions: list[dict[str, Any]] = Field(default_factory=list)
    triggers: list[Any] = Field(default_factory=list)
    requirements: list[Any] = Field(default_factory=list)


class SkillExecuteRequest(BaseModel):
    function: str = Field(..., min_length=1, max_length=64)
    args: dict[str, Any] = Field(default_factory=dict)


class SkillListResponse(BaseModel):
    skills: list[dict[str, Any]]


class SkillExecuteResponse(BaseModel):
    result: Any


# ---------------------------------------------------------------------------
# Browser Automation
# ---------------------------------------------------------------------------

class BrowserNavigateRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)


class BrowserScreenshotRequest(BaseModel):
    url: Optional[str] = Field(None, max_length=2048)


class BrowserClickRequest(BaseModel):
    selector: str = Field(..., min_length=1, max_length=500)


class BrowserTypeRequest(BaseModel):
    selector: str = Field(..., min_length=1, max_length=500)
    text: str = Field(..., max_length=10_000)


class BrowserExtractRequest(BaseModel):
    selectors: dict[str, str] = Field(..., min_length=1, max_length=25)


class BrowserFillFormRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    form_data: dict[str, str] = Field(default_factory=dict, max_length=25)


class BrowserScreenshotResponse(BaseModel):
    screenshot: str
    mime_type: str = "image/png"


class BrowserNavigateResponse(BaseModel):
    title: Optional[str] = None
    url: Optional[str] = None
    text_content: Optional[str] = None
    error: Optional[str] = None


class BrowserActionResponse(BaseModel):
    success: bool
    error: Optional[str] = None


class BrowserFillFormResponse(BaseModel):
    success: bool
    fields_filled: int
    errors: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Payments & Credits
# ---------------------------------------------------------------------------

class CheckoutRequest(BaseModel):
    pack_id: Literal["starter", "plus", "pro", "enterprise"]
    redirect_url: Optional[str] = Field(
        None,
        max_length=2048,
        deprecated=True,
        description="Deprecated. Non-empty values are rejected; checkout returns to APP_BASE_URL.",
    )


class PayPalCaptureRequest(BaseModel):
    order_id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{1,128}$")


class MockSettleRequest(BaseModel):
    invoice_id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{1,128}$")


class StripeCheckoutResponse(BaseModel):
    session_id: str
    checkout_url: str
    mode: Literal["live", "mock"]


class PayPalOrderResponse(BaseModel):
    order_id: str
    checkout_url: str
    mode: Literal["live", "mock"]


class PayPalCaptureResponse(BaseModel):
    status: str
    credits: Optional[int] = None
    mode: Optional[Literal["live", "mock"]] = None
    detail: Optional[str] = None


class BTCPayInvoiceResponse(BaseModel):
    invoice_id: str
    payment_url: str
    mode: Literal["live", "mock"]


class WebhookResponse(BaseModel):
    processed: bool
    already_processed: Optional[bool] = None
    message: Optional[str] = None
    user_id: Optional[int] = None
    credits: Optional[int] = None


class MockSettleResponse(BaseModel):
    status: str
    credits: int
    mode: Literal["mock"] = "mock"


class BalanceResponse(BaseModel):
    balance_sats: int
    credits: int
    credits_exact: float


class CreditPacksResponse(BaseModel):
    packs: dict[str, dict[str, Any]]


class PaymentHistoryResponse(BaseModel):
    history: list[dict[str, Any]]


class UsageHistoryResponse(BaseModel):
    usage: list[dict[str, Any]]


class InvoiceStatusResponse(BaseModel):
    status: str
    amount_sats: Optional[int | float] = None


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

class PushSubscriptionKeys(BaseModel):
    p256dh: str = Field(..., min_length=1, max_length=512)
    auth: str = Field(..., min_length=1, max_length=512)


class PushSubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=1, max_length=2048)
    keys: PushSubscriptionKeys


class TestNotificationRequest(BaseModel):
    title: str = Field("Test Notification", min_length=1, max_length=120)
    body: str = Field(
        "This is a test notification from your AI Companion PWA!",
        min_length=1,
        max_length=500,
    )


class VapidPublicKeyResponse(BaseModel):
    public_key: str
    configured: bool


class TestNotificationResponse(BaseModel):
    sent_count: int
