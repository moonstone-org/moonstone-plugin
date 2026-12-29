# Moonstone notifications, protocol 2

Ordinary notifications are sealed so the forwarder and Apple cannot read their content. Optional Live Activities use a separate, deliberately public generic lifecycle format. Both plugins implement this contract; sealed notifications remain protocol 2.

## Parties

- **Device:** generates a P-256 key pair and a 16-byte auth secret, and keeps the private key in its Keychain. It registers with the forwarder for a device id and a forward token.
- **Plugin:** runs on the gateway. It decides what alerts, seals it to the device's key, and posts the result to the forwarder.
- **Forwarder:** holds Apple's push key. It checks the token and hands the sealed bytes to APNs. It has no key that opens them.

## Device registration

The app gives the plugin one JSON object per device:

```json
{
  "v": 2,
  "id": "relay device id",
  "name": "Moonstone on iPhone",
  "forwarder": "https://relay.example/v1/forward/<id>",
  "token": "bearer token for that URL",
  "p256dh": "base64url, 65-byte uncompressed P-256 public key",
  "auth": "base64url, 16 bytes",
  "text": true
}
```

`text: false` means this device asked for no message text: the plugin leaves `title` and `body` out of every alert it seals for it, and the alert stays generic unless the device can reach the gateway.

`forwarder` must be exactly `<origin>/v1/forward/<id>`, where the plugin fixes the origin, so whoever can register a device can't aim the gateway at another host. A test sets `MOONSTONE_FORWARDER_ORIGIN`.

Registering an `id` again replaces that device. A device can get every approval and question, so on OpenClaw registering or removing one takes `operator.approvals` and `operator.questions`, or `operator.admin`.

