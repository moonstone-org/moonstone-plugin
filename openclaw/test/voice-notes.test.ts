import assert from "node:assert/strict";
import { test } from "node:test";
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";
import { registerVoiceNotes, voiceNotesMedia } from "../voice-notes.ts";

type Register = OpenClawPluginApi["registerGatewayMethod"];

function register(config: unknown) {
  let handler: Parameters<Register>[1] | undefined;
  registerVoiceNotes({
    registerGatewayMethod(name, registered, options) {
      assert.equal(name, "moonstone.voiceNotes.status");
      assert.deepEqual(options, { scope: "operator.read" });
      handler = registered;
    },
    runtime: { config: { current: () => config } } as unknown as OpenClawPluginApi["runtime"],
  });
  return () => new Promise<unknown[]>((resolve) => {
    void handler!({ params: {}, respond: (...args: unknown[]) => resolve(args) } as Parameters<NonNullable<typeof handler>>[0]);
  });
}

test("voice-note status names the transcribers without their credentials", async () => {
  const read = register({
    tools: {
      media: {
        audio: {
          enabled: true,
          preferredModel: "cli:/opt/secret-path/whisper",
          prompt: "Private names",
          language: "it",
          models: [{ type: "cli", command: "/opt/secret-path/whisper", args: ["--key", "synthetic-arg-secret"], capabilities: ["audio"] }],
        },
        models: [
          { provider: "openai", model: "gpt-4o-transcribe", apiKey: "synthetic-key", baseUrl: "https://synthetic-host.example", headers: { Authorization: "synthetic-header" }, capabilities: ["audio"] },
          { provider: "google", model: "synthetic-image-model", capabilities: ["image"] },
        ],
      },
    },
    models: { providers: { openai: { apiKey: "synthetic-provider-key" } } },
  });
  const [ok, payload] = await read();
  assert.equal(ok, true);
  assert.deepEqual(payload, {
    protocol: 1,
    media: {
      audio: { enabled: true, preferredModel: "cli:whisper", models: [{ type: "cli", command: "whisper", capabilities: ["audio"] }] },
      models: [{ provider: "openai", model: "gpt-4o-transcribe", capabilities: ["audio"] }],
    },
  });
  assert.doesNotMatch(JSON.stringify(payload), /synthetic|secret-path|Private names/u);
});

test("voice-note status tells turned off from not set up", () => {
  assert.equal(voiceNotesMedia({ tools: { media: { audio: { preferredModel: "openai/gpt-4o-transcribe" } } } }).audio.preferredModel, "openai/gpt-4o-transcribe");
  assert.deepEqual(voiceNotesMedia({ tools: { media: { audio: { enabled: false } } } }), { audio: { enabled: false, models: [] }, models: [] });
  assert.deepEqual(voiceNotesMedia({}), { audio: { models: [] }, models: [] });
  assert.deepEqual(voiceNotesMedia({ tools: { media: { models: "not a list", audio: { models: [null, 3] } } } }), { audio: { models: [] }, models: [] });
});

test("voice-note status fails without a config to read", async () => {
  const [ok, , error] = await register(undefined)();
  assert.equal(ok, false);
  assert.deepEqual(error, { code: "UNAVAILABLE", message: "config unavailable" });
});
