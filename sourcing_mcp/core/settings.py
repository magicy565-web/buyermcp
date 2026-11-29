"""Runtime settings read from the environment on every call, so tests can change them."""
import os


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def production() -> bool:
    return env("APP_ENV", "development") == "production" or env("VERCEL_ENV") == "production"


def fixtures_allowed() -> bool:
    """Fixture suppliers can only ever receive requests outside production."""
    return not production() and env("ALLOW_FIXTURE_SUPPLIERS") == "1"


def public_base_url() -> str:
    return env("PUBLIC_BASE_URL", "http://localhost:8100").rstrip("/")


def inbound_domain() -> str:
    return env("INBOUND_EMAIL_DOMAIN", "replies.example.invalid")


def outreach_from() -> str:
    return env("OUTREACH_FROM", "Sourcing desk <sourcing@example.invalid>")
