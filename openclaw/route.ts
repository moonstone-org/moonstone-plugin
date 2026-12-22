// What should reach a device. This is the whole policy, and it runs on your gateway.

/** Sealed for the device. `refresh` is silent: it wakes the app to read a session it follows. */
export type Message = {
  v: 2;
  /** Set when sending: see `Sequence`. */
  seq?: number;
  kind: "reply" | "approval" | "question" | "task-failed" | "refresh";
  title?: string;
  body?: string;
  sessionKey?: string;
  agentId?: string;
  approvalId?: string;
  questionId?: string;
  jobId?: string;
  /** A test alert's nonce, from the device that asked for it. */
  test?: string;
  /** A reply this plugin judged by which device is in use and sent to this device: it alerts as
   * sent, rather than judging again seconds later on different stamps (PROTOCOL.md, In use elsewhere). */
  chosen?: boolean;
};

/** The turn's source is read on the gateway and dropped before sealing. */
export type RoutedMessage = Message & { askedIn?: string };

// The app's chats, by key alone. Shared/SessionKey.swift reads them the same way, and
// test-vectors/session-keys.json holds the cases both check (PROTOCOL.md, People).

/** A person's main chat (`moonstone-main-<person>`), or a guest's session in one
 * (`agent:atlas:moonstone-main-<person>-guest-of-juno`). Strict, unlike the older markers: nothing
 * else may follow, so a channel or a guest of a guest named that way is no chat. */
const MAIN = /^agent:[^:]+:(moonstone-main-([0-9a-f]{8}))(?:-guest-of-((?:(?!-guest-of-)[^:])+))?$/u;
/** Chats of the app's own before `moonstone-main-`: ones it creates, and ones an agent opens from
 * them. An ordinary chat's key says `moonstone-app-` and has no further `:`, unlike a channel whose
 * name starts that way; chats from before it, and older main chats, say `ios-native-`. A guest's
 * session in one carries its suffix after the chat's own. */
const CHAT = /^agent:[^:]+:(?:moonstone-app-[^:]*$|ios-native-|dashboard:)/u;
/** Sessions nobody follows as a conversation: an agent's main session, heartbeats, jobs, helpers. */
const NEVER_FOLLOWED = /^main$|:heartbeat$|^cron:|^subagent:/u;

/** The end of a run, from the agent event stream's `lifecycle` phase `end`. Only a visible reply
 * counts: an aborted run, a yielded parent still waiting for its children or a silent turn has
 * nothing to say. */
export function replyMessage(event: { sessionKey?: string; agentId?: string; data?: Record<string, any> }): Message | null {
  const { sessionKey, data } = event;
  if (!sessionKey || data?.phase !== "end" || data.aborted === true || data.yielded === true) return null;
  const reply = data.terminalReply;
  if (reply?.disposition !== "visible") return null;
  return routeReply(sessionKey, event.agentId, reply.text);
}

/** A scheduled task's result committed into a chat, from `onSessionTranscriptUpdate`: an assistant
 * message carrying `openclawAutomation`. A job run in its own `cron:` session ends there, which
 * `replyMessage` skips, so this is the only word that the chat has something new. A job run inside
 * the chat usually said so as it ended: then the copy OpenClaw commits from 2026.11.10 sends nothing
 * (`RunsInChat`). Neither marker is a promise of OpenClaw's: README.md, "What could break between
 * OpenClaw releases". */
export function automationPostMessage(update: { target?: { sessionKey?: string; agentId?: string }; message?: any }, runs?: RunsInChat, answers?: RunAnswers): Message | null {
  const message = update.message;
  if (message?.role !== "assistant" || !message.openclawAutomation || !update.target?.sessionKey) return null;
  if (runs?.repeats(update)) return null;
  const text = textOf(message);
  const body = text && isCronAutomation(message.openclawAutomation) ? withoutAutomationJobPrefix(text) : text;
  // A post with files keeps its words whole, as the app shows them around the files.
  const files = Array.isArray(message.content) && message.content.some((block: any) => block?.type !== "text") || /MEDIA:/u.test(body ?? "");
  // Every post uses up its job's words, so a later run whose rows went unheard never takes them.
  const answer = answers?.answer(message.openclawAutomation.jobId, body ?? "");
  return routeReply(update.target.sessionKey, update.target.agentId, (!files && answer) || body);
}

