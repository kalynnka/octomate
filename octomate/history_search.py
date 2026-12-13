"""The text shared by history queries and SQLite's derived search index."""

from unicodedata import name


def is_han(character: str) -> bool:
    return name(character, "").startswith(
        ("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")
    )


def history_search_text(value: str) -> str:
    """Separate Han characters while preserving English words for Porter stemming."""
    return "".join(
        f" {character} " if is_han(character) else character for character in value
    )
