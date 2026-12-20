import assert from "node:assert/strict";
import { createECDH, randomBytes } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { mock, test } from "node:test";
import { pathToFileURL } from "node:url";
import { DeviceFile, forwarderOrigin, type Device } from "../devices.ts";

const sharedSession = "agent:a:moonstone-main-11111111";
const otherSession = "agent:b:moonstone-main-22222222";
const named = { authenticatedUserProfile: { profileId: "profile-a" }, connect: { scopes: ["operator.write"], device: { id: "device-a" } } };
const other = { authenticatedUserProfile: { profileId: "profile-b" }, connect: { scopes: ["operator.write"], device: { id: "device-b" } } };
const owner = { authenticatedUserProfile: { profileId: "gateway-owner" }, connect: { scopes: ["operator.admin"], device: { id: "device-owner" } } };
type Recipient = { profileId: string; deviceId: string; sessionKey: string; agentId?: string };
type Authorize = <T>(recipient: Recipient, start: () => T | Promise<T>) => Promise<T | undefined>;

function device(id: string, fields: Partial<Device> = {}): Device {
  const key = createECDH("prime256v1");
  key.generateKeys();
  return { v: 2, id, forwarder: `${forwarderOrigin()}/v1/forward/${id}`, token: "fixture",
    p256dh: key.getPublicKey().toString("base64url"), auth: randomBytes(16).toString("base64url"), ...fields };
}

const flush = async () => { for (let i = 0; i < 8; i++) await new Promise(setImmediate); };

/** Load the actual plugin with the Gateway SDK and forwarder replaced by local test doubles. */
async function fixture(authorize?: Authorize, stored: Device[] = []) {
  const folder = mkdtempSync(join(tmpdir(), "moonstone-named-profile-"));
  const registrations = new DeviceFile(join(folder, "moonstone/devices.json"));
  for (const row of stored) registrations.add(row);
  const originalFetch = globalThis.fetch;
  const methods = new Map<string, any>(), hooks = new Map<string, any>();
  const posts: Array<{ id: string; path: string; kind?: string }> = [];
  let transcript: any, event: any, service: any, approvals: any, questions: any;
  let presence: any[] = [];
  let response = (_id: string): Response => new Response(null, { status: 200 });
  (globalThis as any).__moonstoneNamedProfileTest = {
    definePluginEntry: (entry: any) => entry,
    resolveGatewayAuth: () => ({}),
    createOperatorApprovalsGatewayClient: async (options: any) => {
      approvals = options;
      return { start() {}, stop() {} };
    },
    GatewayClient: class {
      readonly options: any;
      constructor(options: any) { this.options = options; if (options.onEvent) questions = options; }
      start() { this.options.onHelloOk?.(); }
      stop() {}
      async request(method: string) {
        if (method === "system-presence") return presence;
        if (method === "sessions.describe") return { session: { unread: true } };
        return undefined;
      }
    },
  };
  const source = readFileSync(new URL("../index.ts", import.meta.url), "utf8")
    .replace(/import .* from "openclaw\/plugin-sdk\/gateway-runtime";/u, 'const { createOperatorApprovalsGatewayClient, GatewayClient, resolveGatewayAuth } = globalThis.__moonstoneNamedProfileTest;')
    .replace(/import .* from "openclaw\/plugin-sdk\/plugin-entry";/u, 'const { definePluginEntry } = globalThis.__moonstoneNamedProfileTest;')
    .replace(/from "\.\/([\w-]+)\.ts"/gu, (_, name) => `from "${new URL(`../${name}.ts`, import.meta.url)}"`);
  writeFileSync(join(folder, "plugin.mjs"), stripTypeScriptTypes(source));
  globalThis.fetch = (async (url, options) => {
    const path = new URL(String(url)).pathname;
    const id = path.split("/").at(-1)!;
    const body = JSON.parse(options!.body as string);
    posts.push({ id, path, kind: body.kind });
    return response(id);
  }) as typeof fetch;
  const close = () => {
    service?.stop();
    globalThis.fetch = originalFetch;
    delete (globalThis as any).__moonstoneNamedProfileTest;
    rmSync(folder, { recursive: true });
  };
  try {
    const plugin = (await import(pathToFileURL(join(folder, "plugin.mjs")).href)).default;
    plugin.register({
      registerTool() {}, logger: { warn() {} }, runtime: {
        state: { resolveStateDir: () => folder },
        ...(authorize ? { gateway: { withAuthorizedSessionNotificationRecipient: authorize } } : {}),
        events: {
          onAgentEvent: (fn: any) => { event = fn; return () => {}; },
          onSessionTranscriptUpdate: (fn: any) => { transcript = fn; return () => {}; },
        },
      },
      registerGatewayMethod: (name: string, fn: any) => methods.set(name, fn),
      on: (name: string, fn: any) => hooks.set(name, fn),
      registerService: (value: any) => service = value,
    });
    await service.start({ config: {} });
    return {
      registrations, posts, close,
      setPresence: (rows: any[]) => { presence = rows; },
      setResponse: (fn: typeof response) => { response = fn; },
      async call(method: string, params: object, client: any = named) {
        let result: { ok: boolean; value?: any; error?: any } | undefined;
        await methods.get(`moonstone.notifications.${method}`)({ params, client,
          respond: (ok: boolean, value?: any, error?: any) => { result = { ok, value, error }; } });
        assert.ok(result);
        return result;
      },
      async injected(sessionKey: string, messageId: string, automation = false) {
        transcript({
          target: { sessionKey, agentId: sessionKey.split(":")[1] }, messageId,
          message: { role: "assistant", content: "Fixture notice",
            ...(automation ? { openclawAutomation: { kind: "cron", jobId: "job" } } : { provider: "openclaw", model: "gateway-injected" }) },
        });
        await flush();
      },
      async reply(sessionKey: string, runId: string) {
        event({ sessionKey, runId, stream: "lifecycle", data: { phase: "end", terminalReply: { disposition: "visible", text: "Fixture reply" } } });
        await flush();
      },
      async unsupported(sessionKey: string) {
        approvals.onEvent({ event: "exec.approval.requested", payload: { id: "approval-fixture", request: { sessionKey, command: "fixture" } } });
        questions.onEvent({ event: "question.requested", payload: { id: "question-fixture", sessionKey, questions: [{ question: "Fixture?" }] } });
        hooks.get("cron_changed")({ action: "finished", status: "error", jobId: "fixture-job", job: { name: "Fixture job" } });
        await flush();
      },
    };
  } catch (error) { close(); throw error; }
}

