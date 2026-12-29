import { createHash, randomBytes } from "node:crypto";
import { chmodSync, mkdirSync } from "node:fs";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { latestCommit } from "./git.ts";
import { waitForLock } from "./lock.ts";
import { UserError } from "./types.ts";

/** The GitHub App people sign in to. It can only read code. Neither value is secret. */
const CLIENT_ID = "Iv23liuXA6gn3DcOX221";
export const APP_LINK = "https://github.com/apps/codebase-helper-jas";
export const SIGN_IN_PAGE = "https://github.com/login/device";

/** The person whose computer this is. */
export const OWNER = "owner";

const RECHECK_MS = 5 * 60_000;

type SignIn = { access_token: string; refresh_token: string; expires_at: number };
type GitHubReply = { access_token?: string; refresh_token?: string; expires_in?: number; device_code?: string; user_code?: string; error?: string };

/** What GitHub shows: the newest commit, and the token needed to see it. No token means the repo is public. */
export type Found = { commit: string; token?: string };

const hash = (key: string) => createHash("sha256").update(key).digest("hex");

async function askGitHub(path: string, fields: Record<string, string>): Promise<GitHubReply> {
  const response = await fetch(`https://github.com/login/${path}`, {
    method: "POST",
    headers: { Accept: "application/json" },
    body: new URLSearchParams({ client_id: CLIENT_ID, ...fields }),
    signal: AbortSignal.timeout(10_000),
  }).catch(() => undefined);
  if (!response?.ok) throw new UserError("GitHub sign-in could not be reached. Try again later.");
  return (await response.json()) as GitHubReply;
}

/**
 * Who may connect, and each person's own GitHub sign-in. One key belongs to one person, and only its hash is kept.
 * GitHub's tokens are kept in people.db, which only this computer's user can open. They are never logged or shown.
 */
export class People {
  readonly #db: DatabaseSync;
  readonly #file: string;
  /** Codes that people were shown but have not entered yet. */
  readonly #waiting = new Map<string, { deviceCode: string; userCode: string }>();
  readonly #checked = new Map<string, { canRead: boolean; at: number }>();

