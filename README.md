<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/logo-green.svg">
    <img src="docs/media/logo-dark-green.svg" width="360" alt="Motet">
  </picture>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/stave-dark.svg">
    <img src="docs/media/stave-light.svg" width="520" alt="">
  </picture>
</p>

<p align="center">
  <b>Your AI agents, in concert.</b><br>
  An agent that sits above your agents: it listens to them, tells you which one needs you, and cues the right one when you say the word.
</p>

<p align="center">
  <a href="#take-the-podium">Try it</a> &middot; <a href="#what-it-does">What it does</a> &middot; <a href="#duplum">Duplum</a> &middot; <a href="#works-today">Works today</a> &middot; <a href="#not-yet">Not yet</a> &middot; <a href="#what-leaves-your-computer">What leaves your computer</a> &middot; <a href="#fair-questions">Fair questions</a> &middot; <a href="#guides">Guides</a> &middot; <a href="#license">License</a>
</p>

<p align="center">
  <img src="docs/media/workspace-room.png" width="1000" alt="The Motet stage in Workspace with 22 fictional agents. Large front monitors and smaller child monitors form several rows on a light floor, with project names below and edge stations partly outside the view. The sidebar groups agents by project. Motet's question box sits at the bottom with three suggested questions above it, and shows the model Motet is set to, Opus 5.5 at Medium effort.">
</p>

You have several agents playing at once: Claude Code on one part, Codex on another, Cursor on a third. Each is good alone, but nobody is keeping them together. You find out an agent stopped to ask a question twenty minutes after it asked.

Motet gives you the podium, and an assistant beside it who has been listening to every player.

*A motet is a piece of music for several independent voices. That's what running agents is.*

