"""The settings catalogue (D108): one declarative entry per setting.

Each entry declares the setting's variable name, type, bounds and default,
its scope, its layer, who may change it, when a change takes effect, whether
it is secret, and (through ``CROSS_CHECKS``) its rules against other keys.
``config/settings.py`` takes every field's default from here and validates
the values against these bounds and cross-checks at start.

At step 0 the catalogue holds the terminal settings only. The browser layer,
the wizard, the admin forms, the generated configuration reference, the
support bundle's redaction list and the ledger entries are built from it at
step 3.

Error texts built here name the variable and never its value (S-1.4 c).
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum


class Scope(StrEnum):
    """Whom a setting applies to."""

    INSTALLATION = "installation"
    PERSON = "person"


class Layer(StrEnum):
    """Where a setting's value is set."""

    TERMINAL = "terminal file"
    BROWSER = "browser policy"
    WIZARD = "required wizard step"


class ChangedBy(StrEnum):
    """Who may change a setting."""

    ADMIN = "admin"
    PERSON = "person"


class TakesEffect(StrEnum):
    """When a changed value takes effect."""

    AT_ONCE = "at once"
    ON_RESTART = "on restart"
    ON_NEW_GENERATION = "on a new embedding generation"
    ON_REINGEST = "on re-ingest"


# Section name (the attribute on ``Settings``) → variable prefix.
SECTION_PREFIXES: Mapping[str, str] = {
    "edgar": "EDGAR_",
    "embedding": "EMBEDDING_",
    "chunking": "CHUNKING_",
    "database": "DB_",
    "column_key": "COLUMN_KEY_",
    "search": "SEARCH_",
    "log_file": "LOG_FILE_",
    "hugging_face": "HUGGING_FACE_",
    "api": "API_",
}

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
#: Where the column master key is kept (D47, D61, D121), and what
#: ``COLUMN_KEY_ID`` looks like there. An Azure key is named without its
#: version, an AWS key by its own ARN, not by an alias that can move.
COLUMN_KEY_IDS: Mapping[str, str] = {
    "google-cloud-kms": r"projects/[^/\s]+/locations/[a-z0-9-]+/keyRings/[\w-]+/cryptoKeys/[\w-]+",
    "aws-kms": r"arn:aws[a-z-]*:kms:[a-z0-9-]+:\d{12}:key/[A-Za-z0-9-]+",
    "azure-key-vault": r"https://[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+/keys/[A-Za-z0-9-]+",
}
COLUMN_KEY_SOURCES = ("file", *COLUMN_KEY_IDS)

FLAG_ON = ("1", "true", "yes")
FLAG_OFF = ("", "0", "false", "no")


@dataclass(frozen=True)
class Entry:
    """One setting.

    ``type`` is the Python annotation of the settings field. ``minimum`` and
    ``maximum`` are inclusive; ``choices`` are compared without regard to
    case. A field whose variable is not ``prefix + FIELD`` is read through
    its full variable name (``LOG_LEVEL`` in the ``log_file`` section).
    """

    key: str
    section: str
    field: str
    type: object
    default: object
    description: str
    minimum: int | float | None = None
    maximum: int | float | None = None
    choices: tuple[str, ...] | None = None
    secret: bool = False
    scope: Scope = Scope.INSTALLATION
    layer: Layer = Layer.TERMINAL
    changed_by: ChangedBy = ChangedBy.ADMIN
    takes_effect: TakesEffect = TakesEffect.ON_RESTART

    @property
    def needs_alias(self) -> bool:
        """Whether the variable differs from the section prefix plus the field."""
        return self.key != f"{SECTION_PREFIXES[self.section]}{self.field.upper()}"

    def bound_problem(self, value: object) -> str | None:
        """Return the rule a value breaks, or ``None``. Never echoes the value."""
        if value is None or isinstance(value, bool):
            return None
        if not isinstance(value, int | float):
            return None
        low, high = self.minimum, self.maximum
        if low is not None and high is not None and not low <= value <= high:
            return f"{self.key} must be between {low} and {high}."
        if low is not None and value < low:
            return f"{self.key} must be at least {low}."
        if high is not None and value > high:
            return f"{self.key} must be at most {high}."
        return None

    def choice_rule(self) -> str:
        """The text of the choice rule, listing the allowed values."""
        shown = ", ".join(repr(c) if c == "" else c for c in self.choices or ())
        return f"{self.key} must be one of: {shown} (any case)."