  constructor(dataDir: string) {
    mkdirSync(dataDir, { recursive: true });
    this.#file = join(dataDir, "people.db");
    this.#db = new DatabaseSync(this.#file);
    chmodSync(this.#file, 0o600);
    // secure_delete overwrites what is deleted, so that no token stays behind in the file.
    this.#db.exec(`
      PRAGMA busy_timeout = 10000;
      PRAGMA secure_delete = ON;
      CREATE TABLE IF NOT EXISTS people (
        name TEXT PRIMARY KEY, key_hash TEXT UNIQUE, access_token TEXT, refresh_token TEXT, expires_at INTEGER, last_used INTEGER
      );
    `);
  }

  close(): void {
    this.#db.close();
  }

  hasKeys(): boolean {
    return this.#db.prepare("SELECT 1 FROM people WHERE key_hash IS NOT NULL").get() !== undefined;
  }

  /** Returns a new key, which can't be shown again. Any key this person had stops working. */
  makeKey(name: string): string {
    if (!/^[a-z0-9-]{1,30}$/.test(name)) throw new UserError("A name can have small letters, digits and hyphens, such as anna.");
    const key = randomBytes(32).toString("hex");
    this.#db.prepare("INSERT INTO people (name, key_hash) VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET key_hash = excluded.key_hash").run(name, hash(key));
    return key;
  }

  cancelKey(name: string): void {
    if (this.#db.prepare("UPDATE people SET key_hash = NULL WHERE name = ?").run(name).changes === 0) throw new UserError(`There is no key for "${name}".`);
  }

  /** Looking up the hash of a long random key gives away nothing useful about the key through timing. */
  whoHas(key: string): string | undefined {
    return this.#db.prepare("SELECT name FROM people WHERE key_hash = ?").get(hash(key))?.name as string | undefined;
  }

  /** Returns the code to enter on GitHub's sign-in page, or nothing once the person has signed in. */
  async signIn(name: string): Promise<string | undefined> {
    const waiting = this.#waiting.get(name);
    if (waiting) {
      const reply = await askGitHub("oauth/access_token", { device_code: waiting.deviceCode, grant_type: "urn:ietf:params:oauth:grant-type:device_code" });
      if (reply.error === "authorization_pending" || reply.error === "slow_down") return waiting.userCode;
      this.#waiting.delete(name);
      if (reply.access_token) return this.#save(name, reply);
    }
    const { device_code: deviceCode, user_code: userCode } = await askGitHub("device/code", {});
    if (!deviceCode || !userCode) throw new UserError("GitHub sign-in did not start. Try again later.");
    this.#waiting.set(name, { deviceCode, userCode });
    return userCode;
  }

  #save(name: string, reply: GitHubReply): undefined {
    this.#checked.clear();
    this.#db
      .prepare(
        `INSERT INTO people (name, access_token, refresh_token, expires_at, last_used) VALUES (?1, ?2, ?3, ?4, ?5)
         ON CONFLICT (name) DO UPDATE SET access_token = ?2, refresh_token = ?3, expires_at = ?4, last_used = ?5`,
      )
      .run(name, reply.access_token!, reply.refresh_token ?? "", Date.now() + (reply.expires_in ?? 8 * 3600) * 1000, Date.now());
  }

  #signedIn(name: string): SignIn | undefined {
    const row = this.#db.prepare("SELECT access_token, refresh_token, expires_at FROM people WHERE name = ? AND access_token IS NOT NULL").get(name);
    return row as SignIn | undefined;
  }

  isSignedIn(name: string): boolean {
    return this.#signedIn(name) !== undefined;
  }

  /** A token that works now, renewed if it is about to end. */
  async #token(name: string): Promise<string | undefined> {
    const isFresh = (signIn?: SignIn) => signIn && signIn.expires_at > Date.now() + 60_000;
    if (!this.#signedIn(name) || isFresh(this.#signedIn(name))) return this.#signedIn(name)?.access_token;
    const release = await waitForLock(`${this.#file}.lock`); // GitHub lets each renewal token be used once.
    try {
      const signIn = this.#signedIn(name);
      if (!signIn || isFresh(signIn)) return signIn?.access_token;
      const reply = await askGitHub("oauth/access_token", { grant_type: "refresh_token", refresh_token: signIn.refresh_token });
      if (reply.access_token) this.#save(name, reply);
      else this.#forget(name); // The person ended it on GitHub, or it is too old.
      return reply.access_token;
    } finally {
      release();
    }
  }

  #forget(name: string): void {
    this.#checked.clear();
    this.#waiting.delete(name);
    this.#db.prepare("UPDATE people SET access_token = NULL, refresh_token = NULL, expires_at = NULL, last_used = NULL WHERE name = ?").run(name);
    this.#db.prepare("DELETE FROM people WHERE key_hash IS NULL AND access_token IS NULL").run();
  }

  /** Deletes a person's sign-in here, and asks GitHub to cancel it. */
  async signOut(name: string): Promise<void> {
    const signIn = this.#signedIn(name);
    this.#forget(name);
    if (!signIn) return;
    const response = await fetch("https://api.github.com/credentials/revoke", {
      method: "POST",
      headers: { Accept: "application/vnd.github+json", "Content-Type": "application/json" },
      body: JSON.stringify({ credentials: [signIn.access_token, signIn.refresh_token].filter(Boolean) }),
      signal: AbortSignal.timeout(10_000),
    }).catch(() => undefined);
    if (!response?.ok) console.error("GitHub could not be asked to cancel a sign-in. It was deleted here.");
  }

  async signOutUnused(since: number): Promise<void> {
    for (const { name } of this.#db.prepare("SELECT name FROM people WHERE access_token IS NOT NULL AND last_used < ?").all(since)) await this.signOut(name as string);
  }

  /** Finds a repo as anyone could, then as this person. Returns null if neither works. */
  async find(name: string, id: string): Promise<Found | null> {
    const commit = await latestCommit(id);
    if (commit) return { commit };
    const token = await this.#token(name);
    const shown = token && (await latestCommit(id, token));
    return shown ? { commit: shown, token } : null;
  }

  /** Whether this person's own GitHub account can read a private repo. Asks GitHub again every 5 minutes, and "can't tell" counts as no. */
  async canRead(name: string, id: string): Promise<boolean> {
    if (!this.isSignedIn(name)) return false;
    this.#db.prepare("UPDATE people SET last_used = ? WHERE name = ?").run(Date.now(), name);
    const known = this.#checked.get(`${name} ${id}`);
    if (known && known.at > Date.now() - RECHECK_MS) return known.canRead;
    const token = await this.#token(name).catch(() => undefined);
    const commit = token && (await latestCommit(id, token).catch(() => undefined));
    if (commit === undefined) return false;
    this.#checked.set(`${name} ${id}`, { canRead: Boolean(commit), at: Date.now() });
    return Boolean(commit);
  }
}
