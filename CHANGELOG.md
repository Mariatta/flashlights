# Changelog

Each release publishes the image `ghcr.io/mariatta/flashlights:X.Y.Z`
(and `X.Y.Z-full`, with machine transcription) and a GitHub release with
the section below. Until 1.0, read every entry before upgrading; from 1.0,
a change to the [public API](docs/developer/community_apps.md#public-api)
for community apps is marked **Breaking**.
[Releasing](docs/developer/releasing.md) says how a release is made.

## 0.7.0 (unreleased)

- **Every site says how to report a security problem.** The footer of
  every page links to "Report a security issue", which separates a
  problem with the site from one in the software, and
  `/.well-known/security.txt` says the same to security tools. Set the
  new, optional `SECURITY_CONTACT` to an email address or an `https://`
  page that the people running your instance read. It is shown publicly.
  Unset, the page tells people to contact the organizers. Any other
  value stops the boot.

## 0.6.0 (2026-12-24)

- **The schedule grid step is a setting per edition.** On Speaker
  settings, "Schedule grid step" takes any whole number of minutes from
  1 to 60 that divides an hour, 15 by default, so a five-minute
  lightning talk can be placed. A slot is at least one step long,
  however it gets onto the schedule. Saving a step or a time zone that
  leaves placed slots starting between the grid's rows says which (up
  to three). A slot under ten minutes shows its title only, with its
  times on hover and behind its pencil.
- **A session and its slot on the schedule share one length.**
  Resizing a slot changes the session's length, and changing the
  session's length moves the end of its slot. On upgrade, a migration
  gives each placed session its slot's length (a cancelled session keeps
  its own). A session edit page opened before someone resized its
  slot keeps the new length when its own is left as shown, and says so.
- **The schedule's pencil flyout is easier to use.** Its buttons no
  longer run past its edge, and selecting text in its fields no longer
  drags the card or closes the flyout.
- **Schedule times no longer run into the session label.** On a
  speaker's Schedule page, the end of a time range such as 09:00–09:15
  ran over the session's kind and room beside it. The time column now
  fits the range.
- **Organizers see withdrawn proposals.** A speaker who withdrew a
  proposal before anyone answered left no trace on the organizers' side:
  the "New session proposal" email had arrived, and the proposal was no
  longer waiting for an answer. The Proposals page now keeps it, with
  the status **Withdrawn**, after every other proposal: the title, the
  speaker's name and when it was withdrawn, with no link to what they
  wrote. A proposal sent again goes back to waiting for an answer.
  Withdrawing still sends the organizers no email.
- **Speaker emails say what each session's status is.** The list of
  sessions that opens the checklist reminder and the todo list notice
  called every session without a published time "not scheduled yet", so
  a withdrawn proposal read as one still to be scheduled. It now marks
  a withdrawn proposal "withdrawn", a proposal nobody has answered
  "waiting for an answer" and a cancelled session "cancelled", and
  leaves out a proposal that was not accepted. The speaker's dashboard
  uses the same words, so a withdrawn proposal reads "Withdrawn" there
  instead of "Waiting for an answer".
- **Speaker emails no longer use em dashes.** The session lines in the
  checklist reminder, the todo list notice and the "added to a session"
  email put a colon before the status. The checklist lines separate
  their parts with commas: the session and the due date, and in the
  organizers' copies of the reminder and the notice, who the item is
  for.
- **Organizers can cancel a session, and bring it back.** On a session's
  page, whoever runs the program can choose "Cancel this session". A
  page says what will happen first: the session leaves the public
  schedule, the embed and the calendar feeds right away, its open
  checklist items are skipped so nobody is reminded about them, and each
  speaker who confirmed on it gets an email, with a note from the
  organizer if they write one. An optional reason is kept in the
  activity log for the team only. A cancelled session can be restored
  from its page: the skipped items open again (blocked ones come back
  blocked), it is confirmed again when nothing blocks that, and its
  speakers are told if they were told of the cancellation. Its slot is
  kept when the time is still free; otherwise the slot and the time
  shown to the speakers are both removed until it is placed and
  published again. It is not public again until an organizer publishes
  it, except a break or another program item, which returns with the
  schedule itself. An invitation to a cancelled session cannot be
  answered until the session is restored.
- **Removing a presenter from a session closes their to-dos for it.**
  Their open checklist items for that session are now skipped, so the
  reminder emails stop chasing them for a session they are no longer on.
  Items they finished, and their items for other sessions, are
  untouched. If they are added back and confirmed on it again, those
  items open again.
