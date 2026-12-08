class TransientError(Exception):
    """Retryable failure (network, 429, 5xx, LLM provider outage)."""


class PermanentError(Exception):
    """Non-retryable failure (auth, 404, bad config)."""


class StaleReviewError(Exception):
    """Head SHA moved or the change request closed; results must not be published."""


class PublishUncertainError(TransientError):
    """A publish request may or may not have been applied remotely (timeout, lost response, 5xx).
    Always retried; the next attempt must look up what was published before posting again."""
