# A briefing of your own

Added after the contest entry (tag `submission-2026-08-31`), as stage 2 of "What's
next". Each family member gets their own morning message. Adults get everything.
A child gets only their own items.

## How it is decided

1. The planner writes today's facts one at a time. Each says who it is about and
   what kind of fact it is (`school`, `money`, `health` and so on).
2. The critic checks who each fact is about. If it does not pass the plan, no facts
   leave the cloud, and only the adults are briefed that day.
3. The facts travel with the household lead's briefing. The house picks, in plain code, what each person may see (`house/briefings.py`).
   Roles and ages stay in a file on the house machine and are not sent to the cloud. The tokens
   are, and ones like `[[P_KID1]]` or `[[P_MOM]]` say who is a child. If the cloud should not
   know that either, use plain ones in your token map, like `[[P_1]]`.

A child sees a fact only if **all** of these hold:

- its topic is on the list for that role in `config/policy.yaml`
- it is about that child alone, or about the whole family
- its text names nobody else, whether as a token, a written-out name or a word like "brother"
- it says nothing about money, or about adult matters like court or surgery
- it carries no link and nothing that reads like an instruction to an AI

What fails stays in the adults' briefing. The log on the house machine records how
many facts were left out and which check stopped them, never the facts. The event
that may reach the cloud holds totals only. A fact is shown whole or not at all, and
"+2 more. Ask a grown-up." says when some did not fit. If nothing is left, no
message is sent. A briefing that comes due in quiet hours is not sent later,
and one left over from an older day goes to the lead only.

## Turning it on

Nobody but the household lead gets anything until `config/members.local.yaml`
exists. Copy `fixtures/members.fixture.yaml` and fill it in. Start without
`send: true`: each message is then only written to `data/briefing_previews/`, so
an adult can read a few mornings of them first.

A role can change on a date with `later:`, for example from `child` to `teen` on
a sixteenth birthday.

## What this does not do

- The checks trust the tags for facts that name nobody. If the planner tags one
  child's dentist visit as another's and writes no name, the wrong child sees it.
  The critic is told to look for this, and previews are there to catch it.
- Word lists miss things. "Bring twenty for the trip" does not read as money.
  They also stop some harmless facts, like "Your cousin's party is at 2". Those stay
  in the adults' briefing.
- Mission Control shows anyone who opens it only counts, stages and refusals. The briefing itself, in token
  form, is on `/missioncontrol/full`, which needs `HEARTH_VIEW_PASSWORD`. With no password set, nobody can open it.