/** What each job's run last wrote as a model, from the run's own rows in its `cron:<job>` session as
 * `onSessionTranscriptUpdate` publishes them, ahead of its post. A claude-cli run's post joins every
 * note the run wrote above the answer it ended on, with nothing to mark where the answer starts, so
 * an alert would open with the notes and the answer cut off. Neither the session's key nor the order
 * of its rows is a promise of OpenClaw's: README.md, "What could break between OpenClaw releases".
 * Keeps the latest 500 jobs. */
export class RunAnswers {
  private words = new Map<string, string>();

  /** Any transcript update: notes a model's words in a job's own session, and forgets them when the
   * job's next run starts (its prompt row), so a run whose rows went unheard never takes another's. */
  heard(update: { target?: { sessionKey?: string }; message?: any }) {
    const job = /^agent:[^:]+:cron:([^:]+)(?::|$)/u.exec(update.target?.sessionKey ?? "")?.[1];
    const message = update.message;
    if (job && message?.role === "user") this.words.delete(job);
    // What the gateway wrote itself (a model switch's notice, a delivery's copy) is no model's.
    if (!job || message?.role !== "assistant" || message.provider === "openclaw" || message.api === "openclaw-transcript") return;
    const text = textOf(message);
    if (!text) return;
    this.words.delete(job);
    this.words.set(job, text);
    if (this.words.size > 500) this.words.delete(this.words.keys().next().value!);
  }

  /** The words `job`'s run ended on, once, when `post` is those words with more above them on lines
   * of their own (the run's notes), as `GatewayMessage.automationAnswer` in the app reads it;
   * undefined when the post is the answer alone or ends otherwise. */
  answer(job: unknown, post: string): string | undefined {
    if (typeof job !== "string") return undefined;
    const words = this.words.get(job)?.trim(), whole = post.trim();
    this.words.delete(job);
    if (!words || whole.length <= words.length || !whole.endsWith(words)) return undefined;
    return /\n[ \t]*$/u.test(whole.slice(0, whole.length - words.length)) ? words : undefined;
  }
}

function isCronAutomation(automation: any): boolean {
  return automation?.kind === "cron" || typeof automation?.jobId === "string";
}

/** Strips OpenClaw 2026.12.15+'s leading `[<job name>]\n` line (`labelCronDeliveryPayloads`),
 * matching `GatewayMessage.withoutAutomationJobPrefix` in the app. Preserves any leading `[[…]]`
 * tokens OpenClaw left before the label, allows balanced inner brackets and half-open ranges like
 * `Ranges [0, 5)`, and keeps Markdown links (`[a](url)`, `[a][b]`) and bare single-line `[label]`
 * whole. See README.md, "What could break between OpenClaw releases". */
function withoutAutomationJobPrefix(text: string): string {
  const leading = text.replace(/^[\uFEFF \t]+/, "");
  if (!leading.startsWith("[")) return text;
  const nl = leading.search(/\r?\n/);
  if (nl < 0) return text;
  const rawLine = leading.slice(0, nl).trim();
  const rest = leading.slice(nl).replace(/^(?:\r?\n)+/, "");
  if (!rest.trim()) return text;
  const [keptPrefix, line] = splitLeadingDoubleBrackets(rawLine);
  if (!line.startsWith("[") || !line.endsWith("]") || !isSingleBracketedLabel(line)) return text;
  if (!line.slice(1, -1).trim()) return text;
  if (!keptPrefix) return rest;
  const needsSpace = !/\s$/.test(keptPrefix) && !/^[\s,.;:!?)\]}]/.test(rest);
  return `${keptPrefix}${needsSpace ? " " : ""}${rest}`;
}