A device can also send `muted` when status advertises `mutes: 1`, `otherChannels` and `followed` when status advertises `channelRequests: 1`, `inbox` when status advertises `routineInbox: 1`, `rooms` when status advertises `groupRooms: 1`, `helperCompletions` when status advertises `helperCompletions: 1`, and `people`, `chats` and `devices` when status advertises `people: 1`. See [Muted chats](#muted-chats), [Requests from other channels](#requests-from-other-channels) and [People](#people).

The forwarder hands out the `id`, so a device refuses one it has already seen: it would otherwise overwrite another gateway's key.

## Sealing

The plaintext is UTF-8 JSON:

```json
{
  "v": 2,
  "seq": 1794006306974,
  "kind": "reply | helper | approval | question | task-failed | inbox | room | device-request | refresh",
  "title": "optional",
  "body": "optional",
  "sessionKey": "agent:<agent>:<rest> or hermes-room-<roomId>",
  "roomId": "for a Hermes group room alert or room approval",
  "agentId": "<agent>",
  "approvalId": "for an approval",
  "questionId": "for a question",
  "options": ["for a question, its choices in the card's order"],
  "jobId": "for a failed job or Routine Inbox result",
  "requestId": "for a device-request, the Hermes mobile connector's request id",
  "truncated": "true when body was shortened, or on feedback the person sends only from its card",
  "test": "for a test alert, the nonce the device asked with",
  "chosen": "true on a reply the plugin judged by which device is in use (In use elsewhere)"
}
```

The device reads only these fields, and takes the device id from the push it opened with, so a message can't name another gateway. A question's `options` are listed under its `body`, numbered as its card numbers them; `text: false` leaves them out with the rest of the text, and a question too long for both keeps its words and drops its choices. On a gateway using this route it trusts nothing outside the seal: a push that doesn't open shows a bare placeholder and carries no actions. An approval whose text is missing or shortened, or marked `truncated` as feedback to read on its card (Feedback), offers no Allow. For an exec approval the text is the command, for a plugin approval it's the title and description, each trimmed, on two lines, and for a change to the gateway's setup (`openclaw.approval.requested`) it's the request's description as sent: Allow compares it byte for byte with what's pending.

A `device-request` (Hermes plugin 0.21.0) says an agent's request waits on one of this person's Moonstone devices that isn't answering (the app is away): its title and body name the device and what the agent asks, and `requestId` is the request's id in Hermes's mobile connector, which the device that claims it uses to take the alert down. It goes out Time Sensitive with no buttons, and a tap opens its chat. A build older than it shows the sealed words, and its tap opens the chat too.

A `refresh` only counts as a silent push, and anything else only as an alert. A device that opens a push writes a receipt beside it, a code only it can make, and from then on acts only on a push with a receipt. So a push that reaches the screen without going through the device's notification extension can show words of its own, but a tap on it does nothing and it offers nothing that works.

It is encrypted with Web Push's `aes128gcm` (RFC 8291 over RFC 8188): a fresh ephemeral P-256 key and 16-byte salt per message, one record, record size 4096, the 65-byte ephemeral public key as the key id.

**Replay:** `seq` stops anyone who kept a sealed body, or who holds Apple's key, from showing it again. It's an integer that only ever goes up across everything a plugin sends: milliseconds since 1970, or the last number plus one if that's higher, kept on disk so a clock set back can't repeat a number. Hermes profiles share one sequence file and lock at the Hermes root because the same recipient can be registered in several profiles. A device remembers the highest `seq` it has opened and every number within ten minutes behind it, starting when it makes its key. It opens a number once, and treats one it has seen, one further behind than that, a message with no `seq`, or a key with no such record, as a push that doesn't open. Ten minutes leaves room for pushes arriving out of order; nothing compares `seq` with the device's clock, so a gateway's wrong clock costs nothing. A retry sends the same sealed body, and the same `seq`.

**Padding:** every message's padded plaintext, the JSON plus the `0x02` delimiter plus zeros, is exactly **2048 bytes**. So every sealed body is 2150 bytes, 2867 in base64url, whatever it says. Drop `options` first, then shorten `body` until the JSON fits in 2047 bytes, cutting on a character boundary, ending with `…`, and setting `truncated`.

## Forwarding

```
POST <forwarder>
Authorization: Bearer <token>
Content-Type: application/json

{"kind": "alert" | "silent", "sealed": "<base64url>"}
```

`kind` is `silent` for a `refresh`, and `alert` for everything else. That one word is all the forwarder learns about what happened.

Send a `User-Agent` of your own on this and the activity route. Cloudflare sits in front of Moonstone's forwarder and refuses some libraries' defaults, Python's `Python-urllib/3.x` among them, with a 403 (`error code: 1010`) that never reaches the forwarder.

The forwarder accepts a sealed body of exactly 2867 base64url characters and nothing else, so nothing a sender writes reaches a screen. Live Activity events (`/v1/activity/<id>`) have 60 a minute of their own, so a busy card never costs an alert. It allows 60 pushes a minute per device, counted after the token check, so nobody else can spend a device's allowance. It keeps the token only as a hash. It keeps no record of a delivery in storage or logs, failures included. For ten minutes after Apple takes an alert, it keeps a hash of the device id and sealed body in the Cloudflare location's own cache, so the same body sent again isn't shown twice (below). It sends an alert to Apple as "Moonstone / New notification" with `mutable-content`, and a silent push as a background push at priority 5. The sealed body and device id ride beside them, untouched.

| Answer | Meaning | Plugin does |
| --- | --- | --- |
| 200 | Apple accepted it | Nothing |
| 202 | Taken and not sent: the device muted this gateway, as it isn't the one in use there | Nothing; the device reads no fault into it |
| 401, 410 | Bad token, or the device is gone | Removes the device, unless it registered again with a new token meanwhile, and ends its Live Activity rows |
| 404 | No such route on this forwarder | Keeps the device: it says nothing about it |
| 413, 400 | Malformed | Logs it, a bug |
| 403 | Cloudflare refused the request before the forwarder saw it (see `User-Agent` above) | Logs it, a bug |
| 429 | Over the device's rate limit | Drops this push, honoring `Retry-After` if it retries |
| 502 | APNs refused, failed or didn't answer within 4 seconds | Retries once |
| None | A timeout or a dropped connection | Retries once |

A plugin waits at least 5 seconds for an answer. A retry sends the same sealed body and `seq`. When Apple took the first, the forwarder answers the retry 200 without sending it again, so the device shows one alert. The check is best effort: it holds within one Cloudflare location, and only once the first got Apple's answer. A retry that still reaches the device can't open there and shows as a bare "Moonstone / New notification": a rare extra alert, traded for one that would otherwise be lost.

## Health

A plugin answers its status call (OpenClaw `moonstone.notifications.status`, Hermes dashboard `GET /api/plugins/moonstone/status?profile=<profile>`, legacy API server `GET /v1/moonstone/status`) with:

```json
{
  "version": "0.9.0",
  "protocol": 2,
  "liveActivities": 2,
  "localActivities": 1,
  "mutes": 1,
  "channelRequests": 1,
  "listening": { "approvals": true, "questions": true },
  "devices": [
    { "id": "relay device id", "name": "Moonstone on iPhone", "text": true,
      "delivery": { "seq": 1794006306974, "status": 200, "at": 1794006307100 } }
  ]
}
```

`protocol` is the version of this document. OpenClaw's plugin 0.7.0 on adds `browserPointer: 1`: it makes drags in the agent's browser (`moonstone.browser.pointer`, owner only, `{targetId, profile?, gesture, events: [{type: down | move | up, x, y, t}]}` with a new `gesture` id per press, the page's CSS pixels and milliseconds since the press, a press only first and a release only last, at most 200 a call, answering `{sent}`; another gesture's late move or release answers `{sent: 0}` and touches nothing). 0.16.0 on adds `browserHover: 1`: the same method takes the pointer passing with nothing held, `{type: hover, x, y, t}`, never in one call with a drag's events, under a `gesture` id of the caller's that it can keep; while a button is held it answers `{sent: 0}`. It also adds `browserStill: 1`: a sharp still of what a tab shows (`moonstone.browser.still`, owner only, `{targetId, profile?, scale}` with 1 to 3 pixels for each CSS pixel, answering `{type: "image/webp", data, width, height, scale}`, `data` in base64 and the size in CSS pixels). A device tells someone to update a plugin older than it needs. `listening` is what the plugin has signed in to, where it signs in to anything: left out, it has nothing that can drop. `delivery` is the last alert (never a `refresh`, which iOS may drop as it likes) sent to that device: its `seq`, the forwarder's answer or 0 for no answer, and when. From OpenClaw's plugin 0.16.1 and Hermes's 0.23.0, one that got no answer also carries `error`, a code for why and never the error's text: the network's own (`ENOTFOUND`, `ENETUNREACH`, a certificate's), else the error's name (`TimeoutError`, Python's `gaierror` for a name that didn't resolve). The device compares that `seq` with the newest alert it has shown to tell one that never arrived. OpenClaw keeps it in memory, so a restart forgets it. Hermes keeps only this latest delivery metadata per device in its locked private files, shared between the turn worker and the dashboard plugin host. A registration that changes only the device's follows, mutes, name or text preference keeps it; one with a new token starts afresh.

