"""Small BM25 search over tool names, descriptions and parameter names. No dependencies."""

from __future__ import annotations

import math
import re
from collections import Counter

STOPWORDS = frozenset(
    "a an and are at be by can do does for from how i in into is it its me my of on or "
    "please s some that the this to use what when which with you your".split()
)

# Words people say -> words tool authors write. Matches through these count half.
SYNONYMS = {
    "folder": "directory", "repo": "repository", "pr": "pull request", "bug": "issue", "ticket": "issue",
    "website": "url page", "webpage": "url page", "site": "url page", "open": "navigate create",
    "visit": "navigate", "find": "search", "look": "search", "remember": "memory store", "save": "write store",
    "download": "fetch url", "make": "create", "raise": "create", "new": "create", "remove": "delete",
    "forget": "delete", "picture": "screenshot image", "photo": "screenshot image", "switch": "checkout",
    "js": "javascript", "db": "database", "rename": "move", "uncommitted": "unstaged staged status",
}


def _stem(word: str) -> str:
    """Crude on purpose: it only has to treat queries and descriptions the same way."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "xes", "sses")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    if len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
    elif len(word) > 4 and word.endswith("ed"):
        word = word[:-2]
    if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "lsz":
        word = word[:-1]  # committ -> commit
    if len(word) > 3 and word.endswith("e"):
        word = word[:-1]  # merge / merged -> merg
    return word


def tokenize(text: str) -> list[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)  # split camelCase
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOPWORDS]


_SYNONYMS = {_stem(word): tokenize(other) for word, other in SYNONYMS.items()}


class Index:
    def __init__(self, tools: dict[str, tuple[str, str, list[str]]]):
        """tools: qualified name -> (server, description, parameter names)."""
        names = {q: tokenize(q.removeprefix(f"{server}.")) for q, (server, _, _) in tools.items()}
        by_server: dict[str, list[set[str]]] = {}
        for qualified, (server, _, _) in tools.items():
            by_server.setdefault(server, []).append(set(names[qualified]))
        # A prefix every tool of a server carries ("API-", "browser_") says nothing about which tool.
        shared = {s: set.intersection(*sets) if len(sets) >= 3 else set() for s, sets in by_server.items()}

        self.servers = {q: server for q, (server, _, _) in tools.items()}
        self.docs: dict[str, Counter[str]] = {}
        for qualified, (server, description, params) in tools.items():
            words = [w for name in names[qualified] for w in [name] * (1 if name in shared[server] else 3)]
            words += tokenize(server) * 2
            words += tokenize(description)[:200] + tokenize(" ".join(params))
            self.docs[qualified] = Counter(words)
        lengths = [sum(d.values()) for d in self.docs.values()]
        self.average = sum(lengths) / len(lengths) if lengths else 1.0
        self.frequency = Counter(word for d in self.docs.values() for word in d)

    def search(
        self, query: str, limit: int = 8, server: str | None = None, k1: float = 1.2, b: float = 0.75
    ) -> list[str]:
        words = dict.fromkeys(tokenize(query), 1.0)
        for word in list(words):
            for other in _SYNONYMS.get(word, []):
                words.setdefault(other, 0.5)
        scores: dict[str, float] = {}
        total = len(self.docs)
        for name, doc in self.docs.items():
            if server and self.servers[name] != server:
                continue
            length = sum(doc.values())
            score = 0.0
            for word, weight in words.items():
                tf = doc.get(word, 0)
                if not tf:
                    continue
                df = self.frequency[word]
                idf = math.log(1 + (total - df + 0.5) / (df + 0.5))
                score += weight * idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / self.average))
            if score:
                scores[name] = score
        return sorted(scores, key=lambda n: (-scores[n], n))[:limit]