@dataclass(frozen=True)
class CrossCheck:
    """A rule over several settings. ``rule`` is the refusal text."""

    name: str
    keys: tuple[str, ...]
    rule: str
    holds: Callable[[Mapping[str, object]], bool]


def _int(values: Mapping[str, object], key: str) -> int:
    value = values[key]
    if not isinstance(value, int):
        raise TypeError(f"{key} is not an integer.")
    return value


def _column_key_id_fits(values: Mapping[str, object]) -> bool:
    pattern = COLUMN_KEY_IDS.get(str(values["COLUMN_KEY_SOURCE"]))
    return pattern is None or re.fullmatch(pattern, str(values["COLUMN_KEY_ID"])) is not None


_RESTART = TakesEffect.ON_RESTART
_REINGEST = TakesEffect.ON_REINGEST

ENTRIES: tuple[Entry, ...] = (
    # EDGAR identity.
    Entry(
        "EDGAR_IDENTITY_NAME",
        "edgar",
        "identity_name",
        str | None,
        None,
        "Name sent to SEC EDGAR in the User-Agent; unset when each user sends their own.",
    ),
    Entry(
        "EDGAR_IDENTITY_EMAIL",
        "edgar",
        "identity_email",
        str | None,
        None,
        "Email sent to SEC EDGAR in the User-Agent; unset when each user sends their own.",
    ),
    # Embedding.
    Entry(
        "EMBEDDING_MODEL_NAME",
        "embedding",
        "model_name",
        str,
        "google/embeddinggemma-300m",
        "Embedding model; documents and queries must use the same one.",
        takes_effect=_REINGEST,
    ),
    Entry(
        "EMBEDDING_DEVICE",
        "embedding",
        "device",
        str,
        "auto",
        "Device for the model: auto, cpu, cuda or another torch device name.",
    ),
    Entry(
        "EMBEDDING_BATCH_SIZE",
        "embedding",
        "batch_size",
        int,
        32,
        "Texts encoded per batch.",
        minimum=1,
    ),
    Entry(
        "EMBEDDING_IDLE_TIMEOUT_MINUTES",
        "embedding",
        "idle_timeout_minutes",
        int,
        0,
        "Unload the model after this many idle minutes; 0 keeps it loaded.",
        minimum=0,
    ),
    # Chunking.
    Entry(
        "CHUNKING_TOKEN_LIMIT",
        "chunking",
        "token_limit",
        int,
        500,
        "Target chunk size in model tokens.",
        minimum=1,
        takes_effect=_REINGEST,
    ),
    Entry(
        "CHUNKING_TOLERANCE",
        "chunking",
        "tolerance",
        int,
        50,
        "Tokens a chunk may run short of or over the limit.",
        minimum=0,
        takes_effect=_REINGEST,
    ),
    Entry(
        "CHUNKING_OVERLAP",
        "chunking",
        "overlap",
        int,
        50,
        "Token budget of whole sentences repeated at the start of the next chunk.",
        minimum=0,
        takes_effect=_REINGEST,
    ),
    # Database.
    Entry(
        "DB_CHROMA_PATH",
        "database",
        "chroma_path",
        str,
        "./data/chroma_db",
        "ChromaDB directory, inside the working directory.",
    ),
    Entry(
        "DB_MAX_FILINGS",
        "database",
        "max_filings",
        int,
        2500,
        "Most filings the store holds.",
        minimum=0,
    ),
    # PostgreSQL. Passwords have a file form only (D5), so no entry holds one.
    Entry("DB_HOST", "database", "host", str, "localhost", "PostgreSQL server."),
    Entry("DB_PORT", "database", "port", int, 5432, "PostgreSQL port.", minimum=1, maximum=65535),
    Entry("DB_NAME", "database", "name", str, "sec_semantic", "PostgreSQL database."),
    Entry(
        "DB_PASSWORD_FILE",
        "database",
        "password_file",
        str | None,
        None,
        "File holding the app role's PostgreSQL password.",
    ),
    Entry(
        "DB_SUPERUSER_PASSWORD_FILE",
        "database",
        "superuser_password_file",
        str | None,
        None,
        "File holding the PostgreSQL superuser's password; only the db-roles job gets it.",
    ),
    Entry(
        "DB_OWNER_PASSWORD_FILE",
        "database",
        "owner_password_file",
        str | None,
        None,
        "File holding the owner role's password; only the db-roles and migrate jobs get it.",
    ),
    Entry(
        "DB_MAINTENANCE_PASSWORD_FILE",
        "database",
        "maintenance_password_file",
        str | None,
        None,
        "File holding the maintenance role's password.",
    ),
    Entry(
        "DB_TASK_HISTORY_RETENTION_DAYS",
        "database",
        "task_history_retention_days",
        int,
        0,
        "Days ingest history is kept; 0 keeps it.",
        minimum=0,
    ),
    Entry(
        "DB_TASK_HISTORY_PERSIST_TICKERS",
        "database",
        "task_history_persist_tickers",
        bool,
        False,
        "Whether ingest history keeps the tickers.",
    ),
    # The column key (D61). The master key itself has a file form only (D5).
    Entry(
        "COLUMN_KEY_SOURCE",
        "column_key",
        "source",
        str,
        "file",
        "Where the column master key is kept: a secret file or a cloud's key service.",
        choices=COLUMN_KEY_SOURCES,
    ),
    Entry(
        "COLUMN_KEY_FILE",
        "column_key",
        "file",
        str | None,
        None,
        "File holding the column master key, 64 hexadecimal digits; read only for "
        "COLUMN_KEY_SOURCE=file.",
    ),
    Entry(
        "COLUMN_KEY_ID",
        "column_key",
        "id",
        str | None,
        None,
        "The master key in the cloud's key service: Google's resource name, AWS's key ARN "
        "or Azure's key identifier without a version.",
    ),
    # Search.
    Entry(
        "SEARCH_TOP_K",
        "search",
        "top_k",
        int,
        5,
        "Default number of results.",
        minimum=1,
        maximum=100,
    ),
    Entry(
        "SEARCH_MIN_SIMILARITY",
        "search",
        "min_similarity",
        float,
        0.0,
        "Default minimum similarity.",
        minimum=0.0,
        maximum=1.0,
    ),
    # Logging.
    Entry("LOG_LEVEL", "log_file", "level", str, "INFO", "Log level.", choices=LOG_LEVELS),
    Entry(
        "LOG_REDACT_QUERIES",
        "log_file",
        "redact_queries",
        bool,
        False,
        "Log a hash in place of query text.",
        choices=FLAG_ON + FLAG_OFF,
    ),
    Entry(
        "LOG_FILE_PATH",
        "log_file",
        "path",
        str | None,
        None,
        "Also log to this file; unset logs to the console only.",
    ),
    Entry(
        "LOG_FILE_MAX_BYTES",
        "log_file",
        "max_bytes",
        int,
        10_485_760,
        "Rotate the log file at this size; 0 never rotates.",
        minimum=0,
    ),
    Entry(
        "LOG_FILE_BACKUP_COUNT",
        "log_file",
        "backup_count",
        int,
        3,
        "Rotated log files kept.",
        minimum=0,
    ),
    # Hugging Face.
    Entry(
        "HUGGING_FACE_TOKEN",
        "hugging_face",
        "token",
        str | None,
        None,
        "Hugging Face token for model downloads.",
        secret=True,
    ),
    # API.
    Entry("API_HOST", "api", "host", str, "127.0.0.1", "Address the API binds to."),
    Entry("API_PORT", "api", "port", int, 8000, "Port the API binds to.", minimum=1, maximum=65535),
    Entry(
        "API_CORS_ORIGINS",
        "api",
        "cors_origins",
        list[str],
        ("http://localhost:3000",),
        "Origins other than the API's own that may call it, such as the development server.",
    ),
    Entry(
        "API_KEY",
        "api",
        "key",
        str | None,
        None,
        "Shared API key; unset disables the check.",
        secret=True,
    ),
    Entry(
        "API_RATE_LIMIT_SEARCH",
        "api",
        "rate_limit_search",
        int,
        60,
        "Search requests per minute for each account; 0 disables.",
        minimum=0,
    ),
    Entry(
        "API_RATE_LIMIT_INGEST",
        "api",
        "rate_limit_ingest",
        int,
        10,
        "Ingest requests per minute for each account; 0 disables.",
        minimum=0,
    ),
    Entry(
        "API_RATE_LIMIT_DELETE",
        "api",
        "rate_limit_delete",
        int,
        30,
        "Delete requests per minute for each account; 0 disables.",
        minimum=0,
    ),
    Entry(
        "API_RATE_LIMIT_GENERAL",
        "api",
        "rate_limit_general",
        int,
        120,
        "Other requests per minute for each account, or for each address "
        "before sign-in; 0 disables.",
        minimum=0,
    ),
    Entry(
        "API_ADMIN_KEY",
        "api",
        "admin_key",
        str | None,
        None,
        "Admin key for destructive operations; unset leaves them open.",
        secret=True,
    ),
    Entry(
        "API_EDGAR_SESSION_REQUIRED",
        "api",
        "edgar_session_required",
        bool,
        False,
        "Whether each browser session sends its own EDGAR identity.",
    ),
    Entry(
        "API_DEMO_MODE",
        "api",
        "demo_mode",
        bool,
        False,
        "Demo mode: oldest filings evicted, clear-all disabled.",
    ),
    Entry(
        "API_DEMO_EVICTION_BUFFER",
        "api",
        "demo_eviction_buffer",
        int,
        500,
        "Filings evicted at once in demo mode.",
        minimum=0,
    ),
    Entry(
        "API_MAX_TASK_QUEUE_SIZE",
        "api",
        "max_task_queue_size",
        int,
        5,
        "Most running and waiting ingest tasks.",
        minimum=1,
    ),
    Entry(
        "API_MAX_TICKERS_PER_REQUEST",
        "api",
        "max_tickers_per_request",
        int,
        0,
        "Most tickers in one ingest request; 0 is unlimited.",
        minimum=0,
    ),
    Entry(
        "API_MAX_FILINGS_PER_REQUEST",
        "api",
        "max_filings_per_request",
        int,
        0,
        "Most filings in one ingest request; 0 is unlimited.",
        minimum=0,
    ),
    Entry(
        "API_MAX_TASK_DURATION_MINUTES",
        "api",
        "max_task_duration_minutes",
        int,
        0,
        "Minutes before an ingest task is cancelled; 0 disables.",
        minimum=0,
    ),
)

