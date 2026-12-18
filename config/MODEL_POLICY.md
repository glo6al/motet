Version: 1
Q&A model: claude-haiku-5-5
Summary model: claude-sonnet-5-5

Automatic (shown as Auto) uses the stronger Summary model for the whole conversation.
One answering loop holds the conversation and can use its messaging and control tools.
There is no separate intent check, sorter or message-writing model call.
The Version 1 labels stay compatible: Summary selects Automatic's conversation model;
Q&A remains for legacy compatibility, not per-question classification.
Automatic is the normal behavior, including when upgrading an older installation.
Only a new explicit manual model choice overrides it for the entire question.
This policy controls Motet only. It never changes an agent's model or permissions.
