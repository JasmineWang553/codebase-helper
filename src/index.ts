import { setPriority } from "node:os";
import { join, resolve } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { showCode } from "./citation.ts";
import { localEmbedder } from "./embed.ts";
import { repoId } from "./git.ts";
import { CodebaseHelper } from "./helper.ts";
import { createMcpServer } from "./mcp.ts";
import { APP_LINK, OWNER, People, SIGN_IN_PAGE, type Found } from "./people.ts";
import { UserError, type SearchMode } from "./types.ts";
import { signOut, Visitor } from "./visitor.ts";
import { startWeb } from "./web.ts";
import { refresh, runWorker, startWorker } from "./worker.ts";

const USAGE = `Commands:
  add <github-link>              add a repo, or get its newest code if it was added before
  list                           show added repos
  search <owner/name> <words>    find code by what it does
  find <owner/name> <words>      find exact words
  remove <owner/name>            delete the copy of a repo
  mcp                            let an AI app on this computer use the app
  web                            let Claude in the browser, or on another computer, use the app
  key <name>                     make a web key for one person. Any key they had stops working
  cancel <name>                  cancel a person's web key and delete their GitHub sign-in`;

const dataDir = resolve(import.meta.dirname, "..", process.env.DATA_DIR ?? "data");

// Progress goes to stderr; in MCP mode stdout carries only protocol messages.
const onProgress = (message: string) => console.error(message);
const helper = new CodebaseHelper({ dataDir, embedder: localEmbedder(join(dataDir, "models"), onProgress), onProgress });
const people = new People(dataDir);

/** Works out meaning until a repo is ready, showing progress. */
async function finish(id: string): Promise<void> {
  setPriority(10); // Let other programs have the processor first.
  let shown = -1;
  for (;;) {
    const percent = helper.percentReady(id);
    if (percent === 100) return;
    if (percent >= shown + 5) console.error(`Getting ${id} ready to search by meaning: ${(shown = percent)}%`);
    if (!(await helper.fillMeaning())) await sleep(500); // Another process is doing it.
  }
}

/** Finds a repo on GitHub, asking the owner to sign in if it isn't public. */
async function findOrSignIn(id: string): Promise<Found> {
  const first = await people.find(OWNER, id);
  if (first) return first;
  if (!people.isSignedIn(OWNER)) {
    const code = await people.signIn(OWNER);
    console.log(`GitHub shows no public repo at ${id}. If it is private, open ${SIGN_IN_PAGE} and enter the code ${code}. Waiting.`);
    let next: string | undefined;
    do {
      await sleep(6000); // GitHub refuses to be asked more often than every 5 seconds.
      next = await people.signIn(OWNER);
      if (next && next !== code) throw new UserError("The code was not used in time. Run the same command again.");
    } while (next);
  }
  const found = await people.find(OWNER, id);
  if (!found) throw new UserError(`Your GitHub sign-in can't read ${id}. Check the link, or give the app access to the repo at ${APP_LINK}`);
  return found;
}

async function add(link: string): Promise<void> {
  const id = repoId(link);
  const found = await findOrSignIn(id);
  const { files, changed, removed, skipped } = await helper.update(id, found.token);
  helper.setPublic(id, !found.token);
  helper.setAddedBy(id, null);
  await finish(id);
  console.log(`${id} is ready: ${files} files, ${changed} new or changed, ${removed} removed, ${skipped} skipped.`);
}

async function search(id: string, words: string, mode: SearchMode): Promise<void> {
  await refresh(helper, people, helper.getRepo(id));
  if (mode === "meaning") await finish(helper.getRepo(id).id);
  const hits = await helper.search(id, words, mode);
  console.log(hits.map(showCode).join("\n\n") || "No matches.");
}

async function serveMcp(): Promise<void> {
  const worker = startWorker();
  const server = createMcpServer(new Visitor(helper, people, OWNER, worker.wake, false));
  await server.connect(new StdioServerTransport());
  server.server.onclose = worker.stop;
  process.stdin.on("close", worker.stop);
}

async function serveWeb(): Promise<void> {
  if (process.env.WEB_KEY) console.error("WEB_KEY no longer works, because each person now has their own key. Remove it from .env.");
  if (!people.hasKeys()) console.error('Nobody has a web key yet. To make one, use the command "key <name>".');
  const port = Number(process.env.WEB_PORT || 8321);
  if (!Number.isInteger(port) || port < 0 || port > 65535) throw new UserError("WEB_PORT must be a port number.");
  const visitorWith = (key: string) => {
    const person = people.whoHas(key);
    return person === undefined ? undefined : new Visitor(helper, people, person, () => worker.wake(), true);
  };
  const { address, stop } = await startWeb(visitorWith, process.env.WEB_HOST || "127.0.0.1", port);
  const worker = startWorker();
  console.error(`Serving on http://${address.address}:${address.port}/mcp. Press Ctrl+C to stop.`);
  const quit = async () => {
    worker.stop();
    await stop();
    process.exit();
  };
  process.once("SIGINT", quit).once("SIGTERM", quit); // A second Ctrl+C stops at once.
}

function makeKey(name: string): void {
  console.log(`Secret web key for ${name}, shown only this once:\n\n  ${people.makeKey(name)}\n`);
}

async function cancel(name: string): Promise<void> {
  people.cancelKey(name);
  await signOut(helper, people, name);
  console.log(`${name}'s key no longer works, and their GitHub sign-in is deleted.`);
}

function remove(repo: string): void {
  const { id } = helper.getRepo(repo);
  if (!helper.remove(id)) throw new UserError(`${id} is being updated. Try again in a minute.`);
  console.log(`Deleted the copy of ${id}.`);
}

function list(): void {
  for (const { id, indexedCommit } of helper.listRepos()) console.log(`${id}  ${indexedCommit.slice(0, 12) || "being added"}`);
}

/** How many words each command needs after its name, and what it does. */
const COMMANDS: Record<string, [needs: number, run: (target: string, text: string) => unknown]> = {
  add: [1, add],
  list: [0, list],
  search: [2, (id, words) => search(id, words, "meaning")],
  find: [2, (id, words) => search(id, words, "keyword")],
  remove: [1, remove],
  mcp: [0, serveMcp],
  web: [0, serveWeb],
  key: [1, makeKey],
  cancel: [1, cancel],
  work: [0, () => runWorker(helper, people)], // Not in the usage text: only startWorker runs this.
};

const [name = "", ...words] = process.argv.slice(2);
const command = Object.hasOwn(COMMANDS, name) ? COMMANDS[name] : undefined;
try {
  if (!command || words.length < command[0]) {
    console.log(USAGE);
    process.exitCode = name ? 1 : 0;
  } else await command[1](words[0] ?? "", words.slice(1).join(" "));
} catch (error) {
  console.error(error instanceof UserError ? error.message : error);
  process.exitCode = 1;
}