CROSS_CHECKS: tuple[CrossCheck, ...] = (
    CrossCheck(
        "chunking-tolerance-below-limit",
        ("CHUNKING_TOLERANCE", "CHUNKING_TOKEN_LIMIT"),
        "CHUNKING_TOLERANCE must be smaller than CHUNKING_TOKEN_LIMIT.",
        lambda v: _int(v, "CHUNKING_TOLERANCE") < _int(v, "CHUNKING_TOKEN_LIMIT"),
    ),
    CrossCheck(
        "chunking-overlap-at-most-half",
        ("CHUNKING_OVERLAP", "CHUNKING_TOKEN_LIMIT"),
        "CHUNKING_OVERLAP must be at most half of CHUNKING_TOKEN_LIMIT.",
        lambda v: _int(v, "CHUNKING_OVERLAP") <= _int(v, "CHUNKING_TOKEN_LIMIT") // 2,
    ),
    CrossCheck(
        "column-key-id-fits-source",
        ("COLUMN_KEY_ID", "COLUMN_KEY_SOURCE"),
        "COLUMN_KEY_ID must name a key of the service in COLUMN_KEY_SOURCE: a Google Cloud KMS "
        "resource name, an AWS key ARN (no alias), or an Azure key identifier without a version.",
        _column_key_id_fits,
    ),
    # Otherwise someone who forgot the source would believe the cloud's key is used.
    CrossCheck(
        "column-key-id-needs-a-service",
        ("COLUMN_KEY_ID", "COLUMN_KEY_SOURCE"),
        "COLUMN_KEY_ID is only for a cloud's key service, and COLUMN_KEY_SOURCE names a file.",
        lambda v: v["COLUMN_KEY_ID"] is None or v["COLUMN_KEY_SOURCE"] != "file",
    ),
)

BY_KEY: Mapping[str, Entry] = {entry.key: entry for entry in ENTRIES}
BY_FIELD: Mapping[tuple[str, str], Entry] = {(e.section, e.field): e for e in ENTRIES}


def entry(key: str) -> Entry:
    """Return the entry for a variable name."""
    return BY_KEY[key]


def section_entries(section: str) -> tuple[Entry, ...]:
    """Return a section's entries in catalogue order."""
    return tuple(e for e in ENTRIES if e.section == section)


def cross_checks_for(key: str) -> tuple[CrossCheck, ...]:
    """Return the cross-checks that involve a setting."""
    return tuple(check for check in CROSS_CHECKS if key in check.keys)


def parse_choice(key: str, value: object) -> str:
    """Return the canonical form of a choice, or refuse with the rule's text."""
    allowed = BY_KEY[key].choices or ()
    if isinstance(value, str):
        for choice in allowed:
            if value.casefold() == choice.casefold():
                return choice
    raise ValueError(BY_KEY[key].choice_rule())


def parse_flag(key: str, value: object) -> bool:
    """Read an on/off setting: on for ``FLAG_ON``, off for ``FLAG_OFF``."""
    if isinstance(value, bool):
        return value
    return parse_choice(key, value) in FLAG_ON