test("named profiles require the host capability and a verified device; existing registrations stay quiet without it", async () => {
  const saved = device("saved", { person: "profile-a", gatewayDevice: "device-a", activities: [{
    trackingID: "7b34eddb-598a-41e0-946e-fd7d0090a124", sessionKey: sharedSession, mode: "manual", backgrounded: true, eligible: true,
    currentRun: { id: "saved-run", startedAt: Date.now() / 1000 },
  }] });
  const f = await fixture(undefined, [saved]);
  try {
    assert.equal((await f.call("register", device("owner"), owner)).ok, true);
    assert.equal((await f.call("register", device("new"))).error?.code, "UNAVAILABLE");
    assert.equal((await f.call("test", { id: "saved" })).error?.code, "UNAVAILABLE");
    assert.deepEqual((await f.call("status", {})).value.devices.map((d: any) => d.id), ["saved"]);
    assert.equal((await f.call("status", {}, other)).value.devices.length, 0);
    await f.injected(sharedSession, "notice");
    await f.unsupported(sharedSession);
    assert.ok(f.posts.length > 0);
    assert.ok(f.posts.every((post) => post.id === "owner"));
    assert.equal((await f.call("unregister", { id: "owner" })).error?.code, "FORBIDDEN");
    assert.equal((await f.call("unregister", { id: "saved" }, other)).error?.code, "FORBIDDEN");
    assert.equal((await f.call("unregister", { id: "saved" })).value.removed, true);
  } finally { f.close(); }
});

