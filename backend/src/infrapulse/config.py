from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

from pydantic import AfterValidator, Field, SecretStr, StringConstraints, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError

Role = Literal["api", "worker", "scheduler", "broker", "migration"]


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
    redis_host: Host = "redis"
    redis_password: SecretStr | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    readiness_timeout: float = Field(default=2, gt=0, le=10)
    trusted_proxy: IPv4Address | IPv6Address | None = None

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
            "api": ("db_password", "redis_password"),
            "worker": ("db_password", "broker_password"),
            "scheduler": ("db_password", "broker_password"),
            "broker": ("broker_password",),
            "migration": ("db_password",),
        }
        for field in required[role]:
            value = getattr(self, field)
            if value is None or not value.get_secret_value().strip():
                raise RuntimeError(
                    f"Missing required configuration for {role}: INFRAPULSE_{field.upper()}"
                )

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
        return f"redis://:{credential(self.redis_password)}@{self.redis_host}:6379/0"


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
