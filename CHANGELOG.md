# Changelog

## Unreleased

- Prepared dormant owner admission, retry settlement and message copies for the bridge's future storage move.

- Attachment messages keep their identifiers reserved so other messages cannot reuse them.

- Prepared bridge administration to run separately; messages and opening waiting chats work as before.

- Startup logs now report stored messages that cannot yet be classified for the future bridge storage move. Message delivery is unchanged.

- Duplum has checked storage gates and a read-only storage status command. Daily messaging keeps its existing records and startup path.

- Claude message delivery now lives in Duplum. Existing plugin hooks and installed connections keep working without setup changes.

- Antigravity message delivery and helper installation now live in Duplum. Existing messages and installed connections keep working without setup changes.

- Duplum has a bounded test-window start for one explicitly selected Codex chat, with its own private records and loopback connection. Daily messaging still uses the host app; installed connections are unchanged.

- Codex message delivery and reply tracking now live in Duplum. Existing messaging behaviour and app setup stay the same.

- The bridge connector and its setup, status and repair commands now live in Duplum. Existing app entry points stay the same; release folders also need the connector libraries installed with `npm --prefix duplum/connector ci --ignore-scripts --no-audit --no-fund`.

## 0.6.8 — 2026-12-25

- **One request can now go to several chats.** Ask Motet to tell up to five chats something, for example "tell Ada and Grace to work together on the import". Motet queues a separate message for each chat and can word it for each one. It works out who you mean from the conversation, so "tell them both to start" works when the conversation makes clear who "them" is. The conversation engine is unchanged: this is the same message action with room for more recipients.
- **Motet queues the messages one at a time, not at the same moment.** Delivery happens separately, so the chats may receive them in a different order. In the workspace, each chat gets its own receipt under Motet's single answer, with its recipient and status.
- **If Motet cannot identify every chat, or two names point to the same chat, nothing is sent to anyone.** Motet explains what needs clearing up. Each message can be up to 2,000 characters, and there is a size limit for the whole request; shorten the messages or split the request if it is too large.
- **A refusal for one chat does not stop the others.** That chat's receipt gives the reason and the next chat is tried. A failure that is not about one chat stops the remaining sends, and those chats are reported as not sent.
- **An unconfirmed message says so.** If Motet cannot confirm that a message was queued, its receipt says the status could not be confirmed, the remaining chats are skipped and reported as not sent, and nothing is resent automatically. If a delivery becomes uncertain later, other chats may already have been reached.
- **Known limits.**
  - A pass-on ("then pass the answer to ...") or a review loop still starts with one chat.
  - To stop, pause or redirect work already in progress, ask about one chat at a time.
  - There is no "try again" button for a several-chat request. Check the receipts and make a new request naming only the chats still marked as not sent.
  - If Motet is interrupted part-way through, it does not pick up where it left off. Check the receipts it kept for each chat's last known status.
  - The existing queue and rate limits still apply to each message.
  - A real two-chat request was checked on a Mac with a Claude chat and an Antigravity chat. Refusals, unconfirmed messages and a partly processed request being reopened are covered by automated tests only. Not checked on a real Windows or Linux PC.

## 0.6.7 — 2026-12-24

- **An out-of-date connector now says so.** The connector is the small program each chat app runs to reach Motet's bridge. A chat app keeps the connector it started with, so after an upgrade an open app can still be running an older one. An older connector now gets a plain reason when `get_reply` is for a request to an Antigravity chat, or when any entry on a `list_agents` or `list_requests` page is an Antigravity chat. Motet withholds the whole result, the Codex and Claude entries on that page included, and the chat shows "Peer request rejected (409): This Motet connector is out of date. Restart this chat app so it loads the current connector." Lookups with no Antigravity chat in the result are answered as before.
- **After upgrading, load the current connector in each open chat app.** The 0.6.7 connector marks each bridge tool request so Motet can recognise it. The 0.6.6 connector and earlier ones do not, so they can get the sentence above on those lookups until the app loads the 0.6.7 connector. That includes 0.6.6 connectors, which could read Antigravity chats before. If a Codex or Claude bridge configuration points at an old release folder, update it first; then restart the app. An Antigravity plugin that was installed against one release folder keeps that folder's connector: disable it in Antigravity, remove it, and install it again.
- **Shortened Antigravity tool output no longer stops reply capture.** Antigravity records some steps that are not the model's answer (reading a long file, for example) under the model's name. When it marked the content of such a step as shortened, Motet treated it as a cut-short answer and stopped following the reply. Only a shortened model response counts now. That still requires recovery, even when the response was unfinished and followed a complete answer. Replies already withheld before the upgrade still require recovery.
- **The Antigravity installer can register a launcher** (macOS and Linux). Install with `--credential` and `--launcher` and your launcher selects the Motet release, instead of the plugin being tied to one release folder; `--node` and `--repo` are not used. The plugin runs the launcher from its own folder, and the launcher must pass through the credential arguments it receives. Use an absolute path with no symlinks to a regular executable, with the file and the folders above it owned by you or root and protected against other users' writes. No launcher is shipped. Your launcher must check Node, the selected release and its dependencies, and run the connector by its real path. An existing different registration is never overwritten: remove it first. `watch_peer.py config <credential> --client antigravity --launcher <path>` prints the same configuration without installing.
- After installation, the result says that Antigravity asks you once to allow each bridge tool.
- **Known limits.**
  - Connectors from before Antigravity chats were supported still reject a send to an Antigravity chat with their own general error. Only the lookups above get the new sentence. The 0.6.6 connector can still send to a known Antigravity chat when the usual delivery checks pass.
  - The mark is a hint about the connector's age, not a security check.
  - The older-connector case was checked with a saved copy of an older connector, not with a chat app running one.
  - These changes have not been checked on a real Windows or Linux PC.

