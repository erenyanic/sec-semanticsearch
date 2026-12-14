"""Configuration management using Pydantic Settings v2.

The settings catalogue (``config/catalogue.py``, D108) declares every
setting; the classes here load the values and take each field's default and
bounds from it. Values are validated at start, when this module is imported:
a bad value is refused with a ``SettingsError`` that names the variable and
never its value (S-1.4 c).
"""

import re
from pathlib import Path
from typing import Any, ClassVar, Self

from dotenv import load_dotenv
from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic_settings import SettingsError as SourceError

from sec_semantic_search.config import catalogue

# Load .env into os.environ before any settings class reads the environment.
# The section classes have no env_file of their own and search only
# os.environ, so without this a value set only in .env would be ignored.
load_dotenv()


class SettingsError(ValueError):
    """A setting is invalid. The message names variables, never values."""


def setting(key: str) -> Any:
    """Return the pydantic field for a catalogue entry: its default and variable."""
    entry = catalogue.entry(key)
    alias = key if entry.needs_alias else None
    if isinstance(entry.default, tuple):
        items = entry.default
        return Field(default_factory=lambda: list(items), validation_alias=alias)
    return Field(default=entry.default, validation_alias=alias)


class CatalogueSettings(BaseSettings):
    """A catalogue section: bounds and cross-checks come from the catalogue."""

    section: ClassVar[str]

    model_config = SettingsConfigDict(hide_input_in_errors=True)

    @model_validator(mode="after")
    def _check_catalogue(self) -> Self:
        entries = catalogue.section_entries(self.section)
        problems = [
            problem
            for entry in entries
            if (problem := entry.bound_problem(getattr(self, entry.field))) is not None
        ]
        if not problems:
            values = {entry.key: getattr(self, entry.field) for entry in entries}
            problems = [
                check.rule
                for check in catalogue.CROSS_CHECKS
                if set(check.keys) <= values.keys() and not check.holds(values)
            ]
        if problems:
            raise ValueError(" ".join(problems))
        self._after_catalogue()
        return self

    def _after_catalogue(self) -> None:
        """Section-specific checks, run once the catalogue's rules hold."""


class EdgarSettings(CatalogueSettings):
    """SEC EDGAR API credentials.

    In web deployments (Scenarios B/C) where ``EDGAR_SESSION_REQUIRED=true``,
    ``identity_name`` and ``identity_email`` may be unset — each user provides
    their own credentials per session via HTTP headers.  The CLI still requires
    them.

    EDGAR rate limiting is handled by edgartools internally (``pyrate_limiter``
    token bucket at 9 req/s by default, configurable via the
    ``EDGAR_RATE_LIMIT_PER_SEC`` env var that edgartools reads directly).
    """

    section: ClassVar[str] = "edgar"

    identity_name: str | None = setting("EDGAR_IDENTITY_NAME")
    identity_email: str | None = setting("EDGAR_IDENTITY_EMAIL")

    model_config = SettingsConfigDict(env_prefix="EDGAR_")


class EmbeddingSettings(CatalogueSettings):
    """Embedding model configuration."""

    section: ClassVar[str] = "embedding"

    model_name: str = setting("EMBEDDING_MODEL_NAME")
    device: str = setting("EMBEDDING_DEVICE")
    batch_size: int = setting("EMBEDDING_BATCH_SIZE")
    idle_timeout_minutes: int = setting("EMBEDDING_IDLE_TIMEOUT_MINUTES")

    model_config = SettingsConfigDict(env_prefix="EMBEDDING_")


class ChunkingSettings(CatalogueSettings):
    """Text chunking configuration.

    Out of proportion, these turn nearly every sentence into a chunk boundary
    and multiply embedding work and storage per filing; the catalogue's
    bounds and cross-checks refuse such values.
    """

    section: ClassVar[str] = "chunking"

    token_limit: int = setting("CHUNKING_TOKEN_LIMIT")
    tolerance: int = setting("CHUNKING_TOLERANCE")
    overlap: int = setting("CHUNKING_OVERLAP")

    model_config = SettingsConfigDict(env_prefix="CHUNKING_")


