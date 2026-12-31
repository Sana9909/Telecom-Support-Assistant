"""Works out what a message means in context, then gets the reply."""

import re
import uuid

from app.engine.conversation import Reply
from app.engine.policy import ACCOUNT_ACTIONS, ACCOUNT_READS, refusal
from app.engine.router import ORDINALS, Route, Router, RuleRouter
from app.services.accounts import AccountService
from app.services.actions import (
    ActionNotFound, ActionService, InvalidToken, NoSuchChoice, NotEligible, Offer, REASONS, describe,
)
from app.services.handover import BACK, HandoverService
from app.services.knowledge import KnowledgeReply, KnowledgeService
from app.services.telecom import SignInExpired, TelecomUnavailable
from app.storage.base import (
    Action, Confirmation, Customer, Focus, Handover, HandoverSummary, Option, Store, Topic,
)
from app.text import SIZE, closest, find_details, stem, subject, words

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
CHECK_STATUS = {
    journey: Option(label="Check the status", journey=journey, query="status")
    for journey in ACCOUNT_ACTIONS
}
CHOICES = {o.journey: o for o in (BALANCE, INVOICE, SUBSCRIPTIONS, BUY, CANCEL, PERSON)}

NEEDS_SIGN_IN = {
    "balance": "Please sign in to see your balance.",
    "invoice": "Please sign in to see your bill.",
    "subscriptions": "Please sign in to see your subscriptions.",
    "buy_bundle": "Please sign in to buy data.",
    "cancel_subscription": "Please sign in to cancel a subscription.",
    "handover": "Sign in and I can ask them to call you.",
}
WRONG_ACCOUNT_TYPE = {
    "balance": ("You're on postpaid, so there is no prepaid balance to show. "
                "I can show your bill instead.", [INVOICE, USAGE]),
    "invoice": ("You're on prepaid, so there are no bills. "
                "I can show your balance instead.", [BALANCE]),
    "buy_bundle": ("Data bundles are for prepaid customers, and you're on postpaid. "
                   "You could change plan instead.", [PLANS]),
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
YES = {"yes", "yeah", "yep", "yup", "sure"}
NO = {"no", "nope"}
STATUS_WORDS = {"status", "through", "confirmed"}
WHICH_BUNDLE = "Which bundle would you like?"
WHICH_SUBSCRIPTION = "Which subscription do you want to cancel?"
NOTHING_TO_CANCEL = "You have no active subscriptions."
JOURNEY_NAMES = {
    "plan_question": "Plans and products", "policy_question": "Policies",
    "troubleshooting": "Fixing a phone problem", "balance": "Balance", "invoice": "Bill",
    "subscriptions": "Subscriptions", "buy_bundle": "Buying data",
    "cancel_subscription": "Cancelling a subscription",
}
CONSENT_BUTTONS = ["Yes", "No"]
NO_DESK = "I can't connect you to a person from here."
NOT_SHARED = "OK, nothing was shared. I can keep helping."
CALLBACK_EXISTS = "You already have a callback request. Our support team will call you."
CALLBACK_SAVED = "Your callback request is saved. Our support team will call you when they're open."
QUEUED = ("You're number {position} in the queue. A person will reply here. "
          "Until then I'll pass on what you write.")
INVALID_BUTTON = "That button doesn't work here. Nothing was changed."
YES_OR_NO_FIRST = "Please answer yes or no first."
# Words that ask for a cancellation without saying which subscription.
CANCEL_WORDS = {stem(w) for w in (
    "stop cancel remove deactivate end off turn rid unsubscribe subscription service thing "
    "anymore first second third other").split()}
POINTERS = {"it", "its", "that", "those", "them", "one"}
FIX_WORDS = {"work", "help", "fix", "try", "tried", "same", "problem", "issue", "happen", "already"}
FILLER = {"one", "instead", "phone", "mean", "wait", "actually", "sorry", "using"}


class Assistant:
    def __init__(
        self, knowledge: KnowledgeService, accounts: AccountService | None = None,
        actions: ActionService | None = None, handovers: HandoverService | None = None,
        store: Store | None = None, router: Router | None = None,
    ):
        self._parts = (knowledge, accounts, actions, handovers, store, router or RuleRouter())

    def __call__(
        self, text: str, topic: Topic, customer: Customer | None = None, conversation_id: str = ""
    ) -> Reply:
        return _Exchange(*self._parts, customer, conversation_id).reply(text, topic)

    def tap(
        self, token: str, choice: str, topic: Topic, customer: Customer | None,
        conversation_id: str,
    ) -> Reply:
        return _Exchange(*self._parts, customer, conversation_id).tap(token, choice, topic)


class _Exchange:
    """One message and its reply, for one customer."""

    def __init__(
        self, knowledge, accounts, actions, handovers, store, router, customer: Customer | None,
        conversation_id: str,
    ):
        self._knowledge: KnowledgeService = knowledge
        self._accounts: AccountService | None = accounts
        self._actions: ActionService | None = actions
        self._handovers: HandoverService | None = handovers
        self._store: Store | None = store
        self._router: Router = router
        self._customer = customer
        self._conversation_id = conversation_id

    def reply(self, text: str, topic: Topic) -> Reply:
        offer = self._actions.live(self._conversation_id) if self._customer else None
        said = set(words(text)) - {"please"}
        if offer and said and (said <= YES or said <= NO):
            return self._answer_offer(offer, said <= YES, topic)
        # Offers of one kind close the other, so a "yes" has only one meaning.
        consent = None
        if self._handovers and not offer:
            consent = self._handovers.open_offer(self._conversation_id)
        if consent and said and (said <= YES or said <= NO):
            return self._answer_consent(consent, said <= YES, topic)
        reply = self._understand(text, topic)
        if consent and reply.route == "unclear":
            return reply.model_copy(update={
                "text": f"{YES_OR_NO_FIRST} {self._consent_text(consent)}",
                "buttons": CONSENT_BUTTONS, "topic": topic.model_copy(update={"options": []}),
            })
        if consent and reply.route != "handover":
            self._handovers.close_offers(self._conversation_id)
        if offer and reply.route == "unclear":
            # Keep the offer open, but make sure the next "yes" is about it.
            return reply.model_copy(update={
                "text": f"{YES_OR_NO_FIRST} {describe(offer)}", "buttons": ["Yes", "No"],
                "topic": topic.model_copy(update={"options": []}),
            })
        if offer and reply.route not in ACCOUNT_ACTIONS:
            self._actions.close_offers(self._conversation_id)
        return reply

    def _understand(self, text: str, topic: Topic) -> Reply:
        said = words(text)
        if option := self._chosen(text, topic):
            return self._open(option, topic)
        if said and set(said) <= YES | NO:
            return self._ask_menu(NOTHING_TO_CONFIRM, topic)
        if re.search(r"\b(go|get|take me) back\b(?! (my|the) money)", " ".join(said)) and topic.paused:
            return self._resume(topic)

        if topic.journey in ACCOUNT_ACTIONS and "action" in topic.details and set(said) & STATUS_WORDS:
            return self._action_status(topic)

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
        if route.journey in ACCOUNT_ACTIONS:
            return self._change_account(route, text, topic)
        return self._hand_over(text, topic, route.confidence)

    # Passing the chat to a person

    def _hand_over(self, text: str, topic: Topic, confidence: float = 1.0) -> Reply:
        desk = self._handovers
        if desk is None:  # no agent desk is connected
            return self._finish(
                Reply(text=NO_DESK), "handover", topic, text, options=[HOURS], confidence=confidence)
        desk.close_offers(self._conversation_id)
        if desk.is_open() and desk.has_room():
            kind, reason = "chat", ""
        else:
            kind, reason = "callback", (
                "Nobody is free at the moment." if desk.is_open()
                else f"Our support team is closed now. It opens {desk.next_opening()}."
            )
            if self._customer is None:
                return self._said_handover(
                    f"{reason} {NEEDS_SIGN_IN['handover']}", "needs_sign_in", topic, confidence)
            if desk.callback_for(self._customer.account_id):
                return self._said_handover(
                    f"{reason} {CALLBACK_EXISTS}", "callback_requested", topic, confidence)
        summary = self._summary(text)
        offer = desk.offer(self._conversation_id, self._customer, summary, kind)
        return self._said_handover(
            f"{reason} {self._consent_text(offer)}".strip(), "needs_consent", topic, confidence,
            CONSENT_BUTTONS,
        )

    def _said_handover(
        self, message: str, answer: str, topic: Topic, confidence: float = 1.0,
        buttons: list[str] = [],
    ) -> Reply:
        # The topic keeps the customer's question, ready for when they come back.
        after = topic.model_copy(update={"options": []})
        return Reply(
            text=message, route="handover", confidence=confidence, answer=answer,
            buttons=buttons, topic=after,
        )

    def _summary(self, text: str) -> HandoverSummary:
        turns = self._store.list_turns(self._conversation_id)
        taps = {"confirm", "not now", "check the status"}
        asked = [
            t for t in turns
            if t.route not in (None, "handover", "unclear")
            and t.text.casefold() not in taps and not set(words(t.text)) <= YES | NO
        ]
        last = asked[-1] if asked else None
        steps = [s.title for t in turns if t.route == "troubleshooting" for s in t.sources]
        requests = []
        for action in self._store.actions_in(self._conversation_id):
            if self._customer and action.status not in ("offered", "closed"):
                action = self._actions.status(action.id, self._customer)
                what = "Buy" if action.kind == "buy_bundle" else "Cancel"
                reference = f", {action.reference}" if action.reference else ""
                requests.append(f"{what} {action.item}: {action.status}{reference}")
        return HandoverSummary(
            issue=last.text if last else text, journey=last.route if last else None,
            steps_given=list(dict.fromkeys(steps)), requests=requests,
            trace_id=turns[-1].trace_id if turns else uuid.uuid4().hex,
        )

    @staticmethod
    def _consent_text(offer: Handover) -> str:
        """Everything the agent will see, taken from the saved record."""
        shared, summary = [], offer.summary
        if offer.account_id:
            shared.append(f"Name and account: {offer.name}, {offer.account_id}")
        shared.append(f"What you asked: \u201c{summary.issue}\u201d")
        if summary.journey in JOURNEY_NAMES:
            shared.append(f"Topic: {JOURNEY_NAMES[summary.journey]}")
        if summary.steps_given:
            shared.append(f"Guides I gave you: {', '.join(summary.steps_given)}")
        if summary.requests:
            shared.append(f"Your requests: {'; '.join(summary.requests)}")
        shared.append("A trace number, to look up this chat if something went wrong")
        if offer.kind == "callback":
            shared.append(f"Your phone number ending {offer.phone[-4:]}")
            start, end = "I can ask them to call you.", "Shall I request the call?"
        else:
            shared.append("What you write until the chat ends")
            start, end = "I can connect you to a person.", "Shall I connect you?"
        lines = "\n".join(f"- {line}" for line in shared)
        return f"{start} I would share:\n{lines}\n\n{end} Reply yes or no."

    def _answer_consent(self, offer: Handover, agreed: bool, topic: Topic) -> Reply:
        if not agreed:
            self._handovers.close_offers(self._conversation_id)
            return self._said_handover(NOT_SHARED, "closed", topic)
        if not self._handovers.agree(offer):
            return self._hand_over(offer.summary.issue, topic)  # needs a new consent
        if offer.kind == "callback":
            return self._said_handover(CALLBACK_SAVED, "callback_requested", topic)
        position = self._handovers.position(offer)
        return self._said_handover(
            QUEUED.format(position=position), "handover_waiting", topic, buttons=[BACK])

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

    # Changing an account

    def _change_account(self, route: Route, text: str, topic: Topic) -> Reply:
        journey = route.journey

        def finish(message, answer, options=(), **details) -> Reply:
            return self._finish(
                Reply(text=message, answer=answer), journey, topic, text, options=list(options),
                details={**route.details, **details}, confidence=route.confidence,
            )

        refused = refusal(journey, self._customer)
        if refused == "needs_sign_in":
            return finish(NEEDS_SIGN_IN[journey], refused)
        # A new request replaces the last one, even if this one goes nowhere.
        self._actions.close_offers(self._conversation_id)
        if refused == "wrong_account_type":
            message, options = WRONG_ACCOUNT_TYPE[journey]
            return finish(message, refused, options)
        try:
            if earlier := self._actions.unsettled(self._customer, journey):
                return self._show(earlier, topic)
            if journey == "buy_bundle":
                offer = self._actions.offer_bundle(
                    self._customer, self._conversation_id, route.details.get("size")
                )
            else:
                name = self._named_subscription(text, route.details.get("choice"))
                offer = self._actions.offer_cancellation(
                    self._customer, self._conversation_id, name
                )
            return self._show(offer, topic, text, route.confidence)
        except NoSuchChoice as error:
            if not error.choices:
                return finish(NOTHING_TO_CANCEL, "not_eligible")
            buying = journey == "buy_bundle"
            options = [
                Option(journey=journey, label=(
                    f"Buy {item.upper()} for ${price:.2f}" if buying else f"Cancel {item}"
                ))
                for item, price in error.choices
            ]
            return finish(WHICH_BUNDLE if buying else WHICH_SUBSCRIPTION, "needs_choice", options)
        except NotEligible as error:
            return finish(REASONS.get(str(error), REASONS["not_eligible"]), "not_eligible", [PLANS])
        except SignInExpired:
            return finish(NEEDS_SIGN_IN[journey], "needs_sign_in")
        except TelecomUnavailable:
            return finish(UNAVAILABLE, "service_unavailable", [CHOICES[journey]])

    def _named_subscription(self, text: str, choice: str | None) -> str:
        """The one subscription the message means, or "" if that is not clear."""
        names = [name for name, _ in self._actions.subscriptions(self._customer)]
        if choice and int(choice) <= len(names):
            return names[int(choice) - 1]
        by_word = {name: set(subject(name)) for name in names}
        known = set().union(*by_word.values()) if names else set()
        about = [w for w in subject(text) if w not in CANCEL_WORDS]
        meant = {closest(word, known) for word in about} - {None}
        matches = [name for name in names if by_word[name] & meant]
        if len(matches) == 1:
            return matches[0]
        return names[0] if len(names) == 1 and not about else ""

    def tap(self, token: str, choice: str, topic: Topic) -> Reply:
        try:
            if self._customer is None:
                raise InvalidToken
            act = self._actions.confirm if choice == "confirm" else self._actions.decline
            return self._show(act(token, self._customer, self._conversation_id), topic)
        except InvalidToken:
            return Reply(text=INVALID_BUTTON, answer="invalid_confirmation")

    def _answer_offer(self, offer: Action, agreed: bool, topic: Topic) -> Reply:
        act = self._actions.confirm_action if agreed else self._actions.decline_action
        return self._show(act(offer, self._customer), topic)

    def _action_status(self, topic: Topic) -> Reply:
        if self._customer is None:
            return Reply(
                text=NEEDS_SIGN_IN[topic.journey], route=topic.journey, answer="needs_sign_in"
            )
        try:
            return self._show(
                self._actions.status(topic.details["action"], self._customer), topic
            )
        except ActionNotFound:
            return self._ask_menu(MENU, topic)

    def _show(
        self, result: Action | Offer, topic: Topic, text: str | None = None, confidence: float = 1.0
    ) -> Reply:
        """Word a reply from the stored record, and only from that."""
        offer = result if isinstance(result, Offer) else None
        action = offer.action if offer else result
        waiting = action.status in ("confirmed", "submitted", "unknown")
        reply = Reply(
            text=describe(action),
            answer="needs_confirmation" if action.status == "offered" else action.status,
            confirmation=offer and Confirmation(
                token=offer.token, action_id=action.id, expires_at=action.expires_at
            ),
        )
        details = {"action": action.id}
        if action.kind == "buy_bundle":
            details["size"] = action.item
        return self._finish(
            reply, action.kind, topic, text or topic.query, confidence=confidence, details=details,
            options=[CHECK_STATUS[action.kind]] if waiting else [],
        )

    def _open(self, option: Option, topic: Topic) -> Reply:
        if option.journey in ACCOUNT_ACTIONS and option.query == "status":
            return self._action_status(topic)
        if option.query:
            return self._look_up(option.query, topic, find_details(option.query))
        if option.journey == "troubleshooting":
            return self._ask_problem(topic)
        route = Route(
            journey=option.journey, details=find_details(option.label), confidence=1.0
        )
        return self._account(route, option.label, topic)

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
            confirmation=reply.confirmation, topic=after,
        )


def _replace_details(query: str, details: dict[str, str]) -> str:
    """The earlier question with its phone, account type or size swapped."""
    kept = words(query)
    for name in details:
        kept = [w for w in kept if name not in find_details(w)]
    return " ".join([*kept, *details.values()])
