# ADR 0017: Front desk assistant

Status: Accepted. Numbered 0017 because ADR numbers are shared across the three repositories.
Date: 2026-12-19

## Context

Front desk staff ask the same things all day: find a patient, what is on tomorrow,
is anything free on Tuesday afternoon, book or move a visit. A language model can
answer these from a typed request. It also brings new risks into a system that holds
patient data for many clinics:

- the model could read or change another clinic's data;
- text in the data (a patient name) could carry instructions the model follows;
- the model could make a change nobody intended;
- patient details could end up in logs or in a new store;
- cost could run away.

## Decision

**The model works through tools, and every tool runs inside `clinic_session`.**
The clinic comes from the API key, exactly as for the API. The model never names a
clinic, so row-level security bounds it the same way it bounds every other request.
The tools call `app/services.py`, the same code the HTTP routes use.

**The model can read, and it can propose. It cannot change anything.** The
`propose_*` tools only insert a row into `assistant_actions`. Staff see a card and
press Confirm; only then does the normal service code run. The card text is written
by the server from database values, not by the model, so staff confirm what will
actually happen. A proposal runs at most once (row lock and status check) and
expires after 15 minutes.

**Tools see only what the front desk needs.** Patient search returns the name, the
phone and whether an email exists, never the address.

**Nothing new is stored about the conversation.** The browser keeps the chat in memory
and sends it with each message (at most 20 messages of 2,000 characters). Prompts and
answers are never logged. The audit trail is `assistant_actions`: what was proposed,
and whether staff confirmed or dismissed it.

**Bounded turns.** At most `AI_MAX_ROUNDS` (6) model calls per message, `AI_MAX_TOKENS`
(1,024) output tokens per call, temperature 0. No database transaction stays open
while the model runs. Extended thinking is turned off (`AI_THINKING=disabled`): Claude
Sonnet 5 on Bedrock thinks by default, which does not allow temperature 0 and adds
latency that front desk lookups do not need.

**The model is reached through Amazon Bedrock (Converse API).** Data stays in the
AWS account and under its IAM and logging controls. The client sits behind a small
interface, so tests use a scripted fake and CI never calls AWS. `AI_ENABLED` is off
by default; the endpoint answers 503 until it is on.

## Groundwork added for the assistant

- `app/services.py`: route logic moved out of `app/api.py` so routes and tools share it.
- `GET /patients?q=`: search by part of a name or phone (wildcards are taken literally).
- `clinic_settings` (migration 004): time zone, opening hours, slot length, open days.
  `GET/PUT /settings` and `GET /slots` work out free slots in the clinic's time zone.
- `POST /appointments/{id}/reschedule`: cancel and rebook in one transaction. The
  dispatcher already deletes the old schedule when a reminder is cancelled, so the
  reminder path did not change.

## Evidence

- `tests/test_assistant.py` drives the real code with a scripted model. It shows that a
  second clinic finds nothing and cannot confirm or dismiss another clinic's proposal;
  that the model is refused another clinic's patient; that a booking waits for Confirm
  and a double Confirm books once; that a patient name containing instructions, even
  with a model that obeys it, changes nothing; that a looping model is cut off; and
  that an outage answers 502 without details.
- `tests/test_tenant_isolation.py` covers both new tables, `clinic_settings` and
  `assistant_actions`.
- Mutation check: removing the pending-status check, leaking the email into search
  results, or turning off row-level security on `assistant_actions` each made a test fail.
- The Bedrock request was checked against botocore's service model with `Stubber`.

## Consequences

- Pods have no AWS credentials (IMDSv2, hop limit 1, by design). On the cluster the API
  pod gets its own role through web identity, allowed only `bedrock:InvokeModel` on one
  inference profile ([infra ADR 0018](https://github.com/Apoor-Tyagi/clinicflow-infra/blob/main/docs/adr/0018-pod-identity-and-bedrock-access.md)).
- A booking is not checked against other bookings: the front desk can double-book on
  purpose. The proposal card says when a time overlaps a booking or is outside hours.
- The model can still give a wrong answer in words (say, misread a date). The
  guarantee is about changes, not about every sentence.
- New patients and their first booking take two steps, because a patient has no id
  until its proposal is confirmed.

## Not done yet

- A daily token budget per clinic, and a Bedrock budget alarm.
- An evaluation set run against the real model, with measured accuracy and latency.