This repository holds two things. **Motet** is the stage you watch and talk to. **[Duplum](#duplum)** is the MCP bridge that carries messages between your agents.

> [!NOTE]
> Early, and in daily use by its author. It runs on macOS; on Windows much of it is checked only by automated tests so far. [Status](#status) has the detail.

## Take the podium

Two minutes, nothing to install. You need Git and Python 3.9 or later (3.12 or later on Windows for previews), on a Mac or a Windows PC. On Windows use `py` in place of `python3`; [docs/WINDOWS.md](docs/WINDOWS.md) has the steps.

```bash
git clone https://github.com/glo6al/motet.git && cd motet
python3 src/server.py
```

**Start with the demo.** Open <http://127.0.0.1:8793/?demo>. Made-up agents on made-up projects play through a working session: one is waiting for permission, one has a question, one hands off to another. You can click everything. Nothing is sent anywhere.

**Then your own agents.** Open <http://127.0.0.1:8793/> and press **Unlock**. Sessions that were active in the last twenty minutes appear.

No computer to hand? **Try the live demo in your browser: <https://usemotet.com/demo>.** Made-up agents, nothing to install.

<details>
<summary><b>Optional setups</b>: asking Motet, answering prompts, messaging, Duplum</summary>

| To do this | Set up this |
|---|---|
| Ask Motet questions or cue an agent | Set up a separate signed-in profile for your Claude or ChatGPT plan and start Motet with its folder named, or save your Anthropic API key. Then pick a model on Motet’s box. File questions use the API with your key and spending limit, even with a plan selected. See [Set up Motet’s engines](docs/MOTET.md#engines). |
| See and answer Claude Code's permission prompts in Motet | With the server running, `python3 scripts/install_hooks.py`, then switch **Answer prompts here** on in a window. Read [What leaves your computer](#what-leaves-your-computer) first. |
| Message a Claude Code chat, or send it files | The optional plugin for Claude Code. See [Messaging an existing Claude chat](docs/MESSAGING.md#messaging-an-existing-claude-chat). |
| Let a Claude Code chat and a Codex chat talk to each other | Duplum, the bridge. See [the bridge guide](docs/PEER_BRIDGE.md). |

Prefer a terminal? With the server running, `python3 src/watch_tty.py` in another terminal shows the same ensemble as a board, with the agents waiting on you first. The longer version of all of this is in [Setting up and running Motet](docs/SETUP.md).

</details>

## What it does

Motet is an agent of its own. It follows what each of your agents records, so you ask one assistant instead of opening six windows.

### Say it once.

You’re done copying from one agent and pasting into the next. Tell Motet once: name one chat to cue, or two chats for a pass-on or a bounded review loop.

- **It cues a desk.** Ask Motet to put a question to an agent. It carries your words to that desk and brings the answer back. On verified versions of the Codex app it can also steer or stop a running turn.
- **It passes answers on.** *Ask Ada for the result, then pass it to Bram.* You name both agents, and Motet can queue one quote of Ada's verified reply for Bram within 24 hours of your request, marked as Motet's wording. Say *Send that to Ada* and Motet writes the message from your recent conversation, or asks what you meant.
- **It runs a review loop.** *Ada writes it, Bram reviews it, back to Ada until it’s GO.* Motet passes each reply to the other chat as a quote for two rounds, or one to three if you ask. The reviewer must end with GO or NO-GO. The loop stops at GO, after the last round, or when a day has nearly passed; a missing verdict or a permanent refusal ends it, and a temporary refusal can be retried. Long forwarded replies are cut short. It never goes on by itself. It works between chats Motet can already message and needs no API key if your plan is answering.
- **Bring a player in.** Message an agent from its desk, hand it a PDF or a picture, or start a fresh Codex chat in a project's folder, including a folder you add yourself.

<p align="center"><img src="docs/media/workspace-motet.png" width="1000" alt="Motet's desk in Workspace. Asked Who is waiting on me?, Motet answers with a short list: Ada wants permission to update the pricing snapshots, and Esme probably asked a question. Under the answer are a link to two pieces of recorded evidence and the note Scripted demo answer, no live agents contacted. Above the question box the model list is open: Opus 5.5, ticked, then Fable 5.2, then GPT-6.2-Sol and GPT-6.2-Astra, both marked as unable to run right now, then Effort, More models and API. A panel on the right names the selected model and lists Watch, Actions, Evidence and Memory."></p>
<p align="center"><sub><b>Motet's desk.</b> Ask about the stage and read the answer with the recorded evidence behind it. In the demo the answers are scripted and say so.</sub></p>

### Claude and Codex, on speaking terms.

Your Claude Code chats and your Codex chats live in separate apps. [Duplum](#duplum) gives them a way to talk. One agent asks another a question in plain words and the answer comes back to it, so the work carries on without you copying notes from window to window.

- **Across companies.** It works between eligible Claude Code, Codex and Antigravity chats on your Mac today. On Linux a Claude Code chat can receive too (a Codex chat receives only on a Mac); on Windows a Claude Code chat can receive too, as on Linux, checked by automated tests but not yet on a real PC; the Antigravity sending plugin and shared inbox stay macOS and Linux only. An Antigravity chat can ask them too, through an optional plugin. Agents from the same company keep using that app's own tools.
- **You stay in charge.** Agents are instructed to contact another only when you have asked for it. The bridge cannot check who is calling, so that is a rule they follow, not a lock. A message from another agent never gives it new permissions.
- **Nothing passes as delivered.** A question that is waiting, failed or answered is shown as what it is. Request and reply content expires after 24 hours; small records that prevent duplicate sends remain. A reply is filed against the question and collected when the asking agent needs it; it does not wake a chat that has stopped.

The bridge is optional. Set it up once in each app; a Claude Code chat also needs the plugin connected and agent messaging switched on. Connected agents can read the shared record, so keep secrets out of it. See [the bridge guide](docs/PEER_BRIDGE.md).

<details>
<summary>When a chat is held</summary>

**A finished turn frees the chat.** When Motet sees an agent's turn end, the chat takes new messages again, even if its reply could not be used. When Motet cannot confirm that a message arrived or that its turn ended, it frees the chat by itself 30 minutes after it last saw progress and says so in Motet's box. An accepted Codex message not yet seen starting can wait for 24 hours. Dismissing or expiring the hold does not cancel it. Until then the chat is listed in Settings → Connections under **Chats on hold** on the computer running Motet, with the reason and, where it can, a **Clear** button. A turn that still looks like it is running is not listed.

</details>

### Stop babysitting your agents.

- **Hear the cue.** With the optional hooks installed, when a Claude Code agent stops to ask permission, it is marked, counted and put in the bell, with the exact command it wants to run. A question an agent asks is shown too, and one worked out from its last words is labelled as probable. Codex's own permission prompts are not visible to Motet.
- **Catch the wrong note.** A command that looks like a deploy, a push, a delete or a send is flagged as it happens. You choose the words it listens for.
- **See the whole ensemble.** Your recent sessions on this Mac, grouped by project, each one showing what it is doing right now. Sub-agents sit under the agent that handed off to them.

Motet shows what the records contain and says so when they run out. It would rather tell you less than guess.

- **Started is not finished.** A command with no recorded result is shown as open or returned, never as done.
- **A guess is labelled a guess.** "Probably needs you" means probably. It is worked out from what the agent said, and it can be wrong.
- **Quiet is not idle.** "No log entry for ten minutes" means the log is silent, and nothing more.
- **No invented reasoning.** An agent's private thinking isn't in its log, so Motet never shows or paraphrases it.

The complete list is in [What you can and cannot see](docs/EVIDENCE.md).

### Step away. Come back.

One question catches you up. What your agents did, in plain words, not a wall of logs.

- **It listens.** Motet follows each agent's log as it is written: what it was asked, what it ran, what it changed, where it stopped.
- **It answers.** *What did I miss? Is anything stuck? Who changed this file?* It answers from the records, links the entries it used, and says what it can't confirm. With **Automatic** (shown as **Auto**) under **API**, Motet uses its stronger conversation model for the whole exchange. An explicit model choice overrides Auto.
- **Read the score.** Open an agent's desk: the conversation on the left, its work on the right. The edits, the commands, the files and the pages it opened. Long runs of steps fold away until you want them.

<p align="center"><img src="docs/media/workspace-desk.png" width="1000" alt="Ada's desk in Workspace. The Related work row shows Ada and her fictional children. The conversation on the left contains your pricing request, a folded run of steps, Ada's rounding update and an approval card asking to update the pricing snapshots. The Changes panel on the right shows one recorded edit to the pricing file as a red and green excerpt."></p>
<p align="center"><sub><b>A desk.</b> The conversation, with the work it produced beside it. Fictional demo data.</sub></p>

### It learns, and it helps fix itself.

- **It learns how you like things.** With its self files installed, Motet can save eligible preference notes with a checked answer. Other valid proposals need your **Apply**, and **Undo** appears after a change while it can still be reversed. See [Managing Motet's self](docs/MOTET_SELF.md).
- **It helps fix its own code, on a Mac.** In Settings > Motet, choose a Motet checkout with a `dev` branch on `origin` as the Code folder. Eligible server errors and checked bug reports can then appear as cards. **Fix it** starts a Claude chat, Codex reviews fixes that pass Motet's scans, and your **Merge** pushes an approved fix to `dev`.

Motet acts only when you ask. It does not yet act by itself; that is the biggest thing it does not do yet. See [where it is going](#on-the-roadmap). A question you send this way is queued for the agent and does not interrupt it. Motet can message, steer or stop an agent while you have a Claude or ChatGPT plan selected. These work on your Claude or ChatGPT plan or on the API; no key is needed if a plan is set up.

## Duplum

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/two-voices-dark.svg">
    <img src="docs/media/two-voices-light.svg" width="740" alt="A short score for two voices, joined by a bracket at the left. The upper line is named Duplum: three notes, labelled Claude Code, Codex and Antigravity, joined under one beam. The lower line is named Motet: one long held note beneath them.">
  </picture>
</p>
<p align="center"><sub><b>Two voices.</b> Motet conducts. Duplum carries.</sub></p>

Duplum is the MCP bridge between your agents. When a Claude Code chat asks a Codex chat a question, Duplum carries the question across and files the answer against it. Motet is what you watch and talk to; Duplum is what carries the messages.

It is its own project, living in this repository, not yet something you can run on its own. It has its own folder, [`duplum/`](duplum/), with its own source, tests, licence and notice. It imports only the Python standard library and its own modules. Running it needs Motet: there is no separate service and no command of its own.

*In a medieval motet, the duplum is the second voice, written above the first.*

What it carries, and between which apps, is under [Claude and Codex, on speaking terms.](#claude-and-codex-on-speaking-terms) Setting it up is in [the bridge guide](docs/PEER_BRIDGE.md).

## Bring the subscriptions you already have

Motet is not another model plan, and it does not sit between you and one. Your agents keep running in their own desktop apps, under whatever plan you already use them with. Motet connects to those apps on your Mac.

| | Motet reads it | Motet can cue it |
|---|---|---|
| Claude Code | Yes | With the optional plugin |
| Codex | Yes | Yes, for eligible chats |
| Cursor | Yes, without tool results | Not yet |
| Antigravity | Yes, without tool outcomes | With the optional messaging helper, confirmed on a Mac. Windows and Linux still need a real-machine check. |

Your agents keep their own sign-ins. An engine is your Claude or ChatGPT plan answering for Motet. Motet uses a separate profile you sign in to. If you pick the Anthropic API, you supply the key and Anthropic bills that account.

<details>
<summary>What uses your plan, and what uses the API</summary>

Answers and cues through a selected plan use that plan’s allowance. With the API selected, Anthropic may charge your API account for the answering loop. Motet makes no separate API intent-check call before a plan answers.

The selected answering model can cue an agent through its messaging and control tools. File questions require your Anthropic API key and file-reading spending limit, including when a plan is selected. The plan never sees the files.

File questions also need a local spending policy. Watching needs no key. Direct messaging, file sending and starting chats need no Anthropic API key, but may need the optional connections, supported versions and set-up described below. Asking Motet needs a plan engine you set up or an API key. Questions about files always need the API key and a spending limit. File reading needs a current policy and a one-time allowance that cannot be raised or reset; see the [file-reading guide](docs/MOTET_FILE_READING.md) for model and usage limits. See [Usage and cost](docs/MOTET.md#motet-usage-and-cost).

</details>

## Works today

We would rather name the gaps than let you find them.

| | Claude Code | Codex | Cursor | Antigravity |
|---|---|---|---|---|
| See what it is doing | Yes | Yes | Yes, without tool results | Yes, without tool outcomes |
| Open the chat in its own app | Yes, in the desktop app | Yes, in the desktop app | Not yet | With an optional connector, on a Mac |
| Send it a message | With the optional plugin | Yes, for eligible chats, on a Mac | Not yet | With the optional messaging helper, confirmed on a Mac. Windows and Linux still need a real-machine check. |
| Answer its permission prompts | With the optional hooks | Not yet | Not yet | Not yet |
| Send it a PDF or a picture | With the plugin, for eligible chats | On a verified app version, for eligible chats | Not yet | Not yet |
| Start a new chat | No self-serve setup yet | On a verified app version | Not yet | Not yet |
| Steer or stop a running turn | Not yet | On a verified app version | Not yet | Not yet |
| Message another company's agent | With the optional bridge | With the optional bridge | Not yet | Can send a request to a Codex or Claude chat and read the answer, with the optional bridge plugin |

A chat has to qualify before Motet will send to it. When something isn't available, the button is off and says why. Steering and New chat are verified on one build of the Codex app; sending files on another. With one installed you get one group. Sending files also needs SQLite 3.45 or newer in the Python that runs Motet. The conditions are in [What works with what](docs/PROVIDER_SUPPORT.md). Use **Add project folder** on the Mac running Motet to choose a folder in the Mac's own folder window; adding one never starts a chat.

<details>
<summary>More that works today</summary>

- **Motet on your plan.** Ask about your agents on your Claude or ChatGPT subscription, or use the Anthropic API. The picker on Motet’s box shows models from the providers you set up and the effort levels they offer. If a selected model can’t run, Motet tells you why and keeps your choice.
- **Chats on hold.** A bridge chat whose turn has ended frees itself, even if its reply could not be used; the request then reads *Finished; reply withheld* or *Finished; reply unavailable*. A chat whose message or turn end Motet could not confirm is freed by itself 30 minutes after Motet last saw progress (a Claude plugin of 0.6.8 or later can ask for up to 30 minutes more while it delivers a saved reply), and Motet's box says so. An accepted Codex message not yet seen starting can wait for 24 hours, and freeing the hold does not cancel it. Until then it is listed in Settings → Connections → Chats on hold on the computer running Motet, with the time from which Motet can free it and why. **Clear** frees it sooner; it does not stop the agent, and a late answer to the earlier message is not shown. A hold Motet can't match to one request is never freed by itself, and the bell names it.
- **Remove a saved project folder.** In Settings → Connections → Project folders, remove a folder you added to Motet. Motet forgets it; the folder itself and its chats are untouched. If a connected app still knows the folder, it stays available.
- **A roomier message box.** On the desktop stage, quick questions sit above the box and one small arrow opens the conversation. At every stage width, the recipient stays at the top, your words have a full-width row of their own, and the model choice, microphone and Send sit underneath at the right. The model choice hides while you dictate.
- **Optional local dictation.** A separate local helper and English model enable the microphone beside Send; typing works without them. See [local dictation](docs/DICTATION.md). The helper must be installed and enabled; page checks used generated audio plus an earlier real-microphone proof, and the native engine is verified only on Apple Silicon macOS.

</details>

<details>
<summary>Antigravity messaging, step by step</summary>

On an Antigravity desk, open **Connection → Turn on messaging**, then enable the separate messaging helper once in Antigravity’s **Customizations → Installed**. Until the helper checks in, Motet says “Messaging is off in Antigravity”. Motet sends only when the chat is quiet, and the message appears as a system notice. Navigation remains a separate connection. Steer, Stop, files and permission answers are unavailable. Windows and Linux use the same helper but still await a real-PC check.

</details>

## Not yet

- **Motet has no loop.** It follows through on a chain, a review loop or a fix you start, then waits. It does not take up new work by itself.
- **It does not plan your day.** There is no morning brief and no to-do list, the way a chief-of-staff agent would keep one.
- **Cursor is watch-only.** Motet can see its chats but cannot message them.
- **No live browser.** You see the pages an agent opened, not the page as it is right now.
- **Mac and Windows, and only coding sessions on this computer.**

<details>
<summary>Windows and Linux, in full</summary>

On Windows, Motet watches and answers, and it can message a Claude chat through the plugin. Allow and Deny and Claude messaging are new there and checked only by automated tests so far, not yet on a real PC. Messaging Codex stays Mac-only for now. The bridge between agents now starts on Windows too, with Claude chats as recipients, as on Linux; it is checked by automated tests, not yet on a real PC. New chat can now start a Claude chat on Windows too, once the PC's owner has written its readiness record; it is checked by automated tests, not yet on a real PC, and New chat for Codex stays Mac-only. On Windows, Motet can also read a PDF or PNG you give it, once its key and reading policy are saved privately, and send files to a Claude chat through the plugin, which needs Git for Windows installed for all users; both are checked by automated tests, not yet on a real PC. Sending files to Codex stays Mac-only, and dictation's speech engine has not been run on Windows yet. Claude messaging, and the bridge with Claude chats as recipients, also work on Linux now, checked by automated tests. Web chats are not brought in.

</details>

## On the roadmap

**Designed, not built yet**

- **Motet takes the baton.** A loop of its own. Motet would watch for the cue you care about, follow up with an agent, plan the day with you, and keep two agents working on the same piece in step. You would stay the conductor and decide how much it may do.
- **Dictation on more devices.** Local desktop dictation is optional; phone capture and broader native-platform support need further work.
- **A live browser at the desk.** A real page you will open and operate yourself beside an agent's conversation, kept apart from the record of the pages its tools fetched.
- **Permission requests at phone width.** The same request cards on a phone-sized screen. Today a request can only be answered on the computer that runs Motet; answering from another device has to be proven safe first.

**Further out**

- **More engines for Motet.** Add more ways to run Motet beyond the Claude and ChatGPT plans and the Anthropic API.
- **New chat everywhere.** Claude Code and more apps, with files in the first instruction.
- **More players.** Messaging for Cursor where a supported route exists.
- **Older history.** Bring in sessions from before Motet was running. Today its optional memory covers only what it recorded while it ran.
- **Everything on Windows, then Linux.**

A roadmap is a direction, not a promise or a date. The full version, with what has been proven and what is only an idea, is in [docs/ROADMAP.md](docs/ROADMAP.md).

## What leaves your computer

Motet reads the session logs your agents already write, and it never changes them. It listens only on your own computer, behind a private key kept in your user folder. No account and no sign-up. Answering Claude Code's permission prompts through the hooks is off until you switch it on, one browser window at a time.

- **A question you ask Motet** can send your conversation and relevant log excerpts to Anthropic under your Claude plan or API key, or to OpenAI under your ChatGPT plan. Your pick on Motet’s box decides where the answer runs. The selected answering model holds the conversation and can use messaging and control tools when your current message asks it to act; there is no separate API intent check. File questions send the selected files to Anthropic under your API key and file-reading spending limit, even when a plan is selected. The plan never sees the files.
- **A message, a cue or a new chat** goes to that agent's own app, and from there to its provider, just as if you had typed it there.
- **A file you send to an agent** is copied into that agent's project folder. Its provider can receive it when the agent reads it.
- **With a Code folder chosen,** **Fix it** sends the bug report to a chat under your Claude account and gives it a separate checkout of `origin/dev`, where it can read tracked files. If another fix round is available, Motet can send Codex's findings back to it. During review, Codex can see the report text, the change and the repository's tracked files. **Merge** pushes the reviewed commit to `dev` on `origin`.
- **The model picker** asks configured providers which models they offer. With a separate admin key, Motet can ask Anthropic for your organization’s usage figures. These requests carry no logs.
- **With the bridge set up,** chat names, project labels, and the questions and replies agents exchange can reach the other company's model.

The Motet app sends none of this to us. It runs only on your computer, and there is no Motet cloud.

> [!IMPORTANT]
> Read the full [trust boundary](docs/TRUST_BOUNDARY.md) before you let Motet answer prompts, send files or start chats.

<details>
<summary>What Motet keeps of your conversation with it</summary>

Motet keeps a short private conversation for each place: the last 12 completed exchanges, for at most 24 hours. Held questions keep their context until they are resumed or removed. Optional Memory has separate retention, 30 days by default. It keeps your words, its replies and its action receipts, with exact private values from the running stage removed. This works with archive recording off or paused. Erasing the archive clears the conversation too; excluded chat and project desks are not kept.

</details>

## Fair questions

<details>
<summary><b>Is it free?</b></summary>

Yes. Motet is open source under the Apache 2.0 licence: free to use at home and at work, and free to change. The licence does not grant rights to use the Motet name or logo as your branding. The software is free; any API use is billed by Anthropic, and answers on a plan use that plan’s allowance.

</details>

<details>
<summary><b>Does Motet run my agents?</b></summary>

Existing chats keep running in their own apps; Motet watches them and carries your messages, files and answers to them. With the required set-up, New chat can also start a locally managed coding session.

</details>

<details>
<summary><b>Does it work on Windows or Linux?</b></summary>

Windows, yes, with limits. On Windows it has been run on one real PC, where watching works. Its answers, Allow and Deny, messaging and New chat for Claude chats, and sending files to them are new there and checked so far only by the automated tests; Codex messaging, New chat and file sending stay Mac-only. [docs/WINDOWS.md](docs/WINDOWS.md) explains how to try it and what to report. The ChatGPT plan option is not on Windows. On Linux, Claude messaging and the bridge with Claude chats as recipients are checked by automated tests.

</details>

<details>
<summary><b>Do I need API keys?</b></summary>

Not to watch. Direct messaging, file sending and starting chats need no Anthropic API key, though they may need the optional connections, supported versions and set-up described under [Works today](#works-today). Asking Motet needs a plan engine you set up or an API key. Questions about files always need the API key and a spending limit; the [file-reading guide](docs/MOTET_FILE_READING.md) has the limits.

</details>

<details>
<summary><b>Will it show my Claude or ChatGPT web chats?</b></summary>

No. It follows coding sessions that were recently active on this computer. It does not import your account history.

</details>

<details>
<summary><b>Can Motet coordinate my agents by itself?</b></summary>

Not yet. Motet acts when you ask: it answers, carries your message to an agent, can pass on a quote of that agent’s reply to a second agent you name, and can run a review loop between two agents for up to three rounds, stopping early at GO. Following up and coordinating without being asked is the biggest item on the [roadmap](#on-the-roadmap).

</details>

## Free at work, too

Motet is open source under the Apache License 2.0. Use it at home or at your company, change it, and build on it.

| You can | One thing we ask |
|---|---|
| Use Motet for anything, paid work included | Please give versions you distribute their own name |
| Change it and share your version | The licence does not grant rights to use the Motet name or logo as your branding |
| Ship it inside your own product, keeping the licence and notices with it and marking changed files | |

## Guides

The detail lives in guides, one subject each.

| Guide | What it covers |
|---|---|
| [Setting up and running Motet](docs/SETUP.md) | Starting it, the demo, the optional hooks, moving around, the terminal view, Windows differences |
| [A tour of the stage and the desk](docs/TOUR.md) | The two views, in Workspace and in the earlier Classic interface |
| [What you can and cannot see](docs/EVIDENCE.md) | What Motet shows, how each item was learned, and what the records cannot tell you |
| [What works with what](docs/PROVIDER_SUPPORT.md) | Each app's abilities today, files, New chat, and the conditions a chat has to meet |
| [Motet, the assistant](docs/MOTET.md) | Its instructions, its evidence, what questions cost, and its optional memory |
| [Messaging and controlling agents](docs/MESSAGING.md) | Sending to an agent, asking through Motet, steering Codex, the Claude plugin |
| [Duplum, the bridge](docs/PEER_BRIDGE.md) | Letting a Claude Code chat and a Codex chat talk to each other |
| [Trust boundary](docs/TRUST_BOUNDARY.md) | What Motet can reach, what leaves the computer, and what is left unproven |
| [How Motet works](docs/HOW_IT_WORKS.md) | Where the stage gets what it shows, and the project layout |
| [Motet agent core](docs/MOTET_AGENT_CORE.md) | The design for Motet's working day between your questions: not built yet |
| [Roadmap](docs/ROADMAP.md) | What is being built, what is designed, what is only an idea, and the known limits |
| [Windows](docs/WINDOWS.md) | Installing and trying it on Windows, and what to report |

## Status

Early, and in daily use by its author. It runs on macOS. On Windows it has been run on one real PC, where watching works. Its answers, Allow and Deny, messaging and New chat for Claude chats, and sending files to them are new there and checked so far only by the automated tests; Codex messaging, New chat and file sending stay Mac-only. [docs/WINDOWS.md](docs/WINDOWS.md) explains how to try it and what to report. The earlier interface is still available at `?ui=classic`.

Current version is [v0.6.8](CHANGELOG.md).

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md). Open pull requests against the `dev` branch, not `main`, because changes are checked together on `dev` before a release. Two rules keep the project honest:

- **Label the source.** Recorded is not inferred, running is not finished, failed is not blocked, absent is not zero, and unknown is not success.
- **Review before trust.** Changes that touch the key, permission prompts or previews get an independent review before they are relied on.

If you find a way for a log, a preview or another local program to do something this page or the guides say it cannot, please report it privately through the repository's security advisory page.

## License

Motet is open source under the [Apache License 2.0](LICENSE): free to use at home and at work, and free to change. The Motet name and logo are reserved and are not covered by that license. See [NOTICE](NOTICE) for attribution and [Third-party notices](THIRD_PARTY_NOTICES.md) for bundled third-party terms.

Built by its owner with AI coding agents, and reviewed before each release by a different model from the one that wrote the change.
