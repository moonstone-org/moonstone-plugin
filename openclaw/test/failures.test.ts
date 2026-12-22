import assert from "node:assert/strict";
import { test } from "node:test";
import { createECDH } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { forwarderOrigin } from "../devices.ts";
import { HeldFailures, repairBrief, repairsFailures } from "../failures.ts";
import type { Message } from "../route.ts";

function fixture({ repairs = true } = {}) {
  let now = 0;
  const scheduled = new Set<any>(), sent: Array<{ message: Message; toldIn?: string }> = [];
  const time = { briefMs: 90_000, runMs: 900_000, retryMs: 300_000,
    later: ((fn: () => void, delay: number) => { const token = { fn, due: now + delay, unref() {} }; scheduled.add(token); return token; }) as any,
    cancel: ((token: any) => scheduled.delete(token)) as any };
  const failures = new HeldFailures((message, toldIn) => sent.push({ message, toldIn }), repairs, time);
  return { failures, sent, scheduled, tick(ms: number) { now += ms; for (const token of [...scheduled]) if (token.due <= now) { scheduled.delete(token); token.fn(); } } };
}
const failed: Message = { v: 2, kind: "task-failed", jobId: "j1", title: "Probe daily OK failed", body: "cron: job execution timed out" };
const chat = "agent:nova:ios-native-1";

/** The prompt row as the dev gateway (2026.11.10) stored it, its text cut short. */
const briefRow = { target: { sessionKey: chat, agentId: "nova" }, message: {
  role: "user", provenance: { kind: "internal_system", sourceTool: "cron_failure_repair" },
  content: "Automation repair request from the scheduler, not a user message. Do not relay it; follow the steps below.\nAn automation (id j1), created in this conversation, failed. The user was not alerted; you are their notice.",
  __openclaw: { runId: "5f56dd2a-aa90-4318-b1fa-ca29b1c1998e" } } };

test("repair turns arrive with OpenClaw 2026.11.10", () => {
  for (const version of ["2026.11.10", "2026.11.10-beta.2", "2026.12.1", "2027.1.0"]) assert.equal(repairsFailures(version), true, version);
  for (const version of ["2026.11.3", "2026.10.7", "2026.9.30", "", undefined, 2026]) assert.equal(repairsFailures(version), false, String(version));
});

test("the repair turn's prompt names its job and chat; any other row doesn't", () => {
  const run = "5f56dd2a-aa90-4318-b1fa-ca29b1c1998e";
  assert.deepEqual(repairBrief(briefRow), { jobId: "j1", sessionKey: chat, runId: run });
  assert.deepEqual(repairBrief({ ...briefRow, message: { ...briefRow.message, content: [{ type: "text", text: briefRow.message.content }], __openclaw: {} } }), { jobId: "j1", sessionKey: chat });
  assert.equal(repairBrief({ ...briefRow, message: { ...briefRow.message, provenance: { kind: "external_user" } } }), null);
  assert.equal(repairBrief({ ...briefRow, message: { ...briefRow.message, role: "assistant" } }), null);
  assert.equal(repairBrief({ message: briefRow.message }), null);
});

test("the agent's reply stands in for the failed alert", () => {
  const f = fixture();
  f.failures.failed("j1", failed);
  f.tick(5_000);
  f.failures.brief(repairBrief(briefRow)!);
  f.tick(120_000);
  assert.equal(f.sent.length, 0);
  f.failures.ended("agent:nova:ios-native-other", true);
  assert.equal(f.sent.length, 0);
  f.failures.ended(chat, true);
  assert.deepEqual(f.sent, [{ message: failed, toldIn: chat }]);
  assert.equal(f.scheduled.size, 0);
});

