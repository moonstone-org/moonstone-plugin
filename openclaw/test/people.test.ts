import assert from "node:assert/strict";
import { createECDH, randomBytes } from "node:crypto";
import { test } from "node:test";
import { DeviceFile, forwarderOrigin, maxChats, parseDevice } from "../devices.ts";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { quietingDevices, approvalMessage, belongs, chatLineage, chatPerson, cronJob, forDevice, hostKey, inChat, inJob, inUseElsewhere, isChat, isShared, jobChat, judgeAgainst, namesJob, reaches, replyMessage, SHARED_OWNER, takesParent, type Message } from "../route.ts";

const uuid = "1b2c3d4e-aaaa-4bbb-8ccc-ddddeeeeffff";
const mine = "3fa29c1e", theirs = "0badf00d";

test("a chat names its person by its key, and a chat from before people names nobody", () => {
  assert.equal(chatPerson(`agent:juno:moonstone-app-${mine}-${uuid}`), mine);
  assert.equal(chatPerson(`agent:juno:ios-native-main-${mine}`), mine);
  // A guest speaks in its host's chat, so it's the host's person.
  assert.equal(chatPerson(`agent:atlas:moonstone-app-${mine}-${uuid}-guest-of-juno`), mine);
  // A legacy key's uuid starts with eight hex digits too: only a whole uuid after the id counts.
  assert.equal(chatPerson(`agent:juno:moonstone-app-${uuid}`), undefined);
  assert.equal(chatPerson(`agent:juno:ios-native-${uuid}`), undefined);
  // No build minted a person under the old marker.
  assert.equal(chatPerson(`agent:juno:ios-native-${mine}-${uuid}`), undefined);
  assert.equal(chatPerson("agent:juno:ios-native-main"), undefined);
  assert.equal(chatPerson(`agent:juno:ios-native-main-${mine}x`), undefined);
  assert.equal(chatPerson(`agent:juno:moonstone-app-${mine.toUpperCase()}-${uuid}`), undefined);
  assert.equal(chatPerson(`agent:juno:dashboard:${uuid}`), undefined);
  assert.equal(chatPerson("agent:juno:main"), undefined);
  assert.equal(chatPerson("agent:juno:telegram:direct:42"), undefined);
});

// The app reads the same cases (Tests/), and so does the relay.
type KeyCase = { key: string; chat: boolean; person: string | null; host: string | null; main: boolean };
const keyCases = JSON.parse(readFileSync(new URL("../../test-vectors/session-keys.json", import.meta.url), "utf8")) as KeyCase[];

test("session keys: which are chats, whose, and which chat a guest speaks in", () => {
  for (const { key, chat, person, host } of keyCases) {
    assert.equal(isChat(key), chat, key);
    assert.equal(chatPerson(key) ?? null, person, key);
    assert.equal(hostKey(key) ?? null, host, key);
    const reply = replyMessage({ sessionKey: key, data: { phase: "end", terminalReply: { disposition: "visible", text: "Done." } } });
    assert.equal(reply?.kind === "reply", chat, `${key} alerts as a reply`);
  }
});

test("a person's main chat, and a guest's session in it, reach only that person", () => {
  const alice = { people: [mine] }, bob = { people: [theirs] };
  const shared = isShared([alice, bob]);
  const main = `agent:juno:moonstone-main-${mine}`;
  for (const key of [main, `agent:atlas:moonstone-main-${mine}-guest-of-juno`]) {
    assert.equal(takesParent(key), false, key);
    const approval = approvalMessage("exec.approval.requested", { id: "a1", request: { command: "ls", sessionKey: key, agentId: "juno" } })!;
    assert.deepEqual(belongs(approval), { chat: main }, key);
    assert.equal(reaches(alice, { chat: [main] }, shared), true, key);
    assert.equal(reaches(bob, { chat: [main] }, shared), false, key);
  }
  // A guest's reply is muted with the chat it speaks in, and only that chat's mute quiets it.
  const guestReply: Message = { v: 2, kind: "reply", body: "Hi", sessionKey: `agent:atlas:moonstone-main-${mine}-guest-of-juno`, agentId: "atlas" };
  assert.equal(forDevice(guestReply, { [main]: 0 }).kind, "refresh");
  assert.equal(forDevice(guestReply, { [`agent:juno:moonstone-main-${theirs}`]: 0 }).kind, "reply");
  // A key that only looks like one is no chat: its parents decide whose it is.
  const lookalike = `agent:juno:moonstone-main-${mine}:telegram:direct:42`;
  assert.equal(takesParent(lookalike), true);
  assert.deepEqual(belongs(approvalMessage("exec.approval.requested", { id: "a2", request: { command: "ls", sessionKey: lookalike } })!), { session: lookalike });
});

