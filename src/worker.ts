import { spawn } from "node:child_process";
import { setPriority } from "node:os";
import { join } from "node:path";
import type { CodebaseHelper } from "./helper.ts";
import { OWNER, type People } from "./people.ts";
import { UserError, type Repo } from "./types.ts";
import { cleanUp } from "./visitor.ts";

const CHECK_EVERY_MS = 5 * 60_000;

/** Updates a repo if GitHub has a newer commit. If that fails, says so and leaves the old index in use. */
export async function refresh(helper: CodebaseHelper, people: People, repo: Repo): Promise<void> {
  try {
    const found = await people.find(repo.addedBy ?? OWNER, repo.id);
    helper.setPublic(repo.id, found !== null && !found.token);
    if (!found && repo.publicAt) throw new Error("It is not public any more. To sign in, add it again.");
    if (!found || found.commit === repo.indexedCommit) return;
    await helper.update(repo.id, found.token);
    console.error(`Updated ${repo.id} to ${found.commit.slice(0, 12)}`);
  } catch (error) {
    console.error(`Could not update ${repo.id}. Still using the index from ${repo.indexedCommit.slice(0, 12)}.\n${(error as Error).message}`);
  }
}

async function addRequested(helper: CodebaseHelper, people: People, { id, addedBy }: Repo): Promise<void> {
  try {
    const found = await people.find(addedBy ?? OWNER, id);
    if (!found) throw new UserError("GitHub does not show it to the person who asked for it.");
    await helper.update(id, found.token);
  } catch (error) {
    console.error(`Could not add ${id}:`, error);
    helper.setProblem(id, error instanceof UserError ? error.message : "Something went wrong. The app's own messages say what");
  }
}

/** Adds what people asked for, checks for new commits, cleans up, and works out meaning in between, until the process ends. */
export async function work(helper: CodebaseHelper, people: People, woken: () => Promise<unknown>): Promise<never> {
  let nextCheck = 0;
  for (;;) {
    try {
      for (const repo of helper.listRepos()) if (!repo.indexedCommit && !repo.problem) await addRequested(helper, people, repo);
      if (Date.now() >= nextCheck) {
        nextCheck = Date.now() + CHECK_EVERY_MS;
        await cleanUp(helper, people);
        for (const repo of helper.listRepos()) if (repo.indexedCommit) await refresh(helper, people, repo);
      }
      // A few pieces at a time, so that nobody waits long for a new repo.
      if (await helper.fillMeaning()) continue;
    } catch (error) {
      console.error("Background work failed. It will be tried again:", error);
    }
    await Promise.race([woken(), new Promise((resolve) => setTimeout(resolve, nextCheck - Date.now()))]);
  }
}

/**
 * Starts the `work` command in its own process, because working out meaning blocks the process it runs in.
 * It ends when its input closes, which also happens if this process is killed.
 */
export function startWorker(): { wake: () => void; stop: () => void } {
  // Its stdout is dropped: ours carries only MCP messages.
  const child = spawn(process.execPath, [join(import.meta.dirname, "index.ts"), "work"], { stdio: ["pipe", "ignore", "inherit"] });
  child.on("error", (error) => console.error(`Background work could not start: ${error.message}`));
  child.stdin.on("error", () => {}); // It has ended, which is reported below.
  let stopping = false;
  child.on("exit", (code, signal) => {
    if (code !== 0 && !stopping) console.error(`Background work stopped (${signal ?? `code ${code}`}). Searches still work, but repos can't be added.`);
  });
  return {
    wake: () => child.stdin.write("\n"),
    stop() {
      stopping = true;
      child.stdin.end();
    },
  };
}

/** The other end of `startWorker`. */
export async function runWorker(helper: CodebaseHelper, people: People): Promise<never> {
  process.stdin.on("close", () => process.exit(0));
  setPriority(10); // Let searches, and the person's other programs, have the processor first.
  let isCalled = false; // Remembers a call that comes while there is other work.
  let wake = () => {};
  process.stdin.on("data", () => ((isCalled = true), wake()));
  return work(helper, people, async () => {
    if (!isCalled) await new Promise<void>((resolve) => (wake = resolve));
    isCalled = false;
  });
}
