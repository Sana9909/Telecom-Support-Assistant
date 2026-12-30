"""Local keyword search that tolerates typos and shorthand.

Azure AI Search hybrid search can replace this class; vectors need a model.
"""

import math
from collections import Counter

from app.storage.releases import Document
from app.text import closest, subject

BODY_CREDIT = 0.5  # a word only in the body is weaker proof of the topic
MIN_COVERAGE = 0.5
TIE = 0.95


class SearchIndex:
    def __init__(self, documents: list[Document]):
        self._entries = [
            (d, Counter(subject(f"{d.title} {d.keywords}")), Counter(subject(d.body)))
            for d in documents
        ]
        seen = Counter(word for _, head, body in self._entries for word in {*head, *body})
        total = len(documents)
        self._weight = {w: math.log(1 + total / n) for w, n in seen.items()}
        self._unknown = math.log(1 + total)

    def on_topic(self, topic: str, allowed) -> list[Document]:
        return [d for d, _, _ in self._entries if d.topic == topic and allowed(d)]

    def mentions(self, topic: str, text: str) -> bool:
        terms = {closest(word, self._weight) for word in subject(text)}
        return any(
            terms & {*head, *body} for d, head, body in self._entries if d.topic == topic
        )

    def search(self, query: str, allowed) -> list[Document]:
        """Best matches first, leaving out any that miss most of the question."""
        return [d for _, d in self._ranked(query, allowed)]

    def tied_for_best(self, query: str, allowed) -> list[Document]:
        ranked = self._ranked(query, allowed)
        return [d for score, d in ranked if score >= ranked[0][0] * TIE]

    def _ranked(self, query: str, allowed) -> list[tuple[float, Document]]:
        terms = []
        for word in dict.fromkeys(subject(query)):
            known = closest(word, self._weight)
            terms.append((known, self._weight.get(known, self._unknown)))
        possible = sum(weight for _, weight in terms)
        if not possible:
            return []
        hits = []
        for document, head, body in self._entries:
            if not allowed(document):
                continue
            covered = score = 0.0
            on_subject = any(word in head for word, _ in terms)
            for word, weight in terms:
                if word in head:
                    covered += weight
                elif word in body:
                    covered += weight * BODY_CREDIT
                count = 3 * head[word] + body[word]
                score += weight * count / (count + 1.5)
            if on_subject and covered / possible >= MIN_COVERAGE:
                hits.append((score, document))
        return sorted(hits, key=lambda hit: (-hit[0], hit[1].id))
