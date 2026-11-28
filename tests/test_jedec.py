import pytest

from fakehw.kb.jedec import JedecTable, JedecTableError, is_valid_jedec_code


def test_builtin_jedec_table_loads_and_resolves_major_vendors():
    table = JedecTable.load()
    assert len(table.entries) >= 9
    assert table.lookup_code("802C").name == "Micron Technology"
    assert table.lookup_code("80AD").name == "SK Hynix"
    assert table.lookup_code("80CE").name == "Samsung"
    assert table.lookup_code("0198").name == "Kingston Technology"
    assert table.lookup_code("029E").name == "Corsair"
    assert table.lookup_code("830B").name == "Nanya Technology"
    assert table.lookup_code("04CB").name == "ADATA Technology"
    assert table.lookup_code("04CD").name == "G.Skill"
    assert table.lookup_code("04EF").name == "Team Group"
    assert table.lookup_code("802D") is None  # even parity -> invalid


def test_is_valid_jedec_code_rejects_even_parity_and_reserved_ids():
    assert is_valid_jedec_code("802C") is True
    assert is_valid_jedec_code("0198") is True
    assert is_valid_jedec_code("802D") is False  # bad parity
    assert is_valid_jedec_code("0000") is False  # even parity + id 0
    assert is_valid_jedec_code("FFFF") is False  # even parity + id 0x7F
    assert is_valid_jedec_code("8080") is False  # odd parity on both bytes, but reserved 7-bit ID 0
    assert is_valid_jedec_code("807F") is False  # reserved continuation byte 0x7F as ID
    assert is_valid_jedec_code("ZZZZ") is False


def test_jedec_table_rejects_invalid_entries(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text("entries:\n  - {bank: 0, id: 0, name: Bad, source: s}\n", encoding="utf-8")
    with pytest.raises(JedecTableError):
        JedecTable.load(p)
