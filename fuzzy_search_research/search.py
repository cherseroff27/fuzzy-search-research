"""Deterministic name-only retrieval. No access to needs, qrels or pool data."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import math
import re
import unicodedata

from rapidfuzz import fuzz
from rapidfuzz.distance import Levenshtein, DamerauLevenshtein, JaroWinkler

NORMALIZATION = "nfkc-casefold-yo-decimal-dimension-v1"
METHODS = ("substring", "levenshtein", "damerau_levenshtein", "jaro_winkler",
           "token_set", "char_tfidf", "bm25")
PARAMETERS = {"substring": {}, "levenshtein": {}, "damerau_levenshtein": {},
              "jaro_winkler": {"prefix_weight": 0.1}, "token_set": {},
              "char_tfidf": {"ngram_range": [3, 5], "tf": "raw", "idf": "smooth", "norm": "l2"},
              "bm25": {"k1": 1.2, "b": 0.75, "query_tf": "binary"}}


def normalize_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    value = re.sub(r"(?<=\d),(?=\d)", ".", value)
    value = re.sub(r"(?<=\d)\s*[xх×*]\s*(?=\d)", " x ", value)
    return " ".join(re.findall(r"\d+(?:\.\d+)*|[^\W\d_]+|%", value))


@dataclass(frozen=True)
class Document:
    product_id: str
    name: str


@dataclass(frozen=True)
class Match:
    product_id: str
    score: float


def prepare_documents(products):
    docs = tuple(Document(pid, normalize_name(name)) for pid, name in sorted(products))
    if not docs or len({d.product_id for d in docs}) != len(docs):
        raise ValueError("Empty catalogue or duplicate product ID.")
    return docs


def ngrams(text):
    return Counter(text[i:i+n] for n in range(3, 6) for i in range(len(text)-n+1))


class Ranker:
    def __init__(self, method, docs):
        if method not in METHODS:
            raise ValueError("Unknown method.")
        self.method, self.docs = method, docs
        self.postings = defaultdict(list)
        self.idf = {}
        if method in ("char_tfidf", "bm25"):
            features = [ngrams(d.name) if method == "char_tfidf" else Counter(d.name.split()) for d in docs]
            df = Counter(term for terms in features for term in terms)
            n = len(docs)
            if method == "char_tfidf":
                self.idf = {t: math.log((n+1)/(f+1))+1 for t, f in df.items()}
                for d, terms in zip(docs, features):
                    weights = {t: v*self.idf[t] for t, v in terms.items()}
                    norm = math.sqrt(sum(w*w for w in weights.values()))
                    for t, w in weights.items():
                        self.postings[t].append((d.product_id, w/norm))
            else:
                self.idf = {t: math.log1p((n-f+0.5)/(f+0.5)) for t, f in df.items()}
                avg = sum(sum(x.values()) for x in features)/n or 1
                for d, terms in zip(docs, features):
                    norm = 1.2*(0.25+0.75*sum(terms.values())/avg)
                    for t, v in terms.items():
                        self.postings[t].append((d.product_id, self.idf[t]*v*2.2/(v+norm)))

    def search(self, raw_query, k=10):
        if type(k) is not int or k < 1:
            raise ValueError("k must be a positive integer.")
        q = normalize_name(raw_query)
        if not q:
            return []
        method = self.method
        scores = defaultdict(float)
        if method == "char_tfidf":
            weights = {t: v*self.idf[t] for t, v in ngrams(q).items() if t in self.idf}
            norm = math.sqrt(sum(w*w for w in weights.values()))
            for t, w in weights.items():
                for pid, dw in self.postings[t]:
                    scores[pid] += (w/norm)*dw
        elif method == "bm25":
            for t in sorted(set(q.split())):
                for pid, weight in self.postings.get(t, ()):
                    scores[pid] += weight
        else:
            for d in self.docs:
                if not d.name:
                    continue
                if method == "substring":
                    score = len(q)/len(d.name) if q in d.name else 0
                elif method == "levenshtein":
                    score = Levenshtein.normalized_similarity(q, d.name)
                elif method == "damerau_levenshtein":
                    score = DamerauLevenshtein.normalized_similarity(q, d.name)
                elif method == "jaro_winkler":
                    score = JaroWinkler.normalized_similarity(q, d.name, prefix_weight=0.1)
                else:
                    score = fuzz.token_set_ratio(q, d.name, processor=None)/100
                if score > 0:
                    scores[d.product_id] = score
        return [Match(pid, score) for pid, score in
                sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:k] if score > 0]