function splitLeadingDoubleBrackets(line: string): [string, string] {
  const match = /^(?:[ \t]*\[\[[^\]]*\]\])+/.exec(line)?.[0] ?? "";
  if (match && line[match.length] === "[") return [match, line.slice(match.length)];
  return ["", line];
}

function isSingleBracketedLabel(line: string): boolean {
  let depth = 0;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (ch === "[") depth += 1;
    else if (ch === "]") {
      depth -= 1;
      if (depth < 0) return false;
      if (depth === 0) return i === line.length - 1;
    }
  }
  return depth >= 0 && line.endsWith("]");
}

/** Runs a scheduled task starts inside a chat (`sessionTarget: session:<key>`), from their prompt rows
 * as `onSessionTranscriptUpdate` publishes them (`provenance.sourceTool: cron_execution`). From
 * 2026.11.10 OpenClaw copies such a run's result into the chat after its end, as an automation post
 * naming the run in `openclawAutomation.runId`, and hides the run's own reply. Once a reply in that
 * chat has gone out, the copy repeats it; a run whose end said nothing (a result of files alone)
 * still has its copy. Keeps the latest 500. */
export class RunsInChat {
  private runs = new Map<string, { sessionKey: string; replied: boolean }>();

  /** Any transcript update: notes the prompt row of a run starting inside a chat. */
  heard(update: { target?: { sessionKey?: string }; message?: any }) {
    const message = update.message, sessionKey = update.target?.sessionKey, runId = message?.provenance?.runId;
    if (message?.role !== "user" || message.provenance?.sourceTool !== "cron_execution" || !sessionKey || typeof runId !== "string") return;
    this.runs.set(`${sessionKey}\n${runId}`, { sessionKey, replied: false });
    if (this.runs.size > 500) this.runs.delete(this.runs.keys().next().value!);
  }

  /** A reply that went out for `sessionKey`, as an alert or a refresh. */
  replied(sessionKey: string) {
    for (const run of this.runs.values()) if (run.sessionKey === sessionKey) run.replied = true;
  }

  /** Whether an automation post is the copy of a run's result whose reply already went out. */
  repeats(update: { target?: { sessionKey?: string }; message?: any }): boolean {
    const runId = update.message?.openclawAutomation?.runId;
    return typeof runId === "string" && this.runs.get(`${update.target?.sessionKey}\n${runId}`)?.replied === true;
  }
}

/** A message posted into a chat with `chat.inject`, such as a script telling the person a job is
 * done, from `onSessionTranscriptUpdate`. It starts no run, so `replyMessage` never hears of it, and
 * the gateway's own Web Push skips it as transcript-only. The gateway writes other
 * `gateway-injected` rows too, which this leaves alone: a slash command's reply and a run's
 * mirrored reply carry their send's `idempotencyKey`, and a stopped reply's partial carries
 * `openclawAbort`. `chat.inject` writes neither. A guess at the row's shape, not a promise of
 * OpenClaw's: README.md, "What could break between OpenClaw releases". */
export function injectedMessage(update: { target?: { sessionKey?: string; agentId?: string }; message?: any }): Message | null {
  const message = update.message;
  if (message?.role !== "assistant" || message.provider !== "openclaw" || message.model !== "gateway-injected") return null;
  if (message.idempotencyKey || message.openclawAbort || !update.target?.sessionKey) return null;
  return routeReply(update.target.sessionKey, update.target.agentId, textOf(message));
}

function textOf(message: any): string | undefined {
  const text = Array.isArray(message.content)
    ? message.content.filter((block: any) => block?.type === "text" && typeof block.text === "string").map((block: any) => block.text).join("\n").trim()
    : typeof message.content === "string" ? message.content.trim() : "";
  return text || undefined;
}

/** An app chat alerts with the text, a session someone may follow gets a silent refresh, and the
 * rest send nothing: the relay's rules for a reply. */
