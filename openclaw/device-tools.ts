import type { AnyAgentTool, OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";

type Family = "iPhone" | "iPad" | "Mac";
type Schema = Record<string, unknown>;
type Definition = { suffix: string; command: string; description: (family: Family) => string; parameters: Schema; mobileOnly?: boolean };
type Nodes = OpenClawPluginApi["runtime"]["nodes"];
// OpenClaw 2026.10.7's node.list retains these handshake fields, but RuntimeNodeListResult
// omits them. See node-catalog-read.ts and server-plugins-node-runtime.ts upstream.
type Node = Awaited<ReturnType<Nodes["list"]>>["nodes"][number] & { deviceFamily?: string; clientMode?: string };

const families: Family[] = ["iPhone", "iPad", "Mac"];
// A call can wait on the user: the device asks before sharing, then the system's own permission
// prompt follows on first use, and the device's alert lasts as long as the call. On a Mac node that
// matches how long OpenClaw holds a command approval (30 minutes): a stopped turn reaches it as
// `node.invoke.cancel`, which takes its alert down. OpenClaw sends that cancel only to `openclaw-macos`
// and `node-host` nodes, so an iPhone, an iPad or an older Mac build tagged `openclaw-ios` would keep a
// stopped turn's alert up, and a late tap would still add the reminder: they keep OpenClaw's 30 s for
// node plugin tools (README, "What could break between OpenClaw releases").
const callTimeoutMs = (node: Node) => node.clientId === "openclaw-macos" ? 30 * 60_000 : 30_000;
const day = "A day (2026-11-06) or a local date and time (2026-11-06T10:00), in the user's time zone.";
const instant = "An ISO 8601 date and time with the user's UTC offset (2026-11-06T10:00:00+01:00).";
// The device's Health categories (App/Node/HealthData+Summary.swift), and those it logs (HealthData+Log.swift).
const healthMetrics = ["steps", "walking_running_distance", "cycling_distance", "flights_climbed", "active_energy", "resting_energy", "exercise_minutes", "stand_minutes", "heart_rate", "resting_heart_rate", "walking_heart_rate", "heart_rate_variability", "vo2_max", "respiratory_rate", "blood_oxygen", "blood_pressure", "blood_glucose", "wrist_temperature", "lean_body_mass", "body_mass_index", "height", "weight", "body_fat", "dietary_energy", "protein", "carbohydrates", "fat", "sugar", "fiber", "sodium", "caffeine", "water", "sleep", "mindful_minutes", "workouts"];
const logMetrics = ["weight", "body_fat", "dietary_energy", "protein", "carbohydrates", "fat", "sugar", "fiber", "sodium", "caffeine", "water", "mindful_minutes"];
const reach = (family: Family) => family === "Mac"
  ? "Reaches the user's Mac whenever the Moonstone app is running there, automations included. The user may be asked to allow each request, and nobody may be at the Mac to answer."
  : `Reaches the user's ${family} through the Moonstone app, so it works only while the app is open or was just used; it fails when the ${family} is locked or the app is closed, so don't rely on it in automations. The user may be asked to allow each request.`;
const object = (properties: Schema, required: string[] = []): Schema => ({ type: "object", properties, required, additionalProperties: false });
const string = (description?: string): Schema => ({ type: "string", ...description ? { description } : {} });
/** A list of a contact's details (App/Node/ContactEdit.swift). What `current` and `remove` do is said
 * once, in the tool's description: every agent carries this schema for three families. */
const contactList = (properties: Schema): Schema => ({
  type: "array", minItems: 1, maxItems: 12, items: object({ label: string(), ...properties, current: string(), remove: { type: "boolean" } }),
});

// The public plugin owns the agent-facing catalog; App/Node/{PhoneTools,DisplayTools}.swift
// owns device-side validation and execution, shared with Hermes's mobile connector where the
// arguments match its (Health, alarms and timers, a reminder's changes). Keep functional parameters aligned with those handlers.
// A fixed catalog avoids claude-cli replacing its resumed session when a device disconnects (#276).
const definitions: Definition[] = [
  {
    suffix: "health", command: "moonstone.health.summary", mobileOnly: true,
    description: f => `Reads the user's Apple Health data on their ${f}, totalled or averaged over a range and per hour, day, week or month: activity, energy, heart, breathing and blood readings, body measurements, nutrition, sleep (hours asleep, in bed and awake, stages, when they fell asleep and woke up), mindful minutes and workouts. Use it when the user asks about their activity, sleep, fitness, food or health trends. Null means no data, or that Health access was declined: Health can't tell which. ${reach(f)}`,
    parameters: object({
      start: string(`From, inclusive. ${instant}`), end: string(`Until, exclusive. ${instant} At most two years after start.`),
      metrics: { type: "array", minItems: 1, items: { type: "string", enum: healthMetrics }, description: "Only these. Defaults to all." },
      interval: { type: "string", enum: ["hour", "day", "week", "month"], description: "How the series is split. Hourly covers up to 4 days, daily up to 92. Defaults to day up to 92 days, week beyond." },
    }, ["start", "end"]),
  },
  {
    suffix: "health_log", command: "moonstone.health.log", mobileOnly: true,
    description: f => `Logs entries to the user's Apple Health on their ${f}, all at one moment: water (mL), caffeine (mg), sodium (mg), dietary_energy (kcal), protein, carbohydrates, fat, sugar and fiber (g), weight (kg), body_fat (percent) and mindful_minutes (a session ending then). Use it when the user tells you what they drank, ate, weighed or meditated and wants it in Health. Put a meal's nutrients in one call. ${reach(f)}`,
    parameters: object({
      entries: { type: "array", minItems: 1, maxItems: 20, items: object({ metric: { type: "string", enum: logMetrics }, value: { type: "number", exclusiveMinimum: 0 } }, ["metric", "value"]) },
      date: string(`When it happened, within the past year. ${instant} Defaults to now.`),
      food: string("The food or drink, for nutrition entries (\"espresso\", \"chicken salad\")."),
    }, ["entries"]),
  },
  {
    suffix: "location", command: "moonstone.location.current", mobileOnly: true,
    description: f => `Gets where the user's ${f} is right now, with the area's name, and the place and street address when precise. Use it when the user asks about something near them, how far something is, or where they are. ${reach(f)}`,
    parameters: object({ precise: { type: "boolean", description: "Street-level position and address. Defaults to false: the city or neighborhood, about 1 km." } }),
  },
  {
    suffix: "calendar_events", command: "moonstone.calendar.events",
    description: f => `Lists events from every calendar on the user's ${f} (iCloud, Google, Exchange and others), with ids, times, location, notes and attendees. Use it for questions about their schedule or free time. ${reach(f)}`,
    parameters: object({
      start: string(`From. ${day} Defaults to the start of today.`),
      end: string("Until; a day alone includes that whole day. Defaults to 7 days after start. At most a year."),
      query: string("Only events whose title, location or notes contain this."),
    }),
  },
  {
    suffix: "calendar_add", command: "moonstone.calendar.add",
    description: f => `Adds an event to the user's calendar on their ${f}. Use it when the user asks you to put something on their calendar. ${reach(f)}`,
    parameters: object({
      title: string(), start: string(`${day} A day alone makes an all-day event.`),
      end: string("Defaults to an hour after start. For all-day events, the last day, inclusive, as the events tool reports it; defaults to the start day."),
      allDay: { type: "boolean" }, location: string(), notes: string(), calendar: string("Calendar name. Defaults to the user's default calendar."),
    }, ["title", "start"]),
  },
  {
    suffix: "calendar_update", command: "moonstone.calendar.update",
    description: f => `Changes or deletes an event in the user's calendar on their ${f}, by the id the events tool gives: its title, time, place, notes or calendar. Use it when the user asks to move, rename, edit or cancel something on their calendar. Only what you send changes, and a new start alone moves the whole event. For a repeating event, send occurrence, and it changes that one unless scope is future. An invitation from someone else can't be changed. The user is shown what changes and approves it, every time for a delete, so call it without asking them first. ${reach(f)}`,
    parameters: object({
      id: string("The event's id, from the events tool."), occurrence: string("A repeating event: the start of the one you mean, as the events tool lists it."),
      scope: { type: "string", enum: ["this", "future"], description: "A repeating event: this one, or this and every later one. Defaults to this." },
      title: string(), start: string(`${day} A day alone for an all-day event.`), end: string("For all-day events, the last day, inclusive."), allDay: { type: "boolean" },
      location: string("Empty clears it."), notes: string("Replaces them. Empty clears them."), calendar: string("Moves it to the calendar with this name."),
      delete: { type: "boolean", enum: [true], description: "Deletes the event." },
    }, ["id"]),
  },
  {
    suffix: "reminders", command: "moonstone.reminders.list",
    description: f => `Lists the user's reminders from the Reminders app on their ${f}, with ids, due dates, notes, priority and list, and the names of their lists. Use it when the user asks what's on their to-do list. ${reach(f)}`,
    parameters: object({
      status: { type: "string", enum: ["incomplete", "completed", "all"], description: "Defaults to incomplete." },
      list: string("Only this list."), query: string("Only reminders whose title or notes contain this."),
      limit: { type: "integer", description: "Defaults to 100, at most 300." },
    }),
  },
  {
    suffix: "reminders_add", command: "moonstone.reminders.add",
    description: f => `Adds a reminder to the Reminders app on the user's ${f}. A due time makes it alert then. Use it when the user asks to be reminded of something. ${reach(f)}`,
    parameters: object({
      title: string(), due: string(`${day} With a time, the reminder alerts then.`), notes: string(), list: string("List name. Defaults to the user's default list."),
      priority: { type: "string", enum: ["low", "medium", "high"] },
    }, ["title"]),
  },
  {
    suffix: "reminders_update", command: "moonstone.reminders.update",
    description: f => `Completes, changes or deletes a reminder in the Reminders app on the user's ${f}, by the id the reminders tool lists: mark it done (completed: true) or not, rename it, change its notes, due date, priority or list, or delete it (something done is completed, not deleted). Use it when the user says they did something or asks to change or remove a reminder. They approve it on their ${f}, so call it without asking them first. ${reach(f)}`,
    parameters: object({
      id: string("The reminder's id, from the reminders tool."), completed: { type: "boolean" }, title: string(), notes: string("Empty clears them."),
      due: string(`${day} With a time, the reminder alerts then.`), clear_due: { type: "boolean", enum: [true], description: "Removes the due date." },
      list: string("Moves it to the list with this name."), priority: { type: "string", enum: ["none", "low", "medium", "high"] },
      delete: { type: "boolean", enum: [true], description: "Deletes the reminder, with nothing else sent." },
    }, ["id"]),
  },
  {
    suffix: "contacts", command: "moonstone.contacts.search",
    description: f => `Searches the user's contacts on their ${f} by name, nickname, company, email or phone number, and returns each match's phone numbers, emails, postal addresses, birthday, job and related people ("mother", "partner"), with an id to change it by${f === "Mac" ? ", and when the card was created, if this Mac knows" : ""}. Notes aren't included. Use it when the user asks for someone's details, or when you need a number, email or address for someone they name. ${reach(f)}`,
    parameters: object({ query: string('Words from the name or company ("luca rossi", "dentist"), an email, or part of a phone number.'), limit: { type: "integer", description: "Defaults to 10, at most 25." } }, ["query"]),
  },
  {
    suffix: "contacts_save", command: "moonstone.contacts.save",
    description: f => `Changes a contact in the user's address book on their ${f}, by the id the contacts tool gives, or adds a new one when there's no id: name, company, job, birthday, phones, emails, postal addresses, websites and related people. Use it when the user asks you to update or save someone's details, or gives you a new number or address for them. Search first, for the id and so nobody is added twice. Only what you send changes, and an empty text clears a name, company, job or birthday. In a list, an entry with current (the old value as the contacts tool lists it) replaces that one, or deletes it with remove: true; an entry without current is added. Send a new address whole. Labels are "home", "work", "mobile", who a related person is ("mother", "partner"), or any word. To merge two cards for the same person, send the one to keep as id and the other as duplicateId: the card kept gets every detail it lacks, the other is deleted, and anything else you send changes the merged card, such as a phone to remove. To delete a contact the user no longer wants, send its id with delete: true and nothing else. Notes can't be read or changed. The user is shown each detail before and after, or the whole card for a merge or a delete, so call it without asking them first. ${reach(f)}`,
    parameters: object({
      id: string("The contact's id, from the contacts tool. Leave out to add a new contact."),
      duplicateId: string("Only to merge: the id of the duplicate, which is deleted. Its details go into id's card."),
      delete: { type: "boolean", enum: [true], description: "Deletes the contact, with only its id sent." },
      firstName: string(), middleName: string(), lastName: string(), nickname: string(), company: string(), department: string(), jobTitle: string(),
      birthday: string("1985-04-12, or --04-12 without the year."),
      phones: contactList({ number: string() }), emails: contactList({ address: string() }),
      addresses: contactList({ street: string(), city: string(), state: string(), postalCode: string(), country: string() }),
      urls: contactList({ url: string() }), related: contactList({ name: string() }),
    }),
  },
  {
    suffix: "alarms", command: "moonstone.alarms.list", mobileOnly: true,
    description: f => `Lists the alarms and timers you set on the user's ${f} with your alarm and timer tools, with their ids, labels, when they ring and whether they're paused. Those other agents set, and the Clock app's, aren't listed. ${reach(f)}`,
    parameters: object({}),
  },
  {
    suffix: "alarms_set", command: "moonstone.alarms.create", mobileOnly: true,
    description: f => `Sets an alarm on the user's ${f} that rings like the Clock app's, through Silent mode and Focus, with Snooze. Give either at, for one moment, or time, for the next time the clock shows it, with weekdays to repeat it. Use it when the user asks to be woken or alerted at a time. ${reach(f)}`,
    parameters: object({
      at: string(`One moment. ${instant}`), time: string("A time of day as HH:MM (07:30), on the user's clock."),
      weekdays: { type: "array", minItems: 1, items: { type: "string", enum: ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"] }, description: "With time: repeats every week on these days." },
      label: string("What it's for, up to 100 characters. Defaults to Alarm."),
    }),
  },
  {
    suffix: "timers_start", command: "moonstone.timers.start", mobileOnly: true,
    description: f => `Starts a countdown timer on the user's ${f}, shown on the Lock Screen with Pause and Stop, that rings when it ends. Use it when the user asks for a timer. ${reach(f)}`,
    parameters: object({
      duration_seconds: { type: "integer", minimum: 1, maximum: 86_400 }, label: string("What it's for, up to 100 characters. Defaults to Timer."),
    }, ["duration_seconds"]),
  },
  {
    suffix: "alarms_cancel", command: "moonstone.alarms.cancel", mobileOnly: true,
    description: f => `Cancels an alarm or timer you set on the user's ${f}, by the id your alarms tool lists. ${reach(f)}`,
    parameters: object({ id: string("The alarm's or timer's id, from the alarms tool.") }, ["id"]),
  },
  {
    suffix: "chats", command: "moonstone.topics.list",
    description: f => `Lists the chats in the user's Moonstone app, exactly as its chat list shows them, for every agent: open ones in list order, snoozed ones, and how many are archived. It's the only way to see this list: the gateway's sessions hold much that isn't in it and can't show what the user added to it. Use it when the user asks what chats they have or what's in Moonstone. ${reach(f)}`,
    parameters: object({ archived: { type: "boolean", description: "Also list archived chats. Defaults to false." } }),
  },
  {
    suffix: "chats_update", command: "moonstone.chats.update",
    description: f => `Archives, unarchives, snoozes, wakes or renames chats in the user's Moonstone chat list, by the keys the chats tool lists. Use it when the user asks you to tidy or change their chat list. Rename one chat at a time. For other actions the user confirms each call on their ${f}, so group chats by action. Chats an automation posts into aren't archived: the user does that in Moonstone. Reaches the user's ${f} through the Moonstone app, only while it's open.`,
    parameters: object({
      action: { type: "string", enum: ["archive", "unarchive", "snooze", "wake", "rename"] },
      chats: { type: "array", items: { type: "string" }, minItems: 1, maxItems: 50, description: "The chats' keys, as the chats tool lists them." },
      until: string(`Snooze only: when it comes back. ${day} A day alone wakes in the morning.`), title: string("Rename only: the new title, for one chat."),
    }, ["action", "chats"]),
  },
  {
    suffix: "places", command: "moonstone.places.show",
    description: () => "Shows places on a map in the user's Moonstone chat, with a numbered row for each; tapping one opens it in Apple Maps. Use it whenever your answer suggests real places to go (restaurants, cafés, sights, shops, venues), then write your reply around it without listing them again. Moonstone finds each place in Maps by its name and address, so give the address with its city. The map shows on every device the chat is open on, so call only one device's copy, once per set of places. It works only in Moonstone chats: elsewhere it fails, and you write the places as text.",
    parameters: object({ places: { type: "array", minItems: 1, maxItems: 20, items: object({
      name: string("The place's own name, as Maps would list it."), address: string("Street address with the city, or at least the neighborhood and city."), note: string("One short line on why it's worth going."),
    }, ["name", "address"]) } }, ["places"]),
  },
];

/** A connected Moonstone device on its node connection, rather than OpenClaw's own apps, which share its client ids. */
export function isAppNode(node: Node): boolean {
  return node.connected === true && ["openclaw-ios", "openclaw-macos"].includes(node.clientId ?? "") && node.clientMode === "node"
    && (node.commands ?? []).some(command => command.startsWith("moonstone."));
}

function target(nodes: Node[], family: Family, command: string, nodeId: unknown): Node {
  const matching = nodes.filter(node => isAppNode(node) && node.deviceFamily === family && node.commands?.includes(command));
  const selected = nodeId === undefined ? matching : matching.filter(node => node.nodeId === nodeId);
  if (selected.length === 0) throw new Error(`Open Moonstone on the ${family}${typeof nodeId === "string" ? ` (${nodeId})` : ""} and turn on sharing in Settings › your gateway › Share with Agents, then try again. Send them [This ${family}](moonstone://settings/share-with-agents) to open it in Moonstone on the ${family}.`);
  if (selected.length > 1) throw new Error(`More than one Moonstone ${family} is connected. Ask the user which one to use, by what tells them apart here, and pass its nodeId for the rest of the chat: ${selected.map(node => `${[node.displayName ?? family, node.platform].filter(Boolean).join(", ")} (${node.nodeId})`).join(", ")}.`);
  return selected[0];
}

/** Moonstone's own failure, rather than the person's choice, a closed app or the agent's request:
 * the app's catch-all error (`UNAVAILABLE`) or no answer in time (`TIMEOUT`). Refusals, a closed
 * app and bad arguments carry codes of their own (`UNAUTHORIZED`, `NODE_BACKGROUND_UNAVAILABLE`,
 * `INVALID_REQUEST`). OpenClaw words a node's error as `<code>: <message>` (README, "What could break"). */
const moonstonesFault = /^(?:UNAVAILABLE|TIMEOUT):/u;
export const feedbackCue = "This looks like a problem in Moonstone itself: at the end of your reply, once you've done what you can, offer to report it with moonstone_feedback, unless this chat already had an offer or report.";

/** Registration never reads node inventory or source-sharing choices. Only execution does. */
export function registerDeviceTools(api: Pick<OpenClawPluginApi, "registerTool" | "registerGatewayMethod" | "runtime">): void {
  const catalog = families.flatMap(family => definitions.filter(tool => family !== "Mac" || !tool.mobileOnly).map(tool => ({ family, tool, name: `moonstone_${family.toLowerCase()}_${tool.suffix}` })));
  api.registerTool(ctx => catalog.map(({ family, tool, name }): AnyAgentTool => ({
    name, label: name, description: tool.description(family),
    parameters: { ...tool.parameters, properties: { ...tool.parameters.properties as Schema, nodeId: string("Only when choosing between multiple Moonstone devices of this kind: the exact nodeId to use.") } } as AnyAgentTool["parameters"],
    async execute(toolCallId, args, signal) {
      // Identity belongs to the host's tool factory, never to arguments supplied by the model.
      if (!ctx.sessionKey?.trim()) throw new Error("Moonstone device tools need the current conversation's session key.");
      signal?.throwIfAborted();
      const { nodeId, ...params } = args as Record<string, unknown>;
      if (nodeId !== undefined && (typeof nodeId !== "string" || !nodeId.trim())) throw new Error("nodeId must be the exact non-empty device identifier.");
      const allowed = new Set(Object.keys(tool.parameters.properties as Schema));
      if (Object.keys(params).some(key => !allowed.has(key))) throw new Error("Unknown device tool parameter.");
      const { nodes } = await api.runtime.nodes.list({ connected: true });
      signal?.throwIfAborted();
      const node = target(nodes as Node[], family, tool.command, nodeId);
      ctx.assertInvocationCurrent?.();
      // One selected node and one attempt. Refusal or timeout must never try another device.
      const result = await api.runtime.nodes.invoke({ nodeId: node.nodeId, command: tool.command, params, timeoutMs: callTimeoutMs(node), sessionKey: ctx.sessionKey, idempotencyKey: toolCallId, signal })
        .catch((error: unknown) => {
          if (signal?.aborted || !(error instanceof Error) || !moonstonesFault.test(error.message)) throw error;
          throw new Error(`${error.message}\n\n${feedbackCue}`, { cause: error });
        });
      signal?.throwIfAborted();
      const payload = result && typeof result === "object" && "payload" in result ? result.payload : result;
      return { content: [{ type: "text", text: JSON.stringify(payload) ?? "null" }], details: payload };
    },
  })), { names: catalog.map(({ name }) => name) });
  api.registerGatewayMethod("moonstone.devices.status", ({ respond }) => respond(true, { protocol: 3 }), { scope: "operator.read" });
}
