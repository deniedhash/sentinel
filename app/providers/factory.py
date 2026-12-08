from dataclasses import dataclass

from app.core.config import Settings
from app.core.errors import PermanentError
from app.core.security import SecretBox
from app.domain.interfaces import ReviewPublisher, SourceControlProvider


@dataclass
class ProviderBundle:
    provider: SourceControlProvider
    publisher: ReviewPublisher
    aclose: "callable"  # async callable releasing HTTP resources


def build_bundle(provider: str, scope: str, credential_encrypted: str | None, settings: Settings) -> ProviderBundle:
    """Only place that maps a stored installation to a concrete provider adapter."""
    if provider == "github":
        return _github_bundle(scope, credential_encrypted, settings)
    if provider != "gitlab":
        raise PermanentError(f"unsupported provider {provider!r}")
    from app.providers.gitlab.client import GitLabClient
    from app.providers.gitlab.provider import GitLabProvider
    from app.providers.gitlab.publisher import GitLabPublisher

    token = (SecretBox(settings.secret_key.get_secret_value()).decrypt(credential_encrypted)
             if credential_encrypted else settings.gitlab_token.get_secret_value())
    if not token:
        raise PermanentError("no GitLab credential configured (GITLAB_TOKEN or installation credential)")
    client = GitLabClient(scope or settings.gitlab_base_url, token)
    return ProviderBundle(GitLabProvider(client), GitLabPublisher(client), client.aclose)


def _github_bundle(scope: str, credential_encrypted: str | None, settings: Settings) -> ProviderBundle:
    from app.providers.github.client import GitHubClient, TokenAuth
    from app.providers.github.provider import GitHubProvider
    from app.providers.github.publisher import GitHubPublisher

    token = (SecretBox(settings.secret_key.get_secret_value()).decrypt(credential_encrypted)
             if credential_encrypted else settings.github_token.get_secret_value())
    if not token:
        raise PermanentError("no GitHub credential configured (GITHUB_TOKEN or installation credential)")
    client = GitHubClient(scope or settings.github_api_url, TokenAuth(token))
    provider = GitHubProvider(client)
    return ProviderBundle(provider, GitHubPublisher(client, provider), client.aclose)