- **Speakers can withdraw from a session they were accepted on.** Until
  now a speaker who could no longer give a session had to write an email.
  Their session page now has "Withdraw from this session", any time until
  the session ends. A page says what will happen first, with room for a
  message to the team. When nobody else has confirmed on the session it is
  cancelled at once: off the public schedule, its open checklist items
  skipped, and an organizer can restore it. When others have confirmed on
  it too, nothing changes on the program. Either way the speaker is
  marked as withdrawn: while the session is not cancelled it has a
  "Speaker withdrew" badge in the Sessions list and a notice on its page
  with the speaker's message, and whoever runs the program chooses
  between "Remove from session", "Cancel this session" and, when the
  speaker can give it after all, "Put back on session". Until they are
  put back, that speaker gets no more emails about the session: no
  checklist reminders, schedule changes or shared files, and nothing
  about a later cancellation or restore. The team (the Speaker team
  address, or everyone who runs the program) and the speaker's liaison
  are emailed at once, and the speaker gets a confirmation. Adds a
  migration.
- **An invitation confirms someone only on a session that is on the
  program.** Two things change, and both add a migration (one file).
  - *An invitation to the event in general is now an invitation to
    propose a session.* Accepting it gives the person an account and
    takes them to the proposal form; their proposal is approved or
    turned down like any other, and approval is what makes them a
    speaker. It used to confirm them on every session they had been
    added to, and on every session added later, with no review. Adding
    them to a session later now confirms nothing: invite them to that
    session. Someone you invited this way can use the proposal form even
    while the edition is not taking proposals from the public. The
    "You've been added to" email is gone with it, and so is
    the restore of a cancelled session confirming anyone. The organizer's
    form says what the invitation is for, and the presenter list and
    page say what was accepted: "Invited to propose", "On a proposal",
    or "Accepted" for a session on the program.
  - *Saying yes to a proposal no longer makes someone a speaker.* A
    co-presenter invited to a session that is still a proposal used to
    get the welcome email, the Speaking menu and a full checklist with
    due dates the moment they accepted, and kept them if the answer was
    no. Accepting now puts them on the proposal and nothing more. When
    the proposal is approved they are confirmed with the proposer, and
    get the same "Your session is in" email and a checklist dated from
    the approval.

  Nobody who accepted under the old behaviour loses anything: sessions
  already confirmed stay confirmed, and someone who accepted a general
  invitation before the upgrade keeps their speaker pages and checklist.
  **After upgrading**, a general invitation that was sent but not yet
  accepted will follow the new rule when it is accepted, so invite
  anyone you meant to confirm to their session. Restart the workers
  together with the web processes: the email that follows an acceptance
  is queued differently, and an old worker cannot send a new one.
- **A co-presenter can read and edit a proposal.** A co-presenter an
  organizer added to a proposal, once they have accepted the invitation
  to it, finds it on My proposals with who sent it, and can edit it
  while it is waiting for an answer. Accepting takes them straight to
  it. If they are already a speaker, their speaker dashboard and My
  sessions link to it too. They read the session's answers in full, private
  ones included, and the note under each session question that is not
  public says that everyone presenting it reads the answer on the
  proposal's page. On upgrade, session answers already given under a
  note that named only the organizers, or the organizers and the
  reviewers, become readable by co-presenters who have accepted. Every
  answer carries a badge saying who reads it, the ones the reviewers
  read included. Someone who has not accepted yet, or who withdrew from
  the session, cannot open the proposal: a link to it takes them to My
  proposals with a note saying why. The edit page of a proposal that
  has been answered no longer shows its form: it goes back to the
  proposal with a note. A co-presenter does not read what another
  speaker answered about themselves.
- **Any speaker can withdraw from a proposal.** Withdraw on a proposal
  now opens a page that says what will happen, with room for a message
  to the team. While someone else is on the proposal only that speaker
  comes off it; when the proposer leaves, the proposal passes to the
  next speaker added who has an account, who is emailed that it is
  theirs; the last speaker to leave withdraws it. The team is emailed
  each time, with the message, and the speaker gets a confirmation. The
  organizers' proposals page marks who withdrew, the proposal's page
  shows what they wrote, and whoever runs the program can withdraw the
  whole proposal from its page, after a page that says who will be
  emailed. Any speaker who was on a proposal when it was withdrawn, or
  came off it before, can send it again, and becomes its proposer.
  Everyone else who was on it and did not withdraw is back on it with
  them, without accepting again, and is emailed that it was
  resubmitted. A speaker who withdrew stays marked as withdrawn, with
  what they wrote, and is not emailed; the organizers have a button to
  put them back. The proposals page marks a proposal the team withdrew
  **Withdrawn by the team**, and the email to a speaker a proposal
  passes to asks them to check their answers to the questions about
  them. A proposal's receipt no longer goes to speakers who came off
  it.
  Someone put back after the proposal was approved without them is
  confirmed, gets their checklist and is emailed that it is in.
  Upgrading runs one migration, `speakers` 0027, which adds three
  columns.

