// Lists a speech provider's voices with OpenClaw's own provider code. See README.md, "What could break between OpenClaw releases".
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";

export type SpeechVoice = { id: string; name?: string; category?: string; description?: string };

// An account with more voices than this is past choosing from a list.
const MAX_VOICES = 500;

const text = (value: unknown, limit: number): string | undefined =>
  typeof value === "string" && value.trim() && value.length <= limit ? value.trim() : undefined;

/** A provider's answer as the app reads it: an id, and the words that name and describe it. */
export function speechVoices(listed: unknown): SpeechVoice[] {
  if (!Array.isArray(listed)) return [];
  const voices: SpeechVoice[] = [];
  for (const raw of listed) {
    if (voices.length >= MAX_VOICES) break;
    if (!raw || typeof raw !== "object") continue;
    const voice = raw as Record<string, unknown>;
    const id = text(voice.id, 200);
    if (!id) continue;
    const found: SpeechVoice = { id, name: text(voice.name, 200), category: text(voice.category, 40), description: text(voice.description, 500) };
    voices.push(Object.fromEntries(Object.entries(found).filter(([, item]) => item !== undefined)) as SpeechVoice);
  }
  return voices;
}

/**
 * `moonstone.tts.voices` (`operator.read`) with `{ provider }`: the voices of the account behind
 * the gateway's key for that provider (ElevenLabs': its own, cloned, designed and saved from the
 * library, and the stock ones). `tts.providers` lists none for a provider whose voices belong to an
 * account, and only `openclaw infer tts voices` reads them, on the host. The key never leaves the
 * gateway: OpenClaw's provider makes the request, as that command does.
 */
export function registerSpeechVoices(api: Pick<OpenClawPluginApi, "registerGatewayMethod" | "runtime">): void {
  api.registerGatewayMethod("moonstone.tts.voices", async ({ params, respond }) => {
    const provider = text((params as { provider?: unknown } | undefined)?.provider, 40);
    if (!provider || !/^[a-z0-9-]+$/u.test(provider)) {
      return respond(false, undefined, { code: "INVALID_REQUEST", message: "provider required" });
    }
    const cfg = api.runtime.config?.current?.();
    if (!cfg) return respond(false, undefined, { code: "UNAVAILABLE", message: "config unavailable" });
    try {
      const listed = await api.runtime.tts.listVoices({ provider, cfg });
      respond(true, { protocol: 1, voices: speechVoices(listed) });
    } catch {
      // No key, a provider that lists none, or one that didn't answer. Its own words can quote
      // the request, so none of them go back.
      respond(false, undefined, { code: "UNAVAILABLE", message: "voices unavailable" });
    }
  }, { scope: "operator.read" });
}
