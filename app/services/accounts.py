"""Words account data. Every figure comes from the telecom API by code."""

from collections.abc import Callable
from datetime import date, datetime, timezone
from decimal import Decimal

from app.services.telecom import AccountData, Invoice, TelecomClient
from app.storage.base import Customer


class AccountService:
    def __init__(
        self, telecom: TelecomClient,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._telecom = telecom
        self._now = now

    def balance(self, customer: Customer) -> str:
        data = self._telecom.balance(customer)
        balance = data.balance
        return self._word(customer, data, "Balance", [
            f"- Credit: {_money(balance.credit)}",
            f"- Data left: {balance.data_left_gb}GB",
            f"- Minutes left: {balance.minutes_left}",
            f"- Valid until: {_day(balance.valid_until)}",
        ])

    def invoice(self, customer: Customer, position: int, explain: bool) -> str:
        """`position` counts back from the latest bill, which is 0."""
        data = self._telecom.invoices(customer)
        if not data.invoices:
            return self._word(customer, data, "Bills", ["There are no bills yet."])
        if position >= len(data.invoices):
            return self._word(customer, data, "Bills", ["I can't see any older bills."])
        invoice = data.invoices[position]
        lines = [
            f"Total: {_money(invoice.total)} ({_status(invoice)})",
            *(f"- {line.name}: {_money(line.amount)}" for line in invoice.lines),
        ]
        if explain and position + 1 < len(data.invoices):
            lines += ["", *_compare(invoice, data.invoices[position + 1])]
        overdue = [i for n, i in enumerate(data.invoices) if i.status == "overdue" and n != position]
        if overdue:
            lines += ["", *(f"Your {i.period} bill of {_money(i.total)} is overdue." for i in overdue)]
        return self._word(customer, data, f"{invoice.period} bill", lines)

    def subscriptions(self, customer: Customer) -> str:
        data = self._telecom.subscriptions(customer)
        lines = [
            f"{n}. {s.name}: {_money(s.price)}, renews {_day(s.renews_on)}"
            for n, s in enumerate(data.subscriptions, start=1)
        ]
        return self._word(
            customer, data, "Subscriptions", lines or ["You have no active subscriptions."]
        )

    def _word(self, customer: Customer, data: AccountData, title: str, lines: list[str]) -> str:
        heading = f"{title} for your number ending {customer.phone[-4:]}:"
        if data.status == "suspended":
            lines = [*lines, "", "Your line is suspended."]
        now = self._now()
        return "\n".join([heading, *lines, "", f"Checked at {now:%H:%M} UTC on {_day(now)}."])


def _compare(now: Invoice, before: Invoice) -> list[str]:
    current = {line.name: line.amount for line in now.lines}
    earlier = {line.name: line.amount for line in before.lines}
    changes = {
        name: current.get(name, Decimal(0)) - earlier.get(name, Decimal(0))
        for name in {**current, **earlier}
    }
    changes = {name: change for name, change in changes.items() if change}
    difference = now.total - before.total
    if not changes:
        return [f"It is the same as your {before.period} bill."]
    summary = (
        f"That is {_money(abs(difference))} {'more' if difference > 0 else 'less'} than"
        if difference else "The total matches"
    )
    return [
        f"{summary} your {before.period} bill. What changed:",
        *(
            f"- {name}: {_money(abs(change))} {'more' if change > 0 else 'less'}"
            for name, change in sorted(changes.items(), key=lambda c: -abs(c[1]))
        ),
    ]


def _status(invoice: Invoice) -> str:
    day = _day(invoice.due_on)
    return {"paid": "paid", "due": f"due by {day}", "overdue": f"overdue since {day}"}[invoice.status]


def _money(amount: Decimal) -> str:
    return f"${amount:.2f}"


def _day(day: date) -> str:
    return f"{day.day} {day:%B %Y}"
