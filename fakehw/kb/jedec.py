"""JEDEC JEP106 manufacturer code validation and optional lookup from a sourced data file."""

from dataclasses import dataclass, field
from pathlib import Path

import yaml

DATA_FILE = Path(__file__).parent / "data" / "jedec.yaml"


class JedecTableError(Exception):
    pass


def _odd_parity(byte: int) -> bool:
    return bin(byte).count("1") % 2 == 1


def is_valid_jedec_code(code: str) -> bool:
    """Validate a 4-hex-digit JEP106 code: odd parity on both bytes and non-reserved ID (1..126)."""
    if len(code) != 4:
        return False
    try:
        b0, b1 = bytes.fromhex(code)
    except ValueError:
        return False
    id_7bit = b1 & 0x7F
    return _odd_parity(b0) and _odd_parity(b1) and 1 <= id_7bit <= 126


@dataclass(frozen=True)
class JedecEntry:
    bank: int
    id: int
    name: str
    source: str


@dataclass(frozen=True)
class JedecTable:
    entries: tuple[JedecEntry, ...]
    _index: dict[tuple[int, int], JedecEntry] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_index", {(e.bank, e.id): e for e in self.entries})

    @classmethod
    def load(cls, path: Path | None = None) -> "JedecTable":
        path = Path(path) if path is not None else DATA_FILE
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as e:
            raise JedecTableError(f"{path.name}: {e}") from e
        entries: list[JedecEntry] = []
        seen: set[tuple[int, int]] = set()
        for raw in (data or {}).get("entries", []):
            try:
                entry = JedecEntry(
                    bank=int(raw["bank"]), id=int(raw["id"]) & 0x7F,
                    name=str(raw["name"]).strip(), source=str(raw["source"]).strip(),
                )
            except (KeyError, TypeError, ValueError) as e:
                raise JedecTableError(f"{path.name}: invalid entry {raw!r}: {e}") from e
            if not entry.name or not entry.source or not (1 <= entry.id <= 126) or entry.bank < 0:
                raise JedecTableError(f"{path.name}: invalid entry values: {raw!r}")
            key = (entry.bank, entry.id)
            if key in seen:
                raise JedecTableError(f"{path.name}: duplicate entry {key}")
            seen.add(key)
            entries.append(entry)
        return cls(tuple(entries))

    def lookup_code(self, code: str) -> JedecEntry | None:
        """Look up a 4-hex-digit JEP106 code (stripping parity bits) if valid."""
        if not is_valid_jedec_code(code):
            return None
        b0, b1 = bytes.fromhex(code)
        return self._index.get((b0 & 0x7F, b1 & 0x7F))