- **A proposal's "not this time" goes to everyone on it.** The note went
  to the proposer only. Each co-presenter who accepted the invitation to
  the proposal, and has not withdrawn from it, now gets it too, as they
  already get "Your session is in" when it is approved.

- **Two people editing a proposal no longer overwrite each other.** A
  proposal can be edited by its proposer and its co-presenters, and a
  save used to replace whatever anyone else had saved since the form
  was opened. Such a save is now refused with a note, which names the
  speaker who changed it when one did; what you typed stays in the
  form, and saving again replaces theirs. An organizer's change to the
  same fields counts too, and the note then says "Someone".
- **Speakers name their co-presenters on a proposal.** The proposal form
  has a **Co-presenters** part: a name and an email address for each
  person you present with. We write to them when the proposal is sent,
  saying you invited them to collaborate on it, and the proposal goes to
  the team without waiting for their answer. They show as Invited on the
  proposal's page and join it once they accept. The proposal's edit page
  offers the same while the proposal is waiting for an answer, to its
  proposer and to any co-presenter who has accepted, and an invitation
  nobody has accepted can be cancelled. Someone the edition already
  knows by that address is not added twice, and someone invited who
  sends a proposal of their own before accepting keeps the one speaker
  profile, once their account has confirmed that address; until then
  they are asked to confirm it or accept the invitation first.
  **Co-presenters a speaker can invite** on Speaker settings says how
  many a proposal's speakers can invite between them (4 by default, 0 to
  switch it off); organizers adding or inviting speakers are not
  limited. Upgrading runs one migration, `speakers` 0028, which adds two
  columns.
- **Co-presenting counts towards the three pending proposals.** A
  proposal you co-present, once you have accepted the invitation to it,
  counts like one you sent while it waits for an answer. The cap is
  checked when you send a proposal, not when you accept an invitation.
- **The receipt for a proposal is reworded.** Wording changes only, in
  the copy a co-presenter gets and in its subject.
- **Proposal pages have a side menu of their own.** My proposals and a
  proposal's page, edit page and withdraw page show the speaker's menu
  to someone on the program, and a short Proposals menu to everyone
  else: My proposals and, while the call is open, Propose a session. It
  is the same for the proposer and for a co-presenter. Before, anyone
  not on the program had no side menu or the volunteering one, and the
  edit page showed the volunteering menu to everyone.
- **The volunteering menu is about volunteering.** "My proposals" is
  no longer in it, and it no longer appears on proposal pages. A
  volunteer reaches their proposals from the Proposals tab at the top,
  or from the Speaking tab once they are on the program. A volunteer
  with no proposal yet proposes from the "Propose a session" card on
  the volunteer hub.
- **The Propose a session form has a breadcrumb.** It keeps its full
  width, with a breadcrumb back to My proposals.
- **A waiting invitation shows in the portal, not only in its email.**
  A signed-in person finds the invitations waiting for their answer on
  their home page and on My proposals, with Accept and Decline. An
  expired one says to ask the organizers to send it again. The note on
  a proposal that opens once you accept, and its row on the speaker
  dashboard, point at the invitation.
- **Declining an invitation sends two short emails.** Whoever sent the
  invitation gets an email saying it was declined: the speaker who
  named a co-presenter, or the organizer who invited. The person who
  declined gets a short record of it. Before, declining only showed as
  a badge on the proposal or session.
- **A co-presenter who has not answered gets one email, not two.**
  Sending a proposal emailed each named co-presenter the invitation
  and also a full copy of the proposal. The copy now goes only to the
  proposer and the co-presenters who have accepted, and its subject for
  a co-presenter reads "You are a co-presenter on a proposal".