## 0.6.6 — 2026-12-21

- **Duplum: three more steps.** The code that carries messages between agents continues to move into its own project in the `duplum/` folder. Ordinary sends keep the same refusal wording, limits and order of checks. Earlier module imports under `src/` still work. Duplum still cannot be used without Motet.
  - **Your steering instructions stay in Motet.** To keep an agent's reply apart from a turn you steered, the bridge needs to know which turn that was. It used to be handed the whole steering record, instruction text included. Motet now removes the instruction text before handing the records over, and the bridge reads only the chat and the turn of each steering action.
  - **Your ordinary messages are admitted by an owner-only entry in Duplum,** `duplum.owner_admission.admit`, which Motet calls inside its own reservation. This covers a message you send from an agent's send box and one Motet sends for you. They keep their own record, as before, and do not appear in the list of requests that agents can read. Messages with files and chats that Motet runs itself keep their separate paths.
  - **One declared service for collision checks.** The bridge asks Motet whether a request is reserved through one service, `reservation`, instead of two internal members.
  - **Moved into Duplum:** the check of Claude reply receipts, the offline recovery tool, and what remains of the retired automatic reply notices.
  - The declared list of what Duplum needs from Motet went from 19 names to 17.
- **For anyone calling these modules from Python.**
  - `SharedBridge` is given its sibling bridge when it is built (keyword `peers=`). Built without one, a Codex send is refused with "The selected chat transport is unavailable." `BridgeHost` no longer exposes `peers`.
  - `ModError`, `ReceiptError` and `EmptyReplyError` now report that they live in `duplum.claude_receipts`. `peer_recovery.claude_mod` is gone: import `claude_mod` directly if you need it, and replace recovery's receipt checks in `duplum.claude_receipts`.
  - `ReplyDelivery.prepare` and `ready` now always raise `PeerError` with status 410 and the message "Automatic reply notices have been removed. Retrieve saved replies with get_reply."
  - `BridgeHost.owner_controls` is replaced by `steered_turns`.
  - If you supply your own admission context to a send, and the write or commit fails on the path without the attachment guard, the rollback now happens before that context exits. On the guarded path it always did.
- **Known limits.**
  - "Try again" does not carry across a restart of Motet. After a restart the retry reports "That message is no longer available to retry. Nothing was sent."; Motet may phrase this differently. Your saved conversation normally keeps the text, and you can send it again.
  - While Motet is still finding chats after a restart, it may refuse a send by name. If it could not identify the recipient, "try again" has no saved message to send: ask again once the chats are found. A chat Motet has already identified exactly can still be reached during that time.
  - The handshake that will keep "try again" safe when the bridge has its own storage is described in `docs/BRIDGE_CHANGES.md` and is not built yet.
  - These changes have not been checked on a real Windows or Linux PC.

## 0.6.5 — 2026-12-20

- **Motet file reading is renewed** from 2026-12-20 to 2027-01-19 (exclusive). Version 0.6.4 stops reading files at 2026-12-24 00:00 UTC, when its own window ends.
  - To upgrade, change only the policy file's `evidenceId` to `haiku-pdf-png-2026-12-20`, keep `usdLimit`, `scopeId` and `scopeRevision` exactly as they are, and restart Motet. Existing budgets and charges carry forward unchanged.
  - Until that line is changed, this version does not read files. Everything else in Motet works as before.
  - The renewal re-read the published prices and limits for the one model file reading uses. No price changed.
- **Older file questions can be looked up and settled after a second renewal.** A question prepared in one window, on a budget first set up in the window before that, could not be looked up once a second renewal was installed, and one that had already been sent could not be settled, so the amount reserved for it stayed held. Both now work when the budget's terms are unchanged. A question that was prepared but not sent under an earlier window must still be prepared again. A question from a window this version does not list, or on a budget whose prices differ, is still refused.
- **The Motet box no longer shows the text it sent to an agent.** Under your message you still see who it went to, the delivery status and any delivery note, and then the reply. The text itself is in the agent's own conversation, which opens when you click the agent's name in that status line, and in the desk's Actions list. Stop and steer status lines remain, and a steer still shows its instruction, as before.
- **A new README**, rewritten around what Motet does, what it can and cannot do with each app, and how to start. Its notation pictures use outlines from the Bravura font under the SIL Open Font License; the credit is in `THIRD_PARTY_NOTICES.md`.
- **Duplum.** The code that carries messages between agents is moving, step by step, into its own project in this repository, in the `duplum/` folder. Duplum imports nothing from Motet. What it needs from Motet it gets through a declared list of members and calls, which tests check. Messaging behaves as it did. Earlier module paths under `src/` keep working. Duplum cannot be used without Motet yet. Motet now needs the `duplum/` folder beside `src/`; a clone, a pull or the ZIP download brings it.
- **Known limits.**
  - The sent text still appears in the desk's Actions list and in the attachments view, and is kept in recorded history.
  - These changes have not been checked on a real Windows or Linux PC.

## 0.6.4 — 2026-12-18

