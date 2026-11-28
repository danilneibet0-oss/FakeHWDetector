"""Signal providers: turn a DeviceRecord plus knowledge bases into named facts for rule conditions.

A signal is True/False, or None when the data needed to decide is not available - the engine then
reports the rule as "could not verify" instead of guessing.
"""

import re
from typing import Any

from ..collectors._placeholder import is_placeholder_text
from ..kb.jedec import is_valid_jedec_code
from ..models.device import DeviceRecord

_COUNTERFEIT = re.compile(r"\b(counterfeit|fake)\b", re.I)
_INTEL = re.compile(r"\bIntel\b")
_AMD = re.compile(r"\bAMD\b")
_NVIDIA_SERIES_ARCH = (
    (re.compile(r"\bRTX\s*50\d{2}\b", re.I), "blackwell"),
    (re.compile(r"\bRTX\s*40\d{2}\b", re.I), "ada"),
    (re.compile(r"\bRTX\s*30\d{2}\b", re.I), "ampere"),
    (re.compile(r"\b(?:RTX\s*20\d{2}|GTX\s*16\d{2})\b", re.I), "turing"),
    (re.compile(r"\b(?:GTX|GT)\s*10\d{2}\b", re.I), "pascal"),
    (re.compile(r"\bGTX\s*9\d{2}\b", re.I), "maxwell"),
)
_TRADEMARK = re.compile(r"\((?:r|tm|c)\)|[®™©]", re.I)
_GPU_NOISE = re.compile(
    r"\b(?:lite\s+hash\s+rate|lhr|laptop\s+gpu|mobile|max[\s-]?q|rev\.?\s*[a-z0-9]+|series)\b", re.I
)
_GPU_VENDOR_PREFIX = frozenset({"nvidia", "amd", "ati", "intel", "corporation", "corp"})
_GPU_TIER_QUALIFIERS = frozenset({
    "ti", "super", "xt", "xtx", "gre", "ultra", "pro", "se", "le", "gs", "gt", "gts", "gtx", "rtx", "rx",
})


def _hex(raw: dict[str, str], key: str) -> int | None:
    v = raw.get(key)
    try:
        return int(v, 16) if v else None
    except ValueError:
        return None


def _int(raw: dict[str, str], key: str) -> int | None:
    try:
        return int(raw[key])
    except (KeyError, ValueError):
        return None


def compute_signals(device: DeviceRecord, ctx) -> dict[str, Any]:
    cls = device.device_class.value
    if cls in ("pci", "gpu"):
        sig = _pci_signals(device, ctx)
        return {**sig, **_gpu_signals(device, ctx)} if cls == "gpu" else sig
    if cls == "usb":
        return _usb_signals(device, ctx)
    if cls == "cpu":
        return _cpu_signals(device, ctx)
    if cls == "ram":
        return _ram_signals(device, ctx)
    if cls == "storage":
        return _storage_signals(device, ctx)
    return {}


def _flag(raw: dict[str, str], key: str) -> bool | None:
    v = raw.get(key)
    return None if v is None else v == "true"


def _placeholder_shape(raw: dict[str, str]) -> bool | None:
    shape = raw.get("serial_shape")
    return None if shape is None else shape != "normal"


def _ram_signals(device: DeviceRecord, ctx) -> dict[str, Any]:
    sig: dict[str, Any] = {}
    code = device.raw_ids.get("manufacturer_code")
    if code and len(code) == 4:
        try:
            bytes.fromhex(code)
            sig["jedec_parity_ok"] = is_valid_jedec_code(code)
        except ValueError:
            pass
    part = device.strings.get("part_number")
    if part is not None:
        sig["part_number_placeholder"] = is_placeholder_text(part)
    placeholder = _placeholder_shape(device.raw_ids)
    if placeholder is not None:
        sig["serial_placeholder"] = placeholder
    return sig


