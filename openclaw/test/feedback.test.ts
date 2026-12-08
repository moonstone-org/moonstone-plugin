import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { draftText, feedbackToolName, parseDraft, registerFeedback, sendFeedbackLink } from "../feedback.ts";

const draft = { kind: "bug", from: "person", title: "Voice note cut off", details: "I recorded 40 seconds and only 12 arrived." };

function harness() {
  let factory: any;
  let names: string[] = [];
  registerFeedback({ registerTool: (registered: any, options: any) => { factory = registered; names = options.names; } } as any);
  const tool = Array.isArray(factory) ? factory[0] : factory({})[0];
  return { names, tool, run: (params: Record<string, unknown>) => tool.execute("call-1", params) };
}

test("the tool sends nothing: it tells the agent the person sends the draft from its card", async () => {
  const realFetch = globalThis.fetch;
  let fetched = 0;
  globalThis.fetch = (async () => { fetched += 1; return new Response(null, { status: 201 }); }) as typeof globalThis.fetch;
  try {
    const h = harness();
    assert.deepEqual(h.names, [feedbackToolName]);
    const result = await h.run(draft);
    const text = result.content[0].text;
    assert.match(text, /never say it was sent/u);
    assert.match(text, /call moonstone_feedback again with the whole revised draft/u);
    assert.ok(text.includes(`[Send Feedback](${sendFeedbackLink(draft as any)})`), "a link for a person reached outside Moonstone");
    assert.deepEqual(result.details, { shown: true });
    assert.equal(fetched, 0);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("a draft missing a field, or too long for its card, goes back to the agent", async () => {
  const h = harness();
  await assert.rejects(h.run({ ...draft, kind: "rant" }), /kind must be one of/u);
  // Who raised it: the team files the person's as a tester's feedback, the agent's as an agent report.
  await assert.rejects(h.run({ ...draft, from: undefined }), /from must be person/u);
  await assert.rejects(h.run({ ...draft, from: "team" }), /from must be person/u);
  await assert.rejects(h.run({ ...draft, title: " \n " }), /title/u);
  await assert.rejects(h.run({ ...draft, details: "x".repeat(401) }), /Shorten the details/u);
  const parsed = parseDraft({ ...draft, title: "  Voice\nnote  ", details: "One.\r\n\r\n\r\n\u0007Two.", quote: "dropped" });
  assert.deepEqual(parsed, { kind: "bug", from: "person", title: "Voice note", details: "One.\n\nTwo." });
  assert.equal(draftText(parsed as any), "Voice note\n\nOne.\n\nTwo.");
});

test("the link opens Send Feedback with the draft, parentheses and all", () => {
  const link = new URL(sendFeedbackLink(draft as any));
  assert.equal(link.protocol + link.host, "moonstone:feedback");
  assert.equal(link.searchParams.get("text"), draftText(draft as any));
  // A parenthesis in the draft can't end the Markdown link early.
  const parenthesized = { ...draft, details: "It stopped (after 12 s) :)" } as any;
  assert.doesNotMatch(sendFeedbackLink(parenthesized), /[()]/u);
  assert.equal(new URL(sendFeedbackLink(parenthesized)).searchParams.get("text"), draftText(parenthesized));
});

test("the manifest declares the tool", () => {
  const manifest = JSON.parse(readFileSync(new URL("../../openclaw.plugin.json", import.meta.url), "utf8"));
  assert.ok(manifest.contracts.tools.includes(feedbackToolName));
});
