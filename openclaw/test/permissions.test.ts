import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { parseAsk, permissionsToolName, registerPermissions } from "../permissions.ts";

const ask = { mode: "full", reason: "To check the automation's last run and retry it." };

function harness() {
  let factory: any;
  let names: string[] = [];
  registerPermissions({ registerTool: (registered: any, options: any) => { factory = registered; names = options.names; } } as any);
  const tool = Array.isArray(factory) ? factory[0] : factory({})[0];
  return { names, tool, run: (params: Record<string, unknown>) => tool.execute("call-1", params) };
}

test("the tool changes nothing: it tells the agent to stop and wait for the person's switch", async () => {
  const h = harness();
  assert.deepEqual(h.names, [permissionsToolName]);
  const result = await h.run(ask);
  const text = result.content[0].text;
  assert.match(text, /switch it to Full access/u);
  assert.match(text, /Nothing has changed yet\. End your reply now/u);
  assert.match(text, /no card shows/u);
  assert.deepEqual(result.details, { shown: true });
});

test("an ask for a mode the app can't switch to, or with no reason, goes back to the agent", async () => {
  const h = harness();
  // Read only narrows: nobody asks for it, and the card offers no switch to it.
  await assert.rejects(h.run({ ...ask, mode: "read-only" }), /mode must be one of guarded, workspace, full/u);
  await assert.rejects(h.run({ ...ask, mode: undefined }), /mode must be one of/u);
  await assert.rejects(h.run({ ...ask, reason: " \n " }), /Write the reason/u);
  await assert.rejects(h.run({ ...ask, reason: "x".repeat(201) }), /Shorten the reason/u);
  assert.deepEqual(parseAsk({ mode: "workspace", reason: "  To run\nthe tests.\u0007 ", extra: 1 }), { mode: "workspace", reason: "To run the tests." });
});

test("the manifest declares the tool", () => {
  const manifest = JSON.parse(readFileSync(new URL("../../openclaw.plugin.json", import.meta.url), "utf8"));
  assert.ok(manifest.contracts.tools.includes(permissionsToolName));
});