def _storage_signals(device: DeviceRecord, ctx) -> dict[str, Any]:
    sig: dict[str, Any] = {}
    placeholder = _placeholder_shape(device.raw_ids)
    if placeholder is not None:
        sig["serial_placeholder"] = placeholder
    vid = _hex(device.raw_ids, "nvme_vid")
    if vid is not None and ctx.pci is not None:
        sig["nvme_vid_known"] = ctx.pci.has_vendor(vid)
    for key in ("identify_model_matches", "size_exceeds_nvme_capacity", "size_exceeds_ata_capacity"):
        flag = _flag(device.raw_ids, key)
        if flag is not None:
            sig[key] = flag
    return sig


def _pci_signals(device: DeviceRecord, ctx) -> dict[str, Any]:
    db = ctx.pci
    vid, did = _hex(device.raw_ids, "vendor_id"), _hex(device.raw_ids, "device_id")
    if db is None or vid is None or did is None:
        return {}
    svid, sdid = _hex(device.raw_ids, "subsys_vendor_id"), _hex(device.raw_ids, "subsys_device_id")
    names = [db.vendor_name(vid), db.device_name(vid, did)]
    if svid is not None and sdid is not None and (svid, sdid) != (0, 0):
        names.append(db.subsystem_name(vid, did, svid, sdid))
    sig: dict[str, Any] = {
        "vendor_known": db.has_vendor(vid),
        "device_known": db.has_device(vid, did),
        "db_marks_counterfeit": any(bool(n and _COUNTERFEIT.search(n)) for n in names),
    }
    if svid is not None and sdid is not None:
        present = (svid, sdid) != (0, 0)
        sig["subsys_present"] = present
        # "present and registered"; False when there is no subsystem so conditions stay decidable
        sig["subsys_vendor_known"] = present and db.has_vendor(svid)
    return sig


def _usb_signals(device: DeviceRecord, ctx) -> dict[str, Any]:
    db = ctx.usb
    vid, pid = _hex(device.raw_ids, "vendor_id"), _hex(device.raw_ids, "product_id")
    if db is None or vid is None or pid is None or vid == 0:
        return {}
    names = (db.vendor_name(vid), db.device_name(vid, pid))
    return {
        "vendor_known": db.has_vendor(vid),
        "device_known": db.has_device(vid, pid),
        "db_marks_counterfeit": any(bool(n and _COUNTERFEIT.search(n)) for n in names),
    }


def _cpu_signals(device: DeviceRecord, ctx) -> dict[str, Any]:
    vendor, brand = device.strings.get("vendor"), device.strings.get("brand")
    family, model = _int(device.raw_ids, "family"), _int(device.raw_ids, "model")
    sig: dict[str, Any] = {}

    if vendor and brand:
        has_intel, has_amd = bool(_INTEL.search(brand)), bool(_AMD.search(brand))
        if has_intel and not has_amd:
            sig["brand_vendor_mismatch"] = vendor != "GenuineIntel"
        elif has_amd and not has_intel:
            sig["brand_vendor_mismatch"] = vendor != "AuthenticAMD"

    if ctx.cpu_tables is not None and vendor and family is not None and model is not None:
        entry = ctx.cpu_tables.lookup(vendor, family, model)
        sig["arch_known"] = entry is not None
        if entry is not None and brand:
            sig["brand_matches_arch"] = entry.matches(brand)
    return sig


