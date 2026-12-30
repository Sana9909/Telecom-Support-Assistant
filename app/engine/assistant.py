"""Works out what a message means in context, then gets the reply."""

import re

from app.engine.conversation import Reply
from app.engine.policy import ACCOUNT_READS, refusal
from app.engine.router import ORDINALS, Route, Router, RuleRouter
from app.services.accounts import AccountService
from app.services.knowledge import KnowledgeReply, KnowledgeService
from app.services.telecom import SignInExpired, TelecomUnavailable
from app.storage.base import Customer, Focus, Option, Topic
from app.text import SIZE, find_details, subject, words

KNOWLEDGE_JOURNEYS = {
    "plan": "plan_question", "faq": "plan_question",
    "policy": "policy_question", "guide": "troubleshooting",
}

BALANCE = Option(label="Check my balance", journey="balance")
INVOICE = Option(label="See my bill", journey="invoice")
SUBSCRIPTIONS = Option(label="List my subscriptions", journey="subscriptions")
BUY = Option(label="Buy more data", journey="buy_bundle")
CANCEL = Option(label="Cancel a subscription", journey="cancel_subscription")
PERSON = Option(label="Talk to a person", journey="handover")
PLANS = Option(label="Compare plans", journey="plan_question", query="compare all plans")
PROBLEM = Option(label="Fix a phone problem", journey="troubleshooting")
USAGE = Option(label="How to check data usage", journey="plan_question",
               query="checking your data usage")
HOURS = Option(label="Support opening hours", journey="plan_question",
               query="support opening hours")
DISPUTE = Option(label="How to dispute a charge", journey="policy_question",
                 query="disputing a charge on your bill")
PROBLEMS = [
    Option(label=label, journey="troubleshooting", query=label)
    for label in ("Mobile data not working", "Slow mobile internet",
                  "Cannot make or receive calls", "Cannot send text messages", "SIM not detected")
]
CHOICES = {o.journey: o for o in (BALANCE, INVOICE, SUBSCRIPTIONS, BUY, CANCEL, PERSON)}

# Journeys that need actions or an agent desk (phases 5 and 6).
NOT_BUILT = {
    "buy_bundle": ("I can't buy data for you in this version. Nothing has been bought.", [PLANS]),
    "cancel_subscription": (
        "I can't cancel subscriptions in this version. Nothing has been cancelled.", [HOURS]),
    "handover": ("I can't connect you to a person in this version.", [HOURS]),
}

NEEDS_SIGN_IN = {
    "balance": "Please sign in to see your balance.",
    "invoice": "Please sign in to see your bill.",
    "subscriptions": "Please sign in to see your subscriptions.",
}
WRONG_ACCOUNT_TYPE = {
    "balance": ("You're on postpaid, so there is no prepaid balance to show. "
                "I can show your bill instead.", [INVOICE, USAGE]),
    "invoice": ("You're on prepaid, so there are no bills. "
                "I can show your balance instead.", [BALANCE]),
}
AFTER_READ = {"balance": [PLANS], "invoice": [DISPUTE], "subscriptions": []}
UNAVAILABLE = "I can't reach your account details right now. Please try again in a few minutes."

OUT_OF_SCOPE = "I can't help with that here. I can help with plans, policies and phone problems."
MENU = "What would you like help with?"
NOTHING_TO_CONFIRM = "There's nothing waiting for a yes or no. " + MENU
WHICH_PROBLEM = "What isn't working?"
WHICH_FIRST = "Which would you like first?"
STEPS_FAILED = "Sorry those steps didn't fix it. What would you like to do next?"

OLDER = {"previous", "before", "earlier", "last", "older"}
WHY = {"why", "high", "higher", "up", "increase", "increased", "expensive", "more"}
YES_NO = {"yes", "yeah", "yep", "yup", "sure", "no", "nope"}
POINTERS = {"it", "its", "that", "those", "them", "one"}
FIX_WORDS = {"work", "help", "fix", "try", "tried", "same", "problem", "issue", "happen", "already"}
FILLER = {"one", "instead", "phone", "mean", "wait", "actually", "sorry", "using"}


class Assistant:
    def __init__(
        self, knowledge: KnowledgeService, accounts: AccountService | None = None,
        router: Router | None = None,
    ):
        self._parts = (knowledge, accounts, router or RuleRouter())

    def __call__(self, text: str, topic: Topic, customer: Customer | None = None) -> Reply:
        return _Exchange(*self._parts, customer).reply(text, topic)


