import { execFile, spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync, readdirSync, rmSync, statSync } from "node:fs";
import { join } from "node:path";
import { text } from "node:stream/consumers";
import { promisify } from "node:util";
import { UserError } from "./types.ts";

const run = promisify(execFile);
const CHECK_TIMEOUT_MS = 10_000;
const MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024;

type TreeFile = { path: string; sha: string; size: number };

/** Turns a github.com link or "owner/name" into "owner/name". Nothing else is accepted, so it can never lead to another host or a local path. */
export function repoId(input: string): string {
  const match = /^(?:https:\/\/github\.com\/)?([A-Za-z0-9][A-Za-z0-9-]*)\/([A-Za-z0-9._-]+?)(?:\.git)?\/?(?:[?#].*)?$/.exec(input.trim());
  const [, owner, name] = match ?? [];
  if (!owner || !name || name === "." || name === "..") {
    throw new UserError("That is not a GitHub repo link. Use one like https://github.com/owner/name");
  }
  return `${owner}/${name}`.toLowerCase();
}

export const repoUrl = (id: string) => `https://github.com/${id}`;

const authorization = (token: string) => `Basic ${Buffer.from(`x-access-token:${token}`).toString("base64")}`;

/**
 * Asks GitHub for the newest commit of the default branch, without downloading anything. Returns null if GitHub won't
 * show the repo, which is also its answer for one that doesn't exist. Without a token, a commit means the repo is public:
 * unlike Git, this never uses a GitHub login saved on this computer.
 */
export async function latestCommit(id: string, token?: string): Promise<string | null> {
  const response = await fetch(`${repoUrl(id)}.git/info/refs?service=git-upload-pack`, {
    headers: token ? { Authorization: authorization(token) } : {},
    signal: AbortSignal.timeout(CHECK_TIMEOUT_MS),
  }).catch(() => {
    throw new UserError("Could not reach GitHub. Check the internet connection, then try again.");
  });
  const { body, status } = response;
  if (status !== 200 || !body) {
    await body?.cancel();
    if ([401, 403, 404].includes(status)) return null;
    throw new UserError(`GitHub is having trouble (error ${status}). Try again later.`);
  }
  let start = "";
  // The newest commit comes first. The rest can be very long, so it is not read.
  for await (const part of body) if ((start += Buffer.from(part).toString("latin1")).length > 200) break;
  const commit = /^001e# service=git-upload-pack\n0000\w{4}([0-9a-f]{40,64}) HEAD\0/.exec(start)?.[1];
  if (!commit) throw new UserError("This repo is empty.");
  return commit;
}

/** Passes a token through the environment: never in arguments, the address, or Git's settings on disk. */
function gitEnv(token?: string): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...process.env, GIT_TERMINAL_PROMPT: "0", GIT_ASKPASS: "" };
  // Give up on a download that has received nothing for a minute.
  env.GIT_HTTP_LOW_SPEED_LIMIT = "1";
  env.GIT_HTTP_LOW_SPEED_TIME = "60";
  // The first setting stops Git from using a GitHub login saved on this computer.
  const settings = [["credential.helper", ""], ...(token ? [["http.https://github.com/.extraHeader", `Authorization: ${authorization(token)}`]] : [])];
  env.GIT_CONFIG_COUNT = String(settings.length);
  settings.forEach(([key, value], i) => {
    env[`GIT_CONFIG_KEY_${i}`] = key;
    env[`GIT_CONFIG_VALUE_${i}`] = value;
  });
  return env;
}

async function git(dir: string, args: string[]): Promise<string> {
  const { stdout } = await run("git", ["--git-dir", dir, ...args], { env: gitEnv(), maxBuffer: 256 * 1024 * 1024 });
  return stdout;
}

/**
 * Git starts helper processes that outlive it if only git is stopped, so they get their own group,
 * which is stopped as a whole if the download is too big or when this process ends.
 */
