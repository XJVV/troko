from pathlib import Path
from typing import Any

from mcp_vitaos.models.common import VitaOSToolError
from mcp_vitaos.models.search import SearchInput, SearchMatch, SearchResult
from mcp_vitaos.tools.vault import _normalize_vault_path
from mcp_vitaos.obsidian_client import ObsidianClient


def _extract_excerpt(item: dict[str, Any]) -> str:
    if "excerpt" in item and item["excerpt"]:
        return str(item["excerpt"])

    matches = item.get("matches")
    if isinstance(matches, list) and matches:
        snippets: list[str] = []
        for m in matches:
            if isinstance(m, dict) and "context" in m:
                snippets.append(str(m["context"]))
            elif isinstance(m, str):
                snippets.append(m)
        if snippets:
            return " ... ".join(snippets)

    return ""


async def search_knowledge(
    input: SearchInput,
    client: ObsidianClient,
) -> SearchResult:
    """Search for knowledge, references and notes in the vault."""
    query = input.query.strip()
    if not query:
        return SearchResult(query="", matches=[], total_count=0)

    raw_results = await client.search_text(query)

    matches: list[SearchMatch] = []
    for item in raw_results[: input.max_results]:
        raw_path = str(item.get("filename") or item.get("path") or "")
        try:
            path = _normalize_vault_path(raw_path)
        except VitaOSToolError:
            continue
        if not path:
            continue
        score = float(item.get("score", 0.0))
        excerpt = _extract_excerpt(item)

        stem = Path(path).stem
        matches.append(
            SearchMatch(
                path=path,
                title=stem,
                score=score,
                excerpt=excerpt,
            )
        )

    return SearchResult(
        query=query,
        matches=matches,
        total_count=len(matches),
    )
