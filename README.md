# Telecom support assistant

Phase 4 of 8. The assistant answers questions from approved documents, and shows
signed-in customers their balance, bills and subscriptions from a mock telecom
API. Purchases, cancellations and handover are recognised but not built yet, and
the reply says so. All documents and accounts are synthetic. There is no model.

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
- Sessions last 30 minutes. Set `COOKIE_SECURE=1` when serving over HTTPS.

To test failures, set `mode` to `error`, `timeout` or `none`:

    Invoke-RestMethod -Method Post http://127.0.0.1:8011/faults -ContentType application/json -Body '{"read":"balance","mode":"timeout"}'

`TELECOM_URL` points the assistant at another telecom API.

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
| `web/` | Chat page |
