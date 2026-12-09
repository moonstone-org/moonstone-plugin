import assert from "node:assert/strict";
import { test } from "node:test";
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";
import { registerSpeechVoices } from "../speech-voices.ts";

type Register = OpenClawPluginApi["registerGatewayMethod"];

function register(listVoices: (request: { provider: string; cfg: unknown }) => Promise<unknown>, config: unknown = { tts: {} }) {
  let handler: Parameters<Register>[1] | undefined;
  registerSpeechVoices({
    registerGatewayMethod(name, registered, options) {
      assert.equal(name, "moonstone.tts.voices");
      assert.deepEqual(options, { scope: "operator.read" });
      handler = registered;
    },
    runtime: { config: { current: () => config }, tts: { listVoices } } as unknown as OpenClawPluginApi["runtime"],
  });
  return (params: unknown) => new Promise<unknown[]>((resolve) => {
    void handler!({ params, respond: (...args: unknown[]) => resolve(args) } as Parameters<NonNullable<typeof handler>>[0]);
  });
}

test("lists the account's voices through OpenClaw's own provider, with the live config", async () => {
  const config = { tts: { providers: { elevenlabs: { apiKey: "synthetic-key" } } } };
  let asked: { provider: string; cfg: unknown } | undefined;
  const ask = register(async (request) => {
    asked = request;
    return [
      { id: "vDchjyOZZytffNeZXfZK", name: "Lisbon Narrator", category: "cloned", description: "My own voice" },
      { id: "JBFqnCBsd6RMkjVDRZzb", name: "George - Warm, Captivating Storyteller", category: "premade", locale: "en-US" },
      { id: "  ", name: "No id" },
      null,
    ];
  }, config);
  const [ok, payload] = await ask({ provider: "elevenlabs" });
  assert.equal(ok, true);
  assert.equal(asked?.provider, "elevenlabs");
  assert.equal(asked?.cfg, config);
  assert.deepEqual(payload, {
    protocol: 1,
    voices: [
      { id: "vDchjyOZZytffNeZXfZK", name: "Lisbon Narrator", category: "cloned", description: "My own voice" },
      { id: "JBFqnCBsd6RMkjVDRZzb", name: "George - Warm, Captivating Storyteller", category: "premade" },
    ],
  });
});

test("a failed listing says nothing of the provider's own words", async () => {
  const ask = register(async () => { throw new Error("ElevenLabs voices API error (401): invalid key xi-synthetic-secret"); });
  const [ok, payload, error] = await ask({ provider: "elevenlabs" });
  assert.equal(ok, false);
  assert.equal(payload, undefined);
  assert.deepEqual(error, { code: "UNAVAILABLE", message: "voices unavailable" });
});

test("refuses a missing or malformed provider without asking it", async () => {
  let calls = 0;
  const ask = register(async () => { calls += 1; return []; });
  for (const params of [{}, { provider: "" }, { provider: "../x" }, undefined]) {
    const [ok, , error] = await ask(params);
    assert.equal(ok, false);
    assert.equal((error as { code: string }).code, "INVALID_REQUEST");
  }
  assert.equal(calls, 0);
});