- **My sessions and My proposals now list different things and look
  the same.** My sessions lists a speaker's sessions on the
  program: accepted proposals and sessions the team added them to. A
  proposal that is waiting, withdrawn or not accepted is on My proposals
  only. An accepted one there has a button to its session, and so does
  the proposal's own page, for someone on that session while their
  speaker pages show its edition: before, the proposal page's link
  could lead to a page that refused them or was not found. Both lists
  use the same card. The speaker dashboard still names both.
- **A proposal's pages use tabs, like an accepted session's.** A
  proposal's page has Details, your answers and Co-presenters on tabs,
  under the same heading and actions as a session's page. Its edit page
  has two: Details holds the form and its Save, and Co-presenters holds
  who presents it with you and the invitation form, which act on their
  own. Sending or cancelling an invitation comes back to the
  Co-presenters tab. A tab with nothing on it is left out, so either
  page can show Details alone.
- **Tabs have a light border everywhere.** The open tab joins the panel
  that holds its content, and the others are tinted. Before, tabs were
  an underline that was easy to miss. Tabs stay on one row: on a narrow
  screen the row scrolls sideways.
- **The organizers' Sessions and Presenters lists use two rows.** On
  Presenters, a presenter's row holds their own details and their
  sessions follow in a row under it, one line per session with its
  role, type and status in columns. On Sessions, a session's row is
  about the session and its presenters follow in a row under it, each
  beside their own liaison. Someone on several sessions, or a session
  with several presenters, stays readable. The Presenters expanded view
  and the downloads are unchanged.
- **The organizers' Proposals page is one table, like Sessions.**
  Waiting, answered and withdrawn proposals were three lists; they are
  now one table that filters by status, type, and title or speaker, and
  sorts by its headings. The ones waiting for an answer come first and
  the withdrawn ones last. Each proposal is two rows: the session
  proposed, then everyone on it with their role, each name linked to
  that speaker's page for whoever reads the program. Approve and Not
  this time are in the last column. Sorting by Answered leaves the
  proposals with no answer last. The summary, the answers to the
  edition's questions and the note of a speaker who came off a waiting
  proposal are no longer on the list: they are on the proposal's own
  page, and the answers about a speaker are on that speaker's page. The
  list shows 50 proposals to a page, like Sessions. Whoever may open the
  list may now open the page of a proposal on it: a liaison who looks
  after someone else, and a reviewer who does not read the rest of the
  program, were refused. They read the whole page, internal notes,
  checklist and activity included, and every action on it keeps its own
  gate.
- **Speaker liaisons manage the program.** The Speaker liaisons team
  preset now includes "Manage the program" and "See every session and
  presenter", so a liaison sees and helps with every speaker and
  session, not only the speakers they look after: they can add and edit
  sessions, invite speakers, change the schedule, approve and decline
  proposals, cancel sessions and remove speakers. With that come the
  rest of what managing and reading the program open: rooms, withdrawing
  a proposal for everyone, the presenter CSV and package and the
  checklist board for every speaker, looking up and linking a speaker's
  ticket order, and proposal answers marked "Organizers only". On an
  edition with no team address they get the emails that go to whoever
  manages the program. The notice that a speaker with no liaison
  uploaded a video is the exception: with no team address it now goes to
  whoever sees session files, since they are the ones who can fetch it.
  The personal rail has "My speakers" for anyone who manages the program
  and is set on a speaker: the presenter list narrowed to theirs.
  Being set as a speaker's liaison is a record of who is in charge of
  that speaker, not a limit: a liaison on the team may edit any speaker's
  details, the email and the liaison included. Confirming the schedule,
  making the program public, checklist templates and guides stay with the
  Program team. A liaison can download every file of the sessions their
  speakers are on; seeing the files of all sessions, uploading and
  editing them come with the Program and Recordings teams.
  The organizers' session page, the post-production board and the
  Sessions list link a session's files, previews and thumbnails only to
  who can fetch all of them: whoever sees session files, and the liaison
  of a speaker on that session. Someone who reads the program and speaks
  on a session no longer has the Video card on its organizer page; their
  own video is on their speaker page. The Download files button on the
  Sessions list now needs "See and download session files": the
  Recordings team now has it, and someone who manages the program
  without that permission no longer sees a button that refused them.
  **A team that already exists is not changed by the upgrade**, and the
  next edition copies it as it is: to give your liaisons the same,
  someone on the Organizers team opens the team's edit form and ticks
  "Manage the program" and "See every session and presenter" under Team
  permissions.
