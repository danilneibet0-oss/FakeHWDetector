"""Storage collector: Win32_DiskDrive + Get-PhysicalDisk, plus the drive's own Identify data when readable.

NVMe Identify works without administrator rights. SATA IDENTIFY and SMART need them: such drives are
reported with privilege_needed=True instead of failing.
"""

import ctypes
import sys
from typing import Callable

from ..models.device import DeviceClass, DeviceRecord
from . import _storage_io as io
from ._placeholder import names_match, serial_shape
from ._util import Clock, failure_record, hash_serial, utcnow
from .base import Collector
from .powershell import PsQueryError, as_list, run_json

SOURCE_NAME = "wmi:Win32_DiskDrive"

_SCRIPT = r"""
$pd = @{}; $rc = @{}
try {
  Get-PhysicalDisk | ForEach-Object {
    $id = [string]$_.DeviceId
    $pd[$id] = $_
    try { $rc[$id] = $_ | Get-StorageReliabilityCounter } catch {}
  }
} catch {}
$r = @(Get-CimInstance Win32_DiskDrive | ForEach-Object {
  $id = [string]$_.Index
  $p = $pd[$id]; $c = $rc[$id]
  [pscustomobject]@{
    Index = $_.Index; Model = $_.Model; SerialNumber = $_.SerialNumber; FirmwareRevision = $_.FirmwareRevision
    Size = $_.Size; InterfaceType = $_.InterfaceType; MediaType = $_.MediaType; PNPDeviceID = $_.PNPDeviceID
    BusType = [string]$p.BusType; PhysicalMediaType = [string]$p.MediaType; HealthStatus = [string]$p.HealthStatus
    SmartTemperature = $c.Temperature; SmartWear = $c.Wear; SmartPowerOnHours = $c.PowerOnHours
    SmartReadErrorsUncorrected = $c.ReadErrorsUncorrected; SmartWriteErrorsUncorrected = $c.WriteErrorsUncorrected
  } })
ConvertTo-Json -InputObject $r -Compress -Depth 3
"""

IdentifyReader = Callable[[dict], dict | None]
PROBED_BUSES = ("NVMe", "SATA", "ATA")  # USB bridges, RAID and virtual disks are not probed


def effective_bus(entry: dict) -> str:
    """Resolve disk bus type: Get-PhysicalDisk BusType first, fallback to PNPDeviceID / InterfaceType."""
    bus = str(entry.get("BusType") or "").strip()
    if bus and bus.lower() != "unknown":
        return bus
    pnp = str(entry.get("PNPDeviceID") or "").upper()
    iface = str(entry.get("InterfaceType") or "").upper()
    if "NVME" in pnp:
        return "NVMe"
    if "USBSTOR" in pnp or iface == "USB":
        return "USB"
    if iface in ("IDE", "SATA", "ATA") or pnp.startswith("IDE\\"):
        return "SATA"
    return ""


class WmiStorageSource:
    def __init__(self, timeout: float = 90.0):
        self.timeout = timeout

    def query(self) -> list[dict]:
        return as_list(run_json(_SCRIPT, self.timeout))


def default_identify_reader(entry: dict) -> dict | None:
    """Read Identify data for NVMe and SATA drives; other buses (USB bridges, RAID) are not probed."""
    index, bus = int(entry["Index"]), effective_bus(entry)
    if bus == "NVMe":
        return {"source": "nvme", **io.parse_nvme_identify(io.read_nvme_identify(index))}
    if bus in ("SATA", "ATA"):
        return {"source": "ata", **io.parse_ata_identify(io.read_ata_identify(index))}
    return None


def is_elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin()) if sys.platform == "win32" else False
    except OSError:
        return False