def resolve_encryption_key_from_values(key: str | None, key_file: str | None) -> str | None:
    """Resolve an encryption key from a direct value or file path.

    Returns the key, the content of ``key_file``, or ``None`` if neither is
    set. The catalogue's cross-check has already refused both being set.
    Errors name the variable, never the path or the file's content.

    Called by ``DatabaseSettings`` only; ``MetadataRegistry`` takes the
    resolved key from settings, so there is one source of truth.
    """
    if key:
        return key

    if key_file:
        key_path = Path(key_file)
        if not key_path.exists():
            raise ValueError("DB_ENCRYPTION_KEY_FILE does not exist.")
        if not key_path.is_file():
            raise ValueError("DB_ENCRYPTION_KEY_FILE is not a file.")
        try:
            key_content = key_path.read_text().strip()
        except (OSError, UnicodeDecodeError):
            # Both exception texts can carry the path or the file's bytes.
            raise ValueError("DB_ENCRYPTION_KEY_FILE cannot be read as text.") from None
        if not key_content:
            raise ValueError("DB_ENCRYPTION_KEY_FILE is empty.")
        return key_content

    return None


class DatabaseSettings(CatalogueSettings):
    """Database configuration."""

    section: ClassVar[str] = "database"

    chroma_path: str = setting("DB_CHROMA_PATH")
    metadata_db_path: str = setting("DB_METADATA_DB_PATH")
    max_filings: int = setting("DB_MAX_FILINGS")

    # SQLCipher encryption key; unset = plain sqlite3 (local dev).
    encryption_key: str | None = setting("DB_ENCRYPTION_KEY")

    # Path to a file containing the SQLCipher encryption key (e.g. Docker
    # secrets at ``/run/secrets/db_encryption_key``). Mutually exclusive with
    # ``encryption_key``. Preferred in production — file contents are not
    # visible in ``/proc/<pid>/environ``.
    encryption_key_file: str | None = setting("DB_ENCRYPTION_KEY_FILE")

    # PostgreSQL. Only the files' paths are settings; ``database/postgres.py``
    # reads a password when it connects, so no settings object holds one.
    host: str = setting("DB_HOST")
    port: int = setting("DB_PORT")
    name: str = setting("DB_NAME")
    password_file: str | None = setting("DB_PASSWORD_FILE")
    superuser_password_file: str | None = setting("DB_SUPERUSER_PASSWORD_FILE")
    owner_password_file: str | None = setting("DB_OWNER_PASSWORD_FILE")
    maintenance_password_file: str | None = setting("DB_MAINTENANCE_PASSWORD_FILE")

    # Task history privacy settings.
    task_history_retention_days: int = setting("DB_TASK_HISTORY_RETENTION_DAYS")
    task_history_persist_tickers: bool = setting("DB_TASK_HISTORY_PERSIST_TICKERS")

    model_config = SettingsConfigDict(env_prefix="DB_")

    def _after_catalogue(self) -> None:
        # The key-source cross-check has run; now read the key file.
        self.encryption_key = resolve_encryption_key_from_values(
            self.encryption_key, self.encryption_key_file
        )
        self._validate_paths()

    def _validate_paths(self) -> None:
        """Validate that database paths resolve within the working directory.

        Prevents path traversal attacks where an attacker controls environment
        variables (e.g. ``DB_METADATA_DB_PATH=../../sensitive/data.sqlite``)
        to write files outside the project directory.

        Checks:
        - Resolved path must be relative to ``Path.cwd()``
        - No symlinks in parent directories (prevents symlink-based escapes)
        """
        base_dir = Path.cwd().resolve()
        for field_name in ("chroma_path", "metadata_db_path"):
            key = catalogue.BY_FIELD[(self.section, field_name)].key
            resolved = Path(getattr(self, field_name)).resolve()

            # Check the path stays within the working directory
            if not resolved.is_relative_to(base_dir):
                raise ValueError(
                    f"{key} resolves outside the project directory. "
                    "Use a relative path within the project directory."
                )

            # Check for symlinks in existing parent directories
            # (prevents symlink-based directory escapes)
            check = resolved
            while check != base_dir:
                if check.is_symlink():
                    raise ValueError(
                        f"{key} contains a symlink. Symlinks are not "
                        "permitted in database paths for security."
                    )
                check = check.parent


