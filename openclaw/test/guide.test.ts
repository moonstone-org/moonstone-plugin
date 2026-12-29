import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { guideToolName, registerGuideTool, stripSection } from "../guide.ts";

function harness(list: () => Promise<any>, openclaw?: string, config?: any) {
  let factory: any;
  let names: string[] = [];
  registerGuideTool({ registerTool: (registered: any, options: any) => { factory = registered; names = options.names; }, runtime: { version: openclaw, nodes: { list }, config: { current: () => config } } } as any, "9.9.9");
  return { names, tool: () => factory({ sessionKey: "agent:juno:ios-native-chat" })[0] };
}

test("the guide tool returns the guide, then which Moonstone devices share right now", async () => {
  const h = harness(async () => ({ nodes: [
    { nodeId: "mac-1", clientId: "openclaw-macos", clientMode: "node", deviceFamily: "Mac", connected: true, commands: ["moonstone.places.show"] },
    { nodeId: "openclaw-app", clientId: "openclaw-ios", clientMode: "node", deviceFamily: "iPhone", connected: true, commands: ["canvas.present"] },
    { nodeId: "other", clientId: "some-other-node", deviceFamily: "Linux", connected: true },
  ] }));
  assert.deepEqual(h.names, [guideToolName]);
  const tool = h.tool();
  assert.equal(tool.catalogMode, "direct-only");
  const text = (await tool.execute("call-1", {})).content[0].text;
  assert.ok(text.startsWith("# Moonstone, for agents\n"));
  assert.match(text, /^## OpenClaw$/m);
  assert.match(text, /^## External docs$/m);
  assert.doesNotMatch(text, /^## Hermes$/m);
  assert.doesNotMatch(text, /::preview\{file=/);
  assert.doesNotMatch(text, /\n\n\n/);
  assert.match(text, /Moonstone Plugin 9\.9\.9/);
  // Only Moonstone's own node: OpenClaw's app shares its client id, and other nodes aren't devices.
  assert.match(text, /Sharing with agents right now: Mac\.\n/);
});

test("without a node inventory the guide still answers", async () => {
  const text = (await harness(async () => { throw new Error("no nodes"); }).tool().execute("call-1", {})).content[0].text;
  assert.match(text, /## How this guide works/);
  assert.doesNotMatch(text, /Sharing with agents/);
});

test("the guide says whether this OpenClaw connects services in a chat, by its version", async () => {
  const text = async (openclaw?: string) => (await harness(async () => ({ nodes: [] }), openclaw).tool().execute("call-1", {})).content[0].text;
  assert.match(await text("2026.12.8"), /- OpenClaw 2026\.12\.8, with the Moonstone Plugin 9\.9\.9\.\n- It connects online services in a chat/);
  assert.match(await text("2026.12.1-beta.2"), /It connects online services in a chat/);
  assert.match(await text("2026.11.10"), /only through Settings › your gateway › Connectors: OpenClaw 2026\.12\.1 and later/);
  // A version it can't read gets the Connectors link, which works on every gateway.
  assert.match(await text(), /- OpenClaw, with the Moonstone Plugin 9\.9\.9\.\n- It connects online services only through Settings/);
});

test("the guide says whether this OpenClaw can hand over the agent's browser, by its version", async () => {
  const text = async (openclaw?: string) => (await harness(async () => ({ nodes: [] }), openclaw).tool().execute("call-1", {})).content[0].text;
  assert.match(await text("2026.11.10"), /- It hands your browser to the person with `ask_user`'s `requiredAction`\./);
  assert.match(await text("2026.12.8"), /It hands your browser to the person/);
  // Older gateways refuse the field (DEV-1136), and so the guide's browser line has the agent say to update.
  assert.match(await text("2026.10.7"), /- It can't hand over your browser: `ask_user` takes `requiredAction` from OpenClaw 2026\.11\.10\./);
  assert.match(await text(), /It can't hand over your browser/);
  assert.match(await text("2026.10.7"), /can't hand over your browser, skip that call/);
});

test("the guide sends them to the computer's screen, shared yet or not", async () => {
  const text = async (config?: any) => (await harness(async () => ({ nodes: [] }), "2026.12.8", config).tool().execute("call-1", {})).content[0].text;
  assert.match(await text({ desktop: { host: { enabled: true } } }), /- This computer shares its screen with them: `\[Watch my screen\]\(moonstone:\/\/screen\)` opens it\./);
  assert.match(await text({}), /- This computer doesn't share its screen with them yet: .* offers to turn that on\./);
  assert.match(await text(), /doesn't share its screen with them yet/);
});

test("stripSection drops only the requested ## section without mangling neighbors or code fences", () => {
  const sample = "# Title\r\n\r\n## Shared\r\n\r\nKeep.\r\n\r\n## Drop\r\n\r\n```md\r\n## KeepNext\r\n```\r\n\r\n### Sub\r\n\r\nGone.\r\n\r\n## KeepNext\r\n\r\nStill here.\r\n";
  assert.equal(stripSection(sample, "Drop"), "# Title\n\n## Shared\n\nKeep.\n\n## KeepNext\n\nStill here.");
  assert.equal(stripSection(sample, "KeepNext"), "# Title\n\n## Shared\n\nKeep.\n\n## Drop\n\n```md\n## KeepNext\n```\n\n### Sub\n\nGone.");
  assert.equal(stripSection(sample, "Missing"), sample.replace(/\r\n/gu, "\n").trimEnd());
});

test("Hermes ships the same guide, and the manifest declares the tool", () => {
  const guide = readFileSync(new URL("../../guide.md", import.meta.url), "utf8");
  assert.equal(readFileSync(new URL("../../hermes/guide.md", import.meta.url), "utf8"), guide, "run `npm run build` to copy plugins/guide.md into hermes/");
  const manifest = JSON.parse(readFileSync(new URL("../../openclaw.plugin.json", import.meta.url), "utf8"));
  assert.ok(manifest.contracts.tools.includes(guideToolName));
});
