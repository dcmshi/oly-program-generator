# processors/windows.py
"""Overlapping character windows over a long section (REFAC-8).

Shared by the principle extractor and the program-template parser, which each
pay one LLM call per window.
"""


def overlapping_windows(text: str, size: int, overlap: int) -> list[str]:
    """`text` cut into windows of `size` chars, each starting `size - overlap`
    after the one before, so nothing past the first is dropped (I-M8).

    Stops at the first window that reaches the end: one more would lie inside
    it and pay a call for text already read (BUG-21 — 15,001 chars gave
    windows of 8,000 / 7,501 / 1). A text of at most `size` chars, the empty
    one included, is one window.
    """
    if not 0 <= overlap < size:
        raise ValueError(f"overlap must be in [0, size), got overlap={overlap}, size={size}")
    step = size - overlap
    windows = []
    for start in range(0, max(len(text), 1), step):
        windows.append(text[start:start + size])
        if start + size >= len(text):
            break
    return windows