The device says when any of this looks wrong, and it never moves to another route by itself: someone who chose a plugin chose not to trust the relay.


## Connector approvals (OpenClaw)

Plugin 0.5.0 advertises `connectorApprovals: 1` in `moonstone.notifications.status` when it registered the hook. The app reads and writes `plugins.entries.moonstone.config.connectorAsks` through `config.get` and `config.patch`. The object is keyed first by agent ID, then by MCP server ID. A nonempty string is the revision of that pair's Ask Every Time setting. The client writes a new revision when it sets Ask Every Time.

`moonstone.connectors.namespaces` (`operator.read`) returns `{ namespaces: { [serverId]: prefix } }`. A missing server ID means the plugin couldn't confirm a stable tool prefix across agent workspaces and possible name collisions. The client offers agent levels only when it has a confirmed prefix for that connector.

The hook uses OpenClaw's `plugin.approval.requested` event and approval list. The plugin ID is `moonstone`, `toolName` names the MCP tool, and the request has the calling agent and session. The title names the connector. The description's first line is the tool title, followed by at most four short argument lines. The standard sealed approval route carries the same title and description.

Resolve via `plugin.approval.resolve`. An `allow-always` decision also asks the hook to remove the matching rule from the gateway's config. The callback leaves a newer revision intact. Allow Once and Deny keep the rule.

## Routing

A plugin applies these, where `rest` is the session key after `agent:<agent>:`:

- On OpenClaw, replies alert in ordinary chats (`moonstone-app-`), personal main chats (`moonstone-main-<id>` from 0.14.0), older chats (`ios-native-`), chats an agent opens (`dashboard:`) and their guest sessions. See `test-vectors/session-keys.json` for the shared examples. On Hermes, a `moonstone` platform or creator and legacy `ios-native-` IDs alert. In a Desktop chat created elsewhere, Hermes plugin 0.17.0 also alerts when `ctx.turn_client()` identifies Moonstone as the sender of this turn. Other turns in that chat refresh silently. A `dashboard:` prefix alone does not identify a Moonstone chat.
- A reply in `main`, or where `rest` ends `:heartbeat` or starts `cron:` or `subagent:`, sends nothing. A Hermes helper's own turn (platform `subagent`) never sends a reply.
- From Hermes plugin 0.22.0, a successful direct helper in an eligible chat sends a separate `helper` alert to devices registered with `helperCompletions: true`, unless the parent chat is muted. It names the parent's `sessionKey` and `agentId` and carries no helper text. Omitting the field or setting it to false silences only this kind.
- In a Moonstone-created Hermes chat (or legacy `ios-native-` chat outside stateless `api_server`), a completed turn that handed work off to a background helper (`post_tool_call` `delegate_task` with `status: "dispatched"`, `mode: "background"`) downgrades from `reply` to a silent `refresh` so the reply alert waits for the follow-up turn with the result (compromise: a mixed turn that both answers part of a prompt and starts a background helper stays quiet until that follow-up turn lands; a Desktop-created chat that only alerted via `ctx.turn_client()` stays audible on Turn 1 because Hermes clears `turn_client()` on automation turns, and failed turns, synchronous fallbacks, and helpers' approvals and questions still alert).
- On OpenClaw, an automation's post (a message committed with `openclawAutomation`) counts as a reply in the chat it was posted to, by these same rules, once per message. A job that runs inside the chat alerts with its run's end instead: from OpenClaw 2026.11.10 the copy of its result that follows sends nothing, unless the run ended without a reply.
- A reply anywhere else is a `refresh`, so a device following that session can read it in the background.
- A pending approval or question can alert from any session under [Requests from other channels](#requests-from-other-channels).
- A failed scheduled task alerts, with `jobId`. When the job runs again within 5 minutes, as OpenClaw's retry after an overloaded model or a dropped connection does, the alert waits for that run, up to 15 minutes past its time: one that works drops it, delivered or not, and a fourth failure in a row alerts however soon the job runs again (or, from 2026.11.10, waits for the agent's turn as below). A failure already handed to an agent waits for its turn alone. From OpenClaw 2026.11.10, a job an agent made in a chat gets a turn there when it fails, asking its agent to look into it, and the agent's reply is the alert: the failed task waits for that turn (up to 90 s for it to start, 15 minutes for it to end) and goes only to the devices that reply doesn't alert, because the agent stayed silent, the turn never came, the chat isn't their person's, or the chat is muted there.
- On Hermes from plugin version 0.18.0 (`routineInbox: 1` in status), each newly filed unread Routine Inbox result sends an `inbox` alert once per device (`sessionKey`, `agentId`, `jobId`, plus `title` and `body` when `text: true`) only to devices registered with `inbox: true`. Existing Inbox results are seeded on first start without alerting, already-read or continued items do not alert even if marked unread later, and failed executions whose `task-failed` alert already went out do not send a second `inbox` alert.
- On Hermes from plugin version 0.19.0 (`groupRooms: 1` in status), internal `bot_room` member turns send nothing from regular reply, approval or Live Activity hooks. Instead, an install-wide room watcher sends one `room` alert per settled or paused discussion (with `sessionKey: "hermes-room-<roomId>"`, `roomId`, `agentId` of the last speaker, plus `title` and `body` when `text: true`), and sends `approval` alerts with `sessionKey: "hermes-room-<roomId>"`, `roomId` and `approvalId: "hermes-room:<roomId>:<requestId>:<generation>"` for pending room approvals, once per device registered with `rooms: true`. Existing room events are seeded on first start without alerting, and a muted `hermes-room-<roomId>` key turns `room` alerts into a silent `refresh` while approvals still alert.
- On OpenClaw, a device naming its person gets only what that person is in: [People](#people).

## People

On OpenClaw from plugin version 0.12.0. Every device paired with a setup code connects as the gateway's one shared Owner (profile `gateway-owner`), so the gateway can't tell two people apart. The app does: each person has an id their iCloud keeps, eight lowercase hex digits, and every chat the app starts carries it in its key, `agent:<agent>:moonstone-app-<id>-<uuid>`, as a person's main chat does. Version 0.14.0 recognises both `agent:<agent>:moonstone-main-<id>` and `agent:<agent>:ios-native-main-<id>`. Both name the same person. A new main key accepts only the eight lowercase hex digits and an optional single guest suffix. A key with no id after the marker (`moonstone-app-<uuid>`, any other `ios-native-` chat, `ios-native-main`), a `dashboard:` chat and every other session name nobody. A guest's session counts as its host chat's.

A device names its person with three fields, all or none, whenever its app knows the person, alone on the gateway or not:

- `people`: the person's ids, current first, at most 16: earlier ones still name chats of theirs.
- `chats`: up to 5000 keys the person is in beyond what their ids name: chats with no person they wrote in, answered a request in, added or kept, someone else's chats they added, and automations they made or changed in the app, as `agent:<agent>:cron:<job>`.
- `devices`: the gateway's ids (`deviceId` in presence) of the person's devices on this gateway, this one included, at most 64.
- `shared` (optional, with the three): `true` once its app has seen someone else on this gateway.

**Alone, a person gets every alert for chats naming nobody.** The gateway counts as shared once any device sends `shared: true`, or the devices name two people or more. Two registrations whose `people` overlap at all are one person (a device that knows an earlier id beside its current one, and an older registration that knows only the earlier), so the plugin counts groups of overlapping ids; devices that name nobody don't count. Until then, a chat naming nobody, its lineage included, and an automation reach every device, as before. A chat naming someone never does: someone else's id in a key is proof they exist, on a Mac that registers nothing, say. Whether the gateway is shared, and whether anyone named a job, is judged against the devices as registered when the alert goes. For a device that names its person:

- A reply, an automation's post, an approval or a question in a chat goes only to the devices whose person is in it: the chat names one of their `people`, or is in their `chats`. A chat an agent opened (`dashboard:`) is whoever's chat it was opened from: the plugin reads its `spawnedBy` (`sessions.describe`), once per session, up to five sessions back. A device not in the chat gets nothing for it, not even a `refresh`, since its app doesn't list it.
- An approval or a question in a session that's no chat, a helper's (`subagent:`) say, goes by where that session came from, the same way: the first chat its `spawnedBy` chain reaches decides. A chain that reaches no chat (the agent's main session, a channel's, a helper of one) leaves the request everyone's.
- An approval or a question in an automation's run (`cron:<job>`, `cron:<job>:run:<id>`) and a failed task go to the devices that named that job in `chats`, by its id whatever agent they named it under, and to the people of the chat the job posts to, when that's an app chat: as the gateway routes the job's own events, its `owner.sessionKey`, else the session in `sessionTarget: "session:<key>"`, else the `sessionKey` it was made in, which every automation made in Moonstone has (`sessionTarget: "current"`). The plugin reads the job with `cron.get`, once until the job changes. A job with no such chat goes to every device when no device named it, so an automation an agent or the CLI made still alerts someone. A job `cron.get` doesn't answer for goes to every device: whether it has a chat isn't known, and a lost failure costs more than one alert too many.
- A reply or a request held for the device in use ([In use elsewhere](#in-use-elsewhere)) is checked again when it would go, against the device's registration and whether the gateway is shared then.
- Only its `devices` count as its person's in [In use elsewhere](#in-use-elsewhere).
- Everything else alerts as before: replies outside a chat, test alerts, Live Activities.

### People on Hermes

From Hermes plugin version 0.25.0 on Hermes v0.23 or later (`people: 1` in status). Everyone signed in to a Hermes is its one owner, and a chat's key there is the id Hermes gave it, which names nobody. The app's own key is the request id the chat was created with, and Hermes keeps that in the chat's creation receipt, so the plugin reads the person from the receipt by the same key forms (a main chat started over after a deletion adds `#<deleted id>`). The rule above holds with these differences:

- A chat goes by any session it has run in: `chats` holds it by the one the app lists, and an alert can name a later one, after a reset or a compaction.
- A copy carries no person, only the chat it came from, so it goes to that chat's person, and to those who have the copy itself in `chats`.
- An agent tagged in a chat has a session of its own, in its own profile. Asked for as `agent:<agent>:moonstone-guest:<profile>:<chat>`, it goes to that chat's person, and to those who have the session itself in `chats`.
- `00000000` in a key is no person: the app's own mark for someone's second main chat.
- A failed task and an Inbox result go to the devices that named the job, and to the people of the chats it posts to: each `moonstone:<chat>` in the job's `deliver`, or for a failed task in its `failure_deliver` when it has one. One with no chat goes to whoever named it, else everyone.
- A session that is no chat of the app's (a terminal's approval) is everyone's. A reply is only sent for a chat the app is part of, wherever it began, so once the gateway is shared one there goes to the people who wrote in it.
- A device sends each profile that profile's `chats`, and no `devices`: in use elsewhere goes by the registrations' `people` and the name a Mac gives ([On Hermes](#on-hermes)).
- When Hermes's store can't be read, the alert goes to everyone.

The app asks who started the chats it lists with `POST /people` and `{"sessions": ["<id>", …]}`, at most 500 ids: `{"chats": {"<id>": {"moonstone": true, "person": "<id>"|null}}}`, leaving out sessions the store doesn't hold. 404 on a Hermes that keeps no receipts, 503 when the store can't be read.

A device that names no person, and one whose registering connection the gateway itself names (any profile but `gateway-owner`, through Tailscale, Access or a sign-in proxy), gets every chat as before: where the gateway knows people, it decides who sees what.


## Muted chats

Plugin version 0.4.6 advertises `mutes: 1` in status. The registration optionally adds `muted`, the chats this device muted: each chat's session key to when its mute ends, in milliseconds since 1970, or `0` for until the person unmutes it. At most 256 chats; omitting it, null or an empty object mutes none. A device sends it only to a plugin that advertises `mutes`, so an older plugin never sees a registration it might refuse.

A guest's session (`agent:<guest>:<rest>-guest-of-<owner>`, where `rest` is a personal main key after the agent or starts with `moonstone-app-`, `ios-native-` or `dashboard:`) is muted with its chat, `agent:<owner>:<rest>`. On Hermes from plugin 0.19.0 (`groupRooms: 1`), `muted` also accepts `hermes-room-<roomId>` keys, turning `room` alerts for that room into a silent `refresh` for that device. A reply in a muted chat, an automation's post included, is sealed as a `refresh` for that device instead of an alert: its app still reads the reply in the background and marks the chat unread, with no sound or banner. Mutes apply only to replies and room summaries. A test alert always alerts. Each device sends its own list, so a chat muted on one device alerts another that hasn't heard yet; the app keeps the lists in step across a person's devices.

## Requests from other channels

OpenClaw plugin 0.9.0 and Hermes plugin 0.10.0 advertise `channelRequests: 1` in `moonstone.notifications.status`. Devices send these fields only when status advertises the flag.

- `otherChannels` is a boolean. With `false`, an approval or question asked in a messaging channel alerts only for a session in `followed`. With `true` or when the field is absent, requests from any channel can alert as before. An absent field means the device predates the setting.
- `followed` lists the channel conversations kept in this device's Chats, using the exact session keys the requests carry. Hermes keys use `agent:<profile>:<session_id>`. The array can contain up to 256 strings starting with `agent:`, each at most 512 characters. The app sends its most recently active conversations when it reaches the limit. Omitting the list, passing `null` or sending an empty array follows no sessions.

The plugin refuses a registration with an invalid list or a non-boolean `otherChannels`. Updating these preferences keeps the device's last delivery record. A skipped request sends no alert or refresh to that device. The plugin uses `askedIn` to decide whether to send and drops it before sealing.

- OpenClaw approvals of all three kinds use `request.turnSourceChannel`, trimmed and lowercased. Missing, empty or internal values leave the request eligible to alert. Internal IDs are `webchat`, `heartbeat`, `cron`, `webhook`, `voice`, `sessions_send`, `internal`, `cli`, `tui` and `node`. A non-null `request.cronExecutionSource` or a session key whose part after the agent starts with `cron:` also keeps the request eligible to alert. A helper can inherit its parent's channel, and matching uses the helper's own key.
- OpenClaw questions infer the channel from `agent:<id>:<channel>:<kind>:<peer>` or `agent:<id>:<channel>:<account>:<kind>:<peer>`, with `direct`, `group` or `channel` as the kind. Thread and topic suffixes are allowed. Internal IDs and `subagent`, `acp`, `hook` and `dashboard` are excluded. A question in `main` can alert even if its turn began on Telegram.
- Hermes approvals and clarify questions use the human-input hook's `platform` when it is `telegram`, `discord`, `whatsapp`, `whatsapp_cloud`, `slack`, `signal`, `mattermost`, `matrix`, `email`, `sms`, `dingtalk`, `feishu`, `wecom`, `weixin`, `bluebubbles`, `qqbot` or `yuanbao`. Requests from other platform IDs can alert as before.

## In use elsewhere

From plugin version 0.4.7 on OpenClaw, a reply, an automation's post included, is sealed as a `refresh` instead of an alert for a device while Moonstone is in use on another of that person's devices, as in a muted chat. Nothing new is asked of the device. Hermes works differently ([below](#on-hermes)).

The app reports activity to OpenClaw with `presence.activity` every 30 s. On iPhone and iPad it reports while on screen. On Mac it reports when running if someone typed, clicked or scrolled since the last report. The gateway stamps that connection's `connectionLastActivityAt` in its presence list. For each reply the plugin reads the list (`system-presence`, on a connection that lasts that one request) and quiets a device when another app entry (`openclaw-ios`, `openclaw-macos`) whose connection is open:

- belongs to another device: its `deviceId` isn't the one this device registered from, which the plugin takes from the registering connection, never from the registration;
- belongs to the same person: among the `devices` this device named, when it named them ([People](#people)), and, where the gateway tells people apart, its `user.id` is the profile or user this device registered as;
- and was used more recently than this device: stamped in the last two minutes and more than 30 seconds after this device's own app was, or, for an app too old to stamp, showing a chat (`watchedSessions`).

So of two devices in use the one used most recently alerts. A device's own last stamp counts even after its connection closed, so an iPhone left a moment ago isn't quieted for an older Mac. A message posted with `chat.inject`, which Moonstone on the Mac doesn't alert for, is never quieted this way.

A reply quieted this way is held, the latest one per device and chat, and looked at again two and a half minutes later, once the other device's use would have lapsed: two minutes after its last stamp, which comes within 30 seconds of its last input. If the chat is still unread (`sessions.describe`) and this device is now the one used most recently, the reply alerts then, as `chosen`. Read by then, or the other device still in use, and nothing more is sent. A reply in a chat already held replaces it under the first deadline, so replies that keep coming can't put it off. A gateway restart drops what's held.

An approval or a question is never turned into a refresh. While another device is the one in use, it isn't sent to this one at once: that device shows it in the app, and this one gets the alert only if the request is still unanswered a minute later, or after a third of the time it has left (`expiresAtMs`) when that's sooner. `*.approval.resolved` or `question.resolved` cancels it, so a request answered where the person is leaves no alert on their other devices. An answer given while the plugin's observer was offline goes unheard, and the alert goes anyway; the app clears it on its next connect. Nothing goes for a request whose time ran out, and a request the gateway sends again alerts each device once. With no device in use, or a presence list that can't be read, it alerts at once, as before. A failed task never waits for the device in use (Routing has the one wait it can have). A reply the plugin judged and still sent to a device carries `chosen: true`, and the device alerts as sent rather than judging again seconds later on stamps that may have moved. Moonstone on the Mac, which takes no pushes, judges by the same stamps and its own last use. Each side judges at its own moment, and the 30-second margin means a stamp landing between them makes both alert, never neither. A device registered before 0.4.7 alerts until its app registers again, which it does on every connect. A presence list that can't be read within two seconds quiets nothing.

### On Hermes

From Hermes plugin version 0.23.0 on Hermes v1.0.6 or later, a reply is sent as a `refresh` instead of an alert to each device the person isn't on, the same rule as above. (0.22.0 did so only while they were at a computer, for all their devices together.) Hermes keeps presence per connection, which the plugin reads at the end of each turn (`ctx.active_clients()`): the label each client gave (`name`, `kind`), the seconds since the person's last input there (`idle_seconds`, from the client's `client.activity` reports or the input Hermes saw on it), and whether it can get their attention (`can_alert`). Moonstone names itself `moonstone` with `kind` `desktop` on the Mac and `mobile` on iPhone and iPad, and reports every 30 s while in use (`sessions: []`, `can_alert: true`): the Mac with its idle time on the system clock (`basis: system`) when someone typed or clicked since the last report, an iPhone or iPad while on screen (`basis: page`, idle 0).

Hermes doesn't say which connection is which registered device, so a plugin that can tell them apart says `deviceUse: 1` in status, and an iPhone or iPad then names its connection `moonstone.<tag>`, `tag` being the first 8 hex characters of the SHA-256 of its registration's `id`. An app sends that name only once the plugin in every profile it uses says so, since an older one knows Moonstone by its bare name. From 0.25.0 a Mac names its person instead, `moonstone.<person>`, once the plugin in every profile that has one answers `POST /people`. A chat's creation label stays `moonstone`.

A device's reply is quieted when another client that counts was used in the last two minutes, and more than 30 seconds more recently than this device's own app. These count:

- Another iPhone or iPad registered in the same profile, on its own report (`can_alert: true`). It gets the reply's alert itself.
- Moonstone on a Mac, on its own report, since it alerts for every Moonstone chat itself. It sends that report only while its alerts are on, saying `can_alert: false` once when they go off: Hermes also counts a send it saw as use, and a Mac with its alerts off would show the reply nowhere.
- Another computer, when the turn was sent from one (`ctx.turn_client()`'s `kind` is `desktop` or `webapp`: Hermes Desktop, its Webapp, or Moonstone's Mac), unless it says it can't alert (`can_alert: false`).

Another app's phone never counts. A Moonstone iPhone or iPad whose name matches no device of the profile may be any of them, so its use counts as each device's own. An entry in any shape Hermes doesn't give, or a Hermes without the accessor, keeps every push audible. A Mac that names its person counts only for that person's devices, as it posts nothing for a chat someone else started. Once people share the gateway ([People](#people)), so do iPhones and iPads, by the ids they registered, and a computer that names nobody quiets no one. Nothing is held for later, since the plugin can't tell whether the reply was read. Approvals, questions, Group Room replies, Inbox results and automations' posts alert as before.

## Live Activities, version 2

Plugin version 0.3.0 advertises `liveActivities: 2` in status. The registration optionally adds `activities`, a list of at most four followed chats with distinct tracking ids; omitting it, null or an empty list stops following. Each entry follows one exact backend session, and each becomes one row on the device's single card:

```json
[{
  "trackingID": "7b34eddb-598a-41e0-946e-fd7d0090a124",
  "sessionKey": "agent:default:ios-native-example",
  "mode": "long",
  "backgrounded": true,
  "eligible": false,
  "currentRun": { "id": "native gateway run or turn id", "startedAt": 1794006306.974 }
}]
```

`trackingID` is a UUID; an entry missing from the next registration ends its row as stopped, and a replaced tracking id is a new target. Entries qualify, update and end independently. `currentRun` is optional and seeds an already running native turn. Hermes requires the actual `turn_id`, not its transcript row id. `manual` starts immediately for that explicit current run only. `long` starts while backgrounded once a run has worked 60 seconds and the device has been backgrounded for 15, counted on the gateway's clock from when the plugin first heard any of the device's entries say `backgrounded: true` (an entry added or replaced meanwhile keeps that time); a run the plugin first learned of more than 120 seconds after that never qualifies until the device registers foreground and then backgrounded again. OpenClaw can qualify earlier, skipping the 60 seconds and shortening the 15 to 5 (from 0.4.7; skipping both before), from a native subagent event, an explicit sessions_spawn tool, or the app's `eligible` hint (a working helper, or progress-card steps or a background task from the live run), which applies only to the run its `currentRun` names, or, with none named, to a row held for the session's helpers; never to the session's later runs. Ordinary tools never qualify early. Hermes uses the time rule alone, ignoring early-eligibility hints. From Hermes plugin 0.10.1, long mode requires a lifecycle start even when a registration carries a currentRun hint. Unrelated sessions never qualify. Updating backgrounded or eligible can qualify an observed run. A terminal run stays terminal; a later native run can qualify in long mode.

From plugin 0.15.0 (Hermes 0.20.0), status also advertises `localActivities: 1`, and a `long` entry can add `"onCard": true` with its `currentRun`: the phone already started a Live Activity for this `trackingID` and the relay accepted it. While backgrounded, that run's row then starts at once, without the 60 seconds, the 15 or the 120-second window, and goes on with the ordinary steps, Needs you and end. It speaks for that run only, never the session's later runs, and only once the plugin hears the run itself: OpenClaw needs one of the run's own events (a registration-seeded run waits for one), Hermes binds it, once per `currentRun` id, to the lifecycle turn it observes working when the hint arrives, since that turn's id differs from the app's; with none, the hint binds to nothing. An ended, unobserved or unrelated run gets no event from it, and a run that ends before the plugin hears it leaves the phone's card to the app and relay. A foreground entry, a `manual` entry, or one without `currentRun` ignores it. Send it only to a plugin advertising `localActivities: 1`: older ones refuse the registration.

The plugin derives `runID` as lowercase SHA256 hex of the UTF-8 native id. It forwards to the fixed origin's `/v1/activity/<deviceID>` with the existing forward bearer token, independently of the sealed route:

```json
{
  "v": 1,
  "trackingID": "7b34eddb-598a-41e0-946e-fd7d0090a124",
  "runID": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "seq": 1794006326974,
  "event": "start",
  "startedAt": 1794006306.974,
  "phase": "working",
  "needsYou": 0
}
```

Only these public fields, optional terminal `endedAt` and the optional step and deadline fields below leave the plugin. No chat title, session key, command, question, tool name, agent name or message text appears on this route. `event` is start, update or end. Working phases are working and needsYou; terminal phases are replied, failed, stopped and stillWorking. `needsYou` is the pending approval/question count, capped at 999; every other phase has zero. Times are Unix seconds. Sequences use the same monotonic allocator as sealed notifications; retries reuse their sequence and exact body.

From plugin 0.8.0 (Hermes 0.9.0), a start or update also carries what the run is doing, so a card keeps moving while the app sleeps: `step`, the kind of the latest tool call the run started, `steps`, how many it has started (1 to 999), and `stepAt`, when that call started. The three come together, from the run's first tool call on, and never on an end. `step` is one word from a fixed list, never the tool's name: `command`, `read`, `edit`, `search`, `browse`, `helper`, `plan`, or `tool` for any other tool. Both plugins map tool names by the same table, normalized (lowercased, `_` and `-` removed, an `mcp__server__` prefix dropped), and `plugins/test-vectors/step-kinds.json` holds the cases each plugin's tests check. `message` (a message sent to a channel) isn't a step and changes nothing. A call counts once, by its call id, whichever of a runtime's events names it. A change of step alone goes out at most every 10 seconds per row, its latest state at the end of the wait, as one try with a short wait (a few seconds, no retry), since the row's next event makes it moot; a phase change goes out at once, carrying the current step. A row's events still go out in order, as the relay ignores a sequence older than the last it took, and a step-only update never takes room an alert or a phase change needs. A relay that refuses the step fields (400, a relay older than them) gets the same event again without them.

From Hermes plugin 0.10.2, a `needsYou` start or update also carries `needsYouUntil`: when the soonest request the row waits on is given up on, in whole Unix seconds on the gateway's clock, so the card can say how long is left to answer. Only a request whose wait ends says so: a Hermes question, whose deadline the plugin reads from the profile's question timeout as its wait starts (90 seconds by default from Hermes v0.23); an approval leaves it out, and so does a question asked in a messaging channel, which asks a batch one card at a time with a wait for each, and a profile that waits for good sends none. It never rides on a working or terminal phase, and the relay refuses one that isn't a whole number within the card's life on its own clock (no earlier than its records keep, no later than eight hours ahead), never comparing it with `startedAt`, which a manually followed run takes from the phone's clock. A relay that refuses it (400, a relay older than it) gets the same event again without it and the step fields.

OpenClaw observes native lifecycle start/end/error and explicit helper-spawn signals. A run that yields, or replies while helpers it spawned still run (`subagent_progress` started/ended, `subagent_ended`), stays working, and the session's next run continues that activity under the same `runID`; a minute after the last helper ends with no new run, it ends as replied, and a run that yields once the helpers it spawned have all ended gets the same minute from its end. Hermes observes `pre_llm_call` (the first hook with a native turn id), `on_session_end`, and human-input request/resolution hooks. It observes `pre_tool_call` for step kinds only. Unresolved request ids are retained before a device follows, so an explicitly seeded manual activity starts as needsYou when the agent already waits. Registration replacement preserves those waits; resolution, native run replacement and terminal outcome clear them. Retention is capped at 256 sessions and 999 ids per session, with eight-hour expiry. Hermes terminal events match a unique exact native turn id across compression segments; ambiguous matches are ignored. Human waits use Hermes's supplied routing session_key when present, with exact request ids retaining resolution identity. Resolution resumes working when none remain. A Hermes device request (a `mobile_*` tool that came back `pending` or `running`) waits like one, counting down to 3 s before its expiry, and outlives its turn: a run ending while one waits stays at needsYou until the last ends (answered, refused or expired), then ends as the run did; a new run in the session takes those waits over. Silent success, abort, error and interruption end an activity. At eight hours an activity ends with stillWorking. Timers are canceled on replacement, terminal outcome and unload. Hermes refreshes the locked registration file once a second while native runs are active, so a dashboard host's registration change reaches the turn observer; dashboard-only instances never start activities.

A pending approval or question turns its row to Needs you. The same request follows the ordinary alert rules on every device, including a device showing that row. The card's own generic alert when its waiting count rises (below) is no notification: nothing Time Sensitive, no Allow or Answer, nothing left in Notification Center. And the relay's 200 doesn't prove the card is on screen: iOS can decline a pushed start, and a card swiped away while the app was closed takes updates until the app reports it gone. Reply alerts remain unchanged and activity ends carry no alert. Activity failures never remove the ordinary notification registration, including 401 and 410. Starts and updates make at most two HTTP attempts; terminal events make at most three, retrying network failures and 502 only. The queue and retry state are in memory; a crash can lose terminal delivery. App reconciliation and stale presentation cover this gap, without guaranteeing terminal delivery after process death.

The relay checks bearer authentication before rate limits, respects mute, ignores tracking ids the device does not follow (202), and ignores old sequences (200). Per tracking id, a newer generation can replace the current one only with start and a newer startedAt, and terminal generations cannot be revived. The relay merges the followed rows into one card per device: the first working row push-starts it, later rows and changes update it, and it ends once no row is working. A finished row stays for two minutes after a reply and one minute otherwise; while other rows still work, the relay wakes when that time is up and pushes the card without it; a row whose run ended before any card showed it never appears. A new run after the card ended, or a card nearing iOS's eight-hour limit, dismisses the old card at once and starts a fresh one carrying the finished rows still within their linger. The latest state is retained until the card's token arrives, for at most nine hours. HTTP 200 acknowledges the event: the relay's card now carries it, or the relay ignored it or had no card to update. A per-device SQLite Durable Object serializes management and forwarding across regions; activity routes return 503 without that binding. APNs delivery itself is not exactly-once or guaranteed.

The app manages tokens separately with `PUT /v1/activities/<deviceID>` using its management secret, `trackingIDs` (the whole followed set, at most four) with an increasing `revision`, or `revoke` (at most sixteen ids to drop, for a relay the app no longer uses), an optional pushToStartToken, an optional `{cardID,value}` update token, and `card`: the card id the device shows for this relay device, or null for none. Dropped ids are retired for nine hours; a set older than the last applied revision, or naming a retired id, is ignored. Such a request changes no token, nor the card it reports, either. A token for a card the relay no longer holds is ignored. Right after a push-start, and at most once a minute while the card's token is missing, the relay sends the device's ordinary APNs token a background push carrying only `{"aps":{"content-available":1},"moonstoneActivity":1}`, so a suspended app wakes to hand the token over. A started card the device reports missing for more than two minutes was swiped away or ended by iOS: the relay stops updating it, keeps the runs it showed working off later cards, and starts a fresh card for new work. The object wakes itself to move a card still carrying work to a fresh one before iOS ends it at eight hours. Activity APNs uses RunActivityAttributes with the relay's `cardID`, `startedAt` and `device` (the relay device id, so a device following chats on several gateways tells their cards apart), content state `{rows: [{id, run, phase, needsYou, startedAt, endedAt?, step?, steps?, stepAt?, needsYouUntil?}]}` (id is the tracking id, run the run hash, the step fields on working rows that have them, `needsYouUntil` on waiting rows that have it), priority 10 (5 for an update that changes only rows' steps) and the `.push-type.liveactivity` topic. Start alerts say Moonstone / Your agent is still working (Your agents are still working with several rows, Your agent needs you when one waits); an update alerts only when the total waiting count rises, and ends are silent. A card whose last row was dropped dismisses immediately; otherwise an ended card stays until its last row's linger.
