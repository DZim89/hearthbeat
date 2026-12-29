# Trust that is earned

Added after the contest entry (tag `submission-2026-08-31`), as stage 3 of "What's
next". Approving the same kind of message every day gets old. After approvals
on five days, with no denial in between, Hearthbeat asks once whether it may send that kind by itself.

**Switched off for now.** A message for Grandma reaches only the lead's phone, as a draft to forward, so
"sent without asking" would not be true. `may_earn` in `config/policy.yaml` is empty until messages can reach
the person themselves. The rest of this page is how it works once a kind is listed there.

## How it works

1. A "kind" is one action to one person, like a message to Grandma. Only the kinds
   listed under `earned_trust` in `config/policy.yaml` can earn trust.
2. An approval on the lead's phone counts, at most one a day. One denial starts the count over.
3. At five, the phone gets one question with two buttons.
   - **Yes, send them:** the house stops asking for 90 days.
   - **No, keep asking:** the house keeps asking, and never suggests it again.
   - No answer means no. The question is not repeated.
4. Every message sent this way is reported to the lead with an **Ask me again**
   button, also when it is not certain that it went out. One tap ends the trust, and it is not suggested again.
5. After 90 days it ends by itself. Approvals on five more days can earn it again.

## Even with trust, the house still asks when

- one was already sent today
- it is quiet hours, or the message is not from a run dated today
- the last one has not been reported to the lead yet, or the phone buttons cannot be read
- the message is about money or an adult matter, like a hospital
- it holds a link or anything that reads like an instruction to an AI
- the file that remembers all this is missing or damaged

## Where it is decided

Only in the house, in `house/trust.py`, from a file that stays there
(`data/trust.json`). The cloud cannot grant trust. If it claims to, the house
checks its own file and asks instead.

`python -m house.trust` lists what is trusted. Add `stop` to end all of it, or
`ask-again` to let declined kinds be suggested once more.

## Before turning it on in a real house

Install the approval bridge again (`docs/ha_automation.yaml`, or `python -m
house.setup_ha`). The new one waits for the last tap to be read. With the old one,
two quick taps can lose the first, which may be "Ask me again". Taps that wait are kept in Home Assistant's
memory, so restarting it while the house program is off loses them.

## What this does not do

- Nobody reads a trusted message before it goes. The checks above are word lists
  and rules, so a wrong but harmless-looking message can go out, at most one a day.
- Run the house program on one machine. Two on the same machine take turns. Two
  machines would each keep their own trust and could clear each other's taps.
- Decisions made in the web console do not count, up or down. The house only
  counts taps it saw itself.
- A compromised cloud cannot say yes for the lead: the house keeps each yes from the phone in a file of its
  own and goes by that. A No, a new question or a day too late clears it. A yes on the web page is only the cloud's word, so the house asks on the phone anyway, unless
  `ACCEPT_WEB_APPROVAL=1` is set there. The cloud could still blur which messages the five approvals were for, but not answer the question.