function routeReply(sessionKey: string, agentId: string | undefined, text: string | undefined): Message | null {
  const parts = sessionKey.split(":");
  if (parts[0] !== "agent" || parts.length < 3) return null;
  const agent = agentId ?? parts[1];
  const rest = parts.slice(2).join(":");
  if (isChat(sessionKey)) return { v: 2, kind: "reply", body: text, sessionKey, agentId: agent };
  if (NEVER_FOLLOWED.test(rest)) return null;
  return { v: 2, kind: "refresh", sessionKey, agentId: agent };
}

/** A plugin approval as the app shows it, title and all: Allow answers for the whole of it. */
function pluginApprovalText(request: Record<string, any>): string | undefined {
  const parts = [request.title, request.description].filter((p) => typeof p === "string").map((p) => p.trim()).filter(Boolean);
  return parts.length ? parts.join("\n") : undefined;
}

const INTERNAL_CHANNELS = new Set(["webchat", "heartbeat", "cron", "webhook", "voice", "sessions_send", "internal", "cli", "tui", "node"]);
const NON_CHANNEL_SESSIONS = new Set(["subagent", "acp", "hook", "dashboard"]);
const PEER_KINDS = new Set(["direct", "group", "channel"]);

// Approval source fields and question conversation keys come from OpenClaw's own routing.
// See README.md, "What could break between OpenClaw releases".
function approvalChannel(request: Record<string, any>): string | undefined {
  if (request.cronExecutionSource != null || /^(?:agent:[^:]+:)?cron:/u.test(request.sessionKey ?? "")) return undefined;
  return openClawChannel(request.turnSourceChannel);
}

function openClawChannel(value: unknown): string | undefined {
  const channel = typeof value === "string" ? value.trim().toLowerCase() : "";
  return channel && !INTERNAL_CHANNELS.has(channel) ? channel : undefined;
}

function questionChannel(sessionKey: unknown): string | undefined {
  if (typeof sessionKey !== "string") return undefined;
  const [scope, agent, source, kindOrAccount, peerOrKind, accountPeer] = sessionKey.split(":");
  const channel = openClawChannel(source);
  if (scope !== "agent" || !agent || !channel || NON_CHANNEL_SESSIONS.has(channel) || channel.startsWith("ios-native-")) return undefined;
  const withoutAccount = PEER_KINDS.has(kindOrAccount) && !!peerOrKind;
  const withAccount = !!kindOrAccount && PEER_KINDS.has(peerOrKind) && !!accountPeer;
  return withoutAccount || withAccount ? channel : undefined;
}

/** The three kinds of approval request. Answered ones send nothing. */
export function approvalMessage(event: string, payload: Record<string, any>): RoutedMessage | null {
  if (event !== "exec.approval.requested" && event !== "plugin.approval.requested" && event !== "openclaw.approval.requested") return null;
  const request = payload.request ?? {};
  // The real command, not a preview: the app offers Allow only if this is exactly what's pending.
  // A setup change's is OpenClaw's own sentence for it, untrimmed, as the app reads it.
  const body = event === "exec.approval.requested" ? request.command
    : event === "openclaw.approval.requested" ? request.description ?? request.command
    : pluginApprovalText(request);
  const askedIn = approvalChannel(request);
  return { v: 2, kind: "approval", approvalId: payload.id, body, sessionKey: request.sessionKey ?? undefined, agentId: request.agentId ?? undefined, ...(askedIn ? { askedIn } : {}) };
}

/** `question.requested`. Several questions in one request alert as the first. */
export function questionMessage(event: string, payload: Record<string, any>): RoutedMessage | null {
  if (event !== "question.requested") return null;
  const askedIn = questionChannel(payload.sessionKey);
  return { v: 2, kind: "question", questionId: payload.id, body: payload.questions?.[0]?.question, sessionKey: payload.sessionKey, agentId: payload.agentId, ...(askedIn ? { askedIn } : {}) };
}

/** The `cron_changed` hook: a scheduled task that finished with an error. Its agent, so the alert
 * comes from it: with several agents or gateways, a job's name alone doesn't say whose it is. */