test("the failed alert goes as before when the agent stays silent, no turn comes, or the turn never ends", () => {
  const silent = fixture();
  silent.failures.failed("j1", failed);
  silent.failures.brief({ jobId: "j1", sessionKey: chat });
  silent.failures.ended(chat, false);
  assert.deepEqual(silent.sent, [{ message: failed, toldIn: undefined }]);

  const none = fixture();
  none.failures.failed("j1", failed);
  none.tick(89_000);
  assert.equal(none.sent.length, 0);
  none.tick(1_000);
  assert.deepEqual(none.sent, [{ message: failed, toldIn: undefined }]);
  none.failures.brief({ jobId: "j1", sessionKey: chat });
  none.failures.ended(chat, true);
  assert.equal(none.sent.length, 1);

  const stuck = fixture();
  stuck.failures.failed("j1", failed);
  stuck.failures.brief({ jobId: "j1", sessionKey: chat });
  stuck.tick(900_000);
  assert.deepEqual(stuck.sent, [{ message: failed, toldIn: undefined }]);

  const stopping = fixture();
  stopping.failures.failed("j1", failed);
  stopping.failures.close();
  assert.equal(stopping.sent.length, 1);
  assert.equal(stopping.scheduled.size, 0);
});

test("a failure OpenClaw retries within minutes alerts only if the retries fail too", () => {
  const overloaded: Message = { ...failed, title: "Heartbeat (main) failed", body: "The AI service is temporarily overloaded. Please try again in a moment." };
  for (const repairs of [true, false]) {
    // The retry 30 s later works: no alert, on any OpenClaw.
    const passing = fixture({ repairs });
    passing.failures.failed("j1", overloaded, 30_000);
    passing.tick(120_000);
    passing.failures.succeeded("j1");
    passing.tick(1_800_000);
    assert.deepEqual(passing.sent, [], `repairs: ${repairs}`);

    // Three retries (30 s, 1 min, 5 min) fail: the last failure alerts, as OpenClaw's own alert would.
    const failing = fixture({ repairs });
    for (const retryIn of [30_000, 60_000, 300_000]) {
      failing.failures.failed("j1", overloaded, retryIn);
      failing.tick(retryIn + 60_000);
    }
    assert.deepEqual(failing.sent, [], `repairs: ${repairs}`);
    const last: Message = { ...overloaded, body: "rate limited" };
    failing.failures.failed("j1", last, 1_800_000);
    if (repairs) failing.tick(90_000);
    assert.deepEqual(failing.sent, [{ message: last, toldIn: undefined }], `repairs: ${repairs}`);
  }

  // A job that runs every 2 minutes and keeps failing alerts on its fourth failure in a row.
  const frequent = fixture({ repairs: false });
  for (let run = 0; run < 3; run++) frequent.failures.failed("j1", failed, 120_000);
  assert.equal(frequent.sent.length, 0);
  frequent.failures.failed("j1", failed, 120_000);
  assert.deepEqual(frequent.sent, [{ message: failed, toldIn: undefined }]);

  // A job that never comes back still alerts, once its run is well overdue.
  const stuck = fixture();
  stuck.failures.failed("j1", overloaded, 60_000);
  stuck.tick(959_000);
  assert.equal(stuck.sent.length, 0);
  stuck.tick(1_000);
  assert.deepEqual(stuck.sent, [{ message: overloaded, toldIn: undefined }]);

  // A failure whose job runs next on its own schedule goes as before.
  const later = fixture({ repairs: false });
  later.failures.failed("j1", failed, 1_800_000);
  assert.deepEqual(later.sent, [{ message: failed, toldIn: undefined }]);

  // A run already overdue when its failure comes waits only what's left of its 15 minutes.
  const overdue = fixture({ repairs: false });
  overdue.failures.failed("j1", overloaded, -600_000);
  overdue.tick(300_000);
  assert.deepEqual(overdue.sent, [{ message: overloaded, toldIn: undefined }]);
});