def _gpu_signals(device: DeviceRecord, ctx) -> dict[str, Any]:
    raw = device.raw_ids
    sig: dict[str, Any] = {}
    dxgi, nvml = _int(raw, "vram_dedicated_bytes"), _int(raw, "nvml_vram_total_bytes")
    if dxgi is not None and nvml is not None and max(dxgi, nvml) > 0:
        sig["vram_sources_disagree"] = abs(dxgi - nvml) / max(dxgi, nvml) > 0.10

    width = _int(raw, "mem_bus_width_bits")
    if width is not None:
        sig["bus_width_valid"] = width > 0 and width % 32 == 0

    cur_g, max_g = _int(raw, "pcie_gen_current"), _int(raw, "pcie_gen_max")
    cur_w, max_w = _int(raw, "pcie_width_current"), _int(raw, "pcie_width_max")
    if None not in (cur_g, max_g, cur_w, max_w):
        sig["pcie_link_consistent"] = cur_g <= max_g and cur_w <= max_w

    vid, did = _hex(raw, "vendor_id"), _hex(raw, "device_id")
    ref = ctx.gpu_refs.lookup(vid, did) if ctx.gpu_refs is not None and vid is not None and did is not None else None
    if ref is not None:
        vram = nvml if nvml is not None else dxgi
        if vram is not None:
            sig["vram_matches_reference"] = ref.vram_matches(vram / (1024 * 1024))
        if width is not None:
            sig["bus_width_matches_reference"] = width in ref.bus_width_bits
        if max_g is not None and max_w is not None:
            sig["pcie_exceeds_reference"] = max_g > ref.pcie_max_gen or max_w > ref.pcie_max_width

    dxgi_name, nvml_name = device.strings.get("dxgi_description"), device.strings.get("nvml_name")
    desc = dxgi_name or nvml_name
    if desc and ctx.pci is not None and vid is not None and did is not None:
        registered = ctx.pci.device_name(vid, did)
        if registered:
            sig["name_matches_pci_ids"] = _name_matches_registered(desc, registered)
    if dxgi_name and nvml_name:
        sig["gpu_names_agree"] = _gpu_names_match(dxgi_name, nvml_name)

    nvml_arch = (raw.get("nvml_arch") or "").strip().lower()
    if nvml_arch:
        expected_arches: list[str] = []
        if ref is not None and ref.arch:
            expected_arches.append(ref.arch)
        claimed_arch = _expected_nvidia_arch(desc or "")
        if claimed_arch:
            expected_arches.append(claimed_arch)
        if expected_arches:
            sig["arch_matches_claimed"] = all(exp == nvml_arch for exp in expected_arches)
    return sig


def _expected_nvidia_arch(name: str) -> str | None:
    for pattern, arch in _NVIDIA_SERIES_ARCH:
        if pattern.search(name):
            return arch
    return None


def _gpu_names_match(a: str, b: str) -> bool:
    ta, tb = _gpu_tokens(a), _gpu_tokens(b)
    if not ta or not tb:
        return False
    tiers_a = {t for t in ta if t in _GPU_TIER_QUALIFIERS}
    tiers_b = {t for t in tb if t in _GPU_TIER_QUALIFIERS}
    return tiers_a == tiers_b and _token_subsequence(ta, tb)


def _gpu_tokens(text: str) -> list[str]:
    cleaned = _GPU_NOISE.sub(" ", _TRADEMARK.sub(" ", text))
    tokens = re.findall(r"[a-z0-9]+", cleaned.lower())
    while tokens and tokens[0] in _GPU_VENDOR_PREFIX:
        tokens.pop(0)
    return tokens


def _expand_slash_variants(text: str) -> list[list[str]]:
    """Expand pci.ids slash-lists like 'Radeon RX 6800/6800 XT / 6900 XT', inheriting the shared model prefix."""
    variants: list[list[str]] = []
    prefix: list[str] = []
    for i, part in enumerate(text.split("/")):
        toks = _gpu_tokens(part)
        if not toks:
            continue
        if i == 0:
            first_num = next((idx for idx, tok in enumerate(toks) if any(ch.isdigit() for ch in tok)), len(toks))
            prefix = toks[:first_num]
            variants.append(toks)
        elif prefix and any(ch.isdigit() for ch in toks[0]):
            variants.append(prefix + toks)
        else:
            variants.append(toks)
    return variants


def _token_subsequence(a: list[str], b: list[str]) -> bool:
    if not a or not b:
        return False
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    n = len(short)
    return any(long[i : i + n] == short for i in range(len(long) - n + 1))


def _name_matches_registered(description: str, registered: str) -> bool:
    """pci.ids names look like "GA104 [GeForce RTX 3060 Ti]"; compare normalised tokens and tier qualifiers."""
    desc_toks = _gpu_tokens(description)
    if not desc_toks:
        return False
    desc_tiers = {t for t in desc_toks if t in _GPU_TIER_QUALIFIERS}
    bracket = re.findall(r"\[([^\]]+)\]", registered)
    for cand_toks in _expand_slash_variants(bracket[-1] if bracket else registered):
        cand_tiers = {t for t in cand_toks if t in _GPU_TIER_QUALIFIERS}
        if desc_tiers == cand_tiers and _token_subsequence(desc_toks, cand_toks):
            return True
    return False