export function failedJobMessage(event: { action?: string; status?: string; jobId?: string; agentId?: string; job?: { name?: string; agentId?: string }; error?: string }): Message | null {
  if (event.action !== "finished" || event.status !== "error") return null;
  return { v: 2, kind: "task-failed", jobId: event.jobId, agentId: event.agentId ?? event.job?.agentId,
           title: event.job?.name ? `${event.job.name} failed` : "Scheduled task failed", body: event.error };
}

/** The chat a guest's session speaks in (`agent:atlas:moonstone-app-1-guest-of-juno` in
 * `agent:juno:moonstone-app-1`): a guest's reply is muted with its chat. */
export function hostKey(sessionKey: string): string | undefined {
  const main = sessionKey.match(MAIN);
  if (main) return main[3] ? `agent:${main[3]}:${main[1]}` : undefined;
  const match = sessionKey.match(/^agent:[^:]+:((?:moonstone-app-[^:]*|ios-native-.*|dashboard:.*))-guest-of-([^:]+)$/u);
  return match ? `agent:${match[2]}:${match[1]}` : undefined;
}

/** An app's entry in the gateway's presence list (`system-presence`), as far as alerts go. */
export type PresenceEntry = {
  clientId?: string;
  deviceId?: string;
  reason?: string;
  user?: { id?: string };
  watchedSessions?: string[];
  connectionLastActivityAt?: number;
};

/** Presence entries from the Moonstone app. The Control UI doesn't count: someone in a browser tab may well be elsewhere. */
const MOONSTONE_APPS = new Set(["openclaw-ios", "openclaw-macos"]);
/** An app says it's in use every 30 s (`presence.activity`), and counts as in use for two minutes
 * after. The app quiets its own alerts by the same rule (`AlertQuiet`). */
const IN_USE_MS = 120_000;
/** Another device quiets this one only when used more recently by more than one beat: each side
 * judges at its own moment, and a stamp landing between them then makes two alerts, never none. */
const MARGIN_MS = 30_000;

/** How long an approval or a question waits before it alerts a device, while another is the one in
 * use and shows it first. */
const REQUEST_HOLD_MS = 60_000;

/** OpenClaw's profile for every device paired with a setup code: the gateway's one shared Owner,
 * which names nobody (`shouldUseGatewayOwnerProfile`). README.md, "What could break between
 * OpenClaw releases". */
export const SHARED_OWNER = "gateway-owner";

/** A person the gateway itself knows: signed in through Tailscale, Access or a sign-in proxy. */
const gatewayPerson = (id: string | undefined) => !!id && id !== SHARED_OWNER;

/** Whether Moonstone was used more recently on another of this person's devices (by more than a beat),
 * a Mac being typed on or an iPhone open, in the last two minutes. False for a device registered
 * before the plugin knew its gateway id, and for a list that couldn't be read: both alert as before.
 * A device that named its person's devices (`devices`) counts only those: on setup codes the gateway
 * sees one Owner, so its `user` can't tell two people apart. */
export function inUseElsewhere(device: { gatewayDevice?: string; person?: string; devices?: string[] }, presence: PresenceEntry[] | undefined, now = Date.now()): boolean {
  if (!presence || !device.gatewayDevice) return false;
  // A closed connection's entry lingers for minutes, marked `disconnect`.
  const live = presence.filter((entry) => entry && typeof entry === "object" && entry.reason !== "disconnect");
  const stamp = (entry: PresenceEntry) => typeof entry.connectionLastActivityAt === "number" ? entry.connectionLastActivityAt : undefined;
  // An app too old to stamp counts as used now while it shows a chat, here or elsewhere alike.
  const used = (entry: PresenceEntry) => stamp(entry) ?? ((entry.watchedSessions?.length ?? 0) > 0 ? Infinity : -Infinity);
  const theirs = (entry: PresenceEntry) => (!device.devices || device.devices.includes(entry.deviceId!))
    && !(device.person && entry.user?.id && entry.user.id !== device.person);
  // This device's own last use counts after its connection closed: an iPhone left a moment ago is
  // still the one used last, and an older Mac, seeing it gone, already stayed quiet.
  const here = Math.max(-Infinity, ...presence.filter((entry) => entry && typeof entry === "object" && entry.deviceId === device.gatewayDevice).map(used));
  const elsewhere = Math.max(-Infinity, ...live.filter((entry) => MOONSTONE_APPS.has(entry.clientId ?? "") && !!entry.deviceId && entry.deviceId !== device.gatewayDevice
    && theirs(entry)).map(used));
  return elsewhere > now - IN_USE_MS && elsewhere > here + MARGIN_MS;
}

