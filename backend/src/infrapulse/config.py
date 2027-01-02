import re
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

from pydantic import AfterValidator, Field, SecretStr, StringConstraints, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError

from infrapulse.auth.keys import AuthKeys, decode_key

Role = Literal["api", "worker", "scheduler", "broker", "migration", "bootstrap"]


def validate_port(endpoint: str) -> str:
    if urlsplit(f"//{endpoint}").port == 0:
        raise ValueError("Port must be positive")
    return endpoint


HOST_PATTERN = r"(?:[a-zA-Z0-9_.-]+|\[[a-fA-F0-9:.]+\])"
Host = Annotated[
    str, StringConstraints(pattern=rf"^{HOST_PATTERN}$"), AfterValidator(validate_port)
]
DatabaseEndpoint = Annotated[
    str,
    StringConstraints(pattern=rf"^{HOST_PATTERN}(?::[0-9]+)?$"),
    AfterValidator(validate_port),
]
Username = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="INFRAPULSE_",
        secrets_dir=Path("/run/secrets") if Path("/run/secrets").is_dir() else None,
        hide_input_in_errors=True,
    )

    environment: Literal["development", "testing", "production"] = "development"
    db_host: DatabaseEndpoint = "postgres"
    db_user: Username = "infrapulse_app"
    db_password: SecretStr | None = None
    broker_host: Host = "rabbitmq"
    broker_user: Username = "infrapulse"
    broker_password: SecretStr | None = None
    outbox_batch_size: int = Field(default=8, ge=1, le=32)
    outbox_claim_ttl_seconds: int = Field(default=90, ge=15, le=600)
    outbox_reconciliation_age_seconds: int = Field(default=30, ge=5, le=3600)
    redis_host: DatabaseEndpoint = "redis"
    redis_password: SecretStr | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    readiness_timeout: float = Field(default=2, gt=0, le=10)
    execution_lock_dir: Path = Path("/locks")
    egress_policy_file: Path | None = None
    trusted_proxy: IPv4Address | IPv6Address | None = None
    public_origin: str | None = None
    registration_enabled: bool = False
    jwt_keyring: SecretStr | None = None
    refresh_key: SecretStr | None = None
    cursor_key: SecretStr | None = None

    @classmethod
    def load(cls, role: Role | None = None) -> "Settings":
        try:
            settings = cls()
        except (ValidationError, SettingsError):
            raise RuntimeError("Invalid InfraPulse service configuration") from None
        if role is not None:
            settings.require(role)
        return settings

    def require(self, role: Role) -> None:
        required = {
            "api": ("db_password", "redis_password", "jwt_keyring", "refresh_key", "cursor_key"),
            "worker": ("db_password", "broker_password"),
            "scheduler": ("db_password", "broker_password"),
            "broker": ("broker_password",),
            "migration": ("db_password",),
            "bootstrap": ("db_password",),
        }
        for field in required[role]:
            value = getattr(self, field)
            if value is None or not value.get_secret_value().strip():
                raise RuntimeError(
                    f"Missing required configuration for {role}: INFRAPULSE_{field.upper()}"
                )
        if role == "api":
            self.browser_origin()
            self.pagination_key()

    def auth_keys(self) -> AuthKeys:
        if self.jwt_keyring is None or self.refresh_key is None:
            raise RuntimeError("Missing authentication key material")
        return AuthKeys.load(
            self.jwt_keyring.get_secret_value(), self.refresh_key.get_secret_value()
        )

    def pagination_key(self) -> bytes:
        keys = self.auth_keys()
        try:
            if self.cursor_key is None:
                raise ValueError
            key = decode_key(self.cursor_key.get_secret_value())
            if key == keys.refresh or key in keys.signing.values():
                raise ValueError
        except ValueError:
            raise RuntimeError("Invalid cursor key material") from None
        return key

    def browser_origin(self) -> str:
        value = self.public_origin
        try:
            if value is None or not value.isascii() or any(ord(char) <= 32 for char in value):
                raise ValueError
            origin = urlsplit(value)
            host = origin.hostname
            if (
                host is None
                or not origin.netloc
                or origin.scheme not in ("http", "https")
                or origin.username is not None
                or origin.port == 0
                or value != f"{origin.scheme}://{origin.netloc}"
            ):
                raise ValueError
            authority = f"[{host}]" if ":" in host else host
            if not re.fullmatch(HOST_PATTERN, authority):
                raise ValueError
            if origin.port is not None and origin.port != {"http": 80, "https": 443}[origin.scheme]:
                authority += f":{origin.port}"
            if authority != origin.netloc:
                raise ValueError
            if origin.scheme == "http" and (
                self.environment == "production" or not is_loopback_host(host)
            ):
                raise ValueError
        except ValueError:
            raise RuntimeError("Invalid INFRAPULSE_PUBLIC_ORIGIN") from None
        return value

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+psycopg://{quote(self.db_user, safe='')}:"
            f"{credential(self.db_password)}@{self.db_host}/infrapulse"
        )

    @property
    def broker_url(self) -> str:
        return (
            f"amqp://{quote(self.broker_user, safe='')}:{credential(self.broker_password)}"
            f"@{self.broker_host}:5672//"
        )

    @property
    def redis_url(self) -> str:
        endpoint = self.redis_host
        if urlsplit(f"//{endpoint}").port is None:
            endpoint += ":6379"
        return f"redis://:{credential(self.redis_password)}@{endpoint}/0"


def is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def credential(value: SecretStr | None) -> str:
    if value is None or not value.get_secret_value().strip():
        raise RuntimeError("Required service credential is missing")
    return quote(value.get_secret_value(), safe="")


def contains_live_process(path: Path) -> bool:
    try:
        pid = int(path.read_text().strip())
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, ValueError, IndexError):
        return False
