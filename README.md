# Telecom support assistant

Phase 6 of 8. The assistant answers questions from approved documents. Signed-in
customers can see their balance, bills and subscriptions, buy data and cancel
subscriptions through a mock telecom API. Anyone can ask for a person. The same
engine serves the web chat and a messaging channel, tested with a mock provider
and a mock agent desk. All documents, accounts and payments are synthetic. There
is no model.

## Set up (PowerShell, Python 3.12)

    python -m venv .venv
    .venv\Scripts\python -m pip install -r requirements-dev.txt

## Run

    .venv\Scripts\python -m knowledge.ingest publish --approver "Your name"
    .venv\Scripts\python -m uvicorn mock_telecom.main:create_app --factory --port 8011

In a second terminal:

    .venv\Scripts\python -m uvicorn app.main:create_app --factory --port 8010

Open http://127.0.0.1:8010. API docs are at `/docs`. Chats are saved in
`data/chat.db`; set `CHAT_DB_PATH` to use another file.

Sign in with any phone number and PIN from `mock_telecom/accounts.json`.

Keep it on this computer. Until a chat is linked to an account, anyone who has
its ID can read it. `data/chat.db` holds chats and sign-in tokens unencrypted.

## Accounts

- The account always comes from the signed-in session, never from the chat.
- `app/engine/policy.py` checks every read, and the telecom API checks again.
- A chat is linked to the first account used in it and opens only for that one.
- Restarting the mock telecom API resets its accounts and orders.
- Sessions last 30 minutes. Set `COOKIE_SECURE=1` when serving over HTTPS.

To test failures, set `mode` to `error`, `timeout` or `none`:

    Invoke-RestMethod -Method Post http://127.0.0.1:8011/faults -ContentType application/json -Body '{"read":"balance","mode":"timeout"}'

`read` can also be `offers`, `orders` or `order_status`. For `orders`, the mode
`lost` carries out the order but loses its reply. To change a bundle price, post
`{"bundle":"5gb","price":"10.00"}` to `/prices`.

`TELECOM_URL` points the assistant at another telecom API.

## Account actions

Buying data and cancelling a subscription always need a confirmation, by button
or by typing yes. `app/services/actions.py` holds the steps and approved wording.

    offered -> confirmed -> submitted -> completed, failed or unknown
    offered -> closed        unknown -> completed or failed

- A button token works once, for one customer, chat, item and price. Only its
  hash is stored, so after a page reload the customer types yes instead.
- Offers last 5 minutes. A new request or a change of topic closes them.
- Price and eligibility are checked again before sending. A new price means a new
  offer.
- An order is sent once and never resent. With no clear answer the status is
  unknown, and the assistant looks the order up by its ID.
- An order that cannot be found counts as failed only 2 minutes after sending.
  Agree this limit with the real telecom API's owner.
- Unknown orders are looked up when the customer asks. There is no background
  check yet.

`POST /v1/conversations/{id}/selections` takes a button tap.
`GET /v1/actions/{id}` returns the true status to its owner.

## Handover to a person

Set `AGENT_TOKEN` before starting the assistant, then open
http://127.0.0.1:8010/desk with that token. With no token set, the desk refuses
everyone. All agents share the token until staff sign-in exists.

- Support hours are in `app/services/handover.py` and use the computer's clock and
  time zone. A test checks that they match the published hours document.
- A chat is offered only while a desk page is open and fewer than 5 customers are
  waiting. Otherwise a signed-in customer can ask for a callback.
- The customer sees what will be shared before agreeing, and the agent gets only
  that and what is written afterwards.
- While a person has the chat, the assistant only passes messages on. The customer
  can return with "Back to the assistant" at any time.

## Messaging channel

Set the same `MESSAGING_SECRET` for the assistant and the mock provider. Any long
random text will do. With no secret set, the webhook refuses everything.

    .venv\Scripts\python -m uvicorn mock_messaging.main:create_app --factory --port 8012

Open http://127.0.0.1:8012 for a mock phone. It also shows the sign-in codes.

- `POST /v1/channels/messaging/webhook` takes events signed with HMAC-SHA256 over
  the timestamp and body, and refuses any older than 5 minutes.
- Customers sign in with a one-time code sent to the number they write from.
  Codes are never saved.
- An event is handled once. If its reply cannot be delivered, the webhook returns
  503, and the repeated event resends the reply without repeating the action.
- A desk message that cannot be delivered goes out with the next message, or when
  the agent sends it again. There is no background retry yet.

`app/channels/messaging.py` and `app/services/messaging.py` hold all the channel
code. A real provider will need its own signature, event and button formats there.

## Knowledge releases

Documents are in `knowledge/documents/`. Raise `version` when you change one,
then publish. Publishing creates a new release and makes it active; unapproved
or incomplete documents are left out and listed. A running server picks up the
change at once.

    .venv\Scripts\python -m knowledge.ingest list
    .venv\Scripts\python -m knowledge.ingest rollback RELEASE_ID

`POST /v1/knowledge/releases` does the same over HTTP. Set `ADMIN_TOKEN` and send
it as a bearer token; with no token set, the endpoint refuses everyone.

Search uses keywords and tolerates typos. It does not understand meaning, so
unusual wording can miss. Azure AI Search will add vectors.

## Routing

`app/engine/router.py` holds the word rules. `app/engine/assistant.py` handles
follow-ups, choices, topic changes and "go back". A model router can replace
`RuleRouter` by returning the same `Route`.

Typos, shorthand and Hindi in Latin letters are handled by word lists in
`app/text.py`. Hindi is a sample until the languages are confirmed. Replies are
always in English.

## Test

    .venv\Scripts\python -m pytest
    .venv\Scripts\python -m evaluation.runner

The runner scores routing, follow-ups, knowledge answers and each language on the
development cases, then writes a CSV to `evaluation/reports/`. Add `--final` to
use the final cases instead: only to report results, never to tune.
It exits with an error if any turn fails or was not saved.

## Layout

| Path | Holds |
| --- | --- |
| `app/channels/` | Web endpoints |
| `app/engine/` | Conversation flow, router and topic handling |
| `app/services/` | Knowledge search and answers |
| `app/storage/` | Storage interface and local SQLite version |
| `knowledge/` | Approved documents and publishing |
| `mock_telecom/` | Mock telecom API and synthetic accounts |
| `evaluation/` | Test cases and replay runner |
| `mock_messaging/` | Mock messaging provider |
| `web/` | Chat, agent desk and mock phone pages |
