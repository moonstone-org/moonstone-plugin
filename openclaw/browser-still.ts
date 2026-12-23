// A sharp still of the agent's page, for a person watching or using it in Moonstone. OpenClaw's
// live picture (`browser.request` `POST /screencast`) has one pixel for each of the page's CSS
// pixels, so on a phone, whose screen has three, a page laid out for it reads soft. Once the page
// holds still the app asks for one of these and shows it in the live picture's place. Taken in the
// tab itself, over the DevTools port of the gateway's own Chrome, without resizing the page or
// moving its focus. Owner only, as the live picture is. See README.md.
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";
import { tabSocket, type Connect, type Gateway } from "./browser-pointer.ts";

/** Chrome answers in under 200 ms; past this the page is busy and the app keeps its live picture. */
const TIMEOUT_MS = 5_000;
/** The most pixels a still may have: a 1440 by 900 page at three to one. */
const MOST_PIXELS = 12_000_000;

/** What the app may ask for: the tab, and how many pixels for each CSS pixel. */
export function parseStill(params: any): { targetId: string; profile?: string; scale: number } | undefined {
  const { targetId, profile, scale } = params ?? {};
  if (typeof targetId !== "string" || !/^[A-Fa-f0-9]{16,64}$/u.test(targetId)) return undefined;
  if (profile !== undefined && (typeof profile !== "string" || !/^[\w-]{1,64}$/u.test(profile))) return undefined;
  if (typeof scale !== "number" || !Number.isFinite(scale) || scale < 1 || scale > 3) return undefined;
  return { targetId, profile, scale };
}

/** The part of the page showing, from Chrome's own layout, at a scale its size allows. */
export function clip(viewport: any, scale: number): { x: number; y: number; width: number; height: number; scale: number } | undefined {
  const { pageX, pageY, clientWidth: width, clientHeight: height } = viewport ?? {};
  if (![pageX, pageY, width, height].every((n) => typeof n === "number" && Number.isFinite(n)) || width < 1 || height < 1) return undefined;
  return { x: pageX, y: pageY, width, height, scale: Math.min(scale, Math.sqrt(MOST_PIXELS / (width * height))) };
}

/** One still over a socket of its own, closed after it. */
export async function takeStill(url: string, scale: number, connect: Connect, timeoutMs = TIMEOUT_MS) {
  const socket = connect(url);
  let id = 0;
  const waiting = new Map<number, { done: (result: any) => void; fail: (error: Error) => void }>();
  const failAll = (message: string) => {
    for (const { fail } of waiting.values()) fail(new Error(message));
    waiting.clear();
  };
  const timer = setTimeout(() => { failAll("the page didn't answer"); socket.close(); }, timeoutMs);
  try {
    await new Promise<void>((done, fail) => {
      waiting.set(0, { done, fail });
      socket.onopen = () => { waiting.delete(0); done(); };
      socket.onerror = () => failAll("DevTools refused the connection");
      socket.onclose = () => failAll("DevTools closed the connection");
      socket.onmessage = (message) => {
        try {
          const reply = JSON.parse(String(message.data));
          const asked = waiting.get(reply.id);
          waiting.delete(reply.id);
          if (reply.error) asked?.fail(new Error(String(reply.error.message ?? "Chrome refused")));
          else asked?.done(reply.result);
        } catch {}
      };
    });
    const call = (method: string, params: object = {}) => new Promise<any>((done, fail) => {
      waiting.set(++id, { done, fail });
      socket.send(JSON.stringify({ id, method, params }));
    });
    const part = clip((await call("Page.getLayoutMetrics"))?.cssVisualViewport, scale);
    if (!part) throw new Error("the page has no size");
    const shot = await call("Page.captureScreenshot", { format: "webp", quality: 82, optimizeForSpeed: true, captureBeyondViewport: false, clip: part });
    if (typeof shot?.data !== "string") throw new Error("Chrome sent no picture");
    return { type: "image/webp", data: shot.data as string, width: part.width, height: part.height, scale: part.scale };
  } finally {
    clearTimeout(timer);
    socket.close();
  }
}

export function registerBrowserStill(api: Pick<OpenClawPluginApi, "registerGatewayMethod">, gateway: () => Gateway | undefined,
                                     connect: Connect = (url) => new WebSocket(url)) {
  /** The still under way on each tab: a second ask for the same waits for it rather than have
   * Chrome draw the page twice. */
  const taking = new Map<string, Promise<any>>();

  api.registerGatewayMethod("moonstone.browser.still", async ({ params, client, respond }) => {
    if (!client?.connect?.scopes?.includes("operator.admin")) {
      return respond(false, undefined, { code: "FORBIDDEN", message: "needs operator.admin" });
    }
    const asked = parseStill(params);
    if (!asked) return respond(false, undefined, { code: "INVALID_REQUEST", message: "invalid still" });
    const { targetId, profile, scale } = asked;
    const key = `${targetId} ${scale}`;
    try {
      let still = taking.get(key);
      if (!still) {
        still = (async () => {
          const from = gateway();
          if (!from) throw new Error("the plugin isn't running");
          // The gateway's own list names the tab's socket, and leaves out a page its rules refuse.
          const [tabs] = await from.browser([{ method: "GET", path: "/tabs", query: profile ? { profile } : undefined }]);
          const url = tabSocket(tabs, targetId);
          if (!url) throw new Error("tab not found");
          return await takeStill(url, scale, connect);
        })().finally(() => { taking.delete(key); });
        taking.set(key, still);
      }
      respond(true, await still);
    } catch (error) {
      respond(false, undefined, { code: "UNAVAILABLE", message: error instanceof Error ? error.message : "no still" });
    }
  }, { scope: "operator.admin" });
}
