// moonstone_request_permissions: the agent asks the person to widen its chat's permission mode, and the
// app shows the ask as a card in the chat whose Switch changes the mode and tells the agent to carry on.
// The tool changes nothing itself: only the person can, from the card or the model menu. Untold, an
// agent held back sends the person to the Control UI, when the switch sits in the chat. What a mode
// holds back on 2026.11.10 (session-permission-exec-mode, core-coding-tools): Read only denies exec and
// drops write and edit, every mode but Full access keeps file tools to the workspace, Ask me and
// Auto-review gate commands. Plugin tools, this one included, stay in every mode. Owner-only tools
// (automations among them) answer to who started the turn instead, which no mode changes.
// See README.md, "Permissions".
import type { AnyAgentTool, OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";

export const permissionsToolName = "moonstone_request_permissions";

/** The modes an agent may ask for, OpenClaw's session `permissionMode` values, widest last. Read only
 * narrows, so nobody asks for it. */
export const requestableModes = ["guarded", "workspace", "full"] as const;
export type RequestableMode = (typeof requestableModes)[number];
export type PermissionAsk = { mode: RequestableMode; reason: string };

/** As Moonstone and OpenClaw's Control UI name them. */
export const modeNames: Record<RequestableMode, string> = { guarded: "Ask me", workspace: "Auto-review", full: "Full access" };

export const reasonLimit = 200;

export const permissionsDescription = "Asks the person to change this chat's permissions in Moonstone, the app they're chatting with you in. "
  + "Each Moonstone chat has its own permission mode, which they switch in a tap: Read only, Ask me, Auto-review or Full access. "
  + "Call it when this chat's mode stops something they asked for: a command denied (\"exec denied ... security=deny\", \"Exec denied by auto-review\"), "
  + "file edits or writes missing or held to the workspace, or approvals that keep stopping the work. "
  + "Moonstone shows your ask as a card with a Switch button; never send them to the Control UI or a settings page for this instead. "
  + "Not for a refusal that asks for the owner or a Control UI administrator (automations, sessions, gateway settings): that's about who started the turn, which no mode changes. "
  + "Ask for the narrowest mode that does the job, and only when you need it now.";

const parameters = {
  type: "object",
  properties: {
    mode: {
      type: "string", enum: [...requestableModes],
      description: "guarded (Ask me): the person approves each new command. workspace (Auto-review): a reviewer model approves safe commands. full (Full access): runs anything without asking.",
    },
    reason: {
      type: "string", maxLength: reasonLimit,
      description: "What you'll do once it's switched, in one or two short sentences to the person: \"To check the automation's last run and retry it.\"",
    },
  },
  required: ["mode", "reason"],
  additionalProperties: false,
} as AnyAgentTool["parameters"];

const oneParagraph = (text: string) => text.replace(/[\p{C}\s]+/gu, " ").trim();

/** The ask the agent wrote, checked, or what it has to fix. */
export function parseAsk(params: Record<string, unknown>): PermissionAsk | string {
  const { mode, reason } = params;
  if (typeof mode !== "string" || !(requestableModes as readonly string[]).includes(mode)) return `mode must be one of ${requestableModes.join(", ")}.`;
  if (typeof reason !== "string" || !oneParagraph(reason)) return "Write the reason: what you'll do once it's switched.";
  const ask: PermissionAsk = { mode: mode as RequestableMode, reason: oneParagraph(reason) };
  if (ask.reason.length > reasonLimit) return `Shorten the reason to ${reasonLimit} characters.`;
  return ask;
}

/** What the agent hears once the card is up: nothing changed yet, the person switches. */
export const askShown = (ask: PermissionAsk) => `The person sees a card in this chat asking to switch it to ${modeNames[ask.mode]}, with your reason and a Switch button. `
  + "Nothing has changed yet. End your reply now, in a line or two: say what you'll do once they switch, without repeating the card or naming another app or page. "
  + `When they switch, a message from them says so, and you carry on under ${modeNames[ask.mode]}. If they don't, do what you can without it. `
  + "If you're reaching them outside Moonstone (a channel such as Telegram), no card shows and Moonstone can't change that conversation's permissions: tell them what's blocked instead.";

/** The tool. It only checks the ask: the app draws the card from the call's own arguments. */
export function registerPermissions(api: Pick<OpenClawPluginApi, "registerTool">): void {
  api.registerTool(() => [{
    name: permissionsToolName, label: permissionsToolName, description: permissionsDescription, parameters,
    async execute(_toolCallId: string, args: Record<string, unknown>) {
      const ask = parseAsk(args ?? {});
      if (typeof ask === "string") throw new Error(ask);
      return { content: [{ type: "text", text: askShown(ask) }], details: { shown: true } };
    },
  } as AnyAgentTool], { names: [permissionsToolName] });
}
