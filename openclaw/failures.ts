// A failed scheduled task's alert, held while OpenClaw retries the job or hands the failure to an
// agent.
// - OpenClaw retries a run that failed on a passing error (overloaded, rate limited, a dropped
//   connection, a timeout), by default 30 s, 1 min and 5 min later, when that's sooner than its next
//   run, and alerts only once those fail too (`resolveTransientCronRetryDecision`). The hook doesn't
//   say a retry is coming, so a failure whose job runs again within 5 minutes waits for that run,
//   three in a row at most and 15 minutes past its time at most: a run that works drops it.
// - From 2026.11.10 a job an agent made in a chat gets a turn there when it fails ("Automation repair
//   request from the scheduler…"), and the agent's reply, which alerts as a reply, is the person's
//   notice. The failed alert waits for that turn and goes only where its reply doesn't alert: the
//   agent stayed silent, the turn never came, or the chat is muted on that device. OpenClaw starts
//   that turn while it retries only for a job's own timeout, which it means to tell at once, so the
//   turn decides even then.
// Neither the retries nor the turn's prompt row is a promise of OpenClaw's: README.md, "What could
// break between OpenClaw releases".
import type { Message } from "./route.ts";
import { isAtLeast } from "./version.ts";

/** The first OpenClaw that hands a failure to the agent of the chat the job was made in. */
const REPAIR_VERSION = [2026, 11, 10] as const;

/** Whether this OpenClaw hands failures to agents, from its `runtime.version` (`2026.11.10`, maybe
 * with a suffix). Unknown is no: its alerts go at once, as before. */
export function repairsFailures(version: unknown): boolean {
  return isAtLeast(version, REPAIR_VERSION);
}

/** The repair turn's prompt, from `onSessionTranscriptUpdate`: a `user` row the scheduler wrote
 * (`provenance.sourceTool: cron_failure_repair`) naming the job as "(id <job>)", in the chat the
 * agent will answer in, with the run that answers it when the row says (`__openclaw.runId`). */
export function repairBrief(update: { target?: { sessionKey?: string }; message?: any }): Brief | null {
  const message = update.message;
  const sessionKey = update.target?.sessionKey;
  if (message?.role !== "user" || message.provenance?.sourceTool !== "cron_failure_repair" || !sessionKey) return null;
  const text = typeof message.content === "string" ? message.content
    : Array.isArray(message.content) ? message.content.map((block: any) => typeof block?.text === "string" ? block.text : "").join("\n") : "";
  const jobId = text.match(/\(id ([^\s)]+)\)/u)?.[1];
  const runId = typeof message.__openclaw?.runId === "string" ? message.__openclaw.runId : undefined;
  return jobId ? { jobId, sessionKey, ...(runId ? { runId } : {}) } : null;
}

/** The scheduler stamps a new alert cycle after applying the job's threshold, retry and cooldown
 * rules. Delivery status alone also counts retries of an old notification. Jobs without a policy
 * keep Moonstone's own alert, even when OpenClaw has no destination. See README, "What could break between OpenClaw releases". */
export function failureDecision(job: {
  failureAlert?: false | object;
  state?: { lastRunAtMs?: number; lastFailureAlertAtMs?: number };
} | undefined, runAtMs: number | undefined, hasDefaults: boolean): boolean | undefined {
  if (!job) return undefined;
  if (job.failureAlert === false) return false;
  if (!job.failureAlert && !hasDefaults) return undefined;
  if (runAtMs === undefined || job.state?.lastRunAtMs !== runAtMs) return undefined;
  return (job.state.lastFailureAlertAtMs ?? -1) >= runAtMs;
}

type Brief = { jobId: string; sessionKey: string; runId?: string };

type Timer = ReturnType<typeof setTimeout>;
type Clock = { later: typeof setTimeout; cancel: typeof clearTimeout; briefMs: number; runMs: number; retryMs: number };
/** The turn's prompt lands seconds after the failure (5 s on 2026.11.10), later behind a run already
 * going in that chat; the turn itself, like a retried run, is the agent's to finish, within OpenClaw's
 * own limit. OpenClaw's last retry comes 5 minutes after a failure. */