- **Confirming the schedule also needs "Publish the program and share
  it".** A confirmed schedule by default emails the speakers and, on a
  public program, is what the public reads, so managing the program is
  no longer enough to confirm it. The Organizers and Program presets
  hold both. A team of your own that manages the program without
  publishing it no longer sees the Confirm schedule button, nor Preview
  as public, which already refused it: tick that permission on its edit
  form if it should.
- **A change of a speaker's liaison or email is on record.** Activity on
  the speaker's page says who changed the liaison, when, and from whom to
  whom, and who changed the email the invitation goes to. It does not
  keep the old or new email address. Changes made before this release
  are not listed.

## 0.5.2 (2026-12-23)

- **Security: a volunteer can no longer give themselves a team's
  access.** An approved volunteer could tick any team that was open to
  new members on their own profile and hold what the team grants at
  once. They now join only teams that grant nothing they do not already
  hold (the tasks assigned to such a team still come with it); the
  organizers add them to the others. An applicant can still name any
  open team, and whoever approves the application must hold what each
  of its teams grants, the ones the applicant named included. A
  profile is offered only the teams of its own edition. After
  upgrading, check the members of every team that grants permissions
  and was open to new members.
- **Security: only its owner edits or deletes a volunteer profile.**
  The edit page checked the owner when showing the form and not when
  saving it, so a signed-in person could save over someone else's
  profile and take it, its approval and its teams with it; the delete
  address asked for no sign-in and no owner, so anyone could delete
  anyone's profile. Both now find only your own profile. After
  upgrading, check that each approved profile on a team that grants
  permissions belongs to the person you approved, and that no
  volunteer's profile has gone missing.

## 0.5.1 (2026-11-11)

- **Signing in works again behind a proxy.** django-allauth 65.21.1, from
  0.5.0, reads the visitor's address from `X-Forwarded-For` only when told
  how many proxies add to it, and otherwise refuses the request when the
  address is missing. On Cabotage, where the web process listens on a unix
  socket, that was every sign-in, sign-up and password reset: each
  answered 403. On a host with a router in front, such as Heroku, every
  visitor shared the router's address, so one rate limit for everyone. The
  instance now trusts one proxy, which is right for Cabotage, Heroku and
  Azure Container Apps (a CDN in front adds one); `TRUSTED_PROXY_COUNT`
  changes it, and `TRUSTED_CLIENT_IP_HEADER` names a header the host sets
  instead. Both are in
  [Environment variables](docs/developer/environment.md).

## 0.5.0 (2026-11-11)

- **Get started shows only what is open.** While volunteer applications
  are closed, the Get started page shows only the Propose a session card,
  at full width, with no question to answer. Before, the Volunteering card
  stayed on the page with a line saying applications were closed. With the
  speaker module on, an account that has neither proposed nor applied,
  while the event takes neither proposals nor volunteer applications, gets
  a short page saying so instead of the volunteer hub.
- **The proposal receipt is a copy of the proposal.** The email sent
  when a session is proposed used to name only the title and kind. It now
  carries the session's details, starting with everyone presenting it
  (the proposer first), what was written for the session and the
  answers to public questions (each person's own, for questions about the
  speaker), and goes to everyone on the proposal. A co-presenter's
  copy says who proposed it, under the subject "We have a proposal with
  you on it". Markdown is rendered in the HTML part and kept as typed in
  the plain-text part. Editing a submitted proposal sends nothing.
- **A proposal has a page of its own.** It shows what was sent (the
  description and the proposer's own answers), the answer once there is
  one, and the same edit, withdraw and send-again actions as My proposals.
  The session title and the "See the proposal" button on My sessions, and
  the title and button (formerly Checklist) on the speaker home, now open
  it, and so does the title on My proposals. A co-presenter on someone
  else's proposal is still sent to My proposals.
- **A link back to the community's website.** Each event has a new
  website field, for its page on the community's main website (for
  example example.org/2026, then example.org/2027), set on the event's edit
  page or in the admin. For the active event, a "<short name> website"
  link appears in the navbar and the footer of every page, on the landing
  page and in the sign-off of every email. Blank, no link appears.
  Starting the next year shows the previous event's website on the form,
  ready to change for the new event. A new migration adds the field.
- **Affiliation rows fit their card.** On the speaker profile, proposal,
  volunteer profile and account profile forms, the Remove checkbox and its
  label spilled past the card border. They now sit in a column sized to
  fit them, and the speaker profile form fills the content column instead
  of two thirds of it.
- **Code of Conduct and Terms of Service on every page.** The footer's
  About group (Code of Conduct, Terms of Service, Documentation) showed only
  on the signed-out landing page, so a signed-in person had no link to
  either. Every page now has it. The Sponsorship group (prospectus, donate)
  stays on the landing page.
