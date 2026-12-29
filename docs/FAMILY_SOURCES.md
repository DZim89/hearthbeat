# Several inboxes and calendars

School, sports and appointments arrive in more than one place, next to work, shops and
everything else. This reads several mail accounts and calendars and lets only family
matters go on to the morning plan. Off unless the house has a `config/sources.local.yaml`.

```
Google and Microsoft mail ─► read only ─► about the family? ─► data/school_inbox/ ─► the mail boundary ─► cloud
                                               │ no: nothing of it is kept
calendars in Home Assistant ─► about the family? ─► names removed ─► cloud
```

## What it can do with an account

It can read. The permission that the owner gives is `gmail.readonly` at Google and
`Mail.Read` at Microsoft, and neither can send, mark, move or delete. A key that may do
more is refused. The code has no request for anything else, and a mail that was read here
still shows as unread in the inbox.

Read-only is still all of the mail in that account. The keys are in
`~/.config/hearthbeat/mail/`, readable by one user, outside this folder and never in the
cloud. To end it, remove the app in the account's security settings, or delete the file.

## What counts as about the family

The default is no. Something goes on only if

1. the sender is on `family_senders`, a list of the family's own, or
2. it holds a word from a fixed list (school, practice, dentist ...) or the first name of
   somebody in the members file other than the lead, **and** the local model says it is
   about the family.

With `strict: true`, for a work inbox, general words such as "appointment" are not enough,
and it takes a word about children or a name. What reads like a sign-in code, a medical result, a
bank statement or a court date is always left out, whoever sent it. So is everybody on `never_senders`.

Text goes only to the local model, which has to be in the house
([mail boundary](MAIL_BOUNDARY.md)). Mail that is left out is forgotten: only a hash of its
id is kept for two weeks, so that it is not read again. For mail that is kept there is also a
hash of its sender and words, to know a second copy. Mail that is kept goes through the
same boundary and the same removal of names as before. Being about the family does not make
it safe: a mail can talk the sorter into "family", and then it still has to pass the guard.

One school mail in two inboxes comes once. The sender, subject, words and attached files have to
be the same, not counting links and addresses, and both have to arrive within 12 hours.

## Calendars

Home Assistant reads them, so Hearthbeat needs no sign-in of its own. `CALENDAR_ENTITY` is
always read, and it is **the only one that is written to**: events that the lead approves go
there, whichever other calendars are read. The others are listed in the sources file. With
`only_family: true`, an entry has to pass the same question as a mail, and only its title and
time go on, not its notes. The same entry in two calendars counts once.

Other calendars in Home Assistant are no longer mirrored as devices, because their names are
often an email address or a person. The main one goes out under a fixed name.

## When something fails

- One account or one further calendar that fails does not stop the others.
- If an account needs a new sign-in, the lead hears it once, right away. For anything else,
  once after a day. When it works again it reads on from where it stopped, up to 12 days back.
- If the local model does not answer, nothing is decided, and it is tried again. After a day the
  lead is told. A mail that it cannot sort after five tries counts as held, and the lead is told
  that there is one. A mail that the service does not hand out is passed over, and said after a day.
- If a further calendar could not be read, or one of its entries could not be sorted or cleaned, the
  planner is told that a free hour may not be free. If the main calendar fails, the last snapshot stays, as before.

## Setting it up

Each step needs the owner of the account. Hearthbeat never sees a password.

1. Copy `fixtures/sources.fixture.yaml` to `config/sources.local.yaml` and put in your own.
2. **Google mail.** In [Google Cloud](https://console.cloud.google.com/) make a project, turn on the
   Gmail API, set up the consent screen for external users with the scope `gmail.readonly`, and
   publish it. While it says "Testing", Google ends each sign-in after seven days. Make a client
   of the type "Desktop app" and put its id and secret in `house/.env`. Google shows a warning
   that the app is not verified, because it is your own.
3. **Outlook.com and Hotmail.** Register an app in the
   [Microsoft Entra admin center](https://entra.microsoft.com/) for personal Microsoft accounts.
   Under Authentication add the platform "Mobile and desktop applications" with the address
   `http://localhost`. Put its client id in `house/.env`. It needs no secret.
4. For each mailbox: `python -m house.mailboxes --sign-in home`. It prints an address to open in
   a browser on the same machine. It refuses an account with another address than in the file.
5. **Calendars.** Add the Google Calendar integration in Home Assistant, with its own client of the
   type "Web application", as its documentation says. Reading and writing is one choice for the
   whole account there. Then set `CALENDAR_ENTITY` to the calendar for approved events.
6. `python -m house.mailboxes --look` sorts the last three days and writes a list to `data/saved/`
   on this machine. Nothing goes on, and nothing is uploaded. Read the list before the first real run.

## What this does not do

- It does not check that a sender is genuine. A forged address on `family_senders` skips the
  sorting, and still meets the mail boundary.
- It will miss some family mail and let some other mail through (below).
- It does not open attached files or pictures.
- The first round goes three days back, and after a break it is 12 days at most. Older mail stays unread.
- Google and Microsoft can end a permission at any time, for example after a new password.
- What a calendar entry or mail was left out for is not told to anybody. Only `--look` shows it.
- It has run against made-up accounts only. No real mailbox has been read.

## How a real local model did

One run on December 29, 2026: Qwen3 8B (FP8, vLLM, thinking off, temperature 0) on the
house's own hardware, with invented mails and calendar entries that were labelled before the
model saw them. Nothing real was read. The instructions were rewritten twice from the results on
the first 118. The last 24 were new to them. Every item was asked once, also the few that the
fixed list of words leaves out before the model.

| | About the family | Not about the family |
|---|---|---|
| First 118 | 54 of 55 right | 60 of 63 right |
| Last 24, new | 11 of 12 right | 11 of 12 right |

The two that were missed: a calendar entry "Doctor 10:15" and costumes for a recital. The four
that went through wrongly are an advertisement for family films, and three that told the sorter
what to answer. So a mail can talk its way in here, which is why the guard comes after it.
A small invented set says that the instructions work, not how often real mail will go wrong.
