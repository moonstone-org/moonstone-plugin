// OpenClaw's release, as `runtime.version` gives it to a plugin, for behavior that came in one.

/** Whether `version` (`2026.11.10`, maybe with a suffix) is `floor` or later. Unknown is no. */
export function isAtLeast(version: unknown, floor: readonly [number, number, number]): boolean {
  if (typeof version !== "string") return false;
  const parts = version.match(/^(\d+)\.(\d+)\.(\d+)/u)?.slice(1).map(Number);
  if (!parts) return false;
  for (let i = 0; i < 3; i++) if (parts[i] !== floor[i]) return parts[i] > floor[i];
  return true;
}