test("a device sorting by person gets its own chats, ones it joined, and nobody else's", () => {
  const device = { people: [mine, "77777777"], chats: [`agent:juno:moonstone-app-${uuid}`, `agent:juno:moonstone-app-${theirs}-${uuid}`] };
  assert.equal(inChat(device, [`agent:juno:moonstone-app-${mine}-${uuid}`]), true);
  // An earlier id of theirs is still theirs.
  assert.equal(inChat(device, ["agent:juno:ios-native-main-77777777"]), true);
  assert.equal(inChat(device, [`agent:juno:moonstone-app-${theirs}-${uuid}`]), true, "someone else's, added");
  assert.equal(inChat(device, [`agent:atlas:moonstone-app-${theirs}-1b2c3d4e-aaaa-4bbb-8ccc-000000000000`]), false);
  assert.equal(inChat(device, [`agent:juno:moonstone-app-${uuid}`]), true, "no person, written in");
  assert.equal(inChat(device, ["agent:juno:ios-native-other"]), false, "no person, never joined");
  // A chat an agent opened is whoever's chat it came from.
  assert.equal(inChat(device, [`agent:juno:dashboard:${uuid}`, `agent:juno:moonstone-app-${mine}-${uuid}`]), true);
  assert.equal(inChat(device, [`agent:juno:dashboard:${uuid}`, `agent:juno:moonstone-app-${theirs}-1b2c3d4e-aaaa-4bbb-8ccc-000000000000`]), false);
  assert.equal(inChat(device, [`agent:juno:dashboard:${uuid}`]), false);
});

test("a device from before people, or one the gateway itself names, gets every chat", () => {
  const chat = [`agent:juno:moonstone-app-${theirs}-${uuid}`];
  assert.equal(inChat({}, chat), true);
  assert.equal(inChat({ person: "alice-profile", people: [mine] }, chat), true);
  // The shared Owner of setup codes names nobody, so the app's own id decides.
  assert.equal(inChat({ person: SHARED_OWNER, people: [mine] }, chat), false);
});

test("an automation alerts whoever made or changed it in the app, or everyone when nobody did", () => {
  const maker = { people: [mine], chats: ["agent:juno:cron:backup"] };
  const other = { people: [theirs] };
  assert.equal(cronJob("agent:juno:cron:backup"), "backup");
  assert.equal(cronJob("agent:juno:cron:backup:run:r1"), "backup");
  assert.equal(cronJob("agent:juno:cron:backup:x"), undefined);
  // By the job's id, whichever agent the device named it under.
  assert.equal(namesJob({ chats: ["agent:atlas:cron:backup"] }, "backup"), true);
  assert.equal(namesJob({ chats: ["agent:atlas:cron:backup2"] }, "backup"), false);
  assert.equal(inJob(maker, "backup", true), true);
  assert.equal(inJob(other, "backup", true), false);
  assert.equal(inJob(other, "backup", false), true);
  assert.equal(inJob({}, "backup", true), true);
});

test("an automation that posts to a chat alerts that chat's people, and whoever changed it in the app", () => {
  const chat = `agent:juno:moonstone-app-${mine}-${uuid}`;
  // Made in Moonstone: `sessionTarget: "current"`, with the chat it was made in.
  assert.equal(jobChat({ id: "backup", sessionTarget: "current", sessionKey: chat }), chat);
  assert.equal(jobChat({ sessionTarget: `session:${chat}`, sessionKey: "agent:juno:main" }), chat);
  assert.equal(jobChat({ owner: { sessionKey: `agent:atlas:moonstone-app-${mine}-${uuid}-guest-of-juno` }, sessionKey: "agent:juno:main" }), chat);
  assert.equal(jobChat({ sessionTarget: "isolated", sessionKey: "agent:juno:telegram:direct:42" }), undefined);
  assert.equal(jobChat({ sessionTarget: "isolated" }), undefined);
  assert.equal(jobChat(undefined), undefined);
  const me = { people: [mine] }, them = { people: [theirs] }, editor = { people: [theirs], chats: ["agent:juno:cron:backup"] };
  // With a chat, nobody naming the job doesn't send it to everyone.
  assert.equal(inJob(me, "backup", false, [chat]), true);
  assert.equal(inJob(them, "backup", false, [chat]), false);
  assert.equal(inJob(editor, "backup", true, [chat]), true);
  assert.equal(inJob({}, "backup", false, [chat]), true);
  // Resolved with its chat, it's still judged as a job: the editor isn't in that chat.
  const resolved = { job: "backup", followed: false, chat: [chat] };
  const judged = judgeAgainst(resolved, [me, editor]);
  assert.equal(reaches(editor, judged, true), true);
  assert.equal(reaches(them, judgeAgainst(resolved, [me, them]), true), false);
});

