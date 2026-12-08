// moonstone_feedback: the agent drafts feedback about Moonstone as the person would write it, and the app
// shows it as a card in the chat. The tool sends nothing: the card's Send opens Moonstone's own Send
// Feedback with the draft filled in, where the person sees everything a report carries and sends it.
// See README.md, "Feedback about Moonstone".
import type { AnyAgentTool, OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";

export const feedbackToolName = "moonstone_feedback";

export const feedbackKinds = ["bug", "confusing", "request", "praise"] as const;
export type FeedbackKind = (typeof feedbackKinds)[number];
/** Who raised it: the person, asking for it, or the agent, which noticed it and offered. The team
 * files the person's as a tester's feedback and the agent's as an agent report. */
export const feedbackOrigins = ["person", "agent"] as const;
export type FeedbackOrigin = (typeof feedbackOrigins)[number];
export type Draft = { kind: FeedbackKind; from: FeedbackOrigin; title: string; details: string };

/** Each field's limit, short enough to read in one card. */
export const feedbackLimits = { title: 80, details: 400 };

export const feedbackDescription = "Drafts feedback about the Moonstone app for the team that makes it. Moonstone shows the draft as a card, and the person sends it from there. "
  + "When they ask you to report something about Moonstone, draft it right away. "
  + "Otherwise offer it when Moonstone itself let them down: a voice note or photo arrived cut off, "
  + "a Moonstone tool failed, the app broke or confused them, they want something it can't do, or they're annoyed with the app. "
  + "Offer it in one line at the end of your reply, once you've done what you can, even when you're asking them to send something again. "
  + "Never for your own mistakes, the model, the gateway, OpenClaw or another service, never while you still have work to do, "
  + "and at most once a chat: not after an earlier offer or report in it, whatever they answered. "
  + "Set from to person when they asked, or agent when you offered. "
  + "Write one issue as they would, in the first person (\"I held the mic for 40 seconds…\", or \"My agent noticed…\" when you raised it), with everything they told you about it and nothing private: no names (yours included), addresses, or what the chat is about beyond the problem. "
  + "When they want it changed, call this again with the whole revised draft: the newest draft replaces the card.";

const parameters = {
  type: "object",
  properties: {
    kind: { type: "string", enum: [...feedbackKinds], description: "bug: something broke. confusing: the app confused them. request: something it can't do. praise: something they liked." },
    from: { type: "string", enum: [...feedbackOrigins], description: "person: they asked you to report it. agent: you noticed it and offered, and they agreed." },
    title: { type: "string", maxLength: feedbackLimits.title, description: "One line, as a list of issues would show it." },
    details: { type: "string", maxLength: feedbackLimits.details, description: "What they tried, what happened and what they wanted, in a few short sentences, written as them: I, my." },
  },
  required: ["kind", "from", "title", "details"],
  additionalProperties: false,
} as AnyAgentTool["parameters"];

const oneLine = (text: string) => text.replace(/[\p{C}\s]+/gu, " ").trim();
/** Keeps line breaks, drops other control characters, which no card shows. */
const paragraphs = (text: string) => text.replace(/\r\n?/gu, "\n").replace(/[^\P{C}\n]/gu, "").replace(/[ \t]+/gu, " ").replace(/\n{3,}/gu, "\n\n").trim();

/** The draft the agent wrote, checked, or what it has to fix. */
export function parseDraft(params: Record<string, unknown>): Draft | string {
  const { kind, from, title, details } = params;
  if (typeof kind !== "string" || !(feedbackKinds as readonly string[]).includes(kind)) return `kind must be one of ${feedbackKinds.join(", ")}.`;
  if (typeof from !== "string" || !(feedbackOrigins as readonly string[]).includes(from)) return "from must be person (they asked you to report it) or agent (you noticed it and offered).";
  if (typeof title !== "string" || !oneLine(title)) return "Write a one-line title.";
  if (typeof details !== "string" || !paragraphs(details)) return "Write the details: what they tried, what happened, what they wanted.";
  const draft: Draft = { kind: kind as FeedbackKind, from: from as FeedbackOrigin, title: oneLine(title), details: paragraphs(details) };
  if (draft.title.length > feedbackLimits.title) return `Shorten the title to ${feedbackLimits.title} characters.`;
  if (draft.details.length > feedbackLimits.details) return `Shorten the details to ${feedbackLimits.details} characters.`;
  return draft;
}

/** The draft as Send Feedback opens with it. */
export function draftText(draft: Draft): string {
  return `${draft.title}\n\n${draft.details}`;
}

/** Opens Send Feedback in Moonstone with the draft filled in, for a person the agent reaches outside
 * Moonstone's chats (a channel), where no card shows. Parentheses encoded too, which
 * `encodeURIComponent` leaves: one would end a Markdown link early. */
export const sendFeedbackLink = (draft: Draft) => `moonstone://feedback?text=${encodeURIComponent(draftText(draft)).replace(/[()]/gu, c => c === "(" ? "%28" : "%29")}`;

/** What the agent hears once the card is up: nothing went, the person sends it. */
export const draftShown = (draft: Draft) => "The person sees your draft as a card in this chat, with Send and Cancel. "
  + "Send opens Moonstone's Send Feedback with it filled in, where they check it and send it themselves, so never say it was sent. "
  + "Tell them in a few words to check it and tap Send, then go back to what you were doing. "
  + "If they want changes, call moonstone_feedback again with the whole revised draft. "
  + `If you're reaching them outside Moonstone (a channel such as Telegram), no card shows: give them this link instead, which opens Send Feedback with the draft. [Send Feedback](${sendFeedbackLink(draft)})`;

/** The tool. It only checks the draft: the app draws the card from the call's own arguments. */
export function registerFeedback(api: Pick<OpenClawPluginApi, "registerTool">): void {
  api.registerTool(() => [{
    name: feedbackToolName, label: feedbackToolName, description: feedbackDescription, parameters,
    async execute(_toolCallId: string, args: Record<string, unknown>) {
      const draft = parseDraft(args ?? {});
      if (typeof draft === "string") throw new Error(draft);
      return { content: [{ type: "text", text: draftShown(draft) }], details: { shown: true } };
    },
  } as AnyAgentTool], { names: [feedbackToolName] });
}
