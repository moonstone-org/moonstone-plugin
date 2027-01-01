<p align="center">
  <a href="https://moonstone.chat"><img src=".github/icon.png" width="84" alt="Moonstone"></a>
</p>

<h1 align="center">Moonstone Plugin</h1>

<p align="center">
  The open-source gateway plugin for <a href="https://github.com/openclaw/openclaw">OpenClaw</a> and <a href="https://github.com/NousResearch/hermes-agent">Hermes Agent</a>.<br>
  Seals your notifications locally and connects gateway features to <a href="https://moonstone.chat">Moonstone</a>.
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#how-sealed-notifications-work">How it works</a> ·
  <a href="#privacy-and-limits">Privacy</a> ·
  <a href="#what-else-the-plugin-does">Capabilities</a> ·
  <a href="PROTOCOL.md">Protocol</a> ·
  <a href="SECURITY.md">Security</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/hero-dark.webp">
    <source media="(prefers-color-scheme: light)" srcset=".github/hero-light.webp">
    <img src=".github/hero-dark.webp" alt="Sealed notification flow: your gateway seals each alert to your device's public key using RFC 8291 aes128gcm padded to 2048 bytes; Moonstone's relay and Apple Push forward the opaque 2150-byte blob without a key; your device opens it once with its Keychain private key.">
  </picture>
</p>