class StorageCollector(Collector):
    def __init__(
        self,
        source=None,
        identify_reader: IdentifyReader = default_identify_reader,
        include_serials: bool = False,
        clock: Clock = utcnow,
    ):
        self.source = source or WmiStorageSource()
        self.identify_reader = identify_reader
        self.include_serials = include_serials
        self.clock = clock

    def collect(self) -> list[DeviceRecord]:
        try:
            entries = self.source.query()
        except PsQueryError as e:
            return [failure_record(DeviceClass.STORAGE, SOURCE_NAME, str(e), self.clock)]
        records = [self._record(e) for e in entries]
        return sorted(records, key=lambda r: int(r.raw_ids.get("disk_index", "0")))

    def _record(self, e: dict) -> DeviceRecord:
        raw: dict[str, str] = {}
        strings: dict[str, str] = {}
        errors: list[str] = []
        privilege = False

        if e.get("Index") is not None:
            raw["disk_index"] = str(e["Index"])
        bus = effective_bus(e)
        if bus:
            raw["bus_type"] = bus
        if e.get("InterfaceType"):
            raw["interface_type"] = str(e["InterfaceType"])
        if e.get("Size") is not None:
            raw["size_bytes"] = str(e["Size"])
        for key, name in (
            ("SmartTemperature", "smart_temperature_c"),
            ("SmartWear", "smart_wear_pct"),
            ("SmartPowerOnHours", "smart_power_on_hours"),
            ("SmartReadErrorsUncorrected", "smart_read_errors_uncorrected"),
            ("SmartWriteErrorsUncorrected", "smart_write_errors_uncorrected"),
        ):
            if e.get(key) is not None:
                raw[name] = str(e[key])
        for key, name in (("Model", "model"), ("FirmwareRevision", "firmware"), ("MediaType", "media_type"),
                          ("PhysicalMediaType", "physical_media_type"), ("HealthStatus", "health_status")):
            if e.get(key):
                strings[name] = str(e[key]).strip()
        serial = e.get("SerialNumber")
        if serial is not None:
            raw["serial_shape"] = serial_shape(str(serial))
            if str(serial).strip():
                s = str(serial).strip()
                strings["serial"] = s if self.include_serials else hash_serial(s)

        raw["identify_source"] = "none"
        try:
            info = self.identify_reader(e) if bus in PROBED_BUSES else None
        except io.PrivilegeRequired:
            privilege = True
            errors.append("requires administrator rights: drive Identify data and SMART were not read")
            info = None
        except (io.StorageIoError, ValueError, OSError) as ex:
            errors.append(f"identify failed: {ex}")
            info = None
        if info:
            raw["identify_source"] = info["source"]
            strings["identify_model"] = info["model"]
            if info.get("firmware"):
                strings["identify_firmware"] = info["firmware"]
            if info.get("model") and strings.get("model"):
                raw["identify_model_matches"] = "true" if names_match(strings["model"], info["model"]) else "false"
            if info["source"] == "nvme":
                raw["nvme_vid"], raw["nvme_ssvid"] = f"{info['vid']:04X}", f"{info['ssvid']:04X}"
                raw["nvme_tnvmcap_bytes"] = str(info["tnvmcap"])
                if info["tnvmcap"] and e.get("Size") is not None:
                    raw["size_exceeds_nvme_capacity"] = "true" if int(e["Size"]) > info["tnvmcap"] else "false"
            elif info["source"] == "ata":
                cap = info.get("capacity_bytes")
                if cap is None and info.get("sectors"):
                    cap = int(info["sectors"]) * int(info.get("logical_sector_size", 512))
                if info.get("logical_sector_size"):
                    raw["ata_logical_sector_size"] = str(info["logical_sector_size"])
                if cap:
                    raw["ata_capacity_bytes"] = str(cap)
                    if e.get("Size") is not None:
                        raw["size_exceeds_ata_capacity"] = "true" if int(e["Size"]) > int(cap) else "false"
        # Note: Windows reports the namespace EUI-64 as an NVMe disk's serial, not the controller SN,
        # so serials are deliberately not compared with Identify data.
        return DeviceRecord(
            device_class=DeviceClass.STORAGE, source=SOURCE_NAME, raw_ids=raw, strings=strings,
            collected_at=self.clock(), privilege_needed=privilege, errors=errors,
        )