/** What one device gets while another is the one in use: a reply goes out as a silent refresh, as in
 * a muted chat; its app still reads the reply in the background and marks the chat unread. The
 * device used most recently keeps the alert, so of two devices in use, one alerts. Anything but a
 * reply goes as it is: an approval or a question waits instead (`requestHoldMs`), and a failed task
 * alerts as ever. */
/** The device as "in use elsewhere" judges it: its person's own devices count only once the gateway is
 * shared, so alone, a device of theirs on a build that doesn't sync its id still quiets the others. */
export function quietingDevices<T extends { devices?: string[] }>(device: T, shared: boolean): T {
  return shared ? device : { ...device, devices: undefined };
}

export function whileInUseElsewhere(message: Message, device: { gatewayDevice?: string; person?: string; devices?: string[] }, presence: PresenceEntry[] | undefined, now = Date.now()): Message {
  if (message.kind !== "reply" || message.test || !presence || !device.gatewayDevice) return message;
  return inUseElsewhere(device, presence, now)
    ? { v: 2, kind: "refresh", sessionKey: message.sessionKey, agentId: message.agentId }
    : { ...message, chosen: true };
}

/** How long an approval or a question waits for the device in use to answer it before it alerts
 * the others: a minute, or a third of the time it has left when it expires sooner (a plugin's
 * permission request lasts two minutes, a command's thirty). */
export function requestHoldMs(expiresAtMs: number | undefined, now = Date.now()): number {
  const left = typeof expiresAtMs === "number" ? Math.max(0, expiresAtMs - now) : Infinity;
  return Math.min(REQUEST_HOLD_MS, Math.floor(left / 3));
}

/** Only a device that opted out skips a channel's request. Match the request's own session key,
 * including for a helper that inherited its parent's channel (PROTOCOL.md, Requests from other channels). */
export function shouldSendRequest(message: RoutedMessage, device: { otherChannels?: boolean; followed?: string[] }): boolean {
  if (!message.askedIn || message.test || device.otherChannels !== false) return true;
  return !!message.sessionKey && device.followed?.includes(message.sessionKey) === true;
}

/** What one device gets: a reply in a chat it muted goes out as a silent refresh, so its app still
 * reads the reply and marks the chat unread without a sound or a banner. `muted` maps a session key
 * to when its mute ends, in epoch ms, or 0 for until unmuted. */
export function forDevice(message: Message, muted: Record<string, number> | undefined, now = Date.now()): Message {
  if (message.kind !== "reply" || !message.sessionKey || !muted || message.test) return message;
  const host = hostKey(message.sessionKey);
  const until = muted[message.sessionKey] ?? (host ? muted[host] : undefined);
  if (until === undefined || (until !== 0 && until <= now)) return message;
  return { v: 2, kind: "refresh", sessionKey: message.sessionKey, agentId: message.agentId };
}

// People. On a gateway paired by setup codes everyone is the one Owner, so the app tells its people
// apart by an id their iCloud keeps, which every chat it starts carries in its key
// (PROTOCOL.md, People).

const PERSON = /^[0-9a-f]{8}$/u;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/u;
/** A chat an agent opened, or the Control UI started: it names no person, but may name its parent. */
const OPENED = /^agent:[^:]+:dashboard:/u;