class _Exchange:
    """One message and its reply, for one customer."""

    def __init__(self, knowledge, accounts, router, customer: Customer | None):
        self._knowledge: KnowledgeService = knowledge
        self._accounts: AccountService | None = accounts
        self._router: Router = router
        self._customer = customer

    def reply(self, text: str, topic: Topic) -> Reply:
        said = words(text)
        if option := self._chosen(text, topic):
            return self._open(option, topic)
        if said and set(said) <= YES_NO:
            return self._ask_menu(NOTHING_TO_CONFIRM, topic)
        if re.search(r"\b(go|get|take me) back\b(?! (my|the) money)", " ".join(said)) and topic.paused:
            return self._resume(topic)

        details = find_details(text)
        route = self._router.route(text, topic)
        if len(route.alternatives) > 1:
            options = [CHOICES[j] for j in route.alternatives if j in CHOICES]
            return self._unclear(WHICH_FIRST, options, topic, route.confidence)
        if route.journey == "out_of_scope":
            return self._out_of_scope(topic, route.confidence)
        if route.journey:
            return self._account(route, text, topic)
        return self._from_knowledge(text, said, details, topic)

    # Understanding a message in context

    def _chosen(self, text: str, topic: Topic) -> Option | None:
        for option in topic.options:
            if option.label.casefold() == text.strip().casefold():
                return option
        about = [w for w in words(text) if w not in {"the", "one", "option", "number"}]
        if len(about) == 1 and about[0] in ORDINALS:
            position = int(ORDINALS[about[0]]) - 1
            if position < len(topic.options):
                return topic.options[position]
        return None

    def _from_knowledge(self, text, said, details, topic: Topic) -> Reply:
        about = [w for w in subject(text) if w not in FILLER and not SIZE.fullmatch(w)]
        waiting = {"device", "account_type"} & set(details) and any(
            find_details(o.label).keys() & details.keys() for o in topic.options
        )

        # Only a detail, such as "iphone 15": finish the question already asked.
        if details and topic.query and (waiting or not [w for w in about if not w.isdigit()]):
            return self._look_up(_replace_details(topic.query, details), topic, details)

        if topic.source_topic:
            failed = {"not", "still", "tried", "same", "already"} & set(said)
            if topic.journey == "troubleshooting" and failed and set(about) <= FIX_WORDS:
                return self._finish(
                    Reply(text=STEPS_FAILED), "troubleshooting", topic, topic.query,
                    options=[PERSON, HOURS], source_topic=topic.source_topic,
                )
            # "it" means the last answer, unless that answer never mentions the subject.
            if POINTERS & set(said) and (
                not about or self._knowledge.mentions(topic.source_topic, text)
            ):
                return self._again(topic, details)

        reply = self._look_up(text, topic, details)
        if reply.route != "out_of_scope":
            return reply
        if POINTERS & set(said) and topic.source_topic:
            return self._again(topic, details)
        if "work" in about:
            return self._ask_problem(topic)
        if not about or set(about) <= {"help"}:
            return self._ask_menu(MENU, topic, details)
        return reply

    # Getting the reply

    def _look_up(self, query: str, topic: Topic, details: dict[str, str]) -> Reply:
        device = details.get("device") or topic.device
        found = self._knowledge.answer(
            query, device, self._customer.account_type if self._customer else None
        )
        if found.answer == "no_source":
            return self._finish(found, "out_of_scope", topic, None, details=details)
        return self._found(found, query, topic, details)

    def _again(self, topic: Topic, details: dict[str, str]) -> Reply:
        known = {**topic.details, "device": topic.device, **details}
        found = self._knowledge.about(topic.source_topic, known)
        return self._found(found, topic.query, topic, details)

    def _found(self, found: KnowledgeReply, query, topic: Topic, details) -> Reply:
        journey = KNOWLEDGE_JOURNEYS.get(found.kind, "out_of_scope")
        options = [Option(label=b, journey=journey, query=b) for b in found.buttons]
        if journey == "troubleshooting" and topic.device:
            details = {"device": topic.device, **details}
        return self._finish(
            found, journey, topic, query, options=options, details=details,
            source_topic=found.source_topic,
        )

    def _account(self, route: Route, text: str, topic: Topic) -> Reply:
        if route.journey in ACCOUNT_READS:
            return self._read_account(route, text, topic)
        message, options = NOT_BUILT[route.journey]
        return self._finish(
            Reply(text=message), route.journey, topic, text,
            options=options, details=route.details, confidence=route.confidence,
        )

    def _read_account(self, route: Route, text: str, topic: Topic) -> Reply:
        journey, details = route.journey, dict(route.details)
        # Checked on every read, whatever happened earlier in the chat.
        answer = refusal(journey, self._customer) or "answered"
        if answer == "needs_sign_in":
            message, options = NEEDS_SIGN_IN[journey], []
        elif answer == "wrong_account_type":
            message, options = WRONG_ACCOUNT_TYPE[journey]
        else:
            try:
                message, options = self._account_text(journey, text, topic, details)
            except SignInExpired:
                answer, message, options = "needs_sign_in", NEEDS_SIGN_IN[journey], []
            except TelecomUnavailable:
                answer, message, options = "service_unavailable", UNAVAILABLE, [CHOICES[journey]]
        return self._finish(
            Reply(text=message, answer=answer), journey, topic, text,
            options=options, details=details, confidence=route.confidence,
        )

    def _account_text(self, journey, text, topic: Topic, details) -> tuple[str, list[Option]]:
        if journey == "balance":
            message = self._accounts.balance(self._customer)
        elif journey == "subscriptions":
            message = self._accounts.subscriptions(self._customer)
        else:
            said, position = set(words(text)), 0
            if topic.journey == "invoice" and "bill" in topic.details and said & OLDER:
                position = int(topic.details["bill"]) + 1
            message = self._accounts.invoice(self._customer, position, bool(said & WHY))
            details["bill"] = str(position)
        return message, AFTER_READ[journey]

    def _open(self, option: Option, topic: Topic) -> Reply:
        if option.query:
            return self._look_up(option.query, topic, find_details(option.query))
        if option.journey == "troubleshooting":
            return self._ask_problem(topic)
        return self._account(Route(journey=option.journey, confidence=1.0), option.label, topic)

    def _resume(self, topic: Topic) -> Reply:
        paused = topic.paused
        if paused.journey in CHOICES:
            route = Route(journey=paused.journey, details=paused.details, confidence=1.0)
            return self._account(route, paused.query, topic)
        return self._look_up(paused.query, topic, paused.details)

    def _out_of_scope(self, topic: Topic, confidence: float) -> Reply:
        reply = Reply(text=OUT_OF_SCOPE, answer="no_source")
        return self._finish(reply, "out_of_scope", topic, None, [PLANS, PROBLEM], confidence=confidence)

    def _ask_problem(self, topic: Topic) -> Reply:
        return self._finish(
            Reply(text=WHICH_PROBLEM), "troubleshooting", topic, None, options=PROBLEMS
        )

    def _ask_menu(self, message: str, topic: Topic, details: dict | None = None) -> Reply:
        options = [PLANS, PROBLEM, BALANCE, INVOICE, PERSON]
        return self._unclear(message, options, topic, 0.0, details)

    def _unclear(self, message, options, topic, confidence, details=None) -> Reply:
        # The topic stays, so the customer can still carry on with it.
        details = details or {}
        after = topic.model_copy(update={
            "options": options, "device": details.get("device") or topic.device,
        })
        return Reply(
            text=message, route="unclear", confidence=confidence, details=details,
            buttons=[o.label for o in options], topic=after,
        )

    @staticmethod
    def _finish(
        reply: Reply, journey: str, topic: Topic, query: str | None, options: list[Option] = [],
        details: dict[str, str] = {}, source_topic: str | None = None, confidence: float = 1.0,
    ) -> Reply:
        """Record the new topic, pausing the old one if the journey changed."""
        same = journey == topic.journey
        details = {**topic.details, **details} if same and journey in CHOICES else dict(details)
        paused = topic.paused
        if not same and topic.query:
            paused = Focus(**topic.model_dump(include=set(Focus.model_fields)))
        after = Topic(
            journey=journey, query=query, source_topic=source_topic, details=details,
            device=details.get("device") or topic.device, options=options, paused=paused,
        )
        return Reply(
            text=reply.text, route=journey, confidence=confidence, details=details,
            buttons=[o.label for o in options], answer=reply.answer, sources=reply.sources,
            topic=after,
        )


def _replace_details(query: str, details: dict[str, str]) -> str:
    """The earlier question with its phone, account type or size swapped."""
    kept = words(query)
    for name in details:
        kept = [w for w in kept if name not in find_details(w)]
    return " ".join([*kept, *details.values()])
