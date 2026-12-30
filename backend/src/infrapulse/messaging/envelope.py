from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID


class Kind(StrEnum):
    CHECK = "check"
    TRANSITION = "transition"
    DELIVERY = "delivery"


@dataclass(frozen=True)
class WorkRef:
    workspace_id: UUID
    kind: Kind
    reference_id: UUID


@dataclass(frozen=True)
class Envelope:
    outbox_id: UUID
    work: WorkRef
    generation: int

    def to_wire(self) -> dict[str, int | str]:
        return {
            "v": 1,
            "outbox_id": str(self.outbox_id),
            "workspace_id": str(self.work.workspace_id),
            "kind": self.work.kind.value,
            "reference_id": str(self.work.reference_id),
            "generation": self.generation,
        }

    @classmethod
    def from_wire(cls, value: object) -> "Envelope":
        if not isinstance(value, dict) or set(value) != {
            "v",
            "outbox_id",
            "workspace_id",
            "kind",
            "reference_id",
            "generation",
        }:
            raise ValueError("Invalid outbox envelope")
        version, generation = value["v"], value["generation"]
        if type(version) is not int or version != 1:
            raise ValueError("Unsupported outbox envelope version")
        if type(generation) is not int or not 0 <= generation < 2**63:
            raise ValueError("Invalid outbox generation")
        ids: list[UUID] = []
        for field in ("outbox_id", "workspace_id", "reference_id"):
            raw = value[field]
            if not isinstance(raw, str) or len(raw) != 36:
                raise ValueError("Invalid outbox identifier")
            identifier = UUID(raw)
            if str(identifier) != raw:
                raise ValueError("Invalid outbox identifier")
            ids.append(identifier)
        try:
            kind = Kind(value["kind"])
        except (ValueError, TypeError):
            raise ValueError("Invalid outbox kind") from None
        return cls(ids[0], WorkRef(ids[1], kind, ids[2]), generation)