class SearchSettings(CatalogueSettings):
    """Search configuration."""

    section: ClassVar[str] = "search"

    top_k: int = setting("SEARCH_TOP_K")
    min_similarity: float = setting("SEARCH_MIN_SIMILARITY")

    model_config = SettingsConfigDict(env_prefix="SEARCH_")


class LoggingSettings(CatalogueSettings):
    """Logging configuration, read by ``core/logging.py``.

    ``LOG_LEVEL`` and ``LOG_REDACT_QUERIES`` keep their variable names; the
    file settings are ``LOG_FILE_PATH``, ``LOG_FILE_MAX_BYTES`` and
    ``LOG_FILE_BACKUP_COUNT``.
    """

    section: ClassVar[str] = "log_file"

    level: str = setting("LOG_LEVEL")
    redact_queries: bool = setting("LOG_REDACT_QUERIES")
    path: str | None = setting("LOG_FILE_PATH")  # unset = console only
    max_bytes: int = setting("LOG_FILE_MAX_BYTES")
    backup_count: int = setting("LOG_FILE_BACKUP_COUNT")

    model_config = SettingsConfigDict(env_prefix="LOG_FILE_")

    @field_validator("level", mode="before")
    @classmethod
    def _parse_level(cls, value: object) -> str:
        return catalogue.parse_choice("LOG_LEVEL", value)

    @field_validator("redact_queries", mode="before")
    @classmethod
    def _parse_redact_queries(cls, value: object) -> bool:
        return catalogue.parse_flag("LOG_REDACT_QUERIES", value)


class HuggingFaceSettings(CatalogueSettings):
    """Hugging Face configuration."""

    section: ClassVar[str] = "hugging_face"

    token: str | None = setting("HUGGING_FACE_TOKEN")

    model_config = SettingsConfigDict(env_prefix="HUGGING_FACE_")


class ApiSettings(CatalogueSettings):
    """API server configuration."""

    section: ClassVar[str] = "api"

    host: str = setting("API_HOST")
    port: int = setting("API_PORT")
    cors_origins: list[str] = setting("API_CORS_ORIGINS")
    key: str | None = setting("API_KEY")  # API key; None = auth disabled (local dev)

    # Rate limiting (requests per minute; 0 = disabled)
    rate_limit_search: int = setting("API_RATE_LIMIT_SEARCH")
    rate_limit_ingest: int = setting("API_RATE_LIMIT_INGEST")
    rate_limit_delete: int = setting("API_RATE_LIMIT_DELETE")
    rate_limit_general: int = setting("API_RATE_LIMIT_GENERAL")

    # Admin key for destructive operations; unset = unrestricted (Scenario A).
    admin_key: str | None = setting("API_ADMIN_KEY")

    # Per-session EDGAR credentials requirement.
    edgar_session_required: bool = setting("API_EDGAR_SESSION_REQUIRED")

    # Demo mode — FIFO eviction, temporary-data banner, "clear all" disabled.
    demo_mode: bool = setting("API_DEMO_MODE")
    demo_eviction_buffer: int = setting("API_DEMO_EVICTION_BUFFER")

    # Task queue size (maximum concurrent + pending ingest tasks).
    max_task_queue_size: int = setting("API_MAX_TASK_QUEUE_SIZE")

    # Abuse prevention caps (0 = unlimited/disabled).
    max_tickers_per_request: int = setting("API_MAX_TICKERS_PER_REQUEST")
    max_filings_per_request: int = setting("API_MAX_FILINGS_PER_REQUEST")
    ingest_cooldown_seconds: int = setting("API_INGEST_COOLDOWN_SECONDS")
    max_task_duration_minutes: int = setting("API_MAX_TASK_DURATION_MINUTES")

    @field_validator("key", "admin_key", mode="before")
    @classmethod
    def _empty_str_to_none(cls, v: str | None) -> str | None:
        return v or None

    model_config = SettingsConfigDict(env_prefix="API_")


