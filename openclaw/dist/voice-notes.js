// Reads the gateway's runtime config in-process. See README.md, "What could break between OpenClaw releases".








const text = (value         , limit = 200)                     =>
  typeof value === "string" && value.trim() && value.length <= limit ? value : undefined;

const fileName = (path        )         => path.split(/[\\/]/u).pop() ?? path;

// A preference names an entry as `provider/model`, a bare model, `provider:<id>` or
// `cli:<command>`, whose command can be a full path: that keeps only its file name.
function preference(value         )                     {
  const named = text(value, 4096);
  if (!named) return undefined;
  return text(named.startsWith("cli:") ? `cli:${fileName(named.slice(4))}` : named);
}

// Which transcriber an entry is, never how it reaches it: no keys, headers, URLs, arguments or
// prompts, and a command only by its file name.
function entry(value         )                    {
  if (!value || typeof value !== "object") return undefined;
  const raw = value                           ;
  const command = text(raw.command, 4096) && fileName(raw.command          );
  const capabilities = Array.isArray(raw.capabilities)
    ? raw.capabilities.filter((item)                 => typeof item === "string" && /^[a-z]{1,20}$/u.test(item)).slice(0, 10)
    : undefined;
  const found        = {
    type: text(raw.type, 20),
    provider: text(raw.provider, 100),
    model: text(raw.model),
    command: text(command, 100),
    capabilities,
  };
  return Object.fromEntries(Object.entries(found).filter(([, item]) => item !== undefined))         ;
}

// Entries tagged for other media only (images, video) never transcribe, so they stay out.
const entries = (value         )          =>
  Array.isArray(value)
    ? value.slice(0, 50).map(entry).filter((item)                =>
      item !== undefined && (!item.capabilities?.length || item.capabilities.includes("audio")))
    : [];

/** The part of `tools.media` that says whether and with what the gateway transcribes voice notes. */
export function voiceNotesMedia(config         )                  {
  const media = (config                                                               )?.tools?.media ?? {};
  const audio = (media.audio && typeof media.audio === "object" ? media.audio : {})                           ;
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
export function registerVoiceNotes(api                                                              )       {
  api.registerGatewayMethod("moonstone.voiceNotes.status", ({ respond }) => {
    const config = api.runtime.config?.current?.();
    if (!config) return respond(false, undefined, { code: "UNAVAILABLE", message: "config unavailable" });
    respond(true, { protocol: 1, media: voiceNotesMedia(config) });
  }, { scope: "operator.read" });
}
