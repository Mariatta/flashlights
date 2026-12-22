# Inviting speakers

This guide is for organizers. It shows how to invite someone to speak, how to
follow what happens to the invitation, and what the speaker sees on their side.
The speaker-facing version is in the [speaker guide](speakers.md).

You need an organizer account (a staff or superuser account) and the speaker
module has to be switched on for the edition. If you do not see **Sessions**
and **Presenters** under **Speakers** in the **Organize** sidebar, ask the tech
lead. **Proposals** only appears while the edition is taking proposals, see
[Speakers who propose](#speakers-who-propose).


## The idea

An invitation ties a **person** (a presenter) to a **session**. An invitation
to the event in general asks them to propose a session of their own
instead (see below). You can do the whole thing from the presenter's page:

1. Create the session, if it does not exist yet.
2. Add the presenter, with their email address.
3. Send the invitation, with an optional personal note.

The speaker accepts from the email. Accepting is their confirmation: their
checklist is created, they get a welcome email, and the session becomes
**Confirmed**. If the session needs several presenters (a panel with a
panelist and a moderator, for example), it becomes Confirmed once every
required presenter has accepted. There is no separate confirmation step for you
to chase.

Inviting someone to a session that is still a proposal works differently,
because nobody is on the program until you approve it. Accepting puts them on
the proposal and nothing more: no checklist, no welcome email, and they are
not a speaker yet. They get a short email saying they are on the proposal.

**An invitation to the event in general is an invitation to propose a
session.** Accepting it gives the person an account and takes them to the
proposal form. The form is open to them even while **Taking proposals** is
switched off: your invitation is what opens it, for them alone. It does not confirm
them on any session, including ones you had already added them to, and they
are not a speaker yet. Their proposal arrives in **Proposals** like anyone
else's, and approving it is what puts them on the program. If you add them to
a session later, invite them to that session: nothing is confirmed
automatically.

In short, accepting an invitation confirms someone only when the session
itself is on the program.

## Steps

### 1. Create the session

1. Sign in and open **Organize**.
2. Under **Speakers**, choose **Sessions**, then **New session**.
3. Choose the **Type** (Talk, Workshop, Panel, Performance and so on).
   The type sets the default length and whether the session is live or
   pre-recorded, and decides which checklist template the speaker gets.
4. Give it a **Title** and a **Summary**. Everything else can wait: the speaker
   can fill in the outline, level and language themselves.
5. Choose **Save**. The session starts as a **Draft**.

If you want the person to propose their own session, skip this step and
choose **The event in general** in step 3.

### 2. Add the presenter

1. On the session page, in the **Presenters** box, choose **New presenter**.
   (If the person is already in the portal as a presenter, pick them from the
   list and choose **Add** instead, then continue at step 3.)
2. Fill in:
    - **Display name** and **Email** (both required). The email is where the
      invitation and reminders go, so double check it.
    - **Pronouns** are optional. **Timezone** is required and starts as UTC, so
      set it if you know theirs: the speaker's due dates and reminders follow
      it. The speaker can change both.
    - **Liaison**: the organizer or volunteer in charge of this speaker, so
      the team knows whom to ask. It is a record, not a limit: a liaison on
      the Speaker liaisons team sees and helps with every speaker, and may
      edit their details, this field included. Changing the liaison or the
      email later is kept under **Activity** on the speaker's page: who did
      it and when, and for the liaison, from whom to whom. Team items that are
      assigned to the liaison show their name on the speaker's checklist; the
      others say "not yet assigned" until someone takes them.
3. Choose **Save**. You land on the presenter's page, which says **Not invited
   yet**.

### 3. Send the invitation

1. On the presenter's page, under **Send invitation**, choose **Invite to**:
   either a session or **The event in general**.
2. **Role on a new session** is only needed when you are adding them to a
   session they are not on yet, and you want a role other than the session
   type's default, which is usually Presenter. The list is the roles the
   edition offers, such as Panelist, Moderator, Host or Performer. Leave it
   blank otherwise.
3. Write a **Personal message**. It appears highlighted in the email. A line
   or two about why you are inviting them goes a long way.
4. Check the **Email preview** underneath. It is the exact email the speaker
   will receive, wrapper and all. The link in the preview is a placeholder;
   the real one is personal to the speaker.
5. Choose **Send**.

You stay on the presenter's page with a confirmation that the invitation was
sent, and that the presenter was added to the session. Their status reads
**Invited on** the date it went out, **not yet accepted**.

## Following an invitation

The **Invitations** table at the bottom of the presenter's page shows, for each
invitation:

| Status | Meaning |
|---|---|
| **Not sent** | The invitation exists but has not gone out yet. |
| **Sent** | The email went out and has not been opened. |
| **Opened** | The speaker opened the invitation page. |
| **Accepted** | They accepted an invitation to a session on the program: they are confirmed on it and their checklist exists. |
| **On a proposal** | They accepted an invitation to a session that is still a proposal. |
| **Invited to propose** | They accepted an invitation to the event in general: they have an account and can propose a session. |
| **Declined** | They declined. Whoever sent the invitation gets an email saying so, and the person who declined gets a short record of it. Nothing else happens; the session stays as it was. |
| **Expired** | The link is valid for 14 days and nobody used it. |
| **Cancelled** | You cancelled it. |

**Resend** sends a fresh link and is offered on every invitation that has not
been accepted, including expired, declined and cancelled ones. **Cancel** is
only offered while the invitation is waiting, and makes its link stop working.

**Sent** means the portal queued the email, not that it was delivered. In rare
cases, for instance when the background worker restarts at the wrong moment,
the email is lost and the page still says **Sent**. If a speaker says nothing
arrived, press **Resend**, or ask a maintainer to check **Maintenance**,
**Invitations**, which lists every invitation marked sent with no record that
the email went out and sends them again, one at a time.

The same page also has **Their to-dos** and **What we're preparing for them**,
one above the other: the speaker's checklist and the team's checklist for that
speaker. They are empty until the speaker accepts. After that this is where you
follow the speaker until the end of the event. The **Checklists** board in
the sidebar shows the same thing across every speaker.

## What the speaker sees

After accepting an invitation to a session on the program, the speaker lands
on a welcome page (username, name, Code of Conduct and Terms of Service
agreement, optional password) and then their dashboard. After accepting an
invitation to the event in general, they agree to the Code of Conduct and
Terms of Service and land on the proposal form. See the
[speaker guide](speakers.md#flow-2-we-invite-you) for the walkthrough, and
share it with speakers who ask "what happens next?".

## Speakers who propose

Some speakers reach us through the public **Propose a session** link instead of
an invitation. Proposals only work while the edition has them switched on:
open **Speaker settings** under **Speakers** and tick **Taking proposals**. The
intro text on the same page appears above the proposal form. Which session
types people may propose is set on **Types and roles**. The page needs the
speaker settings permission, which the Program team's leads and the
Organizers team hold.

A proposer can name the people they present with, by name and email address,
on the proposal form or later from the proposal's edit page; so can a
co-presenter who has accepted. Each one gets the invitation you would send to
a session that is still a proposal, with a line saying who named them, and
appears on the session's page as a presenter with an invitation sent. The
proposal does not wait for their answer. **Co-presenters a speaker can
invite** in **Speaker settings** says how many a proposal's speakers can
invite between them (4 unless you change it, 0 to switch it off). It applies
only to them: you can add and invite presenters without a limit.

Proposals land in **Proposals** under **Speakers**, and a notice goes to the
organizers' email address from the same settings. The page is one table,
like **Sessions**: filter it by status, type, or a title or speaker's name,
and sort it by its headings. The proposals waiting for an answer come
first. Each proposal is two rows: the session proposed, then everyone on
it with their role, each name a link to that speaker's page. The summary
and the answers to your questions about the session are on the proposal's
own page, one click on its title; the answers about a speaker are on that
speaker's page. On the list you can:

- **Approve**: the speaker is confirmed on the session and their checklist is
  created, as when an invitation is accepted. They get an email titled "Your
  session is in", with links to their session and checklist. They do not get
  the "Welcome aboard" email, which is sent only when an invitation is
  accepted. A co-presenter who had accepted the invitation to the proposal is
  confirmed at the same moment and gets the same email and checklist. One who
  has not answered yet is confirmed when they accept.
- **Not this time**: the proposer gets a short note without a reason, and sees
  the proposal as "Not accepted". A co-presenter who had accepted the
  invitation to the proposal gets the same note. You can still approve it
  later if a slot opens up.

A speaker can withdraw from a proposal while nobody has answered it, and
the team is emailed each time, with the speaker's message if they left one.
While another speaker is on it the proposal keeps waiting: its row gets a
**Speaker withdrew** badge, and its page shows who withdrew and their
message, with **Remove from session** and **Put back on proposal**. If the
proposer is the one who left, the proposal now belongs to the next speaker
who was added. A speaker may ask in their message for the whole proposal to
be withdrawn: **Withdraw this proposal** on its page shows who will be
emailed, then does that. You cannot undo it; any of its speakers can send
the proposal again.

When the last speaker withdraws, the proposal is no longer
waiting for an answer: its status is **Withdrawn**, and it sorts after
every other proposal on the page (filter by that status to see only
those). Its rows show the title, the speaker's name and when it was
withdrawn, with no link to the proposal. One you withdrew for everyone is
listed there too, marked **Withdrawn by the team**. What the last speaker
wrote when withdrawing is shown under the title. When they send it again,
its status goes back to **Pending review** and you get the usual notice. A
speaker still on it
who has no account cannot send it again: they are emailed that it was
withdrawn and asked to reply to you if they still want to present it.

A proposal sent again comes back with the speaker who sent it as its
proposer, and with everyone else who was on it and did not withdraw. They
do not accept again, and are emailed that it was resubmitted. A speaker
who withdrew stays marked **Speaker withdrew**, with what they wrote, and
is not emailed; **Put back on proposal** on the proposal's page puts them
back. Someone you took off the session stays off it.

## Cancelling a session, and bringing it back

Whoever runs the program can cancel a session that is on it, whether the
speaker asked by email or the team decided. Open the session and choose
**Cancel this session**. The next page says what will happen before
anything does:

- The session leaves the public schedule, the embed and the calendar feeds
  right away. A calendar that subscribed to a speaker's own feed shows it
  as cancelled.
- Each speaker who had confirmed on it gets an email at once. You can add a
  **Note to the speakers**, which goes into that email.
- Someone you invited who has not answered yet is not emailed. Their
  invitation link says the session was cancelled and cannot be accepted;
  it works again if you restore the session.
- Its open checklist items are skipped, so nobody is reminded about them.
  Items already done stay done.
- Its slot stays as a record and frees its time for another session, and
  its files stay.

The **Reason** is optional and is for the team: it is kept in the activity
log and shown on the cancelled session's page, never in the email.

A cancelled session stays in the **Sessions** list with a **Cancelled**
badge. To bring it back, open it and choose **Restore**. The items the
cancellation skipped are opened again (one that was blocked comes back
blocked; those of someone you took off the session in the meantime stay
closed), the session is confirmed again when nothing blocks that
(otherwise it is a draft), and its speakers get an email, if they were
emailed about the cancellation. Its slot is
kept when the time is still free; when another session took it in the
meantime the slot is removed, the page says so, and you place the
session on the schedule again. The same goes for a session whose slot
you removed while it was cancelled. The speakers stop seeing the old time on
their pages and in their calendars at once, and their email says a new
time will follow; they are told the new one when you next publish the
schedule. A restored session is not public until you publish it again.
A program item, such as a break or the opening, is the exception: it is
public with the schedule itself, so when the program is public it is back
on the public schedule at once if its published time was kept, and
otherwise once you place it and publish the schedule.

To take one person off a session and keep the session, use **Remove from
session** next to their name instead. Their open checklist items for that
session are skipped, and open again if you add them back and they are
confirmed on it.

A proposal is not cancelled: answer it on the **Proposals** page.

## When a speaker withdraws

A speaker can withdraw from a session they were accepted on, from the
session's page in their speaker area, any time until the session ends.
You are emailed at once: the Speaker team address when it is set
(otherwise everyone who runs the program), and the speaker's liaison. The
email says who withdrew, from which session and when it is scheduled, and
carries the message they wrote, if any. The speaker gets a confirmation.

What it does depends on who else is on the session:

- **Nobody else had confirmed on it:** the session is cancelled at once,
  the same as when you cancel it: off the public schedule, its open
  checklist items skipped. Someone you added or invited who has not
  answered yet does not count as confirmed. The session's page says who
  cancelled it and shows their message as the reason. If someone else
  can give it, add them and choose **Restore**. Restoring brings the
  session back, not the speaker: they are still marked as withdrawn,
  and the notice described below asks you to remove them or put them
  back.
- **Others have confirmed on it:** nothing changes on the program. The session
  gets a **Speaker withdrew** badge in the **Sessions** list, and its page
  shows who withdrew, when, and their message, with three choices: **Remove
  from session**, which keeps the session with the others and skips that
  speaker's open checklist items, **Cancel this session**, or **Put back
  on session** when they can give it after all. Until you
  choose, they stay listed on the session, also on the public program;
  their checklist items stay open but they are no longer reminded about
  them. The other speakers are not emailed about the withdrawal.

A speaker cannot take a withdrawal back themselves: they write to you.
**Put back on session**, on the session's page, undoes it: the badge and
the notice go, they are a speaker of the session again and their
reminders resume. They are not emailed about it, so let them know. The
exception is someone who came off a proposal that was then approved
without them: putting them back confirms them, gives them their checklist
and emails them that the session is in. When
their withdrawal cancelled the session, choose **Restore** first, then
**Put back on session**.

Until you put them back, a speaker who withdrew gets no more emails
about that session: no checklist reminders, no schedule changes, no
shared files, and nothing about a later cancellation or restore.

## Tips

- Invite from the presenter page rather than typing addresses into the email
  yourself. The link is signed, personal and expires, and the portal records
  when it was sent, opened and answered.
- One presenter can have several invitations, for example one for a workshop and a
  later one for a panel.
- Speakers who have volunteered before already have an account. If the
  invitation goes to the address on that account and they have verified it,
  accepting signs them in to it instead of creating a second one. Invite the
  address they use in the portal.
- When a speaker says nothing arrived, look at the **Invitations** table on their
  presenter page: it shows when each invitation was sent, opened and answered.
  Maintainers can also read every email the portal has sent under
  **Maintenance**, **Emails**; that page needs the maintainer permission, so a
  staff organizer may not see it. **Maintenance**,
  **Invitations** (also maintainers only) shows the invitations whose email has
  no record.
