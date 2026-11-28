"""RAM collector: SMBIOS data as exposed by Win32_PhysicalMemory (no admin rights, no SPD access)."""

import functools
import re

from ..kb.jedec import JedecTable, JedecTableError
from ..models.device import DeviceClass, DeviceRecord
from ._placeholder import serial_shape
from ._util import Clock, failure_record, hash_serial, utcnow
from .base import Collector
from .powershell import PsQueryError, as_list, run_json

SOURCE_NAME = "wmi:Win32_PhysicalMemory"

_SCRIPT = r"""
$r = @(Get-CimInstance Win32_PhysicalMemory |
  Select-Object BankLabel,DeviceLocator,Manufacturer,PartNumber,SerialNumber,Capacity,Speed,
    ConfiguredClockSpeed,SMBIOSMemoryType,FormFactor,DataWidth,TotalWidth)
ConvertTo-Json -InputObject $r -Compress -Depth 3
"""

_HEX4 = re.compile(r"^(?:0[xX])?([0-9A-Fa-f]{2})[\s-]?([0-9A-Fa-f]{2})$")
_HEX_PADDED = re.compile(r"^(?:0[xX])?([0-9A-Fa-f]{4})((?:00)+|(?:\1)|(?:00)+\1)$")


def parse_jedec_code(manufacturer: str) -> str | None:
    """Extract a 4-hex-digit JEDEC JEP106 code from SMBIOS Manufacturer formats like 802C, 0x802C, 80AD000080AD."""
    s = manufacturer.strip()
    m = _HEX4.match(s)
    if m:
        return (m.group(1) + m.group(2)).upper()
    m = _HEX_PADDED.match(s)
    if m:
        return m.group(1).upper()
    return None


@functools.lru_cache(maxsize=1)
def _jedec_table() -> JedecTable | None:
    try:
        return JedecTable.load()
    except JedecTableError:
        return None


class WmiMemorySource:
    def __init__(self, timeout: float = 90.0):
        self.timeout = timeout

    def query(self) -> list[dict]:
        return as_list(run_json(_SCRIPT, self.timeout))


class MemoryCollector(Collector):
    def __init__(self, source=None, include_serials: bool = False, clock: Clock = utcnow):
        self.source = source or WmiMemorySource()
        self.include_serials = include_serials
        self.clock = clock

    def collect(self) -> list[DeviceRecord]:
        try:
            entries = self.source.query()
        except PsQueryError as e:
            return [failure_record(DeviceClass.RAM, SOURCE_NAME, str(e), self.clock)]
        records = [self._record(e) for e in entries]
        return sorted(records, key=lambda r: (r.strings.get("locator", ""), r.strings.get("bank", ""),
                                              tuple(sorted(r.raw_ids.items()))))

    def _record(self, e: dict) -> DeviceRecord:
        raw: dict[str, str] = {}
        strings: dict[str, str] = {}

        manufacturer = (e.get("Manufacturer") or "").strip()
        if manufacturer:
            strings["manufacturer"] = manufacturer
            code = parse_jedec_code(manufacturer)
            if code:
                raw["manufacturer_code"] = code  # JEDEC bank/ID bytes as printed by the BIOS
                table = _jedec_table()
                entry = table.lookup_code(code) if table is not None else None
                if entry is not None:
                    strings["jedec_manufacturer"] = entry.name
        part = (e.get("PartNumber") or "").strip()
        if e.get("PartNumber") is not None:
            strings["part_number"] = part
        for key, name in (("DeviceLocator", "locator"), ("BankLabel", "bank")):
            if e.get(key):
                strings[name] = str(e[key]).strip()

        serial = e.get("SerialNumber")
        if serial is not None:
            raw["serial_shape"] = serial_shape(str(serial))
            s = str(serial).strip()
            if s:
                strings["serial"] = s if self.include_serials else hash_serial(s)

        for key, name in (
            ("Capacity", "capacity_bytes"), ("Speed", "speed_mhz"), ("ConfiguredClockSpeed", "configured_speed_mhz"),
            ("SMBIOSMemoryType", "smbios_memory_type"), ("FormFactor", "form_factor"),
            ("DataWidth", "data_width"), ("TotalWidth", "total_width"),
        ):
            if e.get(key) is not None:
                raw[name] = str(e[key])
        return DeviceRecord(device_class=DeviceClass.RAM, source=SOURCE_NAME, raw_ids=raw, strings=strings,
                            collected_at=self.clock())
