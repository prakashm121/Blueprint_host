AI_PRETOKEN_DEADLINE_EXCEEDED = "AI_PRETOKEN_DEADLINE_EXCEEDED"
AI_REQUEST_DEADLINE_EXCEEDED = "AI_REQUEST_DEADLINE_EXCEEDED"
AI_MODEL_UNAVAILABLE = "AI_MODEL_UNAVAILABLE"
AI_GENERATION_IDLE_TIMEOUT = "AI_GENERATION_IDLE_TIMEOUT"
AI_STREAM_INTERRUPTED = "AI_STREAM_INTERRUPTED"
AI_QUOTA_EXHAUSTED = "AI_QUOTA_EXHAUSTED"
AI_RATE_LIMITED = "AI_RATE_LIMITED"
AI_PROVIDER_ERROR = "AI_PROVIDER_ERROR"
AI_VALIDATION_ERROR = "AI_VALIDATION_ERROR"


class AIError(Exception):
    """Base class for all AI exceptions."""

    default_code = AI_PROVIDER_ERROR

    def __init__(self, message: str = "", *, error_code: str | None = None):
        super().__init__(message)
        self.error_code = error_code or self.default_code


class AIUnavailableError(AIError):
    """Raised when all configured AI models are unavailable or return 503."""

    default_code = AI_MODEL_UNAVAILABLE


class AIRateLimitError(AIError):
    """Raised when the AI provider returns a 429 Rate Limit or quota error."""

    default_code = AI_RATE_LIMITED


class AITimeoutError(AIError):
    """Raised when the AI provider or request deadline times out."""

    default_code = AI_REQUEST_DEADLINE_EXCEEDED


class AIValidationError(AIError):
    """Raised when the AI returns output that fails schema validation."""

    default_code = AI_VALIDATION_ERROR


class AIProviderError(AIError):
    """Raised for unexpected provider errors (e.g. 500 internal server error or interrupted stream)."""

    default_code = AI_PROVIDER_ERROR
