"""Decides which journey a free-text message belongs to.

RuleRouter uses word rules. A model router can replace it by returning the same
Route; policy checks and answers do not depend on how the route was chosen.
"""

from typing import Protocol

from pydantic import BaseModel

from app.storage.base import Topic
from app.text import SIZE, STOPWORDS, closest, find_details, stem, words


class Route(BaseModel):
    journey: str | None = None  # None: no rule fits, so try the knowledge base
    details: dict[str, str] = {}
    confidence: float = 0.0
    alternatives: list[str] = []  # set when two journeys fit equally well


class Router(Protocol):
    def route(self, text: str, topic: Topic) -> Route: ...


# (journey, weight, words). Every group must appear, in any order. Inside a
# group "/" means any of these. "-word" must not appear. "SIZE" is a data size.
RULES = [
    ("out_of_scope", 9, "another/someone/friend/friends/wife/wifes/husband/husbands/brother/brothers "
                        "balance/bill/invoice/account/customer/subscriptions"),
    ("out_of_scope", 9, "another/other customer/customers"),
    ("out_of_scope", 7, "port/porting"),
    ("out_of_scope", 7, "move/transfer number/line/ownership"),
    ("out_of_scope", 7, "sim swap"),
    ("out_of_scope", 7, "pay my bill/invoice -auto -automatic -long -if"),
    ("handover", 6, "agent/human/representative/operator"),
    ("handover", 6, "talk/speak/chat/connect/transfer someone/person/support/care/team/manager"),
    ("handover", 6, "real person"),
    ("cancel_subscription", 5, "unsubscribe"),
    ("cancel_subscription", 5, "stop/cancel/remove/deactivate/end/off "
                               "subscription/service/music/tune/video/game/streaming/pack"),
    ("buy_bundle", 4, "add/buy/purchase/need/want/give/extra/more data/bundle/SIZE "
                      "-refund -back -plan -usage -roaming -left"),
    ("balance", 3, "balance"),
    ("balance", 3, "left/remaining/much data/minutes/credit/texts -bundle -need -extra -add -buy"),
    ("invoice", 3, "invoice"),
    ("invoice", 3, "bill show/send/see/get/copy/download/latest/last/previous/month/much/why/"
                   "high/higher/up/increase/expensive -dispute -wrong -late"),
    ("subscriptions", 3, "subscribed/subscription/subscriptions"),
    ("subscriptions", 3, "active service/services/pack/packs"),
]

# These apply only while the named journey is the current topic.
FOLLOW_UPS = [
    ("subscriptions", "cancel_subscription", 5, "stop/cancel/remove/deactivate/end/rid"),
    ("cancel_subscription", "cancel_subscription", 5, "first/second/third/other"),
    ("invoice", "invoice", 4, "month/previous/last/before/earlier/older -dispute"),
    ("buy_bundle", "buy_bundle", 5, "SIZE -plan"),
]

ORDINALS = {"1": "1", "first": "1", "1st": "1", "2": "2", "second": "2", "2nd": "2",
            "3": "3", "third": "3", "3rd": "3"}


class _Rule:
    def __init__(self, journey: str, weight: int, pattern: str):
        self.journey, self.weight = journey, weight
        parts = pattern.split()
        self.needed = [{_key(w) for w in p.split("/")} for p in parts if p[0] != "-"]
        self.barred = {_key(p[1:]) for p in parts if p[0] == "-"}

    def fits(self, said: set[str]) -> bool:
        return not said & self.barred and all(said & group for group in self.needed)


def _key(word: str) -> str:
    return word if word == "SIZE" else stem(word)


_RULES = [_Rule(*rule) for rule in RULES]
_FOLLOW_UPS = [(current, _Rule(*rest)) for current, *rest in FOLLOW_UPS]
_VOCABULARY = {
    word
    for rule in [*_RULES, *(r for _, r in _FOLLOW_UPS)]
    for group in [*rule.needed, rule.barred]
    for word in group
}


class RuleRouter:
    def route(self, text: str, topic: Topic) -> Route:
        said = {self._read(word) for word in words(text)}
        details = find_details(text)
        choice = {ORDINALS[w] for w in words(text) if w in ORDINALS}
        if said - STOPWORDS == {"bill"}:
            return Route(journey="invoice", details=details, confidence=1.0)

        rules = [*_RULES, *(r for current, r in _FOLLOW_UPS if current == topic.journey)]
        scores: dict[str, int] = {}
        for rule in rules:
            if rule.fits(said):
                scores[rule.journey] = max(rule.weight, scores.get(rule.journey, 0))
        if not scores:
            return Route(details=details)

        ranked = sorted(scores, key=lambda journey: -scores[journey])
        best = scores[ranked[0]]
        if ranked[0] == "cancel_subscription" and len(choice) == 1:
            details["choice"] = choice.pop()
        return Route(
            journey=ranked[0],
            details=details,
            confidence=round(best / sum(scores.values()), 2),
            alternatives=[j for j in ranked if scores[j] == best] if len(ranked) > 1 else [],
        )

    @staticmethod
    def _read(word: str) -> str:
        if SIZE.fullmatch(word):
            return "SIZE"
        if word in STOPWORDS:
            return stem(word)
        return closest(stem(word), _VOCABULARY) or stem(word)
