import type { AnyAgentTool, OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";
import { existsSync, readFileSync } from "node:fs";
import { isAppNode } from "./device-tools.ts";
import { isAtLeast } from "./version.ts";

// What agents read when the person asks what they can do in Moonstone: plugins/guide.md, shipped with
// the plugin so it changes with each build that installs it, not with app code. Two candidates,
// since this file runs from openclaw/ in tests and from openclaw/dist/ once installed; both point
// at the plugin's root. Read on each call, so an edit on a dev gateway shows without a restart.
const candidates = [new URL("../guide.md", import.meta.url), new URL("../../guide.md", import.meta.url)];

export const guideToolName = "moonstone_guide";

export const guideDescription = "Reference for Moonstone (the iPhone, iPad and Mac app the person is chatting with you in): features, where settings live (calls, voice, reading aloud, voice notes, notifications, models, permissions, appearance, widgets, connectors), and in-app links. Always call this before answering any question about Moonstone, its features, where to find or change an app setting (such as call voice, notifications, or connecting a service), what you can do here or on their device (reminders, events, contacts, alarms, Health), before telling them something can't be shown or done here, when a note or skill of yours is written for another chat app such as Telegram, before handing the person your browser, when you're asked to use the computer or its screen and the `computer` tool is missing or fails, when they want to see or use that screen themselves, or when the user wants a service or capability you have no tools for.";

/** The first OpenClaw whose agents add an online service and start its sign-in from a chat (the
 * `openclaw` tool's `connectMcpServer`, a server's `connect` tool), which the guide's Connectors
 * section sends them to instead of Settings. From 2026.12.6 the sign-in reaches the app as a button
 * (`details.mcpConnect`); before it the tool's result has only a link, which the guide has them pass on. */
const CHAT_CONNECT_VERSION = [2026, 12, 1] as const;

/** The first OpenClaw whose `ask_user` takes `requiredAction`, which the app opens as the agent's
 * browser with Control. Before it the call is refused, so the guide has agents say an update
 * is needed instead (DEV-1136). */
const BROWSER_HANDOFF_VERSION = [2026, 11, 10] as const;

export function readGuide(): string {
  const file = candidates.find(url => existsSync(url));
  if (!file) throw new Error("The Moonstone guide is missing from this plugin. Reinstall the Moonstone Plugin.");
  return readFileSync(file, "utf8");
}

/** Drops one `## <heading>` section (to the next `#`/`##` heading) so each plugin serves only its
 * own backend automatically without asking the model for a parameter. */
export function stripSection(markdown: string, heading: string): string {
  const lines = markdown.replace(/\r\n/gu, "\n").split("\n");
  const out: string[] = [];
  let skipping = false;
  let fence: string | null = null;
  for (const line of lines) {
    if (fence) {
      if (new RegExp(`^ {0,3}${fence[0]}{${fence.length},}\\s*$`, "u").test(line)) fence = null;
    } else {
      const open = /^ {0,3}(`{3,}|~{3,})(.*)$/u.exec(line);
      if (open && (open[1][0] === "~" || !open[2].includes("`"))) fence = open[1];
    }
    if (!fence && /^#{1,2} /u.test(line)) {
      const wasSkipping = skipping;
      skipping = line.trimEnd() === `## ${heading}`;
      if (skipping) {
        // Keep one blank line between surrounding sections once the removed section is gone.
        while (out.length && out[out.length - 1] === "") out.pop();
        continue;
      }
      if (wasSkipping && out.length && out[out.length - 1] !== "") out.push("");
    }
    if (!skipping) out.push(line);
  }
  return out.join("\n").trimEnd();
}

/** The guide, then what's true on this gateway right now: which Moonstone devices share with agents. */
export function registerGuideTool(api: Pick<OpenClawPluginApi, "registerTool" | "runtime">, version: string): void {
  api.registerTool(() => [{
    name: guideToolName, label: guideToolName, description: guideDescription,
    // Keep the guide directly model-visible under OpenClaw's Tool Search and Codex deferral so
    // any agent sees it when asked about Moonstone settings or features (DEV-1086).
    catalogMode: "direct-only",
    parameters: { type: "object", properties: {}, additionalProperties: false } as AnyAgentTool["parameters"],
    async execute() {
      const openclaw = api.runtime?.version;
      const lines = [`- OpenClaw${typeof openclaw === "string" ? ` ${openclaw}` : ""}, with the Moonstone Plugin ${version}.`];
      lines.push(isAtLeast(openclaw, CHAT_CONNECT_VERSION)
        ? "- It connects online services in a chat, with OpenClaw's own tools."
        : `- It connects online services only through Settings › your gateway › Connectors: OpenClaw ${CHAT_CONNECT_VERSION.join(".")} and later connect them in a chat.`);
      lines.push(isAtLeast(openclaw, BROWSER_HANDOFF_VERSION)
        ? "- It hands your browser to the person with `ask_user`'s `requiredAction`."
        : `- It can't hand over your browser: \`ask_user\` takes \`requiredAction\` from OpenClaw ${BROWSER_HANDOFF_VERSION.join(".")}.`);
      // `desktop.host.enabled`, which the app turns on for them from the same link.
      const shares = (api.runtime?.config?.current?.() as { desktop?: { host?: { enabled?: boolean } } } | undefined)?.desktop?.host?.enabled === true;
      lines.push(shares
        ? "- This computer shares its screen with them: `[Watch my screen](moonstone://screen)` opens it."
        : "- This computer doesn't share its screen with them yet: `[Watch my screen](moonstone://screen)` offers to turn that on.");
      try {
        const { nodes } = await api.runtime.nodes.list({ connected: true });
        const sharing = nodes.filter(node => isAppNode(node as Parameters<typeof isAppNode>[0]))
          .map(node => (node as { deviceFamily?: string }).deviceFamily ?? node.displayName ?? "a device");
        lines.push(sharing.length ? `- Sharing with agents right now: ${sharing.join(", ")}.` : "- No Moonstone device is connected to share with agents right now. An iPhone or iPad is only while Moonstone is open on it, so this alone doesn't mean sharing is off.");
      } catch {
        // The guide still answers without the live line.
      }
      const text = `${stripSection(readGuide(), "Hermes")}\n\n## On this gateway\n\n${lines.join("\n")}\n`;
      return { content: [{ type: "text", text }], details: { version } };
    },
  }], { names: [guideToolName] });
}