- **Motet holds the conversation.** Until now Motet carried only part of a conversation forward. A separate first step decided whether your words were a message for an agent, looking at little more than that one sentence, and many of Motet's own earlier replies were dropped before the next question, so a follow-up could be answered as if it were the first message. Now one model holds the conversation in each place (the whole stage, or one agent's desk): what you said, what Motet replied, and what Motet did.
  - You can refer back: "send that to Ada", "tell him it can wait", "let Ada know what Bram is up to", "stop him". The agent's name no longer has to be in the message you just typed. When Motet cannot tell who or what you mean, it asks.
  - Sending, steering and stopping are now tools of that same model, next to the tools it reads the stage with. It writes the message from the conversation. Pass-ons and review loops keep their limits, and you can ask it to send an unsent message again in your own words.
  - The conversation survives a restart of Motet, a page reload, a second window and midnight.
  - A question such as "are there any agents you can't reach right now?" now goes to the model that can look at the stage.
- **You see what Motet did.** Under your message the page shows who it went to, the delivery status and the exact text that was sent, taken from Motet's own record of the send, and then Motet's reply. A steer and each step of a pass-on are shown the same way.
- **What keeps it in bounds.**
  - Only a message you have just typed can start an action, and each message allows at most one send, steer or stop. A pass-on or a review loop counts as one, within its existing limits.
  - A question that was held and answered later, for example when a plan's allowance returns, cannot send, steer or stop anything when it resumes. Motet reports anything it had already sent before the question was held, and you can ask again for the rest.
  - Motet still checks every action itself: that the chat exists and can be reached, and that nothing is sent twice. A request the page sends again, after a reload for example, is not carried out a second time. Typing the same words again is a new message.
  - If an action goes out and the model then fails, the page still shows what was sent.
- **What Motet keeps of the conversation.** Your words, Motet's replies and what it sent, word for word, in a small private file beside the archive. Exact private values of the running stage are removed; bullets, code and paths stay as written. It keeps up to twelve finished exchanges in each place, for at most twenty-four hours, and then removes them; a very long message, reply or sent text is cut to a size limit, and what the model is given of the conversation has a size limit too. It works with archive recording off or paused. Deleting saved memory in **Memory** clears it too. Nothing is kept for the desk of a chat or project you have excluded. A held question keeps its own conversation until it resumes or you remove it. The archive itself is unchanged, so 0.6.3 can still open it.
- **Automatic uses its stronger model throughout.** Under **API**, Auto now uses the Summary model for ordinary conversations, with a 3,000-token answer allowance per call, because the same model decides what to do. This can cost more per message than before. A model you choose yourself is used as before.
- **Removed.** The separate first step and its fixed replies ("Which earlier draft or summary should I send?", and the set reply to "it's awake"), and the rule that an agent had to be named in the message you had just typed.
- **Known limits.**
  - Motet uses its judgment about who and what you mean, and a sent message cannot be unsent. Name the agent when it matters.
  - Text quoted from agents or tools could mislead the model into using its one action during your message. Motet limits and checks the action, but cannot guarantee the model understood you.
  - When the answering model is unavailable, the Motet box cannot send. The send box on an agent's desk works without a model.
  - After a restart of Motet, and sometimes after reloading the page, the Motet box may no longer show the status line and sent text for earlier sends. Motet still knows them.
  - A whole-stage conversation that mentions a chat can stay in the conversation record until its window ends after you exclude that chat.
  - Conversations are separate for the whole stage and for each desk, and Motet forgets what is older than the window.
  - A plain send can take longer than before, because the full model now handles it. A question no longer waits for the separate first step.
  - These changes have not been checked on a real Windows or Linux PC.

## 0.6.3 — 2026-12-17

- **Agent messaging keeps working after you restart your computer.** On a Mac or Linux, a restart of the computer could switch agent messaging off until its records were repaired by hand: agents using the bridge got "Peer operation could not be confirmed. No request was retried.", Motet could not send for you, and the only reason given was a general one about its state folder. Motet kept a note of its own state folder that included a number the system can hand out afresh at every start (on a Mac it does), so after a restart Motet no longer recognised the folder as its own.
  - Motet now brings those records up to date by itself at the next start. It does this only when every recorded file is still the same file at its expected place, all of them are on the one disk the folder is on now, and the records' own check values still agree; otherwise it refuses as before.
  - If you were caught by this, install 0.6.3 and start Motet. No repair by hand is needed when the records are intact.
  - When Motet starts, it now prints one line next to "Motet answers": "Agent messaging: on", or "Agent messaging: off:" with the reason.
  - Windows was not affected by this fault.
- **Motet can message a quiet Codex chat whose last turn was very long.** Before sending to a Codex chat that has gone quiet, Motet reads back through the chat's log, looking for where its last turn began and for any sign that it was stopped part-way. It used to give up after 8 MB, so a chat that had just finished a long piece of work was refused with "Motet couldn't confirm Ada is available. Nothing was sent." It now reads back up to 64 MB. If it still cannot tell, it says so: "Ada's last turn is too long for Motet to check, so nothing was sent. Send any message in Ada's chat in Codex, then ask again."
- **"Try again" after a send that did not go out.** When Motet refuses an ordinary send before anything has left, it remembers that one message for 30 minutes.
  - Tell it the chat is ready, in words such as "it's awake", "Ada is awake", "it's free now" or "Ada is available now", and Motet answers: "The message to Ada wasn't sent. Say "try again" to send it now." Nothing is sent by that.
  - Say "try again", "send it again", "resend" or "yes, send it" (with or without "please") and Motet sends that same message to the same chat, once, if it passes the usual checks. If it is refused again before anything has left, the 30 minutes start again.
  - A newer send, a steer or stop, or a question back from Motet about a send takes its place, so an old message is never sent after you have moved on.