test("what each alert belongs to", () => {
  const reply: Message = { v: 2, kind: "reply", sessionKey: `agent:atlas:moonstone-app-${mine}-${uuid}-guest-of-juno` };
  assert.deepEqual(belongs(reply), { chat: `agent:juno:moonstone-app-${mine}-${uuid}` });
  assert.deepEqual(belongs({ v: 2, kind: "approval", sessionKey: "agent:juno:cron:backup:run:r1" }), { job: "backup" });
  assert.deepEqual(belongs({ v: 2, kind: "question", sessionKey: `agent:juno:dashboard:${uuid}` }), { chat: `agent:juno:dashboard:${uuid}` });
  assert.deepEqual(belongs({ v: 2, kind: "task-failed", jobId: "backup" }), { job: "backup" });
  // A request anywhere else goes by where its session came from: a helper's, by its parent chat.
  assert.deepEqual(belongs({ v: 2, kind: "approval", sessionKey: "agent:juno:subagent:abc" }), { session: "agent:juno:subagent:abc" });
  assert.deepEqual(belongs({ v: 2, kind: "approval", sessionKey: "agent:juno:main" }), { session: "agent:juno:main" });
  // A reply outside a chat, a test or a refresh: everyone, as before.
  assert.equal(belongs({ v: 2, kind: "reply", sessionKey: "agent:juno:main" }), undefined);
  assert.equal(belongs({ ...reply, test: "n" }), undefined);
  assert.equal(belongs({ v: 2, kind: "refresh", sessionKey: "agent:juno:telegram:direct:42" }), undefined);
  assert.equal(belongs({ v: 2, kind: "task-failed" }), undefined);
});

test("only the person's own devices count as in use elsewhere", () => {
  const now = 1_000_000;
  const entry = (deviceId: string) => ({ clientId: "openclaw-macos", deviceId, user: { id: SHARED_OWNER }, connectionLastActivityAt: now - 1_000 });
  // Everyone on setup codes is the shared Owner: someone else's Mac quiets nobody once devices are named.
  assert.equal(inUseElsewhere({ gatewayDevice: "iphone", person: SHARED_OWNER }, [entry("their-mac")], now), true);
  assert.equal(inUseElsewhere({ gatewayDevice: "iphone", person: SHARED_OWNER, devices: ["iphone", "my-mac"] }, [entry("their-mac")], now), false);
  assert.equal(inUseElsewhere({ gatewayDevice: "iphone", person: SHARED_OWNER, devices: ["iphone", "my-mac"] }, [entry("my-mac")], now), true);
});

test("a device names its person, chats and devices, checked", () => {
  const device = createECDH("prime256v1");
  device.generateKeys();
  const good = { id: "abc", forwarder: `${forwarderOrigin()}/v1/forward/abc`, token: "t", p256dh: device.getPublicKey().toString("base64url"), auth: randomBytes(16).toString("base64url") };
  const parsed = parseDevice({ ...good, people: [mine], chats: ["agent:juno:cron:backup"], devices: ["iphone"] });
  assert.deepEqual([parsed?.people, parsed?.chats, parsed?.devices], [[mine], ["agent:juno:cron:backup"], ["iphone"]]);
  assert.equal(parseDevice({ ...good, people: [mine], shared: true })?.shared, true);
  assert.equal(parseDevice({ ...good, people: [mine], shared: false })?.shared, undefined);
  assert.equal(parseDevice({ ...good, shared: "yes" }), null);
  assert.equal(parseDevice(good)?.people, undefined);
  assert.equal(parseDevice({ ...good, people: ["not-hex!"] }), null);
  assert.equal(parseDevice({ ...good, people: Array(17).fill(mine) }), null);
  assert.equal(parseDevice({ ...good, chats: ["juno"] }), null);
  assert.equal(parseDevice({ ...good, chats: Array(maxChats).fill("agent:juno:x") })?.chats?.length, maxChats);
  assert.equal(parseDevice({ ...good, chats: Array(maxChats + 1).fill("agent:juno:x") }), null);
  assert.equal(parseDevice({ ...good, devices: Array(65).fill("d") }), null);
  assert.equal(parseDevice({ ...good, devices: [""] }), null);
});

