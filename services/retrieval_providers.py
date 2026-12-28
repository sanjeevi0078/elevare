"""
Pluggable, Air-Gapped Embedding & Reranking Providers
=====================================================
Default providers are 100% deterministic, 0-GB, and offline (zero Hugging Face downloads):

- `HashedEmbeddingProvider` (`EMBEDDING_MODE` = "lexical" | "hashed"):
  signed feature-hashing of stopword-filtered word unigrams, bigrams, and boundary-marked
  character trigrams into an L2-normalized `EMBEDDING_DIM` vector using BLAKE2b (stable across
  processes, unlike Python's randomized `hash()`). Character trigrams give typo/morphology
  robustness that complements PostgreSQL full-text search.
- `LexicalProximityReranker` (`RERANKER_MODE` = "lexical_proximity"):
  BM25-style IDF over the candidate pool on light-stemmed terms + fuzzy (trigram) term matching
  + exact phrase bonus + minimal-window term proximity + heading boost.

Optional adapters (never used in tests / CI):
- `OpenAICompatibleEmbeddingProvider`: `/embeddings` on local MLX / Tailscale endpoints,
  protected by the Sprint 2 air-gap URL guard (`ALLOW_REMOTE_PUBLIC_LLM=false`).
- `SentenceTransformerEmbeddingProvider` / `CrossEncoderReranker`: lazy-imported local models.
"""

from __future__ import annotations

import hashlib
import math
import re
from functools import lru_cache
from typing import Dict, List, Optional, Protocol, Sequence, Set, Tuple

from config import settings

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")

STOPWORDS: Set[str] = {
    "a", "an", "the", "and", "or", "but", "if", "then", "else", "of", "to", "in", "on", "for",
    "with", "by", "at", "from", "as", "is", "are", "was", "were", "be", "been", "being", "it",
    "its", "this", "that", "these", "those", "do", "does", "did", "doing", "how", "what", "when",
    "where", "which", "who", "whom", "why", "can", "could", "should", "would", "will", "shall",
    "may", "might", "must", "i", "we", "you", "they", "he", "she", "my", "our", "your", "their",
    "me", "us", "them", "about", "into", "over", "under", "so", "not", "no", "yes", "than",
    "too", "very", "just", "also", "any", "all", "some", "such", "there", "here", "have", "has",
    "had", "having", "up", "down", "out", "more", "most", "less", "per", "via",
}


def tokenize(text: str, *, keep_stopwords: bool = False) -> List[str]:
    """Lowercase alphanumeric tokenizer with optional stopword filtering."""
    tokens = _TOKEN_RE.findall((text or "").lower())
    if keep_stopwords:
        return tokens
    return [t for t in tokens if t not in STOPWORDS]


_VOWELS = set("aeiouy")


@lru_cache(maxsize=65536)
def light_stem(token: str) -> str:
    """Deterministic light suffix stemmer (plural / -ing / -ed / -ly / trailing -e).

    Aligns reranker term matching with PostgreSQL `english` FTS stemming so the rerank stage
    never undoes a correct stage-1 match on morphology (raised ~ raising, hires ~ hired).
    """
    t = token
    if len(t) <= 3 or not t.isalpha():
        return t
    if t.endswith("ies") and len(t) > 4:
        t = t[:-3] + "y"
    elif t.endswith(("sses", "shes", "ches", "xes", "zes")):
        t = t[:-2]
    elif t.endswith("s") and not t.endswith(("ss", "us", "is")):
        t = t[:-1]
    for suffix in ("ingly", "edly", "ing", "ed", "ly"):
        if t.endswith(suffix) and len(t) - len(suffix) >= 3:
            stem = t[: -len(suffix)]
            if not any(ch in _VOWELS for ch in stem):
                break
            t = stem
            if len(t) >= 4 and t[-1] == t[-2] and t[-1] not in "lsz":
                t = t[:-1]  # planned -> plann -> plan
            break
    if len(t) > 4 and t.endswith("e"):
        t = t[:-1]
    return t


def char_trigrams(token: str) -> List[str]:
    padded = f"#{token}#"
    if len(padded) < 3:
        return [padded]
    return [padded[i : i + 3] for i in range(len(padded) - 2)]