/** The chat a session shows in: a guest's host, else itself. */
export const chatOf = (sessionKey: string) => hostKey(sessionKey) ?? sessionKey;

/** A chat of the app's own or one an agent opened, a guest's session in either included. */
export const isChat = (sessionKey: string | undefined): sessionKey is string => !!sessionKey && (MAIN.test(sessionKey) || CHAT.test(sessionKey));

/** Whether a session's parent (`spawnedBy`) decides whose it is: a chat an agent opened, or a session
 * that's no chat at all, such as a helper asking for approval on its parent chat's behalf. A chat the
 * app started names its person, or nobody, by its own key. */
export const takesParent = (sessionKey: string) => OPENED.test(sessionKey) || !isChat(sessionKey);

/** The person whose chat this is: `moonstone-main-<id>` for their main chat (`ios-native-main-<id>`
 * before it), `moonstone-app-<id>-<uuid>` for any other they started. A chat from before people
 * (`moonstone-app-<uuid>`, `ios-native-<uuid>`, `ios-native-main`) names nobody: a uuid's first group
 * is eight hex digits too, so only a uuid after the id counts. */
export function chatPerson(sessionKey: string): string | undefined {
  const chat = chatOf(sessionKey);
  const person = chat.match(MAIN)?.[2];
  if (person) return person;
  const main = chat.match(/^agent:[^:]+:ios-native-main-(.*)$/u)?.[1];
  if (main !== undefined) return PERSON.test(main) ? main : undefined;
  const rest = chat.match(/^agent:[^:]+:moonstone-app-([^:]*)$/u)?.[1];
  if (!rest) return undefined;
  const id = rest.slice(0, 8);
  return rest[8] === "-" && PERSON.test(id) && UUID.test(rest.slice(9)) ? id : undefined;
}

/** The automation a cron session runs for: its job's id. */
export function cronJob(sessionKey: string | undefined): string | undefined {
  return sessionKey?.match(/^agent:[^:]+:cron:([^:]+)(?::run:[^:]+)?$/u)?.[1];
}

/** Whether a device named a job among its chats (`agent:<id>:cron:<job>`). By the job's id alone: ids
 * are the gateway's, unique across agents, and a job's agent can be read two ways (`agentId`,
 * `effectiveAgentId`). */
export const namesJob = (device: Audience, job: string) => !!device.chats?.some((key) => key.endsWith(`:cron:${job}`) && cronJob(key) === job);

export type Audience = { person?: string; people?: string[]; chats?: string[]; shared?: boolean };

/** Whether this device's app tells its person apart. One from before people, or one whose person the
 * gateway itself knows (it decides who sees what there), gets everything, as before. */
const sortsByPerson = (device: Audience): device is Audience & { people: string[] } => !!device.people && !gatewayPerson(device.person);

/** Whether a device's person is in a chat: theirs by its key, or one they joined. `lineage` is the
 * chat, then the chat each opened one came from, as far as they were looked up: a chat an agent
 * opened is whoever's chat it was opened from. A chat naming someone is theirs even on a gateway that
 * doesn't count as `shared`: someone else's id is proof they exist, on a Mac that registers nothing,
 * say. One naming nobody is everyone's until the gateway is shared. */
export function inChat(device: Audience, lineage: string[], shared = true): boolean {
  if (!sortsByPerson(device)) return true;
  for (const key of lineage) {
    if (device.chats?.includes(key)) return true;
    const person = chatPerson(key);
    if (person) return device.people.includes(person);
  }
  return !shared;
}

/** The chat an automation posts to, when it's one of the app's: as the gateway routes the job's own
 * events, its owner's session, else the session it targets, else the one it was made in, which an
 * automation made in Moonstone always has (`sessionTarget: "current"`). `job` is as `cron.get` gives it. */
