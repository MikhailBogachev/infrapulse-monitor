from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from email_validator import EmailNotValidError, validate_email
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128


def canonical_email(value: str) -> str:
    try:
        # Preserve provider aliases. Canonicalize case consistently for lookup and uniqueness.
        validated = validate_email(
            value.strip().casefold(), check_deliverability=False, test_environment=False
        )
        return f"{validated.local_part}@{validated.ascii_domain}"
    except EmailNotValidError:
        raise ValueError("Provide a valid email address.") from None


Email = Annotated[
    str,
    Field(max_length=320, json_schema_extra={"format": "email"}),
    AfterValidator(canonical_email),
]


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)

    email: Email
    password: SecretStr = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


class RegistrationCredentials(Credentials):
    password: SecretStr = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)


class EmptyBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Registration(BaseModel):
    enabled: bool


class Account(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    created_at: datetime


class Access(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: Literal[900] = 900
