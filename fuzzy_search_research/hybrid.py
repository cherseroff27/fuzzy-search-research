"""Experimental, fixed-depth hybrid. Does not read judgments or need descriptions."""
from collections import defaultdict

from rapidfuzz import fuzz

from .search import Match, Ranker, normalize_name

HYBRID = "hybrid_rrf"
DEPTH = 10
RRF_C = 60
HYBRID_PARAMETERS = {"candidate_methods": ["bm25", "char_tfidf"],
                     "candidate_depth": DEPTH, "reranker": "token_set_on_union",
                     "fusion": "equal_weight_rrf", "rrf_constant": RRF_C,
                     "missing_rank": "zero_contribution", "tie_break": "product_id"}


class HybridRanker:
    """Union of at most 20 candidates; three rank lists combined by RRF.

    Equal weights, deterministic ties. A component contributes nothing for a
    document absent from its list. Token Set scores <= 0 do not enter its list.
    """
    def __init__(self, docs, *, bm25=None, char_tfidf=None):
        self.by_id = {d.product_id: d.name for d in docs}
        self.bm25 = bm25 if bm25 is not None else Ranker("bm25", docs)
        self.char_tfidf = char_tfidf if char_tfidf is not None else Ranker("char_tfidf", docs)

    def fuse(self, raw_query, bm25, char_tfidf, k=10):
        if type(k) is not int or k < 1:
            raise ValueError("k must be a positive integer.")
        if len(bm25) > DEPTH or len(char_tfidf) > DEPTH:
            raise ValueError("Candidate list exceeds fixed depth.")
        q = normalize_name(raw_query)
        if not q:
            return []
        union = set(bm25) | set(char_tfidf)
        token = [(pid, fuzz.token_set_ratio(q, self.by_id[pid], processor=None)) for pid in union]
        token = [pid for pid, score in sorted(token, key=lambda x: (-x[1], x[0])) if score > 0]
        scores = defaultdict(float)
        for ranking in (bm25, char_tfidf, token):
            if len(set(ranking)) != len(ranking):
                raise ValueError("Duplicate candidate ID.")
            for rank, pid in enumerate(ranking, 1):
                scores[pid] += 1 / (RRF_C + rank)
        return [Match(pid, score) for pid, score in
                sorted(scores.items(), key=lambda x: (-x[1], x[0]))[:k]]

    def search(self, raw_query, k=10):
        return self.fuse(raw_query,
                         [m.product_id for m in self.bm25.search(raw_query, DEPTH)],
                         [m.product_id for m in self.char_tfidf.search(raw_query, DEPTH)], k)
