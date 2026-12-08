// Reads the gateway's runtime config in-process. See README.md, "What could break between OpenClaw releases".
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";

type Entry = { type?: string; provider?: string; model?: string; command?: string; capabilities?: string[] };
export type VoiceNotesMedia = {
  audio: { enabled?: boolean; preferredModel?: string; models: Entry[] };
  models: Entry[];
};

const text = (value: unknown, limit = 200): string | undefined =>
  typeof value === "string" && value.trim() && value.length <= limit ? value : undefined;

const fileName = (path: string): string => path.split(/[\\/]/u).pop() ?? path;

// A preference names an entry as `provider/model`, a bare model, `provider:<id>` or
// `cli:<command>`, whose command can be a full path: that keeps only its file name.
function preference(value: unknown): string | undefined {
  const named = text(value, 4096);
  if (!named) return undefined;
  return text(named.startsWith("cli:") ? `cli:${fileName(named.slice(4))}` : named);
}

// Which transcriber an entry is, never how it reaches it: no keys, headers, URLs, arguments or
// prompts, and a command only by its file name.
function entry(value: unknown): Entry | undefined {
  if (!value || typeof value !== "object") return undefined;
  const raw = value as Record<string, unknown>;
  const command = text(raw.command, 4096) && fileName(raw.command as string);
  const capabilities = Array.isArray(raw.capabilities)
    ? raw.capabilities.filter((item): item is string => typeof item === "string" && /^[a-z]{1,20}$/u.test(item)).slice(0, 10)
    : undefined;
  const found: Entry = {
    type: text(raw.type, 20),
    provider: text(raw.provider, 100),
    model: text(raw.model),
    command: text(command, 100),
    capabilities,
  };
  return Object.fromEntries(Object.entries(found).filter(([, item]) => item !== undefined)) as Entry;
}

// Entries tagged for other media only (images, video) never transcribe, so they stay out.
const entries = (value: unknown): Entry[] =>
  Array.isArray(value)
    ? value.slice(0, 50).map(entry).filter((item): item is Entry =>
      item !== undefined && (!item.capabilities?.length || item.capabilities.includes("audio")))
    : [];

/** The part of `tools.media` that says whether and with what the gateway transcribes voice notes. */
export function voiceNotesMedia(config: unknown): VoiceNotesMedia {
  const media = (config as { tools?: { media?: Record<string, unknown> } } | undefined)?.tools?.media ?? {};
  const audio = (media.audio && typeof media.audio === "object" ? media.audio : {}) as Record<string, unknown>;
  return {
    audio: {
      ...(typeof audio.enabled === "boolean" ? { enabled: audio.enabled } : {}),
      ...(preference(audio.preferredModel) ? { preferredModel: preference(audio.preferredModel) } : {}),
      models: entries(audio.models),
    },
    models: entries(media.models),
  };
}

/**
 * `moonstone.voiceNotes.status` (`operator.read`): from OpenClaw 2026.12.3, `config.get` shows a
 * connection without `operator.admin` a projection that leaves out `tools.media`, so a device without
 * owner access can't tell whether the gateway transcribes voice notes.
 */
export function registerVoiceNotes(api: Pick<OpenClawPluginApi, "registerGatewayMethod" | "runtime">): void {
  api.registerGatewayMethod("moonstone.voiceNotes.status", ({ respond }) => {
    const config = api.runtime.config?.current?.();
    if (!config) return respond(false, undefined, { code: "UNAVAILABLE", message: "config unavailable" });
    respond(true, { protocol: 1, media: voiceNotesMedia(config) });
  }, { scope: "operator.read" });
}
