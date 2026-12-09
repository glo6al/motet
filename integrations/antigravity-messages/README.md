# Motet Messages for Antigravity

On an Antigravity desk, choose **Connection → Turn on messaging**, then enable
**Motet Messages** once in Antigravity's **Customizations → Installed**.
The helper runs in the background without a panel. It is separate from Motet
Navigation, which never sends a message. Python 3.9 or later is required.

For command-line setup, run `python3 scripts/install_antigravity_messages.py install`.
Use `--port` if Motet uses a different local port. The same script accepts
`status` and `remove`. Removal revokes this helper's private key before removing
unchanged installed files. Neither setup nor removal changes Antigravity's
`config.json` or enables a native toggle.

Owner messages do not require the shared bridge. For agent messages, the shared
service must include `antigravity` in its existing provider policy. The page's
**Turn on messaging** action adds that provider; command-line installations keep
the existing bridge policy unchanged.

The helper reads its private connection file from Motet's own state folder and
talks only to `127.0.0.1`. Its key can only poll and report this delivery transport;
it is never an owner key or a general bridge credential. It never reads chats,
calls a model, creates a chat, or chooses a recipient.

Each consumed claim runs `agentapi send-message` once, without a shell. Exit zero
plus the observed JSON `response.sendMessage.recipientId` matching that exact
chat means accepted. Failure to start means failed; every other outcome is
unknown. A timeout, restart or lost report never causes a repeat send. The
scoped key and native output are never printed. Windows and Linux use the same
helper but still need a real-machine check.