[Moonstone](https://moonstone.chat) is a closed-source iPhone, iPad, and Mac app for agents you host yourself. Apple delivers push notifications to iPhone and iPad only through a server, so without this plugin our relay receives each alert from your gateway and decides what to show. With this plugin, your gateway decides instead, seals each alert to a key only your device holds, and hands our relay a blob it can't open.

Both plugins have zero runtime dependencies of their own, so you can read every file before installing.

## Install

Moonstone can install and update the plugin for you from **Settings › your gateway › Notifications › Moonstone Plugin** on iPhone and iPad (on OpenClaw with owner access, or on Hermes). The Mac takes no push alerts, so its gateway pages have no Notifications: it installs the plugin on OpenClaw as you set up **Settings › your gateway › Share with Agents**, and the chat list says when your agents' tools need a newer one. To install it yourself:

### OpenClaw

```sh
openclaw plugins install git:moonstone-org/moonstone-plugin#v0.17.4 --force --accept-capabilities
openclaw plugins enable moonstone
```

`--force` confirms installing outside ClawHub, and `--accept-capabilities` accepts what the plugin declares. Run both commands (install can leave the plugin disabled). No restart needed.

### Hermes Agent

```sh
hermes plugins install moonstone-org/moonstone-plugin#hermes --enable
```

Install it in every profile selected in Moonstone, using `hermes -p <profile> plugins install … --enable` for named profiles. To pin a reviewed commit, add `--ref <40-character-sha>`.

A first install goes live immediately on Hermes `0.22.7` and later, in the dashboard and the running gateway. Updating a copy a profile already runs reaches the dashboard's other profiles (and mounts the legacy API listener) after restarting Hermes and its dashboard.

### Then, in Moonstone

On iPhone or iPad, open **Settings › your gateway › Notifications › Moonstone Plugin** and turn on **Use the Plugin**. The app finds the plugin and registers your device over its own gateway connection, so you never copy a key by hand. **Send Test** passes only if this device opened the sealed alert.

If the plugin stops working, the chat list shows a notice. Moonstone never quietly falls back to plain relay alerts.

## How sealed notifications work

Four steps, each in a file you can read:

1. **Your device registers itself.** When you turn on the plugin, the app generates a P-256 key pair on your device and keeps the private half in Keychain. It sends only the public key, plus our forwarder address and bearer token, over your gateway connection (an OpenClaw method requiring approval and question rights, or Hermes's authenticated dashboard). The plugin stores registrations locally (`0600` on macOS and Linux, inherited folder permissions on Windows) and refuses any forwarder origin except ours, so registering a device can't redirect your gateway elsewhere ([`openclaw/devices.ts`](openclaw/devices.ts), [`hermes/delivery.py`](hermes/delivery.py)).
2. **It listens for what should alert.** On OpenClaw, that's finished agent runs, automation posts, `chat.inject` messages, approval requests, questions, and failed scheduled tasks; for approvals and questions it signs in to its own gateway over `127.0.0.1` as an app would ([`openclaw/index.ts`](openclaw/index.ts)). On Hermes, it uses reply, human-input, and session-prompt hooks ([`hermes/__init__.py`](hermes/__init__.py)), and its send-only cron platform writes scheduled job results back into the chat that created them before sending a sealed alert ([Hermes details](hermes/README.md#cron-results-in-a-moonstone-chat)).
3. **It decides, then seals.** The plugin picks an alert, a silent refresh, or nothing from the gateway's session and turn information ([`openclaw/route.ts`](openclaw/route.ts), `reply_kind` in [`hermes/__init__.py`](hermes/__init__.py)). It attaches a monotonic sequence number so no message can be shown twice, pads the JSON to **2048 bytes**, and encrypts it to your device's key with Web Push's standard `aes128gcm` (RFC 8291), using only Node's or Python's built-in crypto ([`openclaw/seal.ts`](openclaw/seal.ts), [`hermes/seal.py`](hermes/seal.py)).
4. **It posts the sealed blob to our forwarder**, with one word beside it: `alert` or `silent`. The forwarder hands it to Apple, and your device's notification service extension opens it with the private key, verifies its sequence number, and displays it.

### Alert behavior

- **Failed OpenClaw jobs.** The plugin follows each job's failure alert settings, including Off, the number of consecutive failures and the cooldown. A job without its own setting inherits the gateway's failure alert policy, including Off. With neither setting, the plugin still alerts even if OpenClaw has no destination for the job.
- **Muted chats:** a device can list muted chats (`mutes: 1`); replies in those chats go out as silent refreshes instead of alerts, while approvals and questions still alert ([protocol](PROTOCOL.md#muted-chats)).
- **In use elsewhere (OpenClaw):** while Moonstone is active on another of your devices, replies go out as silent refreshes and alert on your other devices after 2.5 minutes if left unread. Approvals and questions show first on the active device and reach the others only if still unanswered a minute later. The plugin reads active devices from your gateway's own presence list, which never leaves your gateway ([protocol](PROTOCOL.md#in-use-elsewhere)).
- **In use elsewhere (Hermes):** while you're using Moonstone on another iPhone or iPad or on your Mac, or sent the message from Hermes Desktop or its Webapp and are still at it, replies reach your other devices as silent refreshes. The plugin reads who's active from Hermes's own client presence, which never leaves your gateway ([protocol](PROTOCOL.md#on-hermes)).
- **Requests from other channels:** devices can choose whether approvals and questions from messaging channels such as Telegram or Slack also alert in Moonstone ([protocol](PROTOCOL.md#requests-from-other-channels)).
- **Live Activities (optional):** follows up to four chats per device on the iPhone and iPad Lock Screen (`liveActivities: 2`). Forwards only generic run phase, step kind and count, and pending-input count on a separate route; conversation text and chat names stay on the sealed route ([protocol](PROTOCOL.md#live-activities-version-2)).

The exact wire format, padding, replay window, and forwarder answers are in [`PROTOCOL.md`](PROTOCOL.md). Both plugins and the app test against the same sealed messages in [`test-vectors/`](test-vectors/).

### What could break between OpenClaw releases

The `cron_changed` hook omits the job's failure policy and alert time. The plugin reads them from the scheduler's synchronous `getJob` on the hook context. OpenClaw stamps `state.lastFailureAlertAtMs` when it starts a new alert, even if delivery fails. Retrying delivery leaves that stamp alone. If a release removes this lookup or omits the run time, the plugin falls back to its own retry and repair waits.

### What could break between Hermes releases

Who started a chat (`people.py`) is read from Hermes's own store, since no hook or route gives it: `persistence_assembly`'s bindings (`conversation_ids`, `binding_marks`, `receipt` and its `request_id`), the session row's `parent_session_id`, `hidden` and `model_config._branched_from`, `profile_scope` for the profile of the chat an agent was tagged in, and `cron.jobs`. If a release moves any of these, `people` leaves the plugin's status or a chat names nobody: everyone sees it and gets its alerts, as before 0.25.0. `test/test_people.py` checks them against a real Hermes (`MOONSTONE_HERMES_SOURCE`).

## Privacy and limits

### What this protects

- **Our server can't read your notifications.** Your gateway seals each alert to a key only your device holds. Our forwarder passes along ciphertext it can't open, keeps no payload or delivery history (only a hash of the sealed body for ten minutes, so a retry isn't shown twice), and sees fixed-size payloads (2150 bytes) so even length reveals nothing.
- **Neither can Apple.** APNs sees the same sealed payload behind the words "New notification".
- **An alert does what it says.** Each one opens once, only on your device, and Allow approves the exact command the alert shows.

### What it doesn't change

- **The app sees your chats.** You trust the Moonstone app with what it shows you, as with any client. This plugin takes our server out of the notification path, not the app.
- **Apple and our server still know when to wake your device.** They see that a push is on its way and whether it's an alert or a silent refresh, plus generic Live Activity progress if you opt in. Never what a message says.
- **The plugin runs inside your gateway.** It sees your alerts and powers the local gateway capabilities listed below. Every line is in this repo, with no external runtime dependencies.
- **It's for one owner, or people who trust each other.** Each person's devices receive alerts only for the chats they're in, by a random id the app keeps. The plugin saves that id on your gateway, with the ids of the chats the person joined. That sorts alerts rather than isolating access: any device registered with the plugin could ask for alerts from any agent on the gateway.

More on what the plugin guards against, and how to report a vulnerability privately: [`SECURITY.md`](SECURITY.md).

## What else the plugin does

Besides sealed notifications and Live Activities, the plugin bridges a narrow set of local gateway features to Moonstone:

| Capability | Gateway | What it accesses and does | Source |
| --- | --- | --- | --- |
| **Agent guide** (`moonstone_guide`) | Both | Returns [`guide.md`](guide.md) from disk so agents know what Moonstone can render and link to, with what's true on this gateway (its version, the devices sharing with agents, whether its computer shares its screen). Makes no network requests. | [`openclaw/guide.ts`](openclaw/guide.ts), [`hermes/guide.py`](hermes/guide.py) |
| **Feedback drafts** (`moonstone_feedback`) | Both | Lets an agent draft a bug report as a chat card; sends nothing itself ([details](#feedback-about-moonstone)). | [`openclaw/feedback.ts`](openclaw/feedback.ts), [`hermes/feedback.py`](hermes/feedback.py) |
| **Device tools** (Share with Agents) | OpenClaw | Registers the fixed `moonstone_iphone_*`, `moonstone_ipad_*`, and `moonstone_mac_*` tool catalog and routes calls to connected Moonstone devices via `node.invoke`. Gateway approvals and each device's sharing and per-agent checks still apply. | [`openclaw/device-tools.ts`](openclaw/device-tools.ts) |
| **Connector approvals** | OpenClaw | Prompts before an agent calls a connector set to Ask Every Time. | [`openclaw/connector-approvals.ts`](openclaw/connector-approvals.ts) |
| **Credentials metadata** | OpenClaw | Answers Moonstone's Credentials page with which settings use SecretRefs, the bundled 1Password plugin's rules, and the vault and item names your 1Password service account can read via 1Password's trusted `op` CLI (so 1Password sees that list call). Never reads or returns secret values. | [`openclaw/credentials.ts`](openclaw/credentials.ts) |
| **Voice notes & speech voices** | OpenClaw | Reads audio transcription config (never keys or arguments) and lists your speech provider's voices (such as ElevenLabs cloned or saved voices) through OpenClaw's own provider code. Names and metadata only. | [`openclaw/voice-notes.ts`](openclaw/voice-notes.ts), [`openclaw/speech-voices.ts`](openclaw/speech-voices.ts) |
| **Browser pointer drags** | OpenClaw | Performs pointer drags (sliders, press-and-hold, drag-and-drop) and passes the pointer over the page (hover menus) when you take over an agent's browser in Moonstone. Owner-only, only while browser control is held, and only into a tab OpenClaw itself lists over loopback debugging. | [`openclaw/browser-pointer.ts`](openclaw/browser-pointer.ts) |
| **Sharp browser stills** | OpenClaw | Takes a sharp picture of the agent's page once it holds still, since OpenClaw's live picture is soft on a phone. Owner-only, only of a tab OpenClaw itself lists, over loopback debugging; it changes nothing on the page. | [`openclaw/browser-still.ts`](openclaw/browser-still.ts) |
| **Permission requests** (`moonstone_request_permissions`) | OpenClaw | Lets an agent ask you to widen a chat's permission mode via a chat card; changes nothing itself ([details](#permissions)). | [`openclaw/permissions.ts`](openclaw/permissions.ts) |
| **Tool status** | OpenClaw | Owner-only check of bundled gateway CLIs (such as `gog` accounts and services from an explicit file keyring; never tokens or scopes). | [`openclaw/tool-status.ts`](openclaw/tool-status.ts) |
| **Automations in chats** | Hermes | Registers the send-only `moonstone` platform so scheduled jobs created in a Moonstone chat write results back into that chat and send a sealed alert. | [`hermes/cron.py`](hermes/cron.py) |
| **Call transcripts** | Hermes | Syncs spoken lines between Moonstone devices. Hermes handles call setup and audio providers without the plugin. | [`hermes/calls.py`](hermes/calls.py) |

### Feedback about Moonstone

When the app gets in your way, your agent can offer to tell us using `moonstone_feedback` ([`openclaw/feedback.ts`](openclaw/feedback.ts), [`hermes/feedback.py`](hermes/feedback.py)). It drafts the report in your words, and Moonstone shows that draft as a card in the chat.

The plugin sends nothing. Tapping **Send** opens Moonstone's own **Send Feedback** screen with the draft filled in, where you see everything attached (diagnostics, recent activity, any screenshot you add), edit what you like, and choose whether to send. **Cancel** folds the card away. Outside Moonstone, in another channel, the agent gives you a `moonstone://feedback` link that opens **Send Feedback** with the same draft.

### Permissions

On OpenClaw, when a chat's permission mode blocks something you asked for, your agent can ask you to widen it using `moonstone_request_permissions` ([`openclaw/permissions.ts`](openclaw/permissions.ts)). It names the mode it needs (**Ask me**, **Auto-review**, or **Full access**) and why, and Moonstone shows that as a card in the chat.

The plugin changes nothing itself. Only you can: tapping **Switch** changes that chat's mode, just like the model menu, and tells your agent to carry on.

## Repository layout

| Path | What it is |
| --- | --- |
| [`openclaw/`](openclaw/) | The OpenClaw plugin. [`openclaw/dist/`](openclaw/dist/) is the same code with TypeScript types stripped line for line. Audit details: [`openclaw/README.md`](openclaw/README.md). |
| [`hermes/`](hermes/) | The Hermes Agent plugin and dashboard routes. Audit details: [`hermes/README.md`](hermes/README.md). |
| [`PROTOCOL.md`](PROTOCOL.md) | Wire format, sealing, replay protection, Live Activities, and forwarder contract. |
| [`SECURITY.md`](SECURITY.md) | Threat model, known limits, and private vulnerability reporting. |
| [`guide.md`](guide.md) | What agents read via `moonstone_guide`; `npm run build` copies it into `hermes/`. |
| [`test-vectors/`](test-vectors/) | Sealed messages, replay steps, and step kinds tested by both plugins and the app, and the chat keys the OpenClaw plugin and the app read alike. |
| [`test/contract/`](test/contract/) | Installs each plugin on a fresh gateway end to end, run nightly against the newest releases. |

The repository root is also the OpenClaw package, because OpenClaw's `git:` install reads from a repository's root.

## Testing

```sh
npm test                                   # OpenClaw plugin
cd hermes && python -m unittest            # Hermes plugin (needs cryptography and aiohttp)
node test/contract/openclaw.mjs [version]  # OpenClaw contract test (needs a committed checkout)
node test/contract/hermes.mjs [tag]        # Hermes contract test (also needs uv)
```

Contract tests run nightly against the latest OpenClaw and Hermes Agent releases ([`nightly.yml`](.github/workflows/nightly.yml)).

## License

[MIT](LICENSE). Reporting a security problem: [`SECURITY.md`](SECURITY.md).