test("named reply and refresh routing uses the host decision, while unsupported notifications and activities remain off", async () => {
  const checks: Recipient[] = [];
  const authorize: Authorize = async (recipient, start) => {
    checks.push(recipient);
    if (recipient.profileId === "profile-a" && recipient.deviceId === "device-a" && recipient.sessionKey === sharedSession && recipient.agentId === "a") return start();
  };
  const f = await fixture(authorize);
  try {
    assert.equal((await f.call("status", {})).value.namedProfileNotifications, 1);
    assert.equal((await f.call("register", device("owner"), owner)).ok, true);
    const input = device("named", { person: "profile-b", gatewayDevice: "device-b", people: ["11111111"], chats: [otherSession],
      activities: [{ trackingID: "7b34eddb-598a-41e0-946e-fd7d0090a124", sessionKey: sharedSession, mode: "manual", backgrounded: true, eligible: true,
        currentRun: { id: "fixture-run", startedAt: Date.now() / 1000 } }] });
    assert.equal((await f.call("register", input)).ok, true);
    const persisted = f.registrations.list().find((d) => d.id === "named")!;
    assert.deepEqual([persisted.person, persisted.gatewayDevice], ["profile-a", "device-a"]);
    assert.equal((await f.call("register", device("no-device"), { ...named, connect: { scopes: ["operator.write"] } })).error?.code, "UNAVAILABLE");
    assert.equal((await f.call("register", device("read-only"), { ...named, connect: { ...named.connect, scopes: ["operator.read"] } })).error?.code, "FORBIDDEN");
    assert.equal((await f.call("register", input, other)).error?.code, "FORBIDDEN");
    assert.equal((await f.call("test", { id: "named" }, other)).error?.code, "FORBIDDEN");
    assert.equal((await f.call("test", { id: "named", test: "nonce" })).value.status, 200);
    assert.equal(checks.length, 0, "fixed generic test carries no session data");
    f.posts.length = 0;
    await f.injected(otherSession, "denied");
    assert.deepEqual(f.posts.map((p) => p.id), ["owner"], "the local chat list cannot authorize a named recipient");
    await f.injected(sharedSession, "allowed");
    assert.deepEqual(f.posts.slice(1).map((p) => p.id).sort(), ["named", "owner"]);
    assert.deepEqual(checks, [
      { profileId: "profile-a", deviceId: "device-a", sessionKey: otherSession, agentId: "b" },
      { profileId: "profile-a", deviceId: "device-a", sessionKey: sharedSession, agentId: "a" },
    ]);
    assert.equal((await f.call("register", { ...input, muted: { [sharedSession]: 0 } })).ok, true);
    f.posts.length = 0;
    await f.injected(sharedSession, "automation", true);
    assert.equal(f.posts.find((p) => p.id === "named")?.kind, "silent");
    assert.equal(checks.at(-1)?.sessionKey, sharedSession);
    const previousChecks = checks.length;
    f.posts.length = 0;
    await f.unsupported(sharedSession);
    assert.equal(checks.length, previousChecks, "unsupported categories never enter session-only authorization");
    assert.ok(f.posts.every((p) => p.id === "owner"));
    assert.equal((await f.call("status", {})).value.devices.length, 1);
    assert.equal((await f.call("status", { }, owner)).value.devices.length, 2);
  } finally { f.close(); }
});

test("a retry rechecks host authorization and never sends after revocation", async () => {
  let allowed = true, checks = 0;
  const authorize: Authorize = async (_recipient, start) => { checks++; if (allowed) return start(); };
  const f = await fixture(authorize);
  try {
    assert.equal((await f.call("register", device("named"))).ok, true);
    f.setResponse(() => { allowed = false; return new Response(null, { status: 502 }); });
    await f.injected(sharedSession, "retry");
    assert.equal(checks, 2);
    assert.deepEqual(f.posts.map((p) => p.id), ["named"]);
    await f.injected(sharedSession, "revoked");
    assert.equal(checks, 3, "an initial denial is not a transport failure or retry");
    assert.equal(f.posts.length, 1);
  } finally { f.close(); }
});

test("removing a device while its authorization is pending prevents the send", async () => {
  let finish: () => void = () => {};
  const authorize: Authorize = async (_recipient, start) => {
    await new Promise<void>((resolve) => { finish = resolve; });
    return start();
  };
  const f = await fixture(authorize);
  try {
    assert.equal((await f.call("register", device("named"))).ok, true);
    await f.injected(sharedSession, "pending");
    assert.equal((await f.call("unregister", { id: "named" })).value.removed, true);
    finish();
    await flush();
    assert.equal(f.posts.length, 0);
  } finally { f.close(); }
});

test("a host failure and a revoked held reply stay quiet", async () => {
  let allowed = true, unavailable = false, checks = 0;
  const authorize: Authorize = async (_recipient, start) => {
    checks++;
    if (unavailable) throw new Error("fixture authority unavailable");
    if (allowed) return start();
  };
  const f = await fixture(authorize);
  mock.timers.enable({ apis: ["setTimeout"] });
  try {
    assert.equal((await f.call("register", device("named", { shared: true, devices: ["device-a", "mac-a"] }))).ok, true);
    unavailable = true;
    await f.injected(sharedSession, "unavailable");
    assert.equal(checks, 1);
    assert.equal(f.posts.length, 0);
    unavailable = false;
    f.setPresence([{ clientId: "openclaw-macos", deviceId: "mac-a", user: { id: "profile-a" }, connectionLastActivityAt: Date.now() - 5_000 }]);
    await f.reply(sharedSession, "held");
    assert.equal(f.posts[0]?.kind, "silent");
    allowed = false;
    f.setPresence([]);
    mock.timers.tick(150_000);
    await flush();
    assert.equal(checks, 3);
    assert.equal(f.posts.length, 1, "the held alert rechecks current recipient authority");
  } finally { f.close(); mock.timers.reset(); }
});
