"""The text shared by history queries and SQLite's derived search index."""

from unicodedata import name


def history_search_text(value: str) -> str:
    """Separate Han characters while preserving English words for Porter stemming."""
    return "".join(
        f" {character} "
        if name(character, "").startswith(
            ("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")
        )
        else character
        for character in value
    )
