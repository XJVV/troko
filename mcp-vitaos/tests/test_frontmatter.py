from mcp_vitaos.utils.frontmatter import build_frontmatter, build_note, parse_frontmatter


def test_parse_frontmatter_standard() -> None:
    content = """---
type: inbox
status: raw
tags:
  - test
---
# Body content
Here is some text.
"""
    fm, body = parse_frontmatter(content)
    assert fm["type"] == "inbox"
    assert fm["status"] == "raw"
    assert fm["tags"] == ["test"]
    assert "# Body content\nHere is some text.\n" in body


def test_parse_frontmatter_no_frontmatter() -> None:
    content = "# Just plain markdown\nNo yaml here."
    fm, body = parse_frontmatter(content)
    assert fm == {}
    assert body == content


def test_parse_frontmatter_empty() -> None:
    fm, body = parse_frontmatter("")
    assert fm == {}
    assert body == ""


def test_parse_frontmatter_empty_yaml_block() -> None:
    content = "---\n---\n# Body"
    fm, body = parse_frontmatter(content)
    assert fm == {}
    assert "# Body" in body


def test_parse_frontmatter_invalid_yaml() -> None:
    content = "---\n: : invalid yaml\n---\n# Body"
    fm, body = parse_frontmatter(content)
    assert fm == {}
    assert "# Body" in body


def test_build_frontmatter_and_note() -> None:
    data = {"type": "project", "status": "active", "title": "Árboles & Plantas"}
    fm_raw = build_frontmatter(data)
    assert fm_raw.startswith("---\n")
    assert "type: project" in fm_raw

    body = "# Árboles & Plantas\nContenido"
    note = build_note(data, body)

    assert note.startswith("---\n")
    assert "type: project" in note
    assert "status: active" in note
    assert "Árboles & Plantas" in note
    assert note.endswith("# Árboles & Plantas\nContenido")
