import { mkdirSync } from "node:fs";
import { dirname } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { setTimeout as sleep } from "node:timers/promises";

/**
 * Takes a lock shared by every process that uses the data folder. Returns a function that frees it,
 * or nothing if another run holds it. SQLite frees the lock even if the process that holds it crashes.
 */
export function tryLock(file: string): (() => void) | undefined {
  mkdirSync(dirname(file), { recursive: true });
  const db = new DatabaseSync(file);
  try {
    db.exec("BEGIN EXCLUSIVE");
    return () => db.close();
  } catch (error) {
    db.close();
    if ((error as { errcode?: number }).errcode === 5) return undefined; // SQLITE_BUSY
    throw error;
  }
}

export async function waitForLock(file: string, onWait?: () => void): Promise<() => void> {
  let release = tryLock(file);
  if (!release) onWait?.();
  while (!release) {
    await sleep(100);
    release = tryLock(file);
  }
  return release;
}
