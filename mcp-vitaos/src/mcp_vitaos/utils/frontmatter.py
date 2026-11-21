from typing import Any

import yaml


def parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter and markdown body from note content.

    Returns:
        tuple of (frontmatter_dict, body_content)
    """
    if not content.startswith("---"):
        return {}, content

    lines = content.splitlines(keepends=True)
    if len(lines) < 2 or lines[0].strip() != "---":
        return {}, content

    closing_index = -1
    for i in range(1, len(lines)):
        line_stripped = lines[i].strip()
        if line_stripped in ("---", "..."):
            closing_index = i
            break

    if closing_index == -1:
        return {}, content

    yaml_text = "".join(lines[1:closing_index])
    body_text = "".join(lines[closing_index + 1 :])

    try:
        data = yaml.safe_load(yaml_text)
        if not isinstance(data, dict):
            data = {}
    except yaml.YAMLError:
        data = {}

    return data, body_text


def build_frontmatter(fields: dict[str, Any]) -> str:
    """Serialize a dict to YAML wrapped in --- delimiters."""
    if not fields:
        return "---\n---\n"
    yaml_str = yaml.dump(
        fields,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    )
    return f"---\n{yaml_str}---\n"


def build_note(frontmatter: dict[str, Any], body: str) -> str:
    """Combine frontmatter dict and body into a complete markdown string."""
    fm = build_frontmatter(frontmatter)
    body_clean = body.lstrip("\r\n")
    if body_clean:
        return f"{fm}{body_clean}"
    return fm