test("a session's parents decide whose it is until a chat names someone", () => {
  assert.equal(takesParent("agent:juno:subagent:abc"), true);
  assert.equal(takesParent(`agent:juno:dashboard:${uuid}`), true);
  assert.equal(takesParent("agent:juno:main"), true);
  assert.equal(takesParent(`agent:juno:moonstone-app-${uuid}`), false);
  const chat = `agent:juno:moonstone-app-${mine}-${uuid}`;
  assert.deepEqual(chatLineage(["agent:juno:subagent:a", "agent:juno:subagent:b", chat]), [chat]);
  assert.deepEqual(chatLineage(["agent:juno:subagent:a", `agent:juno:dashboard:${uuid}`, chat]), [`agent:juno:dashboard:${uuid}`, chat]);
  // A helper of the main session or of a channel: no chat, so everyone's.
  assert.equal(chatLineage(["agent:juno:subagent:a", "agent:juno:main"]), undefined);
});

test("alone on a gateway a person gets every chat naming nobody; a chat naming someone is always theirs", () => {
  const me = { people: [mine, "77777777"] }, them = { people: [theirs] };
  // One person's several devices, an earlier id among them, and devices naming nobody: not shared.
  assert.equal(isShared([me, { people: [mine] }, {}]), false);
  // An older registration knowing only the earlier id is the same person.
  assert.equal(isShared([me, { people: ["77777777"] }]), false);
  // Two devices bridged by a third that knows both ids: one person.
  assert.equal(isShared([{ people: ["11111111"] }, { people: ["22222222"] }, { people: ["22222222", "11111111"] }]), false);
  assert.equal(isShared([me, them]), true);
  // An app that has seen someone else here says so, even registered alone.
  assert.equal(isShared([{ ...me, shared: true }]), true);
  const theirChat = { chat: [`agent:juno:moonstone-app-${theirs}-${uuid}`] };
  const nobodys = { chat: [`agent:juno:moonstone-app-${uuid}`] };
  // Someone else's id is proof enough, shared or not: they may use only a Mac, which registers nothing.
  assert.equal(reaches(me, theirChat, false), false);
  assert.equal(reaches(them, theirChat, false), true);
  assert.equal(reaches(me, nobodys, false), true);
  assert.equal(reaches(me, nobodys, true), false);
  assert.equal(reaches({ ...me, chats: [`agent:juno:moonstone-app-${uuid}`] }, nobodys, true), true);
  assert.equal(reaches({}, theirChat, true), true);
  assert.equal(reaches(me, undefined, true), true);
  // An automation that couldn't be read reaches everyone, whoever named it.
  assert.equal(reaches(me, { job: "backup", followed: true, unknown: true }, true), true);
  assert.equal(reaches(me, { job: "backup", followed: true }, true), false);
  assert.equal(reaches(me, { job: "backup", followed: true }, false), true);
  assert.equal(reaches(me, { job: "backup", followed: false }, true), true);
  // Whether anyone named it is read from the devices it goes to.
  assert.deepEqual(judgeAgainst({ job: "backup", followed: false }, [them, { people: [mine], chats: ["agent:juno:cron:backup"] }]), { job: "backup", followed: true });
  assert.deepEqual(judgeAgainst({ job: "backup", followed: true }, [them]), { job: "backup", followed: false });
});

test("the device list is read again only when its file changes", () => {
  const folder = mkdtempSync(join(tmpdir(), "moonstone-people-"));
  try {
    const key = createECDH("prime256v1");
    key.generateKeys();
    const device = (id: string) => parseDevice({ id, forwarder: `${forwarderOrigin()}/v1/forward/${id}`, token: "t", p256dh: key.getPublicKey().toString("base64url"), auth: randomBytes(16).toString("base64url"), people: [mine] })!;
    const path = join(folder, "devices.json");
    const file = new DeviceFile(path);
    file.add(device("a"));
    assert.deepEqual(file.list().map((d) => d.id), ["a"]);
    file.add(device("b"));
    assert.deepEqual(file.list().map((d) => d.id), ["a", "b"]);
    // Written by another copy of the plugin: read again.
    writeFileSync(path, JSON.stringify([device("c")]));
    assert.deepEqual(file.list().map((d) => d.id), ["c"]);
    // A caller changing its copy of the list leaves the next one whole.
    file.list().pop();
    assert.equal(file.list().length, 1);
  } finally { rmSync(folder, { recursive: true }); }
});

test("a person's own devices quiet a reply only once the gateway is shared", () => {
  const device = { gatewayDevice: "phone", devices: ["phone", "mac"] };
  assert.deepEqual(quietingDevices(device, true).devices, ["phone", "mac"]);
  assert.equal(quietingDevices(device, false).devices, undefined);
});