test("an agent handed a failure OpenClaw also retries answers for it, as for any failure", () => {
  // A job's own timeout: OpenClaw hands it to the agent while it retries, meaning to tell at once,
  // so the turn decides, as for any failure, even once a retry works.
  const silent = fixture();
  silent.failures.failed("j1", failed, 30_000);
  silent.failures.brief({ jobId: "j1", sessionKey: chat });
  silent.failures.succeeded("j1");
  silent.failures.ended(chat, false);
  assert.deepEqual(silent.sent, [{ message: failed, toldIn: undefined }]);

  const replied = fixture();
  replied.failures.failed("j1", failed, 30_000);
  replied.failures.brief({ jobId: "j1", sessionKey: chat });
  replied.failures.ended(chat, true);
  assert.deepEqual(replied.sent, [{ message: failed, toldIn: chat }]);
});

test("two jobs failing in one chat are answered one run each", () => {
  const f = fixture();
  const other: Message = { ...failed, jobId: "j2", title: "Backup failed" };
  f.failures.failed("j1", failed);
  f.failures.failed("j2", other);
  f.failures.brief({ jobId: "j1", sessionKey: chat, runId: "r1" });
  f.failures.brief({ jobId: "j2", sessionKey: chat, runId: "r2" });
  // The second job's turn ends first, silent; then the first job's turn replies.
  f.failures.ended(chat, false, "r2");
  assert.deepEqual(f.sent, [{ message: other, toldIn: undefined }]);
  f.failures.ended(chat, true, "r1");
  assert.deepEqual(f.sent.at(-1), { message: failed, toldIn: chat });

  // Without run ids on the rows, each end answers the turn begun first.
  const g = fixture();
  g.failures.failed("j1", failed);
  g.failures.failed("j2", other);
  g.failures.brief({ jobId: "j1", sessionKey: chat });
  g.failures.brief({ jobId: "j2", sessionKey: chat });
  g.failures.ended(chat, true, "x");
  assert.deepEqual(g.sent, [{ message: failed, toldIn: chat }]);
  g.failures.ended(chat, false, "y");
  assert.deepEqual(g.sent.at(-1), { message: other, toldIn: undefined });
});