# Section class name → section, for naming the variable in an error.
_SECTION_OF_CLASS = {
    cls.__name__: cls.section
    for cls in (
        EdgarSettings,
        EmbeddingSettings,
        ChunkingSettings,
        DatabaseSettings,
        SearchSettings,
        LoggingSettings,
        HuggingFaceSettings,
        ApiSettings,
    )
}


def describe_error(error: ValidationError) -> str:
    """Describe a settings ``ValidationError`` by variable name, without values.

    Only each error's location and message are used, never its input.
    """
    section = _SECTION_OF_CLASS.get(error.title)
    lines = []
    for item in error.errors(include_url=False, include_context=False, include_input=False):
        message = str(item["msg"]).removeprefix("Value error, ")
        loc = item["loc"]
        # A field read through its full variable name is located by that name.
        entry = catalogue.BY_KEY.get(str(loc[-1])) if loc else None
        if entry is None and section is not None and loc:
            entry = catalogue.BY_FIELD.get((section, str(loc[-1])))
        if entry is None and len(loc) >= 2:
            entry = catalogue.BY_FIELD.get((str(loc[0]), str(loc[1])))
        if entry is not None and not message.startswith(entry.key):
            message = f"{entry.key}: {message}"
        lines.append(message)
    return "Invalid settings: " + " ".join(lines)


def describe_source_error(error: SourceError) -> str:
    """Describe a pydantic-settings decoding error by variable name."""
    match = re.search(r'field "(\w+)"', str(error))
    keys = [e.key for e in catalogue.ENTRIES if match and e.field == match.group(1)]
    named = keys[0] if len(keys) == 1 else "A setting"
    return f"Invalid settings: {named} could not be parsed (a list is written as JSON)."


def load_section[SectionT: BaseSettings](cls: type[SectionT]) -> SectionT:
    """Build a settings class from the environment, or raise ``SettingsError``."""
    try:
        return cls()
    except ValidationError as error:
        raise SettingsError(describe_error(error)) from None
    except SourceError as error:
        # pydantic-settings could not decode a value (a list that is not
        # JSON). Its message names the field; name the variable instead.
        raise SettingsError(describe_source_error(error)) from None


class Settings(BaseSettings):
    """Root settings class combining all sections.

    Each section is built once, when this module is imported, after
    ``load_dotenv()`` has run (legacy rule AD#6), through ``load_section()``,
    so an invalid value fails at import with a ``SettingsError`` that names
    the variable. ``reload_settings()`` rebuilds the root only: the sections
    keep the values read at import.
    """

    edgar: EdgarSettings = load_section(EdgarSettings)
    embedding: EmbeddingSettings = load_section(EmbeddingSettings)
    chunking: ChunkingSettings = load_section(ChunkingSettings)
    database: DatabaseSettings = load_section(DatabaseSettings)
    search: SearchSettings = load_section(SearchSettings)
    log_file: LoggingSettings = load_section(LoggingSettings)
    hugging_face: HuggingFaceSettings = load_section(HuggingFaceSettings)
    api: ApiSettings = load_section(ApiSettings)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",  # Ignore prefixed env vars handled by nested classes
        hide_input_in_errors=True,
    )


_settings_instance: Settings | None = None


def get_settings() -> Settings:
    """Return the global Settings instance (singleton pattern)."""
    global _settings_instance
    if _settings_instance is None:
        _settings_instance = load_section(Settings)
    return _settings_instance


def reload_settings() -> Settings:
    """Reload settings from environment (mainly for testing)."""
    global _settings_instance
    _settings_instance = load_section(Settings)
    return _settings_instance
