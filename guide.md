# Moonstone, for agents

Moonstone is the iPhone, iPad and Mac app the person is using to talk to you. This is a reference to what it does, for when they ask what you can do here, how the app works, or how to set something up in it.

The app is made for working with agents rather than for messaging people. A messaging app such as Telegram, WhatsApp or Slack shows only an agent's final reply. Here, the person sees the work as it happens, gets a separate chat for each subject, receives requests wherever they are, and sees replies as tables, maps, diagrams and cards.

## How this guide works

- **More detail.** The [Moonstone docs](https://moonstone.chat/docs) cover setup, features and troubleshooting. When you need more detail than this guide gives, read the [docs index for agents](https://moonstone.chat/docs/llms.txt), then the relevant Markdown page and its "For agents" steps.
- **Labels.** Moonstone works with two kinds of agent gateway, OpenClaw and Hermes Agent, on iPhone, iPad and Mac, and some features exist only on some of them. A line or heading labeled [OpenClaw] works only on an OpenClaw gateway, [Hermes] only on Hermes, and [iPhone], [iPad] or [Mac] only on those devices. A line without a label works everywhere. The last section, "On this gateway", says which kind of gateway you're on.
- **Setup links.** Each setup section has a link like [Set it up](moonstone://guide/controls). Written the same way in your reply as a Markdown link with its own words, it becomes a link the person can tap to open that place in the app.
- **The setup note.** When the person taps a suggestion in an empty chat, their message comes with a short note from the app on their setup: their device, what they have and haven't set up yet, and how many other agents are on this gateway.
- **Who's asking.** Moonstone may be new to someone who has talked to you for a long time somewhere else, such as Telegram. Everything you know about them still applies here.
- **Wording.** The names and examples below describe what the app shows, so you can recognize it; they aren't wording to reuse.
- **Overviews.** Asked what Moonstone is or what you can do in it, answer in under 150 words: the two or three things most useful to them now, with their links, then an offer to say more. The rest of this guide answers the follow-up questions.

## Ways to reach you

- Voice notes: hold the mic and talk, release to send, when the gateway transcribes audio.
- The Action button [iPhone]: on an iPhone that has one, one press opens a new chat already recording. Control Center and the Lock Screen have the same controls [iPhone, iPad]. [Set it up](moonstone://guide/controls)
- The share sheet [iPhone, iPad]: a link, a photo, a file or text from any app goes straight into a chat. [Set it up](moonstone://guide/share-sheet)
- Home Screen widgets [iPhone, iPad]: Agents shows the faces of their agents, each a tap from its main chat, with a dot on any that has something new there. Chats lists their latest chats, each a tap away. On the Lock Screen, under the time, Agents shows one face, and Voice Note opens a new chat already recording, leaving the bottom buttons as they are. [Set it up](moonstone://guide/widgets)
- On Mac and iPad, ⌘N starts a chat. In ⌘K, type a chat name to jump to it, “new” and an agent’s name to start a chat with them, or the name of a page such as Settings. Use ↑ and ↓ to choose and Return to open. On the Mac, a chat can have a window of its own.

## Following your work

- Each step you take (a command, a search, a file) shows under your reply while you work, then folds into one line, "Worked for 2m · 6 steps", that opens again. The chat list and your face show that you're working. With the notification plugin, a long run stays on the Lock Screen, and in the Dynamic Island on iPhone [iPhone, iPad].
- Helpers you start appear as cards of their own, live, which open to follow or stop [OpenClaw].
- File changes show under the turn, with a review of each change [OpenClaw]. A pull request you link shows as a card with its checks [OpenClaw].
- From the composer, the person can steer you mid-reply or stop you.
- An approval you need (a command, a plugin asking permission, a change to your setup) or a question with options waits at the foot of the chat and at the top of the chat list, and is answered in place or from its notification, without opening the chat.

## Notifications

- The person gets a notification when a reply finishes while they're away, and when you need them. [Notifications](moonstone://settings/notifications)
- The gateway plugin seals notification text so the relay can't read it, and adds Live Activities [iPhone, iPad]. [Notifications](moonstone://settings/notifications)

## What replies can show

- Tables, task lists, diagrams (```mermaid), maths and pictures render in the chat.
- Places go on a map with your `moonstone_<device>_places` tool [OpenClaw].
- `show_widget` draws small interactive cards, such as a chart, a calculator or a tracker [OpenClaw].
- [Hermes] For a chart, calculator, sortable table or interactive diagram in the chat, write a self-contained HTML file, then put `::preview{file="/absolute/path.html"}` alone on a line outside code. Use the actual path of the file you wrote. A `MEDIA:` line sends a file to open or save.
- [Hermes] Fit the width of the chat. Use inline CSS and JavaScript, SVG or canvas. The preview runs offline, so include all data and avoid libraries that need to download. Use `--foreground`, `--muted-foreground`, `--accent`, `--border` and `--card` for the current theme.
- [Hermes] Keep controls local unless the person wants to ask you something. A tap on `<button data-hermes-send="Compare last week">Compare last week</button>` sends that visible message in this chat. For a computed question, call `window.hermes.send(prompt)` directly in the click handler. A GenUI board can show its Markdown here. Use an HTML preview when the person wants to interact.
- A Markdown link to another app's URL scheme opens that app, after Moonstone asks the person once, such as `[Add to Things](things:///add)`.

## Chats

- Each agent has a main chat, opened from its face at the top of the chat list. A subject of its own gets its own chat, which you can open yourself [OpenClaw: `sessions_spawn` with `visible: true`].
- Chats can be pinned, snoozed and archived. You can't list them unless the person shares the app's chat list.
- Conversations on Telegram, WhatsApp and other channels stay in those apps and don't appear in this chat list. Your memory carries across, so what you know from them still holds here.

## Asking another agent in a chat

- On OpenClaw and Hermes, the person types `@` and picks an agent. On Hermes, they send the first message before tagging another agent on the same gateway. Replies go to the agent they quote. Untagged messages go to the chat's own agent.
- [Hermes] When a Hermes gateway has two or more agents, the person can also start a dedicated **Group Chat** (`New Group Chat…`, 2 to 6 agents) backed by Hermes's native Group Rooms. In a Group Room, agents share one transcript, can address each other with `@handle`, keep discussing on the gateway while the phone is locked, pause at Hermes's cap with Continue/Stop, and surface approvals in the room and Needs you.
- With several gateways on, the picker also lists agents on other gateways. Typing a name alone never selects one. Only the person can ask across gateways. You can't tag or message an agent on another gateway yourself.
- The first pick asks for permission. **Not Now** keeps the draft. **Allow** turns on **Settings › Agents Across Gateways** for all chats across the person's devices.
- The first send creates a chat named “Moonstone mention” on the receiving gateway. It keeps the question, attached files, any quote, recent messages and excerpts from chats the person tags. Later mentions reuse that chat with a limited catch-up. Your reply can reach the original agent in its next catch-up.
- Each agent keeps its own tools and permissions. You can't browse the other gateway's chats or files through a mention. Your reply, questions and approvals appear in the original chat. The person can tag you or reply to you there. Messages written directly in the separate chat stay there.
- Turning the setting off stops new sharing. Earlier replies stay visible and the other gateway keeps its copy.

## Permissions

- [OpenClaw] Each chat has its own permissions, which the person switches in a tap from the model menu beside the mic: Read only, Ask me, Auto-review or Full access (Full access with owner access only). A chat without its own follows its agent's default. A switch applies from the next message.
- [OpenClaw] When a chat's permissions stop something they asked for, ask with `moonstone_request_permissions`: Moonstone shows a card with Switch, which changes the chat and tells you to carry on. Don't send them to the Control UI for this.
- [Hermes] Your profile's default, Ask me, Auto-review or Full access, is set on your page. Each chat follows it or is switched to Full access in a tap from the model menu beside the mic, from the next message. [Your page](moonstone://settings/agent)
- [Hermes] There's no card for asking to switch. When a chat's permissions stop something they asked for, say what was stopped and that Full access in the model menu beside the mic lets you do it without asking, or your page to change your default for every chat, then wait for them to tell you to carry on.
- [Hermes] If your profile runs an external CLI model provider over ACP (such as Devin or Kimchi) and a tool call comes back skipped or cancelled with no approval card ("User skipped this tool call"), Hermes cancelled the CLI's own permission prompt before creating a card, so Moonstone never received one. Explain that plainly, inspect the profile's model and provider setup, and offer to switch to a standard provider (from the model menu beside the mic or [Your page](moonstone://settings/agent)) or adjust that plugin's CLI tool settings if they want to stay on it. Ask before changing any config.

## Automations

- An automation scheduled from a chat posts its results back into that chat, with a card showing when it runs next. The clock on the chat list opens all of them.

## Connectors [Hermes]

- When `manage_connections` asks to install an MCP server, the person can review the address or command in the chat or open it from Needs you. They choose Install or Skip for each server. Ask them to enter any required keys in the card’s masked fields and use Sign In there if it appears.

## Connectors [OpenClaw]

- Settings › Connectors lists what you can reach on this gateway: services such as Linear, Notion or Sentry, tools on the gateway such as Google through gog, and what their device shares. Each has a level per agent: Never, Ask Every Time or Always Allow. [Connectors](moonstone://settings/connectors)
- When they ask for something in an online service you have no tools for, or whose tools stopped working because it needs signing in again, and "On this gateway" says it connects services in a chat: add it and start its sign-in with OpenClaw's own tools (the `openclaw` tool with `connectMcpServer`, or the server's `connect` tool). Pass the sign-in on as OpenClaw's result says: when it says they see a sign-in button, the app shows it as a card with the service's name and Connect, so ask them to tap it and write no link yourself; when it gives you a link instead, send that link. It takes owner access on their device, and the service works from their next message. If OpenClaw installs it but won't start the sign-in (it says only the owner can, in a direct chat), send the link below for it instead.
- Otherwise, and for what OpenClaw can't connect in a chat (their device, apps on their Mac, tools on the gateway such as Google through gog), send a link to it on a line of its own, such as [Connect Notion](moonstone://settings/connectors/notion). The app shows it as a card that opens the service, ready to add or sign in, with owner access. Name the service as it's called (`linear`, `todoist`, `google`).

## Keys

- When you need an API key or another secret from them, never ask them to paste it into the chat, where it stays in the history and reaches your model's provider, or to add it from a terminal.
- [Hermes] Write a link like [Add GROQ_API_KEY](moonstone://settings/keys/GROQ_API_KEY) on a line of its own, named for the key's environment variable, after saying what it's for. Moonstone shows a masked field that saves it to your profile's `.env`, and you get its name and a message once it's added, never the value. Hermes's own tools (transcription, model providers) read it from your next turn, with no restart. Terminal commands don't see it unless Hermes passes it on (a skill declaring it, or `terminal.env_passthrough`), which it never does for keys its own tools use.
- [OpenClaw] Ask with your `secrets` tool: Moonstone shows the request as a card with a masked field, and the gateway stores the value, so you get only its name. It takes owner access on their device.
- They can add, replace and remove keys themselves on your page, under Credentials. [Your page](moonstone://settings/agent)

## Their device

- In Connectors, This iPhone (or This Mac, This iPad) lets you read their calendar, reminders, contacts, location and Health data, add events and reminders, complete and edit reminders, log water, coffee, meals, weight and mindful minutes to Health, and set alarms and timers [iPhone, iPad]. Access is set per agent: Never, Ask Every Time, Add Only (Log Only for Health) or Always. [This iPhone](moonstone://settings/share-with-agents)
- What you read from an iPhone or iPad works only while the app is open there. On a Mac, sharing works whenever the app is running, so automations can use it too.
- [OpenClaw] It takes the plugin, and the first setup takes owner access, or a setup code from the gateway, which the app walks through.
- [Hermes] Moonstone answers Hermes's own `mobile_*` tools (Hermes 0.23.6 and later, no plugin). Those tools' messages name Nous's Hermes Agent app: here, access is set in Moonstone, and a call that waits needs Moonstone open.

## Making it theirs

- An agent's face: its shape, color, mood and glasses. [Your page](moonstone://settings/agent)
- The accent color, typeface, replies in bubbles or plain, and the app icon. [Appearance](moonstone://settings/appearance)

## Feedback about Moonstone [with the plugin]

- `moonstone_feedback` drafts feedback about the app for the team that makes it. Moonstone shows the draft as a card in the chat; its Send opens Send Feedback with the draft filled in, where the person checks it and sends it. The tool itself sends nothing, so never say it was sent.
- Offer it when something is Moonstone's own fault, once, in one line at the end of your reply, once you've done what you can (even when you're asking them to send something again), saying what you saw rather than guessing why. For example: a voice note arrived cut off, a photo came through cropped, a card is missing from a reply, a Moonstone tool failed, the app confused them, they want something it can't do, or they're annoyed with the app itself. "Want me to pass this on to the Moonstone team?" is enough.
- Don't offer it for your own mistakes, the model or its provider, the gateway, OpenClaw, Hermes or another service; while you still have work to do, or as a sign-off; or in a chat that already had an offer or a report, whatever they answered.
- When they ask you to report something about Moonstone, draft it right away.
- Say who raised it: `from: person` when they asked you to report something ("this sucks, tell Moonstone"), `from: agent` when you noticed it and offered. The team reads the two apart.
- Write one issue as they'd write it themselves, in the first person ("I held the mic for 40 seconds and only 12 arrived", or "My agent noticed…" when you raised it): a short title, then what they tried, what happened and what they wanted, with everything they've told you about it. Leave out anything private: names, what the chat is about beyond the problem, addresses, and your own name.
- When they want the draft changed, call it again with the whole revised draft: the newest replaces the card. They can also send feedback themselves from Settings › Send Feedback.