- **The username in the navbar reads on the dark bar.** The account menu
  showed the signed-in username in black on the dark navbar. It now uses
  the navbar's light link colour, like the other navbar links, and
  brightens on hover.
- **The account menu lines up with the other navbar links.** The avatar
  and username in the top right of the navbar sat higher than the other
  links. They are now centred on the bar like the rest. A long username
  stays on one line, cut with an ellipsis, and screen readers announce the
  account menu as a button rather than a link.
- **Status badges are readable.** A speaker's "Confirmed" session showed
  black text on dark grey. Four badge colours kept Bootstrap's text colour
  on the portal's own backgrounds: confirmed, shared and the volunteer
  application badges (dark on grey), published, approved and other green
  badges (white on green, just short of readable), scheduled and the team
  counts (white on the accent, unreadable on a light accent), and a sponsor
  awaiting a response and the team's pending counts (white on orange). Each
  now has a text colour that reads on its background. A confirmed
  session's badge is light green, short of the solid green of a published
  session, so it no longer looks like a draft. The shared media, volunteer
  application and language badges, and an accepted or invoiced sponsor,
  are outlined.
- **"Propose another session" is a solid button.** On the speaker
  dashboard and My sessions pages it was an outline button; on the
  dashboard that made it easier to miss than the filled "Open my
  checklist". It is now filled on both pages.
- **A new verification code on request.** A person whose verification email
  did not arrive saw only Confirm and Cancel on the code page; nothing said
  that cancelling and signing in again sends a new code. The page now has
  **Send me a new code**, twice per code page, with the newest code the
  only one that works, and a line saying what else to try, which stays when
  the button is gone. allauth sends one email per address every ten
  seconds, so right after a code goes out the page says it was just sent
  and counts down to when a new one can be asked for, with the button
  disabled until then. A request that one of allauth's rate limits refuses
  outright, such as a signup past its limit, or a new code asked for too
  soon in a browser without JavaScript, now lands on a "Please wait a
  moment" page in the instance's own styling instead of a bare "429 Too
  Many Requests". The
  [getting started guide](docs/user/get_started.md) says what to do when
  the code does not arrive.
- **Code pages and emails say how long the code works.** The email
  verification and sign-in code pages said only that the code "expires
  shortly", and the emails carrying the codes said nothing, so a person who
  opened the email late had no hint why the code no longer worked. Both now
  give the time, read from the setting allauth enforces: up to 15 minutes
  for an email address and 3 minutes for a sign-in code. A new verification
  code from the same page does not add time. Once a code has stopped
  working, the verification email says what gets a fresh one: signing in
  again after sign-up, or adding the address again on the Email addresses
  page for an address added later. The password reset code page and email,
  used only on an instance that turns on reset by code, also give the time.
- **Code lifetimes are settings.** `EMAIL_VERIFICATION_CODE_MINUTES`
  (default 15), `SIGN_IN_CODE_MINUTES` (default 3) and
  `PASSWORD_RESET_CODE_MINUTES` (default 3) set how long each emailed code
  works, so an instance can give people longer than allauth's defaults. A
  value that is not a whole number of at least one stops the boot with the
  variable's name. The code pages and emails quote whatever is set.
- **django-allauth 65.21.1.** The accounts library moves from 65.13.0,
  taking in its security fixes since, among them these. A rate limit with
  two windows on one scope, such as the signup limit of 5 an hour and 20 a
  day, no longer lets the longer window be bypassed; cancelling a sign-in
  part way through now discards what it had collected, so the next sign-in
  in the same browser starts clean; rate-limit updates are serialised under
  concurrent requests; and codes typed by a person (email verification,
  sign-in, password reset) are compared in constant time. Those codes are
  now eight characters in two groups of four, such as `LZTL-KPGV`, and a
  person may type them without the dash. On the change-password page the
  "Forgot your password?" link moves under the current-password field, and
  the Confirm access page now shows it too, as the sign-in page already did.
  Nothing changes for a deployment.

## 0.4.1 (2026-11-06)

- **A fresh database migrates again.** On 0.4.0, `migrate` on an empty
  database stopped in the sponsorship app with "cannot drop column id ...
  because other objects depend on it": Django 6.0 no longer drops a column
  with CASCADE, and an early migration swapped the primary key while a
  many-to-many table and a foreign key still pointed at it. A replacement
  migration takes its place on a database that has not applied it, removing
  the two relations first and putting them back on the new key. A database
  past that point, every deployment that upgraded, records the replacement
  and runs nothing. CI now applies every migration to a fresh database, so
  this cannot pass unnoticed again.