const clock: Clock = { later: setTimeout, cancel: clearTimeout, briefMs: 90_000, runMs: 15 * 60_000, retryMs: 5 * 60_000 };
/** OpenClaw's retries after one failure (`DEFAULT_MAX_TRANSIENT_RETRIES`). */
const RETRIES = 3;

type Send = (message: Message, toldIn?: string) => Promise<unknown> | void;

/** `send(message, toldIn)`: `toldIn` is the chat whose reply already told the person, for the
 * devices that alert that reply to skip it. `repairs`: the gateway hands failures to agents
 * (`repairsFailures`). */
export class HeldFailures {
  /** By job. `briefed` orders the turns begun in one chat, which run one after another there;
   * `retries` counts the runs in a row this alert has waited for. */
  private held = new Map<string, { message: Message; timer: Timer; sessionKey?: string; runId?: string; briefed?: number; retries?: number }>();
  private briefs = 0;
  private send: Send;
  private repairs: boolean;
  private time: Clock;

  constructor(send: Send, repairs: boolean, time: Clock = clock) {
    this.send = send; this.repairs = repairs; this.time = time;
  }

  /** A job failed, and runs next in `nextRunIn` ms. Its alert waits for that run when it's a retry,
   * else for the turn that hands it to an agent, where the gateway has one, else goes now. A newer
   * failure of the same job replaces it. */
  failed(jobId: string, message: Message, nextRunIn?: number) {
    const old = this.held.get(jobId);
    if (old) this.time.cancel(old.timer);
    const retries = old?.retries ?? 0;
    if (nextRunIn !== undefined && nextRunIn <= this.time.retryMs && retries < RETRIES) {
      this.held.set(jobId, { message, retries: retries + 1, timer: this.wait(jobId, Math.max(0, nextRunIn + this.time.runMs)) });
    } else if (this.repairs) {
      this.held.set(jobId, { message, timer: this.wait(jobId, this.time.briefMs) });
    } else {
      this.held.delete(jobId);
      this.send(message);
    }
  }

  /** The job ran again and worked, as OpenClaw counts it (`status: ok`), whether or not its result
   * was delivered: its failure no longer needs telling, as OpenClaw's own alert doesn't. A failure an
   * agent was handed waits for its turn. */
  succeeded(jobId: string) {
    const held = this.held.get(jobId);
    if (!held || held.sessionKey) return;
    this.time.cancel(held.timer);
    this.held.delete(jobId);
  }

  /** The turn began in `sessionKey`: the alert waits for that chat's run to end. */
  brief({ jobId, sessionKey, runId }: Brief) {
    const held = this.held.get(jobId);
    if (!held || held.sessionKey) return;
    this.time.cancel(held.timer);
    Object.assign(held, { sessionKey, runId, briefed: ++this.briefs, timer: this.wait(jobId, this.time.runMs) });
  }

  /** A run ended in `sessionKey`. `replied`: with a reply that alerts as one (an app chat's). It
   * answers one job: the one whose prompt named this run, else the first begun in that chat. */
  ended(sessionKey: string, replied: boolean, runId?: string) {
    const waiting = [...this.held].filter(([, held]) => held.sessionKey === sessionKey);
    const [jobId, held] = waiting.find(([, held]) => runId && held.runId === runId)
      ?? waiting.sort(([, a], [, b]) => a.briefed! - b.briefed!)[0] ?? [];
    if (!jobId || !held) return;
    this.time.cancel(held.timer);
    this.held.delete(jobId);
    this.send(held.message, replied ? sessionKey : undefined);
  }

  /** Stopping: what's held goes now rather than never; settles once it has. */
  close(): Promise<unknown> {
    return Promise.all([...this.held.keys()].map((jobId) => this.release(jobId)));
  }

  private wait(jobId: string, ms: number): Timer {
    const timer = this.time.later(() => this.release(jobId), ms);
    timer.unref?.();
    return timer;
  }

  private release(jobId: string) {
    const held = this.held.get(jobId);
    if (!held) return;
    this.time.cancel(held.timer);
    this.held.delete(jobId);
    return this.send(held.message);
  }
}