async function download(dir: string, id: string, token?: string): Promise<void> {
  const args = ["--git-dir", dir, "fetch", "--quiet", "--no-auto-maintenance", "--depth", "1", "--no-tags", `${repoUrl(id)}.git`, "HEAD"];
  const child = spawn("git", args, { env: gitEnv(token), detached: true, stdio: ["ignore", "ignore", "pipe"] });
  const stop = () => {
    try {
      process.kill(-child.pid!, "SIGTERM");
    } catch {} // Already gone.
  };
  const quit = () => process.exit(1); // Without this, Ctrl+C would skip the "exit" event.
  let tooBig = false;
  const packs = join(dir, "objects/pack");
  const size = () => readdirSync(packs).reduce((sum, file) => sum + (statSync(join(packs, file), { throwIfNoEntry: false })?.size ?? 0), 0);
  const limit = size() + MAX_DOWNLOAD_BYTES;
  const timer = setInterval(() => size() > limit && ((tooBig = true), stop()), 500);
  process.on("exit", stop).on("SIGINT", quit).on("SIGTERM", quit);
  try {
    const [stderr, [code]] = await Promise.all([text(child.stderr), once(child, "close")]);
    if (tooBig) throw new UserError(`${id} is too big. The limit is ${MAX_DOWNLOAD_BYTES / 1024 / 1024} MB.`);
    if (code !== 0) throw new Error(`Could not download ${id}.\n${stderr.trim()}`);
  } finally {
    clearInterval(timer);
    process.off("exit", stop).off("SIGINT", quit).off("SIGTERM", quit);
  }
}

/**
 * Downloads the newest commit of the default branch and returns its id.
 * The clone is bare: files stay inside Git's database and are never written out,
 * so a symlink or odd path in a repo has nothing on disk to point at.
 * Git can't run two downloads into one copy, so the caller must hold the repo's lock.
 */
export async function fetchLatest(dir: string, id: string, token?: string): Promise<string> {
  const isNew = !existsSync(dir);
  try {
    if (isNew) {
      await run("git", ["init", "--quiet", "--bare", dir], { env: gitEnv() });
      // Old commits must survive until the index has moved off them.
      await git(dir, ["config", "gc.auto", "0"]);
    }
    rmSync(join(dir, "shallow.lock"), { force: true }); // Left behind if an earlier download was killed.
    await download(dir, id, token);
    return (await git(dir, ["rev-parse", "FETCH_HEAD"])).trim();
  } catch (error) {
    if (isNew) rmSync(dir, { recursive: true, force: true });
    throw error;
  }
}

/** Regular files only: symlinks (120000) and submodules (160000) are left out. */
export async function listFiles(dir: string, commit: string): Promise<TreeFile[]> {
  const files: TreeFile[] = [];
  for (const entry of (await git(dir, ["ls-tree", "-r", "-z", "-l", commit])).split("\0")) {
    const match = /^(\d+) blob (\w+) +(\d+)\t(.+)$/s.exec(entry);
    // A name that isn't valid UTF-8 cannot be told apart from similar ones, so it is left out.
    if (match && match[1]!.startsWith("100") && !match[4]!.includes("\uFFFD")) files.push({ sha: match[2]!, size: Number(match[3]), path: match[4]! });
  }
  return files;
}

/** Reads many files with one git process. Results are in the same order as `shas`. */
export async function readBlobs(dir: string, shas: string[]): Promise<Buffer[]> {
  if (shas.length === 0) return [];
  const child = spawn("git", ["--git-dir", dir, "cat-file", "--batch"], { env: gitEnv(), stdio: ["pipe", "pipe", "ignore"] });
  const exited = new Promise<void>((resolve, reject) => {
    child.on("error", reject);
    child.on("close", () => resolve());
  });
  child.stdin.on("error", () => {});
  child.stdin.end(shas.join("\n") + "\n");
  const parts: Buffer[] = [];
  for await (const part of child.stdout) parts.push(part as Buffer);
  await exited;

  const output = Buffer.concat(parts);
  const blobs: Buffer[] = [];
  let at = 0;
  for (const sha of shas) {
    const lineEnd = output.indexOf(10, at);
    const [id, type, size] = output.toString("utf8", at, lineEnd).split(" ");
    if (lineEnd < 0 || id !== sha || type !== "blob") throw new Error(`Git could not read object ${sha}`);
    const start = lineEnd + 1;
    blobs.push(output.subarray(start, start + Number(size)));
    at = start + Number(size) + 1;
  }
  return blobs;
}