## 0.4.0 (2026-11-06)

- **Django 6.0.** The framework moves from 5.2 to 6.0, so community apps
  built on the image run on it too; Django 6.1 waits for a django-celery-beat
  release that allows it. Nothing changes for a deployment. A community app
  checks its own code against the
  [6.0 release notes](https://docs.djangoproject.com/en/6.0/releases/6.0/)
  before pinning this image: `format_html()` without arguments, the `check`
  keyword of `CheckConstraint` and positional arguments to `Model.save()`
  are gone, `forms.URLField` assumes https, and `ArrayField` and the other
  `django.contrib.postgres` fields now need that app installed, which the
  core does.
- **redis-py 8.** The Redis client in the image moves from 6.4 to 8.1.
  The Celery broker, the core's only use of it, is unchanged: kombu 5.7
  supports redis-py 8 and sets the connection timeouts itself. The broker
  must be Redis 6 or newer: redis-py 8 opens every connection with the
  `HELLO` command, which Redis 5 does not have. A community app that talks
  to Redis directly reads the
  [7.0](https://github.com/redis/redis-py/releases/tag/v7.0.0) and
  [8.0](https://github.com/redis/redis-py/releases/tag/v8.0.0) release
  notes before pinning this image: RESP3 is the wire protocol by default,
  with the old response shapes kept, socket timeouts default to five
  seconds, and the return type hints changed.
- **sqlparse 0.6.1.** The SQL formatter Django uses moves from 0.5.3 to
  0.6.1, which closes several denial-of-service advisories in parsing and
  formatting. Django only hands it its own migration and debug SQL, so
  nothing changes for a deployment. Its maintainer has announced the end of
  the project's maintenance with this release, so no further fixes are
  expected from it.
- **A long side rail scrolls on its own.** On desktop the rail is pinned
  beside the page, and one taller than the window kept its lower items
  below the fold until the page itself was scrolled to its end. The rail
  is now capped at the window's height and scrolls within it.

## 0.3.1 (2026-11-05)

- **The image is back on Python 3.14.** 0.3.0 moved it to 3.15, and its
  slim images run that version, but the full flavour with machine
  transcription did not build: faster-whisper needs onnxruntime, which has
  no wheel for 3.15 yet. So 0.3.0 has slim images only, and no GitHub
  release. Both flavours run 3.14 until onnxruntime catches up, and
  Dependabot's bump to 3.15 is held back with the reason beside the rule.

## 0.3.0 (2026-11-05)

- **The image runs Python 3.15.** Community apps built from it get the same
  interpreter.
- **The vendored libraries move up:** jQuery 4.0, Bootstrap 5.3, Select2
  4.1.0, htmx 2.0.11 and Chart.js 4.6. jQuery 4 dropped utilities such as
  `$.isArray`, `$.camelCase` and `$.trim`; a community app whose own
  scripts call them replaces those calls before pinning this image.
- **Organizers add their own questions to the proposal form.** Under
  Organize, Proposal questions, an edition asks anything beyond the fixed
  fields: about the session (asked per proposal, editable by the proposer
  while it waits) or about the speaker (asked once per person, on the form
  and on the speaker profile). Nine kinds of question: short and long text,
  yes or no, a box to tick, one or several choices from a list, a link,
  links one per line, a number. Each question says who reads the answer
  (organizers only, organizers and proposal reviewers, or everyone on the
  public program) and the form tells the person answering the same thing.
  Answers show on the proposal queue, the session page and the presenter
  page; public ones join the public API as `answers`. Questions can be
  copied from another edition, and "start next year" carries them over. A
  question with answers is switched off rather than deleted.
- **Affiliations reach speakers and the account page.** The affiliation
  rows that volunteers already keep are edited on Update profile, on My
  speaker profile and in the About you half of the proposal form, and shown
  to organizers on the proposal queue and the presenter page. They stay off
  the public program. The affiliation rows, which the volunteer form already
  had, now carry the form's styling instead of bare browser inputs.
- **Prerequisites and language are the edition's choice.** Two switches at
  the top of Proposal questions take either built-in field off the proposal
  form, the session forms, the session pages and the public API, where an
  unasked language prints null. Both stay on unless switched off.
- **The organizer's session page shows every description heading.** Summary,
  outline, prerequisites and audience each keep their heading when empty, so
  a reviewer sees what a proposer left out; the answers to the proposal
  questions follow them, inside the description.
- **A speaker's home page is about speaking.** Signing in used to open the
  volunteer hub for everyone who was not an organizer or a confirmed speaker,
  so a person who had created an account from the proposal form was greeted
  with "Create my volunteer profile", with their proposal below it; a speaker
  whose volunteer application had been declined saw that answer as their
  home. Now a proposal waiting for an answer opens **My proposals**, a
  speaker opens their dashboard unless they also volunteer this year, and an
  account that has done neither while proposals are open gets a page
  offering both ways to take part. A declined or withdrawn volunteer
  application no longer decides where a speaker or proposer lands. A
  **Proposals** tab stands in for **Speaking** until the proposal is
  accepted, and a proposer who does not volunteer sees their proposals on a
  page of their own instead of inside the volunteering rail.
- **The agreements page is styled.** An account that had not yet agreed to
  the Code of Conduct and the Terms of Service was sent to the page that
  asks, and so was its request for `/theme.css`, the stylesheet that
  carries the instance's accent. The browser got HTML in place of CSS, and
  "Agree and continue" rendered as bare text. The gate now lets the theme
  stylesheet, the icons and the share card through.
- **The pages say "your profile".** The agreements page asks "everyone
  with an account" rather than "a portal account". The profile form says
  "Update your profile" rather than "Edit your Portal Profile"; its
  breadcrumb, the account rail and every link to it say "Update profile";
  and the profile page says "Your profile".
- **The share card shows the Flashlights mark.** The mark's beam and
  lights are Beam yellow, so on the Beam accent, the default, a link
  preview showed only the handle. The lockup now sits on a Night band
  along the bottom of the card, as the site footer carries it, and the
  beam keeps its fade.
- **The footer's Flashlights lockup links to flashlights.app.** The
  "Source code" link beside it still goes to the repository.
- **A chosen radio button fills.** It was a Night ring with a Night dot,
  hard to tell from the empty ring beside it. It is now a Night disc with
  a Beam dot, the same fill as a ticked checkbox.

## 0.2.0 (2026-10-22)

- **A health route for the hosts' probes.** `GET /_health/` answers `200
  ok` before the `Host` header is checked and without a database query, so
  Cabotage (whose default probe path it is), Azure Container Apps (the
  template now declares startup, readiness and liveness probes against it)
  and any proxy or uptime monitor can probe the web process without a
  hostname and without rendering a page; the compose template's `web`
  service carries the same check. gunicorn keeps the probes out of the
  access log.

## 0.1.0 (2026-10-21)

The first release of Flashlights, derived from the
[PyLadiesCon portal](https://github.com/pyladies/pyladiescon-portal).

- **Identity is configuration.** The name, colours, logo, favicon, share
  image and links come from environment variables, so one image serves any
  community. The design system (tokens, self-hosted fonts and icons)
  restyles every page.
- **One instance per community, an edition per event.** Editions are one
  event a year or a series of dates, with venues and rooms, a format (in
  person, online or hybrid), recordings and community chat as settings,
  and the next edition planned while the current one runs.
- **Permissions through teams.** Each team grants permissions from a
  catalogue, with presets such as Organizers, Program, Sponsorship and
  Proposal reviewers; the settings organisers need left the Django admin.
- **Speakers.** Invitations, profiles, sessions, two-sided checklists with
  reminders, the schedule, video and file uploads, and a public program
  widget and API.
- **Attendee records** from Pretix or a CSV export, for the stats.
- **Handles per person**: social links and pronouns belong to the account,
  and every form reads from them.
- **Runs on any host.** The boot contract (`web`, `worker`, `release`) and
  the environment reference cover Heroku and compatibles, Azure, Cabotage
  and a plain server; switches turn off volunteering, sponsorship and the
  public stats.
- **Community apps** add a Django app to the image with `EXTRA_APPS`, and
  may replace a core template or static file.
- **Documentation per release.** Each release publishes its own version
  of the docs at `https://docs.flashlights.app/X.Y.Z/`, and
  `latest/` follows the newest release.
- **Nothing loads from anywhere else.** Every script, stylesheet, font and
  chart is served by the instance itself, with Dependabot watching the
  vendored libraries. Sentry receives personal data only with
  `SENTRY_SEND_DEFAULT_PII` on.
- Free software under the GNU AGPL version 3, with a permission to run a
  modified copy for your own organisation's events.
