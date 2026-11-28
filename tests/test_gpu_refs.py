import pytest

from fakehw.kb.gpu_refs import GpuRefs, GpuRefsError


def test_builtin_loads_with_sources():
    refs = GpuRefs.load()
    assert refs.entries
    for e in refs.entries:
        assert e.source and e.vram_mib and e.bus_width_bits


def test_lookup():
    refs = GpuRefs.load()
    assert len(refs.entries) >= 40
    e = refs.lookup(0x10DE, 0x2486)
    assert e is not None and e.bus_width_bits == (256,) and e.pcie_max_gen == 4 and e.pcie_max_width == 16
    assert e.arch == "ampere"
    assert refs.lookup(0x10DE, 0x1C82).arch == "pascal"  # GTX 1050 Ti
    assert refs.lookup(0x10DE, 0x0DC4).arch == "fermi"   # GTS 450
    assert refs.lookup(0x1002, 0x73BF).arch == "rdna2"   # RX 6800/6900 XT
    assert refs.lookup(0x8086, 0x56A0).arch == "alchemist"
    assert refs.lookup(0x10DE, 0xFFFF) is None


def test_every_gpu_ref_exists_in_bundled_pci_ids(tmp_path):
    from fakehw.kb.updater import KbStore

    pci = KbStore(cache_dir=tmp_path).pci()
    for e in GpuRefs.load().entries:
        assert pci.has_device(e.vendor, e.device), f"{e.vendor:04X}:{e.device:04X} ({e.name}) missing from pci.ids"


def test_vram_tolerance():
    e = GpuRefs.load().lookup(0x10DE, 0x2486)
    assert e.vram_matches(8192) and e.vram_matches(8024)      # driver-reserved memory is a few percent
    assert not e.vram_matches(4096) and not e.vram_matches(16384)


def write(tmp_path, text):
    p = tmp_path / "g.yaml"
    p.write_text(text, encoding="utf-8")
    return p


BASE = "vendor: 0x10DE\n    device: 0x2486\n    vram_mib: [8192]\n    bus_width_bits: [256]\n    pcie_max_gen: 4\n    pcie_max_width: 16\n"


def test_entry_without_source_rejected(tmp_path):
    with pytest.raises(GpuRefsError):
        GpuRefs.load(write(tmp_path, f"entries:\n  - {BASE}"))


def test_duplicate_rejected(tmp_path):
    e = f"  - {BASE}    source: s\n"
    with pytest.raises(GpuRefsError):
        GpuRefs.load(write(tmp_path, "entries:\n" + e + e))


def test_missing_file(tmp_path):
    with pytest.raises(GpuRefsError):
        GpuRefs.load(tmp_path / "nope.yaml")
