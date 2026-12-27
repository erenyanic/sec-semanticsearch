"""
Custom exception hierarchy for SEC-SemanticSearch.

All exceptions inherit from SECSemanticSearchError, allowing callers to catch
all project-specific errors with a single except clause when desired.

Exception hierarchy:
    SECSemanticSearchError (base)
    ├── FetchError — SEC EDGAR API or network failures
    ├── ParseError — HTML parsing failures (doc2dict)
    ├── ChunkingError — Text chunking failures
    ├── EmbeddingError — Embedding generation failures
    │   └── EmbeddingBusyError — Model held by another caller past the wait bound
    ├── DatabaseError — ChromaDB or PostgreSQL failures
    │   ├── DatabaseUnavailableError — PostgreSQL cannot be reached
    │   └── FilingLimitExceededError — Maximum filing count reached
    ├── AccountError — A refused change to an account, a link or a password
    ├── ColumnKeyError — The column key is missing or does not work
    └── SearchError — Search operation failures
"""


class SECSemanticSearchError(Exception):
    """
    Base exception for all SEC-SemanticSearch errors.

    Args:
        message: Human-readable error description.
        details: Optional additional context for debugging.
    """

    def __init__(self, message: str, details: str | None = None) -> None:
        self.message = message
        self.details = details
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        if self.details:
            return f"{self.message} — {self.details}"
        return self.message


class FetchError(SECSemanticSearchError):
    """
    Raised when fetching SEC filings fails.

    Examples:
        - Network connectivity issues
        - SEC EDGAR API rate limiting
        - Invalid ticker symbol
        - Filing not found for specified form type
    """

    pass


class ParseError(SECSemanticSearchError):
    """
    Raised when parsing filing HTML fails.

    Examples:
        - Malformed HTML content
        - Unexpected document structure
        - doc2dict library errors
    """

    pass


class ChunkingError(SECSemanticSearchError):
    """
    Raised when text chunking fails.

    Examples:
        - Empty content after parsing
        - Chunking algorithm failures
    """

    pass


class EmbeddingError(SECSemanticSearchError):
    """
    Raised when embedding generation fails.

    Examples:
        - Model loading failures
        - GPU memory exhaustion
        - Invalid input to embedding model
    """

    pass


class EmbeddingBusyError(EmbeddingError):
    """
    Raised when the embedding model could not be acquired in time.

    Only callers that pass a ``lock_timeout`` to ``EmbeddingGenerator``
    can see this. The API maps it to ``503 Service Unavailable`` so a
    search queued behind an ingest batch or a model load fails fast and
    retryably instead of holding a worker thread indefinitely.
    """

    pass


class DatabaseError(SECSemanticSearchError):
    """
    Raised when database operations fail.

    Examples:
        - ChromaDB connection failures
        - PostgreSQL errors
        - Collection not found
    """

    pass


class DatabaseUnavailableError(DatabaseError):
    """
    Raised when PostgreSQL cannot be reached, or a connection to it is lost.

    Temporary by nature: the same call can succeed once the server is back.
    The API answers ``503 database_unavailable`` with ``Retry-After``, never
    ``401`` or ``404`` (D74). A statement the server refused or stopped is a
    plain ``DatabaseError``.
    """

    pass


class FilingLimitExceededError(DatabaseError):
    """
    Raised when the maximum filing limit is reached.

    This is a soft limit for portfolio project scope, configurable via
    DB_MAX_FILINGS environment variable.
    """

    def __init__(
        self,
        current_count: int,
        max_filings: int,
        details: str | None = None,
    ) -> None:
        self.current_count = current_count
        self.max_filings = max_filings
        message = (
            f"Filing limit exceeded: {current_count}/{max_filings} filings stored. "
            f"Remove existing filings or increase DB_MAX_FILINGS."
        )
        super().__init__(message, details)


class AccountError(SECSemanticSearchError):
    """
    Raised when a change to an account, a link or a password is refused.

    ``code`` names the reason for programs (``last_admin``,
    ``username_taken``, ``invalid_link``); the message is for people and
    never holds a token or a password.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class ColumnKeyError(SECSemanticSearchError):
    """
    Raised when the column key is missing, cannot be used or does not fit.

    The message names the setting, the key service and its error code, never
    a key, a value or the service's own text (D61, D14).
    """

    pass


class SearchError(SECSemanticSearchError):
    """
    Raised when search operations fail.

    Examples:
        - Empty query string
        - No filings ingested
        - ChromaDB query failures
    """

    pass