export function jobChat(job: any): string | undefined {
  if (!job || typeof job !== "object") return undefined;
  const target = typeof job.sessionTarget === "string" && job.sessionTarget.startsWith("session:") ? job.sessionTarget.slice(8) : undefined;
  const key = [job.owner?.sessionKey, target, job.sessionKey].find((value) => typeof value === "string" && value.trim());
  return isChat(key?.trim()) ? chatOf(key!.trim()) : undefined;
}

/** Whether a device gets an automation's alert. One that posts to a chat alerts that chat's people
 * (`lineage`, as `inChat` takes it), and whoever made or changed it in the app. One with no chat
 * alerts whoever made or changed it in the app, or everyone when nobody did (`followed` false: an
 * agent or the CLI made it), so no failure goes unseen. */
export function inJob(device: Audience, job: string, followed: boolean, lineage?: string[], shared = true): boolean {
  if (!sortsByPerson(device) || namesJob(device, job)) return true;
  return lineage ? inChat(device, lineage, shared) : !shared || !followed;
}

/** Whose a message is: a chat's; a session's whose parents may lead to a chat (a helper's request); an
 * automation's; or nobody's (everyone gets it, as before). */
export type Belongs = { chat: string } | { session: string } | { job: string } | undefined;

export function belongs(message: Message): Belongs {
  if (message.test) return undefined;
  if (message.kind === "task-failed") return message.jobId ? { job: message.jobId } : undefined;
  if (message.kind !== "reply" && message.kind !== "approval" && message.kind !== "question") return undefined;
  if (isChat(message.sessionKey)) return { chat: chatOf(message.sessionKey) };
  if (message.kind === "reply" || !message.sessionKey?.startsWith("agent:")) return undefined;
  const job = cronJob(message.sessionKey);
  return job ? { job } : { session: message.sessionKey };
}

/** The part of a session's lineage that decides whose it is: from its first chat on. None when its
 * parents lead to no chat (the agent's main session, a channel's, a helper of one): everyone's. */
export function chatLineage(lineage: string[]): string[] | undefined {
  const first = lineage.findIndex(isChat);
  return first < 0 ? undefined : lineage.slice(first);
}

/** A message's audience, resolved: the lineage of its chat, or its automation with whether any device
 * named it and the lineage of the chat it posts to. `unknown`: the job couldn't be read, so whether it
 * has a chat isn't known. */
export type Resolved = { chat: string[] } | { job: string; followed: boolean; chat?: string[]; unknown?: boolean } | undefined;

/** Whether people share this gateway: a device says its app has seen someone else here (`shared`), or
 * the devices name two people or more. Two registrations whose `people` overlap at all are one person
 * (a device that knows an earlier id beside the current one, and one that knows only the earlier),
 * so it counts groups of overlapping ids. Alone, a person gets every alert for chats naming nobody. */
export function isShared(devices: Audience[]): boolean {
  if (devices.some((device) => device.shared === true)) return true;
  const groups: Set<string>[] = [];
  for (const device of devices) {
    if (!device.people?.length) continue;
    const ids = new Set(device.people);
    for (let i = groups.length - 1; i >= 0; i--) {
      if (![...groups[i]].some((id) => ids.has(id))) continue;
      for (const id of groups[i]) ids.add(id);
      groups.splice(i, 1);
    }
    groups.push(ids);
  }
  return groups.length >= 2;
}

/** An audience judged against the devices as registered now: whether any of them named the job. */
export function judgeAgainst(audience: Resolved, devices: Audience[]): Resolved {
  if (!audience || !("job" in audience)) return audience;
  return { ...audience, followed: devices.some((device) => !!device.people && namesJob(device, audience.job)) };
}

/** Whether a device gets a message, on a gateway `shared` or not. An automation that couldn't be read
 * reaches everyone: a lost failure costs more than one too many. */
export function reaches(device: Audience, audience: Resolved, shared: boolean): boolean {
  if (!audience) return true;
  // A job's audience carries the chat it posts to too: it's judged as a job.
  if (!("job" in audience)) return inChat(device, audience.chat, shared);
  if (audience.unknown) return true;
  return inJob(device, audience.job, audience.followed, audience.chat, shared);
}