- **Motet looks at your own earlier messages when working out what a send refers to.** The step that decides whether your words are a message for an agent used to see only the sentence you had just typed. It now also sees up to four of your earlier messages (never an agent's words), so "let Ada know what Bram is up to" is understood as passing on what Motet told you about Bram.
- **Known limits.**
  - Files you kept in a Motet conversation before a restart of the computer can still show "The saved attachment could not be verified." afterwards, and a project folder you saved for New chat can drop off its list until it is found again or you add it again. They have the same cause as the messaging fault and are not fixed yet.
  - "Let Ada know what Bram is up to" is understood but often still does not send. Motet writes that message from its own earlier answers, and it cannot reuse an answer it gave before Motet itself was last restarted: it then asks "Which earlier draft or summary should I send?" It can also reply "Motet could not compose that message. Nothing was sent." Saying the message in full works.
  - The follow-ups above are matched on a short fixed list of phrases. Other wording never resends the remembered message; it can be taken as a new request, and it can lose the remembered message, and then you repeat the request.
  - Motet does not start by itself after a restart of the computer. Start it as before.
  - Two rare cases can still need a repair by hand. If Motet is stopped in the instant it rewrites one of those records, the record can be left unreadable. And if the computer goes back to its earlier number after only one of the two records was rewritten, messaging starts, but checks for the Claude chats Motet runs for you are refused until the number changes again.
  - After Motet starts it looks through all chats again. Until it finishes, agents' bridge messages can be refused with "Motet is still finding chats, so nothing was sent to Ada."; on one Mac with many chats this took about ten minutes.
  - These fixes have not been checked on a real Windows or Linux PC.

## 0.6.2 — 2026-12-09

- **Antigravity chats can receive messages, on a Mac.** On an Antigravity desk, choose Connection from the menu under the chat's name, then Turn on messaging, and switch on Motet Messages in Antigravity's Customizations → Installed. The window shows what is left to do, and "Messaging is on" once the helper is ready. You, and agents using the cross-provider bridge, can then send to eligible chats. Motet waits for the chat to be quiet, delivers one message at a time, and shows the reply once Antigravity has finished. Navigation stays a separate switch.
- **While you wait for a reply, the desk shows Thinking.** On any agent desk, once your message has been delivered, the Thinking line appears under it until the reply arrives. The raw reply line no longer flashes up before the clean reply.
- **Known limits.**
  - Your messages arrive in Antigravity as system notices, not as typed by you.
  - Steering, stopping, sending files and answering permission questions are not available for Antigravity chats. Antigravity chats cannot send through the bridge yet.
  - Turning on messaging makes Motet look through all chats again. Until it finishes, agents' bridge messages are refused with "Motet is still finding chats"; on a Mac with many chats this took about 20 minutes.
  - Windows and Linux have not been checked on a real PC.

## 0.6.1 — 2026-12-09

- **Chats Motet guessed were related can be reached again.** On the stage, Motet marks some links between chats as guesses ("Related work · not a parent"), for example when one chat wrote the words another chat was started with. Motet treated such a guess as if the chat ran inside the other one and refused to reach it: "The selected chat's current chat or project doesn't match its connection, so nothing was sent." The checks below no longer let a guessed link refuse a chat that is otherwise eligible.
  - Claude chats: connecting through the plugin (including reconnecting), the page's connection controls, messages from you and from agents, and sending files.
  - Codex chats: whether you and agents can send to a listed chat, sending files, and steering and stopping a running turn.
  - Every other check still applies. Sub-agents, and chats Motet recorded as started by another chat, are still refused as before.
- **Known limits.**
  - A run that Motet only guessed was started by another agent's command no longer has that guess held against it in these checks. It still has to pass every other check for its kind of chat; Codex's identity checks still refuse runs started with `codex exec`.
  - New chat still treats a guessed link as real: a chat with one is not used as a source of project folders, and New chat can refuse to adopt it.

## 0.6.0 — 2026-12-08

- **You can step away while a review loop runs.** Ask for a loop and Motet passes the work between two chats while you're away.
  - "Ada writes it, Bram reviews it, back to Ada until it's GO": Motet sends each reply on to the other chat as quoted information. A round is one review. There are two rounds by default; you can ask for one, or for three at most, so a loop sends at most six messages.
  - Motet runs a loop only when your message asks to go back to the first agent ("back to Ada" or "return to Ada"). Both chats are checked before the first message goes out. A reply can end a loop, never extend it or send it somewhere else.
  - Each pass-on carries up to 600 characters of your request, the quoted reply and, on the way back, an instruction to revise; the pass-on is capped at 2,000 characters, so a long reply is cut short.
  - The reviewer's reply decides: its last non-blank line must be exactly GO or NO-GO (bold is fine). The loop ends at GO, when the rounds run out, when a review has no such last line, or when a step is refused for good. A step refused for a passing reason, such as a capacity limit, is tried again. Motet sends no new step more than 23 hours after your request; a message Codex already holds can still run. The reason shows on the last message's status line, for example "Chain ended: GO".
  - A single pass-on ("ask Ada, then pass it to Bram") now ends with "Chain ended: reply passed on".
- **Your messages can queue for Codex chats that have been quiet for hours, on a Mac.** In 0.5.0, a Codex chat that had been quiet for about two hours had to be opened before Motet could message it. Messages you ask Motet to send, and the steps of a loop, now queue in Codex after the checks agents' messages already pass: the Codex app is running, it's the exact chat you named, its project hasn't changed, it isn't archived, and its last turn wasn't stopped. Motet also needs to have finished finding chats and to be able to read the chat's history; if it can't, it sends nothing and says why. It checks again just before delivery. Once Codex accepts a message queued this way, and until it starts or Motet opens the chat, it shows "Queued in Codex. Waiting for the chat to start it." Steering and stopping a chat outside Motet's active window are still refused.
- **On a Mac, Motet opens a Codex chat that has a message waiting.** It acts only after you've been away from the keyboard and mouse for 15 minutes and the message has waited two minutes without starting. Each message gets one try, with at most three tries an hour per chat and 20 a day. The status line says "opened" when the Mac's open command succeeds, and "tried to open" otherwise; Codex itself doesn't confirm. Opening never sends or queues anything. This also covers agents' messages to each other; their result shows in the existing waiting banner. On Windows and Linux, Motet does not open chats yet.
- **Smaller fixes.**
  - Motet can name the Code folder you chose.
  - Motet keeps track of the reply when Codex records your message with one extra line break at the end.
  - A pass-on no longer has a doubled full stop after your quoted request, and broken characters in a quoted reply are replaced.
  - A page test that failed around midnight is fixed, and the Windows test runs get more time.
- **Known limits.**
  - If you're watching but haven't touched the keyboard or mouse for 15 minutes, Codex may come to the front when Motet opens a chat.
  - A message Motet marks expired stays queued in Codex and can still start there. Motet can still open its chat until a day after Codex accepted it.
  - If Motet stops between reserving a try and opening the chat, that message's one try is used up and shows as "tried to open".
  - While Motet is still finding chats after a restart, a loop step to a quiet Codex chat can end the loop with "still finding chats". That step sends nothing.
  - The new loop line is in the release's RULES template. A customized self keeps working without it; to add it, follow the 0.5.0 steps for new template lines.

## 0.5.0 — 2026-12-07

- **Motet can propose changes to its installed self.** Eligible short notes (traits, tastes and writing style) save with a checked answer. Other valid proposals can appear as cards with **Apply**, **Dismiss** and **Reply**. A committed change is used from the next question. Its "Changed" line offers **Undo** while the change can still be reversed. Your working files stay untouched: preview with `motet_self.py sync`, then confirm to export the differing active files to `.history/sync/`. See [Managing Motet's self](docs/MOTET_SELF.md).
- **Motet can help fix its own code, on a Mac.** It's off until you choose a Code folder in Settings > Motet: a Motet checkout with a `dev` branch on `origin`.
  - Eligible server errors, and problems you report that pass Motet's checks, become bug report cards with **Fix it** and **Dismiss**, up to five at a time.
  - **Fix it** starts a Claude fix chat on the stage. Motet runs a privacy scan on the commit and scans the exported files for secret patterns, then Codex reviews the change in a read-only sandbox, up to two rounds.
  - **Merge** is your click. It pushes exactly the reviewed commit to `dev` on your origin. Update the checkout you run Motet from, then restart Motet.
  - One fix runs at a time. Report text can reach your Claude and Codex accounts.
- **Motet follows the conversation better.** These come from new lines in the self templates. For a customized self, first bring any active changes you want to keep into your working copies, then add the new lines, run `scan`, confirm `activate` with the new versions, and restart Motet.
  - It speaks to you as "you".
  - With no time given, "What have I missed?" starts from your last recorded question, or local midnight if Motet can't read one.
  - It puts a draft it writes into its answer.
  - It can say what it searched for an earlier answer.
- **"Send that" and reply chains.**
  - "Send that to Ada": Motet works out "that" from your recent conversation and writes the message, or asks if it's unclear. The recipient, and any steer or stop, come only from your own words.
  - "Ask Ada for the result, then pass it to Bram": Motet can queue one quote of Ada's verified reply for Bram, marked as Motet's wording. Long replies are cut short. Motet has 24 hours from your request to do this.
  - A Claude chat connected through the Motet plugin can receive these sends from you with agent receiving turned off. Agents' sends to it are still refused.
  - A Codex chat that has been quiet for a while has to be opened in the Codex app before Motet can message it. Until then, Motet says so and sends nothing.
- **Cards keep slow clicks.** Routine conversation updates no longer drop a held click, or keyboard focus, on **Apply**, **Dismiss** and **Reply**.

## 0.4.0 — 2026-12-06

- **Motet can run from its own self files.** Once you install them, Motet takes its instructions from private files in `~/.live-room/motet-self/`: IDENTITY, SOUL, RULES and VOCABULARY, plus the skill cards listed in `motet/BUILT.md`. The release templates are in `motet/`. The files only instruct Motet: its tools, permissions and message dispatch are still decided in code.
  - Until you install, Motet keeps using the release's instructions and any local edits it already honoured.
  - `scripts/motet_self.py` installs, records and switches versions, and checks the folder. `install` replaces the old `init`, and `restore` is gone. The activation commands preview first and only publish with `--confirm` and the printed plan ID. Changes take effect when you restart Motet. The full steps and limits are in [docs/MOTET.md](docs/MOTET.md).
  - First install refuses a folder that doesn't match this release's templates. **Back up or `scan` any edits of your own before you replace files with the templates.**
  - If the installed files Motet starts with can't be read or don't match their record, Motet stops answering stage questions and says "Motet's self files can't be read. Run motet_self.py check." Messages to agents and questions about attached files keep working.
  - This release adds no self-editing, Agenda, scheduled brief or automatic wake.
- **More agent messages reach idle Codex chats.** In 0.3.1 and 0.3.2, a message through the bridge to a Codex chat outside Motet's active window could be refused with "The selected chat is unavailable or changed. List agents again." if the chat had been idle for less than about two hours. Motet can now hand such a message to Codex when its checks show the chat can take it.
- **Known limits.**
  - Codex may hold a message for a chat it hasn't loaded since it started until you open that chat. As in 0.3.1, if Motet hasn't seen the message start a minute after Codex accepts it, its box shows "‹Name› has a message waiting".
  - Codex may still run a message it had already accepted before you stopped or archived the chat.
  - With the paid API, each answer has a cumulative request allowance, so very large self files can cut a long answer short. Keep them moderate.

## 0.3.2 — 2026-12-05

- **Claude hooks now have their own limited pass.** Hooks use it to report what an agent is doing and to pass permission prompts on to you; it cannot approve or deny a prompt. Owner actions (sending from your page, steering, approving, stopping, deleting and changing settings) now need the owner key that your Motet page and Motet's own command-line tools use.
  - Installed hooks keep working without a reinstall, and open tabs don't need unlocking again.
  - Agent-to-agent messages through the bridge keep their own separate credentials and work as before.
  - The owner key itself stays the same, so a copy obtained before the upgrade still works. Programs running under your own user account can still read it and act as you. This change stops the routine path, not deliberate misuse.
- **A blocked start is explained plainly.** If another Motet is already running ("Another Motet is running; stop it before starting this build") or its port is busy ("Port … is unavailable. Another Motet may be running."), the new one says so and exits without changing any key files.
- **Fewer refusals when sending to Claude chats with long or busy histories.** In 0.3.1, the check Motet makes just before sending to a Claude chat could keep refusing with "Motet is still finding chats" after chat discovery had finished. Three causes are fixed:
  - Neighbouring transcripts that start with large records: Motet now reuses what it has already verified about how each one starts, as long as it can confirm that information is still current.
  - A forked chat (a new chat that starts with a copy of another chat's history) no longer blocks every chat in its project. It only blocks messages to the chat it was copied from.
  - A large chat whose history Motet had already partly read in the background: the check now carries on from there, instead of starting again from the beginning on every send.

  Motet still checks that the chat hasn't continued into a newer conversation, and verifies the chat's identity, before sending. If a neighbouring transcript can't be read, is malformed, or goes beyond the check's limits, Motet sends nothing and says "Motet couldn't read a nearby chat's history safely, so nothing was sent."
- **Known limits.** On Windows, a project folder with several hundred Claude chats can still make Motet defer a send. On any system, a neighbouring transcript that keeps changing can also cause a deferral. Where the file system can't reliably confirm that a transcript is unchanged, Motet reads the part it needs again, and may defer or refuse the send if it can't finish the check. Messages to a chat that has a forked copy in the same project are refused for as long as that copy stays there, because Motet can't tell a fork from a resumed chat. That refusal also says "Motet couldn't read a nearby chat's history safely, so nothing was sent." Right after Motet starts, until it has read a very large chat once in the background, sends to that chat can still say "Motet is still finding chats". A deferral says "Motet is checking whether this chat has continued, so nothing was sent." In every case nothing is sent, and Motet doesn't retry by itself.

## 0.3.1 — 2026-12-04

- **Stuck deliveries clear themselves.** When Motet can't confirm a bridge message, it releases its hold on that chat by itself 30 minutes after it last saw progress: after the message was sent, after its turn was seen starting, or for a Codex turn after its last transcript write, so a long Codex turn that keeps working keeps its place. Nothing is resent, and a late reply stays in the agent's own chat but is not relayed. Motet's box says when it released a chat. No Terminal command is needed.
- A refused message now says when the earlier one can be freed, if Motet has a release time for it, and names only a request ID that `get_reply` can find. The message tool no longer shows the refused message's own ID, which Motet never stored.
- A hold Motet can't match to one exact request is never released by itself; the bell now names it. The five-minute bell notice for ordinary holds is gone.
- **Chats reconnect by themselves.** After a Motet restart, a Claude Desktop chat that is still open and was connected reconnects without needing a new turn, even while it's in the background, as long as Motet can still verify its saved connection. After `/reload-plugins` it reconnects once Claude Desktop next calls the plugin. `/watch-status` shows how the chat last registered: `observed`, `restored` or `none`.
- **A message waiting for a Codex chat.** Codex holds a message for a chat it hasn't loaded since it started, or one that's busy, until it can run it. If Motet hasn't seen the message start a minute after Codex accepted it, its box shows "‹Name› has a message waiting" with **Open** (when offered) and **Dismiss**, and the sender sees that Codex accepted it. Open brings Codex forward on that chat without interrupting a running turn or sending again; Dismiss frees the chat for other senders. Motet never opens a chat by itself. A message Motet hasn't seen start, even after Open, is freed 24 hours after Codex accepted it. After Dismiss or that release, Codex may still run the message when the chat is opened, its reply stays in Codex, and sending it again can run it twice.
- A Codex chat's reply to an agent is no longer withheld when Codex adds its usual note (date, folders) to the turn, as it does on a chat's first turn of the day. A note in an unusual form still withholds the reply, as before.
- **Plain refusals.** When a message can't be sent, the sender sees one sentence with the real cause, such as "Larch isn't connected to Motet, so nothing was sent and you can retry the same selection later." or that Motet is still finding chats, and only a request ID that `get_reply` can find. If a send times out, fails or gets no answer, keep that first request ID and check `get_reply` with it before sending again; a refused retry doesn't settle the first attempt.
- **Claude plugin 0.6.9.** It tells Motet about replies it has saved but not yet delivered, so Motet waits up to 30 minutes more for them, and it takes new messages again on its next check after Motet releases a message it could not confirm, matched to that exact message. It also restores its connection after a restart or reload. Update Motet first, then the plugin, then run `/reload-plugins` in open chats.
- Known limit: with a long chat history, Motet can take several minutes after a restart to find every chat. Until then, a message to a Codex chat that hasn't been active lately can be refused with "Motet is still finding chats, so nothing was sent to ‹Name›."
- Scratch-folder delivery, expected in 0.3.1, was dropped: since Claude Code 2.1.334, a command that moves a chat outside its project folder is undone after the command, so a chat no longer stays in a scratch folder.

## 0.3.0 — 2026-12-02

- **Motet runs on your own plans.** Motet's answers can run on your Claude or ChatGPT subscription instead of the paid API, with the same source checks and erasure rules as before. Each engine is signed in separately, and Motet offers it only its own read-only tools.
- On a Claude or ChatGPT plan, asking Motet to message, steer or stop an agent works as before. The message check still uses your Anthropic API key.
- With a plan picked, questions about attached files still work: Motet reads the files on the API with your key and file-reading spending limit.
- **Model picker.** Choose any model and effort level from your plans or the API on Motet's box. The lists come live from each provider, and a model that is no longer offered drops off.
- **Clear stops.** When a model can't run, Motet stops and says why, with Try again. It never switches model, plan or the API by itself. After an allowance reset it carries on once with the same model and says so.
- With a mouse, picker submenus open on hover and the picker closes as soon as you choose.
- Motet conversations open at the newest message and follow new answers while you stay at the bottom.
- Claude chats started by another chat in Claude Desktop appear under the chat that launched them. Because that link comes from the chat's own log, Motet shows it as reported and never lets it override its own records.
- **Screen changes need your words.** Motet moves to, hides or filters monitors by itself only when your whole message is a plain command such as "dismiss Carl" or "show all projects". Anything else is offered as a suggestion you click.
- Engines run in Motet's own private folders. Motet checks Codex's tool list before a model's first run and stops an engine that tries to run commands, change files or use the web.
- Every answer built from your agents' records goes through Motet's source checks, a held question runs only once, and a busy Motet says so instead of dropping your question.
- When Motet turns a request down, it now reads the request first, so on Windows the sender gets the refusal instead of a dropped connection.
- Sending a file to a Claude chat is no longer refused now and then while Motet refreshes its list of chats.
- When Motet shuts down, Memory gets up to 30 seconds to save what it was writing, instead of 2.
- In Workspace, the model button shows your chosen model when the page loads, without opening the picker.
- A question about a file no longer flashes a "did not hear whether this question was recorded" box while it is being sent.
- **A continued chat is one chat.** When a long Claude chat continues into a new transcript, Motet confirms the link and then lists the chat once, under its newest transcript, so its old transcript no longer makes the name look taken twice. New messages addressed to the old transcript are turned down. Chats Motet started itself are not covered yet.
- When you ask Motet to message an agent by name and none of the chats with that name can take messages, Motet sends nothing and says so plainly, without chat IDs, giving the reason when it can.
- When you ask Motet to steer a Claude chat, Motet queues its instruction as a regular message.
- **Known limit.** Through the Motet plugin, a Claude chat takes new messages only while it is working in its project folder or a folder inside it. While it works anywhere else, such as its own scratch folder, a message may be refused, or wait until the chat is back or the message expires, and Motet may not say that the folder is the reason. We plan to fix this in 0.3.1.

## 0.2.0 — 2026-11-29

Changes since 0.1.0 and its follow-up fixes.

### Upgrading from 0.1.0

1. Stop Motet. If you might go back to 0.1.0 and keep your Memory, save a copy of the Memory archive now, as [rolling back the Memory archive](docs/MOTET.md#rolling-back-the-memory-archive) describes. 0.2.0 upgrades it the first time it starts.
2. Update and start the Motet server first.
3. Then update the Claude plugin to 0.6.6 in Claude Code's plugin manager ([plugin guide](integrations/claude-mod/README.md)). Go straight to 0.6.6 from 0.6.1 or 0.6.4: current Claude Code does not load 0.6.4.
4. Run `/reload-plugins` in each open Claude chat. In Claude Desktop the chat then reconnects by itself at its next activity, unless you clear or switch its conversation (`/clear`, `/resume`) before it has. A chat in a terminal reconnects only if Claude starts the plugin again. If `/watch-status` does not show a chat connected, close it and open it again.
5. If you use Motet file reading, replace your policy with this release's one. Keep `usdLimit`, `scopeId` and `scopeRevision` exactly as they were, so your budget carries forward ([Motet file reading](docs/MOTET_FILE_READING.md)).

### Going back to 0.1.0

- **Memory.** 0.1.0 cannot open the upgraded archive. It shows Memory as "Storage unavailable" and records nothing. Restore the copy you saved, or start 0.1.0 with fresh Memory. Never change the archive's version number by hand ([steps](docs/MOTET.md#rolling-back-the-memory-archive)).
- **Agent-to-agent bridge.** Do not run 0.1.0 against a message database that holds bridge messages, and do not go back while bridge requests are unresolved. The supported way back is to keep 0.2.0 and its database and switch the bridge off ([bridge rollback](docs/PEER_BRIDGE.md#rollback-and-privacy), [completion and reconnects](docs/PEER_BRIDGE.md#completion-and-reconnects), [clearing a stuck request](docs/bridge/RECOVERY.md)).
- **Chats Motet started.** Close Claude chats that Motet started before going back. 0.1.0 refuses the messages Motet worded for them ([messaging](docs/MESSAGING.md#asking-an-agent)).

### What is new

- **Answers while agents are busy.** Motet answers history questions while agents are recording, keeps your saved Motet conversations through routine Memory upkeep, and says plainly when it could not check an answer instead of showing raw records.
- **Messaging chats off the stage.** Motet finds chats that are not on the stage, asks which one when names match, and says in plain words when a chat cannot take a message. Nothing is sent then.
- **Windows does much more.** Besides watching, Motet now answers, and it can message Claude chats through the plugin, answer Allow and Deny, run the bridge with Claude chats as recipients, start a Claude chat from New chat, read a PDF or PNG, send files to Claude chats (with Git for Windows), and show previews with their files. All of this is checked by automated tests only, not yet on a real PC. Codex messaging and file sending stay Mac-only ([Windows](docs/WINDOWS.md), [trial guide](docs/WINDOWS_TRIAL.md)).
- **Linux:** Claude messaging, and the bridge with Claude chats as recipients, checked by automated tests.
- **Who wrote it.** Each message records who wrote it. Motet no longer describes a message it, another chat or an automatic prompt wrote as yours ([messaging](docs/MESSAGING.md#asking-an-agent)).
- **Claude plugin 0.6.5.** It loads in current Claude Code again. After a plugin reload it reconnects by itself in Claude Desktop; a terminal chat may need a restart (step 4). Motet orders and remembers `/watch-connect`, `/watch-setup` and `/watch-disconnect`: in one window in the order you type them, and across windows in the order Motet receives them. A disconnect Motet has not heard of yet stays in force until Motet has it, or until Motet records a later reconnect from the same window. A Claude chat keeps receiving messages after it moves into a subfolder of its own project.
- **Claude plugin 0.6.6.** A chat can no longer stay disconnected for good after Motet's data is reset: a later `/watch-connect` reconnects it. Whenever this computer has no Motet sign-in that Motet accepts, the replies and `/watch-status` say that setup or a pairing code is needed, and a `/watch-connect` that cannot be recorded changes nothing. `/watch-disconnect` stops the chat at once. Fewer old setup records are kept.
- **Codex.** Controls and New chat now work with Codex Desktop `26.1103.60933`, build `25894`. Sending files to Codex still needs `26.1029.61003`, build `24614`. Large Codex records are read instead of withholding the reply, and an idle Codex chat gives a truthful reason.
- **Plan approvals** go to the agent's app instead of offering Allow.
- **Memory** refuses an archive from a newer Motet and leaves it unchanged.
- **Memory** no longer switches itself off when its archive is full; its limit is now 1 GiB. It drops the oldest saved history to make room, notes the gap and keeps recording. An archive that filled up under an earlier release opens again.
- **Motet file reading** accepts this release's policy from 2026-11-24 to 2026-12-24.
- **Stop a chat Motet started.** A Claude chat that New chat started can be stopped from **Stop this chat** in the menu under its name, on macOS and Windows. Motet ends Claude and the programs it runs in its own group (on Windows, its job), denies its waiting request, keeps its history, and the chat takes no new messages. On a Mac, a program the chat started in a session of its own is not stopped and can keep running, even after the stop is confirmed. If Motet cannot confirm the end, the desk says the chat may still be running and offers **Try again** or a Terminal command, both hidden once Claude itself has ended ([New chat](docs/PROVIDER_SUPPORT.md)).

## 0.1.0 — 2026-11-18

Published commit: [295f8de](https://github.com/glo6al/motet/commit/295f8dec9e81745d1c43bb6e7fcd5204bb325921).

- Follow recent, locally recorded activity from Claude Code, Codex, Cursor and Antigravity on the stage. See what is running, what is waiting for you and what the logs recorded about each session. Visibility into Codex cloud is limited to commands Motet can see running locally.
- Queue messages for eligible local Codex chats on macOS or for Claude Code chats connected through the optional plugin. Some Codex controls require a verified desktop build. Claude Code permission responses on macOS use separate optional hooks. Cursor and Antigravity sessions can be watched, and the optional macOS Antigravity connector can open existing chats in their app.
- Ask Motet about recorded work with your own Anthropic API key. Auto mode picks a model for the question. Optional local memory lets you revisit saved evidence and Motet conversations.
- The app runs locally with Python 3.9 or later and the standard library. macOS is the tested desktop platform. Windows coverage is limited to automated tests in CI.
- Check SQLite before starting file delivery to agents, explain when a newer Python is needed, and preserve ordinary messaging across restarts. Bind the local server without a hostname lookup.

### Follow-up fixes

- Refresh message-queue checks before admitting a message, so Motet's own request bookkeeping does not cause a false refusal. Keep definite refusals distinct from uncertain delivery, and identify the recipient when a relayed message was not sent.
- Hide complete, correlated Claude plugin request echoes from the conversation and queue history while keeping the original message and reply visible.
