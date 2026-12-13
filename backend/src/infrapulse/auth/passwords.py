from secrets import token_urlsafe

from anyio import CapacityLimiter, to_thread
from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# One lane per hash, with no more than two simultaneous hashes per process.
HASHER = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=1, type=Type.ID)


class Passwords:
    def __init__(self) -> None:
        self.limit = CapacityLimiter(2)
        self.dummy = ""

    async def initialize(self) -> None:
        self.dummy = await self.hash(token_urlsafe(32))

    async def hash(self, password: str) -> str:
        return await to_thread.run_sync(HASHER.hash, password, limiter=self.limit)

    async def verify(self, stored: str | None, password: str) -> tuple[bool, bool]:
        return await to_thread.run_sync(self._verify, stored, password, limiter=self.limit)

    def _verify(self, stored: str | None, password: str) -> tuple[bool, bool]:
        candidate = stored or self.dummy
        try:
            if len(candidate) > 256 or not candidate.startswith("$argon2id$"):
                raise InvalidHashError
            parameters = extract_parameters(candidate)
            if (
                parameters.memory_cost > HASHER.memory_cost
                or parameters.time_cost > 4
                or parameters.parallelism > 4
            ):
                raise InvalidHashError
            HASHER.verify(candidate, password)
            return stored is not None, HASHER.check_needs_rehash(candidate)
        except VerifyMismatchError:
            return False, False
        except (InvalidHashError, VerificationError, ValueError, OverflowError):
            # Stored hashes are server-managed. Corrupt records still take the dummy path.
            if candidate != self.dummy:
                self._verify(None, password)
            return False, False