@lru_cache(maxsize=65536)
def _trigram_set(token: str) -> frozenset:
    return frozenset(char_trigrams(token))


def trigram_similarity(a: str, b: str) -> float:
    """Jaccard similarity over boundary-marked character trigrams (typo-robust)."""
    if a == b:
        return 1.0
    sa, sb = _trigram_set(a), _trigram_set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _stable_hash(feature: str) -> int:
    return int.from_bytes(hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest(), "big")


# =============================================================================
# EMBEDDING PROVIDERS
# =============================================================================


class EmbeddingProvider(Protocol):
    name: str
    dim: int

    def embed(self, text: str) -> List[float]: ...

    def embed_many(self, texts: Sequence[str]) -> List[List[float]]: ...


class HashedEmbeddingProvider:
    """Deterministic 0-GB signed feature-hashing dense embedder (L2-normalized)."""

    name = "hashed"

    def __init__(
        self,
        dim: Optional[int] = None,
        *,
        word_weight: float = 1.0,
        bigram_weight: float = 0.5,
        trigram_weight: float = 0.35,
    ) -> None:
        self.dim = int(dim or settings.EMBEDDING_DIM)
        self.word_weight = word_weight
        self.bigram_weight = bigram_weight
        self.trigram_weight = trigram_weight

    def _add(self, vec: List[float], feature: str, weight: float) -> None:
        h = _stable_hash(feature)
        idx = h % self.dim
        sign = 1.0 if (h >> 63) & 1 == 0 else -1.0
        vec[idx] += sign * weight

    def embed(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        tokens = tokenize(text)
        for tok in tokens:
            self._add(vec, f"w:{tok}", self.word_weight)
            for tri in char_trigrams(tok):
                self._add(vec, f"c:{tri}", self.trigram_weight)
        for a, b in zip(tokens, tokens[1:]):
            self._add(vec, f"b:{a}_{b}", self.bigram_weight)
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0.0:
            return vec
        return [round(v / norm, 8) for v in vec]

    def embed_many(self, texts: Sequence[str]) -> List[List[float]]:
        return [self.embed(t) for t in texts]


class OpenAICompatibleEmbeddingProvider:
    """Optional `/embeddings` adapter for local MLX / private Tailscale endpoints (air-gap guarded)."""

    name = "openai_compatible"

    def __init__(self, base_url: Optional[str] = None, model: Optional[str] = None, dim: Optional[int] = None) -> None:
        from services.model_gateway import validate_llm_base_url

        self.base_url = validate_llm_base_url(
            base_url or settings.LLM_BASE_URL,
            allow_remote_public=settings.ALLOW_REMOTE_PUBLIC_LLM,
        ).rstrip("/")
        self.model = model or settings.EMBEDDING_MODEL
        self.dim = int(dim or settings.EMBEDDING_DIM)

    def embed_many(self, texts: Sequence[str]) -> List[List[float]]:
        import httpx

        headers = {"Authorization": f"Bearer {settings.LLM_API_KEY}"} if settings.LLM_API_KEY else {}
        resp = httpx.post(
            f"{self.base_url}/embeddings",
            json={"model": self.model, "input": list(texts)},
            headers=headers,
            timeout=30.0,
        )
        resp.raise_for_status()
        data = sorted(resp.json().get("data", []), key=lambda d: d.get("index", 0))
        out: List[List[float]] = []
        for item in data:
            vec = [float(x) for x in item["embedding"]][: self.dim]
            vec += [0.0] * (self.dim - len(vec))
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out

    def embed(self, text: str) -> List[float]:
        return self.embed_many([text])[0]


class SentenceTransformerEmbeddingProvider:
    """Optional local sentence-transformers adapter (lazy import; never used in CI)."""

    name = "sentence_transformers"

    def __init__(self, model_name: str = "sentence-transformers/all-MiniLM-L6-v2", dim: Optional[int] = None) -> None:
        from sentence_transformers import SentenceTransformer  # lazy, optional

        self._model = SentenceTransformer(model_name, device="cpu")
        self.dim = int(dim or settings.EMBEDDING_DIM)

    def embed_many(self, texts: Sequence[str]) -> List[List[float]]:
        vecs = self._model.encode(list(texts), normalize_embeddings=True)
        out: List[List[float]] = []
        for v in vecs:
            vec = [float(x) for x in v][: self.dim]
            vec += [0.0] * (self.dim - len(vec))
            out.append(vec)
        return out

    def embed(self, text: str) -> List[float]:
        return self.embed_many([text])[0]


_PROVIDER_CACHE: Dict[Tuple[str, int], EmbeddingProvider] = {}


def get_embedding_provider(mode: Optional[str] = None) -> EmbeddingProvider:
    """Resolve the embedding provider. `lexical` and `hashed` BOTH map to the 0-GB hashed provider
    (preserving Sprint 2 `EMBEDDING_MODE="lexical"` co-founder matching compatibility)."""
    resolved = (mode or settings.EMBEDDING_MODE or "lexical").lower()
    key = (resolved, int(settings.EMBEDDING_DIM))
    if key in _PROVIDER_CACHE:
        return _PROVIDER_CACHE[key]
    if resolved in ("lexical", "hashed"):
        provider: EmbeddingProvider = HashedEmbeddingProvider()
    elif resolved == "openai_compatible":
        provider = OpenAICompatibleEmbeddingProvider()
    elif resolved == "sentence_transformers":
        try:
            provider = SentenceTransformerEmbeddingProvider()
        except Exception:
            provider = HashedEmbeddingProvider()
    else:
        provider = HashedEmbeddingProvider()
    _PROVIDER_CACHE[key] = provider
    return provider


# =============================================================================
# RERANKER PROVIDERS
# =============================================================================


class RerankerProvider(Protocol):
    name: str

    def rerank(self, query: str, documents: Sequence[str]) -> List[float]: ...


class LexicalProximityReranker:
    """Deterministic 0-GB reranker: BM25-IDF + fuzzy term match + phrase + proximity + heading boost."""

    name = "lexical_proximity"

    def __init__(
        self,
        *,
        k1: float = 1.2,
        b: float = 0.75,
        stem: bool = True,
        fuzzy_threshold: float = 0.45,
        fuzzy_weight: float = 0.85,
        phrase_bonus: float = 0.6,
        proximity_weight: float = 0.5,
        heading_bonus: float = 0.25,
    ) -> None:
        self.k1 = k1
        self.b = b
        self.stem = stem
        self.fuzzy_threshold = fuzzy_threshold
        self.fuzzy_weight = fuzzy_weight
        self.phrase_bonus = phrase_bonus
        self.proximity_weight = proximity_weight
        self.heading_bonus = heading_bonus

    def _match(
        self, q_stem: str, q_raw: str, stem_vocab: Set[str], raw_to_stem: Dict[str, str]
    ) -> Tuple[Optional[str], float]:
        """Exact match on the (stemmed) term, else fuzzy trigram match on SURFACE forms.

        Fuzzy matching runs on surface words (typo `vestng` ~ `vesting`) and is then mapped to
        the document's stemmed term so term frequency is counted consistently.
        """
        if q_stem in stem_vocab:
            return q_stem, 1.0
        best_tok, best_sim = None, 0.0
        for tok in raw_to_stem:
            if abs(len(tok) - len(q_raw)) > 4:
                continue
            sim = trigram_similarity(q_raw, tok)
            if sim > best_sim:
                best_tok, best_sim = tok, sim
        if best_tok is not None and best_sim >= self.fuzzy_threshold:
            return raw_to_stem[best_tok], self.fuzzy_weight * best_sim
        return None, 0.0

    def _stem(self, tok: str) -> str:
        return light_stem(tok) if self.stem else tok

    def _terms(self, text: str) -> List[str]:
        return [self._stem(t) for t in tokenize(text)]

    def rerank(self, query: str, documents: Sequence[str]) -> List[float]:
        if not documents:
            return []
        q_pairs: Dict[str, str] = {}
        for raw in tokenize(query):
            q_pairs.setdefault(self._stem(raw), raw)
        q_terms = list(q_pairs)
        if not q_terms:
            return [0.0 for _ in documents]

        raw_tokens = [tokenize(d) for d in documents]
        doc_tokens = [[self._stem(t) for t in toks] for toks in raw_tokens]
        doc_vocabs = [set(toks) for toks in doc_tokens]
        raw_maps = [
            {r: st for r, st in zip(raws, stems)} for raws, stems in zip(raw_tokens, doc_tokens)
        ]
        n_docs = len(documents)
        avgdl = max(1.0, sum(len(t) for t in doc_tokens) / n_docs)

        # Resolve exact / fuzzy matches per (term, doc) once
        matches: List[Dict[str, Tuple[Optional[str], float]]] = [
            {q: self._match(q, q_pairs[q], vocab, rmap) for q in q_terms}
            for vocab, rmap in zip(doc_vocabs, raw_maps)
        ]
        df: Dict[str, int] = {
            q: sum(1 for m in matches if m[q][0] is not None) for q in q_terms
        }

        scores: List[float] = []
        for idx, toks in enumerate(doc_tokens):
            dl = max(1, len(toks))
            score = 0.0
            positions: List[List[int]] = []
            for q in q_terms:
                tok, weight = matches[idx][q]
                if tok is None:
                    continue
                tf = toks.count(tok)
                idf = math.log(1.0 + (n_docs - df[q] + 0.5) / (df[q] + 0.5))
                denom = tf + self.k1 * (1.0 - self.b + self.b * dl / avgdl)
                score += weight * idf * (tf * (self.k1 + 1.0)) / denom
                positions.append([i for i, t in enumerate(toks) if t == tok])

            # Exact phrase bonus over adjacent query-term bigrams
            joined = " ".join(toks)
            for a, b in zip(q_terms, q_terms[1:]):
                if f"{a} {b}" in joined:
                    score += self.phrase_bonus

            # Proximity bonus: minimal window covering all matched terms
            if len(positions) >= 2:
                window = _min_window(positions)
                if window is not None:
                    score += self.proximity_weight * (len(positions) / (1.0 + window))

            # Heading boost: query terms present in first line / markdown heading
            first_line = self._terms((documents[idx].strip().splitlines() or [""])[0])
            if first_line and any(q in first_line for q in q_terms):
                score += self.heading_bonus

            scores.append(round(score, 6))
        return scores


def _min_window(positions: List[List[int]]) -> Optional[int]:
    """Smallest token span containing at least one position from every list."""
    events: List[Tuple[int, int]] = []
    for li, plist in enumerate(positions):
        for p in plist:
            events.append((p, li))
    if not events:
        return None
    events.sort()
    need = len(positions)
    counts: Dict[int, int] = {}
    have = 0
    left = 0
    best: Optional[int] = None
    for right in range(len(events)):
        pos_r, li_r = events[right]
        counts[li_r] = counts.get(li_r, 0) + 1
        if counts[li_r] == 1:
            have += 1
        while have == need:
            pos_l, li_l = events[left]
            span = pos_r - pos_l
            best = span if best is None else min(best, span)
            counts[li_l] -= 1
            if counts[li_l] == 0:
                have -= 1
            left += 1
    return best


class CrossEncoderReranker:
    """Optional local cross-encoder reranker (lazy import; never used in CI)."""

    name = "cross_encoder"

    def __init__(self, model_name: str = "cross-encoder/ms-marco-MiniLM-L-6-v2") -> None:
        from sentence_transformers import CrossEncoder  # lazy, optional

        self._model = CrossEncoder(model_name, device="cpu")

    def rerank(self, query: str, documents: Sequence[str]) -> List[float]:
        if not documents:
            return []
        return [float(s) for s in self._model.predict([(query, d) for d in documents])]


_RERANKER_CACHE: Dict[str, RerankerProvider] = {}


def get_reranker(mode: Optional[str] = None) -> RerankerProvider:
    resolved = (mode or settings.RERANKER_MODE or "lexical_proximity").lower()
    if resolved in _RERANKER_CACHE:
        return _RERANKER_CACHE[resolved]
    if resolved == "cross_encoder":
        try:
            reranker: RerankerProvider = CrossEncoderReranker()
        except Exception:
            reranker = LexicalProximityReranker()
    else:
        reranker = LexicalProximityReranker()
    _RERANKER_CACHE[resolved] = reranker
    return reranker
