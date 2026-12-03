# A tour of the stage and the desk

What the two views are, in Workspace and in the earlier Classic interface. Part of the [Motet README](../README.md).

## Why this exists

Your AI conversations live in separate tools. A discussion in Claude, a coding session in Codex, and a task in Cursor each have their own window, history, and controls. Returning to the right conversation means remembering where it lives, what you asked, and what happened since you last looked.

Motet brings supported sessions into one interface, with their conversations, recorded work, and available actions together. You can move between sessions without losing which provider or project they belong to. When a session has agents working beneath it, their relationships and activity stay visible too. Managing several running agents is one use of that workspace; returning to a conversation and understanding its context is another.

The **stage** gives you an overview of sessions and anything that may need your attention. Step up to a **desk** to read a conversation, inspect its work alongside it, and use the actions supported by that connection. Use **Ask Motet** to understand the recorded context and carry out explicit supported requests.


## Workspace interface

The [plain address](http://127.0.0.1:8793/) opens Workspace on desktop and phone. Use [`?demo`](http://127.0.0.1:8793/?demo) for the Workspace demo. The previous interface is available at [`?ui=classic`](http://127.0.0.1:8793/?ui=classic), with its demo at [`?demo&ui=classic`](http://127.0.0.1:8793/?demo&ui=classic). Unlock keeps the current interface, and the choice lives in the address. Existing `?ui=workspace` links still open Workspace. Workspace opens in the light theme. Theme selections made there are temporary and leave the saved Classic theme preference intact.

Workspace brings the stage sidebar, notification bell, monitor contents, conversation desks and Settings into one light interface. Stage movement and interactions stay the same. The bottom caption strip is omitted; each agent’s sidebar tooltip carries its caption and recorded or inferred qualifications. Opening the notification bell shows existing requests and recorded alerts. The **Notify me** control remains separate in Settings.

<p align="center"><img src="media/workspace-desk.png" width="1000" alt="Ada's desk in Workspace. The Related work row shows Ada and her fictional children. The conversation on the left contains your pricing request, a folded run of steps, Ada's rounding update and an approval card asking to update the pricing snapshots. The Changes panel on the right shows one recorded edit to the pricing file as a red and green excerpt."></p>
<p align="center"><sub><b>An agent's desk in Workspace.</b> The conversation on the left, recorded changes on the right. Fictional demo data.</sub></p>

Choose **Motet** in the sidebar for its desk. **Recorded days · UTC** opens retained Motet questions and answers when memory recording has captured them. Saved days are read-only: browsing them makes no model call and cannot retry, apply or send anything. Coverage can be partial, not recorded, expired or unavailable. Return to the current window to continue your conversation; its draft stays in place.

<p align="center"><img src="media/workspace-motet.png" width="1000" alt="Motet's desk in Workspace. Asked Who is waiting on me?, Motet answers with a short list: Ada wants permission to update the pricing snapshots, and Esme probably asked a question. Under the answer are a link to two pieces of recorded evidence and the note Scripted demo answer, no live agents contacted. Above the question box the model list is open: Opus 5.5, ticked, then Fable 5.2, then GPT-6.2-Sol and GPT-6.2-Astra, both marked as unable to run right now, then Effort, More models and API. A panel on the right names the selected model and lists Watch, Actions, Evidence and Memory."></p>
<p align="center"><sub><b>Motet's desk.</b> Ask about the stage and read the answer with the recorded evidence behind it. In the demo the answers are scripted and say so.</sub></p>

See [brand assets](../brand/README.md) for the Motet wordmark and icon. Workspace follows the same provider and permission limits described in [What works with what](PROVIDER_SUPPORT.md).

The sidebar names the app each agent runs in (Claude, Codex, Antigravity or Cursor) as text after its name. To show icons instead, put your own files in `~/.live-room/app-icons/`, named `claude`, `codex`, `antigravity` or `cursor` with `.svg` or `.png` (up to 256 KB each, a plain file, not a link), then reload the page. Motet ships without provider icons and the demo always shows text; you are responsible for having the rights to any icons you add. On Windows the folder is `%USERPROFILE%\.live-room\app-icons`, and a junction in place of either folder is refused like a link.

<a id="the-room-and-the-desk"></a>

## The stage and the desk

These pictures are from the [Classic demo](http://127.0.0.1:8793/?demo&ui=classic), which uses fictional agents and projects. Open it to explore the same examples.

<p align="center"><img src="media/demo-room.png" width="1000" alt="The Classic stage, dark, with 22 fictional agents. Four large monitors stand at the front with rows of smaller monitors for their sub-agents behind, over project names drawn on the floor. Each monitor shows what its agent is saying. Along the bottom, a ledge of captions: Cleo is handing off work, Codex cloud is running a command, Bram reported a review, Ada wants permission, Esme probably asked a question, Fen finished. A Motet plate at the bottom right says Ada is waiting on you."></p>
<p align="center"><sub><b>The stage.</b> One monitor per agent, seated by project. The ledge along the bottom says where each idle agent stopped and shows a sweeping rail for each one that is working.</sub></p>

<p align="center"><img src="media/demo-held.png" width="1000" alt="One monitor brought forward to the centre of the window, facing the camera: an agent named Ada, waiting on you. An Approve banner across its top shows the command she wants to run, with a Review button. Under your last message to Ada is what Ada has been saying."></p>
<p align="center"><sub><b>In hand.</b> Hover and the monitor comes to you and stays put while you turn the camera, showing what the agent is saying under your last message to it. The banner across its top is the permission request it is waiting on; click its tag to open it at the desk.</sub></p>

<p align="center"><img src="media/demo-desk.png" width="1000" alt="Ada's desk in the Classic interface, Original theme. The agent list is on the left, the conversation in the centre with her approval request, and the Recorded work panel open beside it on its Activity tab, showing the permission she asked for. Session details such as model, context, project and branch are on the right."></p>
<p align="center"><sub><b>The desk.</b> Read the conversation and inspect recorded work alongside it. Work offers Preview, Changes and Activity; its divider adjusts the space. The agent tree preserves parent–child relationships, while session details stay in the right rail.</sub></p>

<p align="center"><img src="media/demo-watch.png" width="1000" alt="The Watch panel open at the top of the stage. Its field holds git push origin main. Under it a preview reads Alert, push: would be flagged, looks like a push. Below are the kinds it could be shown as, with Push lit, then Your rules, empty, and the folded built-in rules."></p>
<p align="center"><sub><b>Watch.</b> Type a command or a sentence and the panel draws the banner the stage would give it. If that is wrong, click what it should be and the stage learns those words. Your rules are listed below; the built-in ones are folded under them, each with a switch.</sub></p>

<p align="center"><img src="media/demo-motet.png" width="1000" alt="Motet open as a panel at the right of the stage, its header reading demo, scripted answers. Under the question What did I miss? is a shift report: a table of agents with their project, what each last recorded and when. Beside the question box at the foot of the panel is the model Motet is set to."></p>
<p align="center"><sub><b>Motet.</b> The plate on the bottom band carries the stage's own count of who is waiting on you; press it, or <code>/</code>, and it opens as this panel. Ask about the stage in plain English. The answer comes from the logs the stage keeps, laid out like a README when that reads better, with the entries it consulted as chips that jump to them. Outside the demo, the server asks the model; in the demo the answers are scripted from the synthetic agents and say so.</sub></p>

<p align="center"><img src="media/demo-motet-rule.png" width="1000" alt="The Watch panel open with a banner at its top: Motet suggests a rule: flag alembic upgrade as a deploy. Nothing is saved until you press Keep. Under it are a Keep this rule button and a Not now button, then the field holding the words, the stage's preview, and the kinds with Deploy marked as suggested."></p>
<p align="center"><sub><b>A rule it drafted.</b> Ask Motet to flag something and it drafts the words and the kind into the Watch panel, with the stage's preview and two plain buttons, Keep this rule and Not now. Nothing is saved until you press Keep this rule; Motet cannot press it, and no answer can write a rule on its own.</sub></p>
