"""Small text helpers shared by the tools."""

import unicodedata


def normalize_text(value: str) -> str:
    """Lowercase and strip accents so "Descargás" matches "descargas" (voice-friendly)."""
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()
