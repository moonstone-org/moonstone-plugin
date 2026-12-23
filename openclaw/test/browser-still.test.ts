import assert from "node:assert/strict";
import { test } from "node:test";
import { clip, parseStill, registerBrowserStill, takeStill } from "../browser-still.ts";

const targetId = "60D38F80EDBF8BB29C17854AB17802EA";
const wsUrl = `ws://127.0.0.1:18800/devtools/page/${targetId}`;
const viewport = { offsetX: 0, offsetY: 0, pageX: 0, pageY: 1000, clientWidth: 402, clientHeight: 640, scale: 1, zoom: 1 };

/** A DevTools page socket that answers the two calls a still takes. */
function fakeDevTools({ silent = false, refuses = false } = {}) {
  const sent: any[] = [];
  let open = 0;
  const connect = (url: string) => {
    open++;
    const socket: any = {
      url,
      send(data: string) {
        const message = JSON.parse(data);
        sent.push(message);
        if (silent) return;
        const reply = refuses && message.method === "Page.captureScreenshot" ? { error: { message: "Unable to capture screenshot" } }
          : { result: message.method === "Page.getLayoutMetrics" ? { cssVisualViewport: viewport } : { data: "d2VicA==" } };
        queueMicrotask(() => socket.onmessage?.({ data: JSON.stringify({ id: message.id, ...reply }) }));
      },
      close() { open--; queueMicrotask(() => socket.onclose?.()); },
    };
    queueMicrotask(() => socket.onopen?.());
    return socket as WebSocket;
  };
  return { connect, sent, get open() { return open; } };
}

type Answer = { ok: boolean; payload?: any; error?: any };
function gatewayMethod(devTools: ReturnType<typeof fakeDevTools>, tabs: unknown = { tabs: [{ targetId, wsUrl }] }) {
  let method: any;
  const asked: any[] = [];
  registerBrowserStill({ registerGatewayMethod: (_name: string, handler: any) => { method = handler; } } as any,
                       () => ({ browser: async (requests: any[]) => { asked.push(...requests); return [tabs]; } }), devTools.connect);
  const call = (params: unknown, scopes = ["operator.admin"]) => new Promise<Answer>((done) => {
    method({ params, client: { connect: { scopes } }, respond: (ok: boolean, payload: any, error: any) => done({ ok, payload, error }) });
  });
  return { call, asked };
}

test("a still's ask is checked before anything reaches the browser", () => {
  assert.deepEqual(parseStill({ targetId, scale: 3 }), { targetId, profile: undefined, scale: 3 });
  assert.equal(parseStill({ targetId, scale: 0.5 }), undefined);
  assert.equal(parseStill({ targetId, scale: 40 }), undefined);
  assert.equal(parseStill({ targetId, scale: "3" }), undefined);
  assert.equal(parseStill({ targetId: "t2", scale: 2 }), undefined);
  assert.equal(parseStill({ targetId, profile: "../x", scale: 2 }), undefined);
});

test("a still covers what's showing, where the page is scrolled to, within a size", () => {
  assert.deepEqual(clip(viewport, 3), { x: 0, y: 1000, width: 402, height: 640, scale: 3 });
  const huge = clip({ ...viewport, clientWidth: 1280, clientHeight: 9000 }, 3)!;
  assert.ok(huge.scale < 1.1 && huge.width === 1280);
  assert.equal(clip({}, 2), undefined);
});

test("an owner gets a still of the tab the gateway lists, and the socket closes", async () => {
  const devTools = fakeDevTools();
  const { call, asked } = gatewayMethod(devTools);
  const answer = await call({ targetId, profile: "openclaw", scale: 2 });
  assert.equal(answer.ok, true);
  assert.deepEqual(answer.payload, { type: "image/webp", data: "d2VicA==", width: 402, height: 640, scale: 2 });
  assert.deepEqual(asked, [{ method: "GET", path: "/tabs", query: { profile: "openclaw" } }]);
  assert.deepEqual(devTools.sent.map((message) => message.method), ["Page.getLayoutMetrics", "Page.captureScreenshot"]);
  assert.equal(devTools.sent[1].params.clip.y, 1000);
  assert.equal(devTools.open, 0);
});

test("nobody else gets one, nor of a tab the gateway doesn't list or refuses", async () => {
  const devTools = fakeDevTools();
  assert.equal((await gatewayMethod(devTools).call({ targetId, scale: 2 }, ["operator.read", "operator.write"])).error.code, "FORBIDDEN");
  assert.equal((await gatewayMethod(devTools, { tabs: [] }).call({ targetId, scale: 2 })).ok, false);
  assert.equal((await gatewayMethod(devTools, { tabs: [{ targetId, wsUrl, urlUnavailableReason: "navigation-blocked" }] }).call({ targetId, scale: 2 })).ok, false);
  assert.equal(devTools.sent.length, 0);
});

test("two asks for the same still draw the page once", async () => {
  const devTools = fakeDevTools();
  const { call } = gatewayMethod(devTools);
  const answers = await Promise.all([call({ targetId, scale: 2 }), call({ targetId, scale: 2 })]);
  assert.deepEqual(answers.map((answer) => answer.ok), [true, true]);
  assert.equal(devTools.sent.filter((message) => message.method === "Page.captureScreenshot").length, 1);
});

test("a page that doesn't answer, or Chrome refusing, is an error and leaves nothing open", async () => {
  const silent = fakeDevTools({ silent: true });
  await assert.rejects(takeStill(wsUrl, 2, silent.connect, 20), /didn't answer/);
  assert.equal(silent.open <= 0, true);
  const refuses = fakeDevTools({ refuses: true });
  await assert.rejects(takeStill(wsUrl, 2, refuses.connect), /Unable to capture/);
});