test("through the plugin: a retry that works drops its failure, and a stop sends what's held before it ends", async () => {
  const folder = mkdtempSync(join(tmpdir(), "moonstone-failures-")), methods = new Map<string, any>(), hooks = new Map<string, any>();
  (globalThis as any).__moonstoneFailuresTest = { definePluginEntry: (entry: any) => entry, resolveGatewayAuth: () => ({}),
    createOperatorApprovalsGatewayClient: async () => ({ start() {}, stop() {} }), GatewayClient: class { start() {} stop() {} } };
  const source = readFileSync(new URL("../index.ts", import.meta.url), "utf8")
    .replace(/import .* from "openclaw\/plugin-sdk\/gateway-runtime";/u, "const { createOperatorApprovalsGatewayClient, GatewayClient, resolveGatewayAuth } = globalThis.__moonstoneFailuresTest;")
    .replace(/import .* from "openclaw\/plugin-sdk\/plugin-entry";/u, "const { definePluginEntry } = globalThis.__moonstoneFailuresTest;")
    .replace(/from "\.\/([\w-]+)\.ts"/gu, (_, name) => `from "${new URL(`../${name}.ts`, import.meta.url)}"`);
  writeFileSync(join(folder, "plugin.mjs"), stripTypeScriptTypes(source));
  const original = globalThis.fetch, forwarded: string[] = [];
  globalThis.fetch = (async (url: string) => { if (String(url).includes("/v1/forward/")) forwarded.push(String(url)); return new Response(null, { status: 200 }); }) as any;
  let service: any;
  try {
    const plugin = (await import(pathToFileURL(join(folder, "plugin.mjs")).href)).default;
    plugin.register({ registerTool() {}, logger: { warn() {} }, on: (name: string, fn: any) => hooks.set(name, fn), registerService: (value: any) => service = value,
      registerGatewayMethod: (name: string, fn: any) => methods.set(name, fn),
      runtime: { version: "2026.12.10", state: { resolveStateDir: () => folder }, events: { onAgentEvent: () => () => {}, onSessionTranscriptUpdate: () => () => {} } } });
    // A device that names its person, so each alert first looks up whose it is (2 s, unanswered here).
    const key = createECDH("prime256v1"); key.generateKeys();
    methods.get("moonstone.notifications.register")({ client: { connect: { scopes: ["operator.approvals", "operator.questions"] } }, respond: (ok: boolean) => assert.ok(ok),
      params: { v: 2, id: "one", forwarder: `${forwarderOrigin()}/v1/forward/one`, token: "fake", p256dh: key.getPublicKey().toString("base64url"), auth: Buffer.alloc(16).toString("base64url"), people: ["0a1b2c3d"] } });
    await service.start({ config: {} });
    const cron = hooks.get("cron_changed");
    const failure = (jobId: string) => ({ action: "finished", status: "error", jobId, agentId: "main", job: { name: jobId }, error: "The AI service is temporarily overloaded.", nextRunAtMs: Date.now() + 30_000 });
    const later = Date.now() + 1_800_000;
    // The heartbeat's retry works: nothing goes.
    cron(failure("heartbeat"));
    cron({ action: "finished", status: "ok", completionStatus: "succeeded", jobId: "heartbeat", nextRunAtMs: later });
    // The report's retry works though its result had nowhere to go (as a job with no chat or
    // channel reports it, seen on 2026.12.10): OpenClaw counts the run, so nothing goes either.
    cron(failure("report"));
    cron({ action: "finished", status: "ok", completionStatus: "failed", deliveryStatus: "not-delivered", jobId: "report", nextRunAtMs: later });
    // 2026.12.13 exposes the alert cycle on the scheduler job, not the projected hook job.
    // Reattempting delivery during cooldown says "unknown" too, with the original alert time.
    const runAtMs = 1_797_794_994_240;
    function finish(id: string, failureAlert: unknown, consecutiveErrors: number, lastFailureAlertAtMs?: number, defaults?: object) {
      const job = { failureAlert, state: { lastRunAtMs: runAtMs, consecutiveErrors, lastFailureAlertAtMs } };
      cron({ ...failure(id), runAtMs, job: { name: id, state: { lastFailureNotificationDeliveryStatus: lastFailureAlertAtMs ? "unknown" : "not-requested" } } },
        { getCron: () => ({ getJob: (key: string) => key === id ? job : undefined }), config: { cron: { failureAlert: defaults } } });
    }
    const policy = { after: 3, cooldownMs: 3_600_000 };
    finish("off", false, 1);
    finish("early", policy, 2);
    finish("cooldown", policy, 4, runAtMs - 19);
    finish("inherited", undefined, 2, undefined, policy);
    finish("third", policy, 3, runAtMs + 7);
    finish("critical", { after: 1 }, 1, runAtMs, { enabled: false });
    // A job removed before the hook ran leaves only the projection, without alert times.
    cron({ ...failure("gone"), runAtMs, job: { state: { lastRunAtMs: runAtMs } } },
      { getCron: () => ({ getJob: () => undefined }), config: { cron: { failureAlert: policy } } });
    // An event without a run time cannot borrow the previous run's decision.
    cron(failure("untimed"), { getCron: () => ({ getJob: () => ({ failureAlert: policy, state: { lastRunAtMs: runAtMs } }) }) });
    // The backup waits for its retry when the gateway stops: it goes before the stop ends.
    cron(failure("backup"));
    assert.equal(forwarded.length, 0);
    await service.stop();
    assert.equal(forwarded.length, 5); // third, critical, gone, untimed and backup
  } finally {
    globalThis.fetch = original;
    delete (globalThis as any).__moonstoneFailuresTest;
    rmSync(folder, { recursive: true });
  }
});
