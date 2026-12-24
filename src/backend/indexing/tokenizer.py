"""Mixed-language BM25 tokenizer (Latin word unigram + CJK character bigram) & token estimator."""

from __future__ import annotations

import re

# Cụm CJK: Kanji + Hiragana + Katakana + Hangul
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")
# Cụm Latin / Tiếng Việt / Số / Mã kỹ thuật có dấu nối
_LATIN_RE = re.compile(
    r"[A-Za-z0-9\u00c0-\u024f\u1e00-\u1eff]+(?:[-_./()][A-Za-z0-9\u00c0-\u024f\u1e00-\u1eff]+)*"
)
_COMBINED_RE = re.compile(f"({_CJK_RE.pattern})|({_LATIN_RE.pattern})")
_SPLIT_DELIM_RE = re.compile(r"[-_./()]+")
_COMMENT_ANCHOR_RE = re.compile(r"⟦CM:\d+⟧")
_FULLWIDTH = str.maketrans(
    "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ－＿．／（）",
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-_./()",
)


def clean_heading_text(text: str) -> str:
    """Strip internal comment anchor markers (e.g. `⟦CM:0⟧`) and collapse whitespace."""
    cleaned = _COMMENT_ANCHOR_RE.sub("", text or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def tokenize_for_bm25(text: str) -> str:
    """Normalize full-width chars, emit CJK bigrams and Latin/technical-code word unigrams."""
    s = _COMMENT_ANCHOR_RE.sub(" ", text or "").translate(_FULLWIDTH).lower()
    tokens: list[str] = []
    for m in _COMBINED_RE.finditer(s):
        cjk, latin = m.group(1), m.group(2)
        if cjk:
            if len(cjk) == 1:
                tokens.append(cjk)
            else:
                tokens.extend(cjk[i : i + 2] for i in range(len(cjk) - 1))
        elif latin:
            tokens.append(latin)
            parts = [p for p in _SPLIT_DELIM_RE.split(latin) if p and p != latin]
            tokens.extend(parts)
    return " ".join(tokens)


def estimate_tokens(text: str) -> int:
    """Fast heuristic token estimator (~1 token per CJK char, ~1.3 tokens per Latin word)."""
    if not text:
        return 0
    cjk_chars = sum(len(m.group(0)) for m in _CJK_RE.finditer(text))
    non_cjk = _CJK_RE.sub(" ", text)
    latin_words = len(non_cjk.split())
    return max(1, cjk_chars + int(latin_words * 1.3))
