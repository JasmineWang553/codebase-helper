// Several people: their keys, their GitHub sign-ins, private repos, web mode, limits and clean-up.
import assert from "node:assert/strict";
import { once } from "node:events";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { request as httpRequest, type IncomingMessage } from "node:http";
import { connect } from "node:net";
import { networkInterfaces } from "node:os";
import { join } from "node:path";
import { text } from "node:stream/consumers";
import { after, mock, test, type TestContext } from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import type { Transport } from "@modelcontextprotocol/sdk/shared/transport.js";
import { createMcpServer } from "../src/mcp.ts";
import { OWNER } from "../src/people.ts";
import { cleanUp, Visitor } from "../src/visitor.ts";
import { startWeb } from "../src/web.ts";
import { work } from "../src/worker.ts";
import { makeShop, REPO } from "./shop.ts";

const shop = await makeShop();
const { root, dataDir, github, helper, people, makeRepo, update, program, command } = shop;
after(shop.stop);
await update();
const KEY = people.makeKey("anna");
const BOB_KEY = people.makeKey("bob");
const WRONG_KEYS = ["", KEY.slice(0, -1), `${KEY}x`, KEY.toUpperCase(), "x".repeat(KEY.length)];
const HOUR = 3_600_000;
const SECRET = "acme/secret";
makeRepo(SECRET, { "plan.py": "secret_plan = 'launch'\n" }, ["anna-gh", "owner-gh"]).commit();

// The worker, in this process. Tests call `settle` to wait until it has nothing left to do.
let wake = () => {};
mock.method(console, "error", () => {});
void work(helper, people, () => new Promise<void>((resolve) => (wake = resolve)));
async function settle() {
  wake();
  while (helper.listRepos().some((repo) => (!repo.indexedCommit && !repo.problem) || helper.percentReady(repo.id) < 100)) await new Promise((resolve) => setTimeout(resolve, 5));
}
const visitor = (person: string, isWeb = true) => new Visitor(helper, people, person, () => wake(), isWeb);

/** Runs web mode in this process, on a free port. */
async function web(t: TestContext, visitorWith: Parameters<typeof startWeb>[0] = (key) => (people.whoHas(key) ? visitor(people.whoHas(key)!) : undefined)) {
  const { address, stop } = await startWeb(visitorWith, "127.0.0.1", 0);
  t.after(stop);
  return { port: address.port };
}

type Sent = { method?: string; path?: string; headers?: Record<string, string>; body?: string };
/** One plain request, with the right key unless `headers` says otherwise. */
async function send(port: number, { method = "POST", path = "/mcp", headers = {}, body }: Sent = {}) {
  const req = httpRequest({
    port, method, path, host: "127.0.0.1", agent: false,
    headers: { authorization: `Bearer ${KEY}`, "content-type": "application/json", accept: "application/json, text/event-stream", ...headers },
  });
  req.on("error", () => {}); // The server may stop reading a body it has refused.
  req.end(body);
  const [res] = (await once(req, "response")) as [IncomingMessage];
  return { status: res.statusCode, headers: res.headers, body: await text(res) };
}
const LIST = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list", params: {} });
const callBody = (name: string, args: object) => JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name, arguments: args } });

async function webClient(port: number, key = KEY) {
  const client = new Client({ name: "test", version: "1" });
  await client.connect(
    new StreamableHTTPClientTransport(new URL(`http://127.0.0.1:${port}/mcp`), { requestInit: { headers: { Authorization: `Bearer ${key}` } } }) as Transport,
  );
  return { client, call: caller(client) };
}
const caller = (client: Client) => async (name: string, args: Record<string, unknown> = {}) => {
  const result = await client.callTool({ name, arguments: args });
  return { isError: result.isError ?? false, text: (result.content as { text: string }[])[0]!.text };
};

/** What an AI app sees, for one person: over the web, or on the owner's computer. */
async function tools(person: string) {
  const [clientSide, serverSide] = InMemoryTransport.createLinkedPair();
  const client = new Client({ name: "test", version: "1" });
  await Promise.all([createMcpServer(visitor(person, person !== OWNER)).connect(serverSide), client.connect(clientSide)]);
  return { client, call: caller(client) };
}
/** Signs a person in to the stand-in GitHub, the way a person would through Claude. */
async function signIn(person: string, account: string) {
  const { call } = await tools(person);
  assert.match((await call("add_repo", { link: "acme/unknown" })).text, /enter the code CODE-/);
  github.approve = account;
  assert.match((await call("add_repo", { link: "acme/unknown" })).text, /can't read acme\/unknown/);
}

test("Claude is told to ask for a repo, link its sources and say it doesn't know", async () => {
  const { client, call } = await tools(OWNER);
  assert.match(client.getInstructions()!, /ask them for its GitHub link/);
  assert.match(client.getInstructions()!, /Give the GitHub link/);
  assert.match(client.getInstructions()!, /say "I don't know" instead of guessing/);
  assert.match((await call("search_code", { repo: REPO, query: "ResizeImage", mode: "keyword" })).text, /^media\/resize\.go:1-5\nhttps:\/\/github\.com\/acme\/shop\/blob\/\w{40}\/media\/resize\.go#L1-L5\n[^]*3: func ResizeImage/);
  assert.match((await call("search_code", { repo: REPO, query: "nothing_like_this", mode: "keyword" })).text, /No matches.*tell the person you don't know/);
  assert.match((await call("read_file", { repo: REPO, path: "auth.py", startLine: 3, endLine: 3 })).text, /auth\.py#L3-L3\n3: def authenticate/);
});

for (const person of [OWNER, "anna"]) {
  test(`with an empty index, ${person === OWNER ? "an app on this computer" : "a web app"} adds a public repo and searches it`, async () => {
    const id = `tiny/${person}`;
    makeRepo(id, { "a.py": "tiny_function = signin\n" }).commit();
    const { call } = await tools(person);
    const none = await call("search_code", { repo: id, query: "tiny_function", mode: "keyword" });
    assert.ok(none.isError && none.text.includes("Add it with add_repo"));
    const fill = mock.method(helper, "fillMeaning", async () => false);
    assert.match((await call("add_repo", { link: `https://github.com/${id}` })).text, /^Adding/);
    while (!helper.getRepo(id).indexedCommit) await new Promise((resolve) => setTimeout(resolve, 5));
    assert.match((await call("search_code", { repo: id, query: "tiny_function", mode: "keyword" })).text, /1: tiny_function/);
    assert.match((await call("search_code", { repo: id, query: "login", mode: "meaning" })).text, /only 0% ready.*Tell the person so/);
    assert.match((await call("list_repos")).text, new RegExp(`${id}: ready to search by keyword. Search by meaning is 0% ready`));
    fill.mock.restore();
    await settle();
    assert.match((await call("search_code", { repo: id, query: "login", mode: "meaning" })).text, /^a\.py/);
    assert.match((await call("add_repo", { link: id })).text, /already added: ready/);
    assert.match((await call("remove_repo", { repo: id })).text, /Removed/);
    assert.equal(helper.findRepo(id), undefined);
  });
}

test("a private repo needs the person's own GitHub sign-in, and nobody else learns of it", async () => {
  const [anna, bob, owner] = await Promise.all(["anna", "bob", OWNER].map(tools));
  const hidden = async (who: typeof anna, why: string) => {
    assert.doesNotMatch((await who!.call("list_repos")).text, /secret/, why);
    for (const [tool, args] of [["search_code", { query: "secret_plan", mode: "keyword" }], ["read_file", { path: "plan.py" }], ["remove_repo", {}]] as const) {
      const [real, madeUp] = [await who!.call(tool, { repo: SECRET, ...args }), await who!.call(tool, { repo: "acme/madeup", ...args })];
      assert.equal(real.isError, true, why);
      assert.equal(real.text.replace(SECRET, "acme/madeup"), madeUp.text, why);
    }
  };
  /** Adding also says the same for a repo that exists as for one that doesn't. */
  const refused = async (who: typeof anna, why: string) => {
    const same = (text: string) => text.replaceAll(/acme\/\w+/g, "").replace(/CODE-\d+/, "");
    assert.equal(same((await who!.call("add_repo", { link: SECRET })).text), same((await who!.call("add_repo", { link: "acme/madeup" })).text), why);
    assert.equal(helper.findRepo(SECRET)?.addedBy === "bob", false, why);
  };
  for (const who of [anna, bob, owner]) await refused(who, "nobody is signed in");
  assert.equal(helper.findRepo(SECRET), undefined);

  const prompt = (await anna!.call("add_repo", { link: SECRET })).text;
  assert.match(prompt, /Open https:\/\/github\.com\/login\/device and enter the code CODE-\d+\. Only do this if you asked to add a repo just now\./);
  github.approve = "anna-gh";
  assert.match((await anna!.call("add_repo", { link: SECRET })).text, /^Adding acme\/secret/);
  await hidden(bob, "it is still being added");
  await settle();
  assert.match((await anna!.call("search_code", { repo: SECRET, query: "secret_plan", mode: "keyword" })).text, /launch/);
  assert.match((await anna!.call("list_repos")).text, /acme\/secret: ready/);
  await hidden(bob, "bob is not signed in");
  await refused(bob, "bob is not signed in");
  await hidden(owner, "even the owner needs their own sign-in in an AI app");

  await signIn("bob", "bob-gh");
  await hidden(bob, "bob's account can't read it");
  await refused(bob, "bob's account can't read it");

  github.state = "down";
  mock.timers.enable({ apis: ["Date"], now: Date.now() + 5 * 60_000 + 1 });
  await hidden(anna, "GitHub can't say");
  mock.timers.reset();
  github.state = "up";
  assert.match((await anna!.call("list_repos")).text, /secret/);

  // Losing access on GitHub ends it here within 5 minutes.
  github.repos.get(SECRET)!.readers!.delete("anna-gh");
  mock.timers.enable({ apis: ["Date"], now: Date.now() + 5 * 60_000 + 1 });
  await hidden(anna, "anna lost access");
  mock.timers.reset();
  github.repos.get(SECRET)!.readers!.add("anna-gh");
});

test("web mode hides private repos that were already in the index, and repos that turn private", async (t) => {
  // As an older version left them: added by the owner, and never checked.
  makeRepo("acme/old", { "old.py": "old_secret = 1\n" }, ["owner-gh"]).commit();
  await update("acme/old");
  assert.equal(helper.getRepo("acme/old").publicAt, null);
  const { call } = await tools("bob");
  assert.doesNotMatch((await call("list_repos")).text, /acme\/old/);
  assert.equal((await call("search_code", { repo: "acme/old", query: "old_secret", mode: "keyword" })).isError, true);
  assert.match((await call("list_repos")).text, /acme\/shop/);

  github.repos.get(REPO)!.readers = new Set();
  t.mock.timers.enable({ apis: ["Date"], now: Date.now() + 11 * 60_000 });
  assert.doesNotMatch((await call("list_repos")).text, /acme\/shop/);
  assert.equal((await call("read_file", { repo: REPO, path: "auth.py" })).isError, true);
  delete github.repos.get(REPO)!.readers;
  assert.match((await call("list_repos")).text, /acme\/shop/);
  helper.remove("acme/old");
});

test("sign-ins are renewed, never shown, and deleted when a person signs out or their key is cancelled", async (t) => {
  assert.equal(statSync(join(dataDir, "people.db")).mode & 0o777, process.platform === "win32" ? 0o666 : 0o600);
  const { call } = await tools("anna");
  if (!helper.findRepo(SECRET)) await call("add_repo", { link: SECRET });
  await settle();
  const before = [...github.tokens].filter(([, account]) => account === "anna-gh").map(([token]) => token);
  assert.ok(before.length > 0);
  t.mock.timers.enable({ apis: ["Date"], now: Date.now() + 9 * HOUR });
  const listed = (await call("list_repos")).text;
  assert.match(listed, /secret/);
  assert.doesNotMatch(listed, /ghu_|ghr_/);
  const renewed = [...github.tokens].filter(([, account]) => account === "anna-gh").map(([token]) => token);
  assert.notDeepEqual(renewed, before);
  const printed = (console.error as unknown as { mock: { calls: { arguments: unknown[] }[] } }).mock.calls.map((each) => String(each.arguments)).join("\n");
  assert.doesNotMatch(printed, /ghu_|ghr_/);
  t.mock.timers.reset();

  assert.match((await call("sign_out")).text, /Signed out/);
  assert.equal(helper.findRepo(SECRET), undefined);
  for (const token of renewed.filter((each) => !before.includes(each))) assert.ok(github.revoked.includes(token), "cancelled at GitHub too");
  const file = readFileSync(join(dataDir, "people.db"), "latin1");
  for (const token of [...before, ...renewed]) assert.ok(!file.includes(token), "no token stays in the file");

  const key = people.makeKey("carl");
  await signIn("carl", "carl-gh");
  const result = await command(["cancel", "carl"]);
  assert.equal(result.code, 0, result.stderr);
  assert.deepEqual([people.whoHas(key), people.isSignedIn("carl")], [undefined, false]);
  assert.equal((await command(["cancel", "nobody"])).code, 1);
  const made = await command(["key", "dora"]);
  assert.equal(people.whoHas(/\b[0-9a-f]{64}\b/.exec(made.stdout)![0]), "dora");
  assert.ok(!readFileSync(join(dataDir, "people.db"), "latin1").includes(/\b[0-9a-f]{64}\b/.exec(made.stdout)![0]), "only the key's hash is kept");
});

test("unused repos and sign-ins are deleted for real, and the owner's repos stay", async (t) => {
  const { call } = await tools("anna");
  makeRepo("acme/public", { "p.py": "public_leftover = 1\n".repeat(3000) }).commit(); // Long enough to leave whole empty pages.
  await call("add_repo", { link: "acme/public" });
  await settle();
  await signIn("anna", "anna-gh");
  await call("add_repo", { link: SECRET });
  await settle();
  const start = Date.now();
  t.mock.timers.enable({ apis: ["Date"], now: start });
  const at = async (hours: number) => {
    t.mock.timers.setTime(start + hours * HOUR);
    await cleanUp(helper, people);
    return helper.listRepos().map((repo) => repo.id).filter((id) => ["acme/public", SECRET, REPO].includes(id));
  };
  assert.deepEqual(await at(23), ["acme/public", SECRET, REPO]);
  assert.match((await call("read_file", { repo: SECRET, path: "plan.py" })).text, /launch/); // Counts as use.
  assert.deepEqual(await at(46), ["acme/public", SECRET, REPO]);
  assert.deepEqual(await at(48), ["acme/public", REPO]);
  assert.equal(people.isSignedIn("anna"), false);
  assert.equal(existsSync(join(dataDir, "repos", `${SECRET}.git`)), false);
  assert.deepEqual(await at(31 * 24), [REPO]);
  assert.deepEqual(await at(10_000 * 24), [REPO]);
  for (const file of readdirSync(dataDir).filter((name) => name.startsWith("index.db"))) {
    assert.doesNotMatch(readFileSync(join(dataDir, file), "latin1"), /secret_plan|public_leftover/, file);
  }
  assert.match((await call("search_code", { repo: SECRET, query: "x", mode: "keyword" })).text, /Add it with add_repo/);
});

test("a repo stays while someone else uses it, and only the person who added it can remove it", async () => {
  makeRepo("acme/both", { "b.py": "both = 1\n" }).commit();
  const [anna, bob] = await Promise.all(["anna", "bob"].map(tools));
  await anna!.call("add_repo", { link: "acme/both" });
  await settle();
  await bob!.call("search_code", { repo: "acme/both", query: "both", mode: "keyword" });
  assert.match((await bob!.call("remove_repo", { repo: "acme/both" })).text, /Only the person who added/);
  assert.equal((await anna!.call("remove_repo", { repo: REPO })).isError, true, "the owner added it");
  await anna!.call("remove_repo", { repo: "acme/both" });
  assert.equal(helper.getRepo("acme/both").addedBy, "bob");
  await bob!.call("remove_repo", { repo: "acme/both" });
  assert.equal(helper.findRepo("acme/both"), undefined);
});

test("adding is limited: one at a time, 20 in all, and not too big", async (t) => {
  const { call } = await tools("anna");
  makeRepo("acme/big", Object.fromEntries(Array.from({ length: 10_001 }, (_, i) => [`f/${i}.txt`, "x\n"]))).commit();
  await call("add_repo", { link: "acme/big" });
  for (const id of ["acme/one", "acme/two"]) makeRepo(id, { "x.py": "x = 1\n" }).commit();
  assert.match((await call("add_repo", { link: "acme/one" })).text, /Another repo is being added/);
  await settle();
  assert.match((await call("list_repos")).text, /acme\/big: could not be added. acme\/big is too big. It has 10001 files/);
  assert.match((await call("remove_repo", { repo: "acme/big" })).text, /Removed/);
  const nineteen = Array.from({ length: 19 }, (_, i) => ({ ...helper.getRepo(REPO), id: `x/${i}`, addedBy: "bob" }));
  const list = helper.listRepos.bind(helper);
  t.mock.method(helper, "listRepos", () => [...list(), ...nineteen]);
  assert.match((await call("add_repo", { link: "acme/one" })).text, /^Adding/);
  t.mock.restoreAll();
  mock.method(console, "error", () => {});
  await settle();
  t.mock.method(helper, "listRepos", () => [...list(), ...nineteen]);
  assert.match((await call("add_repo", { link: "acme/two" })).text, /No more than 20 repos/);
});

test("web mode: the right key gives these tools and nothing else", async (t) => {
  const { port } = await web(t);
  const { client, call } = await webClient(port);
  const { tools } = await client.listTools();
  assert.deepEqual(tools.map((tool) => [tool.name, tool.annotations?.readOnlyHint]), [["list_repos", true], ["search_code", true], ["read_file", true], ["add_repo", false], ["remove_repo", false], ["sign_out", false]]);
  assert.match((await call("list_repos")).text, /acme\/shop/);
  assert.match((await call("search_code", { repo: REPO, query: "ResizeImage", mode: "keyword" })).text, /3: func ResizeImage/);
  assert.match((await call("search_code", { repo: REPO, query: "signin", mode: "meaning" })).text, /^auth\.py/);
  assert.match((await call("read_file", { repo: REPO, path: "auth.py", startLine: 3, endLine: 3 })).text, /3: def authenticate/);
  for (const name of ["add", "update", "delete", "work", "key"]) assert.equal((await call(name, { repo: REPO })).isError, true, name);
  await client.close();
});

test("web mode: a missing, wrong or URL key gets the same 401, whatever the method or path", async (t) => {
  let lookups = 0;
  const { port } = await web(t, (key) => (people.whoHas(key) ? (lookups++, visitor("anna")) : undefined));
  const body = callBody("list_repos", {});
  const none = await send(port, { headers: { authorization: "" }, body });
  assert.deepEqual([none.status, none.body], [401, "Unauthorized\n"]);
  const same = async (sent: Sent, why: string) => {
    const reply = await send(port, sent);
    assert.equal(reply.status, 401, why);
    if (sent.method !== "HEAD") assert.equal(reply.body, none.body, why);
    const visible = ({ date, ...headers }: IncomingMessage["headers"]) => headers;
    assert.deepEqual(visible(reply.headers), visible(none.headers), why);
  };
  for (const key of WRONG_KEYS) await same({ headers: { authorization: `Bearer ${key}` }, body }, `key "${key}"`);
  for (const authorization of [KEY, `Basic ${KEY}`, `Bearer ${KEY} x`, `Bearer`]) await same({ headers: { authorization }, body }, authorization);
  await same({ headers: { authorization: "", "x-api-key": KEY, cookie: `key=${KEY}` }, body }, "key in another header");
  for (const query of ["key", "token", "access_token", "apiKey", "authorization"]) {
    await same({ path: `/mcp?${query}=${KEY}`, headers: { authorization: "" }, body }, query);
  }
  for (const method of ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "PROPFIND"]) {
    for (const path of ["/mcp", "/", "/.well-known/oauth-protected-resource", `/${KEY}`]) {
      await same({ method, path, headers: { authorization: "" } }, `${method} ${path}`);
      await same({ method, path, headers: { authorization: `Bearer ${WRONG_KEYS[2]}` } }, `${method} ${path}`);
    }
  }
  // Things that Node or this app could answer before looking at the key.
  const early: Record<string, string>[] = [{ host: "evil.example" }, { origin: "https://evil.example" }, { expect: "100-continue" }, { expect: "other" }, { upgrade: "websocket", connection: "Upgrade" }];
  for (const headers of early) await same({ headers: { authorization: "", ...headers }, body }, JSON.stringify(headers));
  await same({ headers: { authorization: "" }, body: "x".repeat(65 * 1024) }, "large body");
  const tunnel = connect(port, "127.0.0.1").end(`CONNECT /mcp HTTP/1.1\r\nHost: localhost\r\n\r\n`);
  assert.doesNotMatch(await text(tunnel), / 200 /);

  assert.equal(lookups, 0);
  await assert.rejects(webClient(port, WRONG_KEYS[2]));
  assert.equal((await send(port, { body })).status, 200);
  assert.equal(lookups, 1);
});

test("web mode: only the MCP address and known hosts are served, and the key never works from the URL", async (t) => {
  const { port } = await web(t);
  const status = async (sent: Sent) => (await send(port, { body: LIST, ...sent })).status;
  assert.equal(await status({}), 200);
  assert.equal(await status({ path: `/mcp?key=${KEY}` }), 404);
  assert.equal(await status({ path: "/" }), 404);
  assert.equal(await status({ method: "GET" }), 405);
  assert.equal(await status({ method: "DELETE" }), 405);
  for (const host of ["my-pc.tail1234.ts.net", "my-pc.tail1234.ts.net:443", "localhost:8321", "[::1]:8321"]) assert.equal(await status({ headers: { host } }), 200, host);
  for (const host of ["evil.example", "ts.net.evil.example", "evil.example/x.y.ts.net", "127.0.0.1.evil.example"]) assert.equal(await status({ headers: { host } }), 403, host);
  assert.equal(await status({ headers: { origin: "https://claude.ai" } }), 200);
  for (const origin of ["https://evil.example", "null", "http://claude.ai", "https://claude.ai.evil.example"]) assert.equal(await status({ headers: { origin } }), 403, origin);
});

test("web mode: large, broken and grouped requests are refused", async (t) => {
  const { port } = await web(t);
  const large = callBody("search_code", { repo: REPO, query: "x".repeat(65 * 1024), mode: "keyword" });
  assert.equal((await send(port, { body: large })).status, 413);
  assert.equal((await send(port, { body: large, headers: { "transfer-encoding": "chunked" } })).status, 413);
  for (const body of ["", "{", "[]", `[${LIST},${LIST}]`, "null", "{}"]) assert.equal((await send(port, { body })).status, 400, body);
  assert.equal((await send(port, { body: LIST })).status, 200);
});

test("web mode: reads outside the repo are refused, and errors do not name local folders", async (t) => {
  const { port } = await web(t);
  const { client, call } = await webClient(port);
  for (const path of ["../outside.txt", "billing/../../outside.txt", "/etc/passwd", "link.txt", ".env"]) {
    const { isError, text } = await call("read_file", { repo: REPO, path });
    assert.ok(isError && text.includes("not an indexed file"), text);
    assert.ok(!text.includes(root) && !text.includes("outside_secret"));
  }
  assert.match((await call("read_file", { repo: "../acme/shop", path: "auth.py" })).text, /not a GitHub repo link/);
  t.mock.method(helper, "findRepo", () => { throw new Error(`cannot open ${root}/index.db`); });
  const reply = await call("read_file", { repo: REPO, path: "x" });
  assert.match(reply.text, /Something went wrong/);
  assert.ok(!reply.text.includes(root) && !/\.ts:\d|\bat /.test(reply.text), reply.text);
  await client.close();
});

test("web mode: two people work at once, and too many requests at once are turned away", { timeout: 10_000 }, async (t) => {
  let waiting = 0;
  let release = () => {};
  const gate = new Promise<void>((resolve) => (release = resolve));
  const { port } = await web(t);
  const realSearch = helper.search.bind(helper);
  t.mock.method(helper, "search", async (...args: Parameters<typeof helper.search>) => (waiting++, await gate, realSearch(...args)));
  const search = (query: string) => ({ repo: REPO, query, mode: "keyword" });
  const [one, two] = await Promise.all([webClient(port), webClient(port, BOB_KEY)]);
  const answers = Promise.all([one.call("search_code", search("ResizeImage")), two.call("search_code", search("loyalty_tier"))]);
  const others = Array.from({ length: 14 }, () => send(port, { body: callBody("search_code", search("invoiceTotal")) }));
  while (waiting < 16) await new Promise((resolve) => setTimeout(resolve, 5));
  assert.equal((await send(port, { body: LIST })).status, 503);
  release();
  const [first, second] = await answers;
  assert.match(first.text, /resize\.go/);
  assert.doesNotMatch(first.text, /schema\.sql/);
  assert.match(second.text, /schema\.sql/);
  for (const reply of await Promise.all(others)) assert.equal(reply.status, 200);
  assert.equal((await send(port, { body: LIST })).status, 200);
  await Promise.all([one.client.close(), two.client.close()]);
});

test("web mode refuses the old shared key, listens only on this computer, and stops cleanly", { timeout: 20_000 }, async (t) => {
  const folder = join(root, "new-data");
  for (const signal of ["SIGINT", "SIGTERM"] as const) {
    const run = program(["web"], { DATA_DIR: folder, WEB_KEY: "old-shared-key-that-worked-before-the-upgrade" });
    t.after(() => run.child.kill());
    const port = await new Promise<number>((resolve) => {
      let seen = "";
      run.child.stderr.on("data", (part) => {
        const match = /:(\d+)\/mcp/.exec((seen += part));
        if (match) resolve(Number(match[1]));
      });
    });
    const addresses = Object.values(networkInterfaces()).flat().filter((entry) => entry?.family === "IPv4" && !entry.internal).map((entry) => entry!.address);
    if (process.platform === "linux") addresses.push("127.0.0.2");
    for (const address of addresses) await assert.rejects(once(connect(port, address), "connect"), { code: "ECONNREFUSED" }, address);
    const key = /[0-9a-f]{64}/.exec((await command(["key", OWNER], { DATA_DIR: folder })).stdout)![0];
    await assert.rejects(webClient(port, "old-shared-key-that-worked-before-the-upgrade"));
    const { client, call } = await webClient(port, key);
    assert.match((await call("list_repos")).text, /No repos yet. Ask the person which GitHub repo/);
    if (signal === "SIGINT") {
      // The whole way through real processes: the web server hands the repo to its worker.
      assert.match((await call("add_repo", { link: REPO })).text, /^Adding/);
      const deadline = Date.now() + 8000;
      const find = () => call("search_code", { repo: REPO, query: "loyalty_tier", mode: "keyword" });
      while ((await find()).isError && Date.now() < deadline) await new Promise((resolve) => setTimeout(resolve, 100));
      assert.match((await find()).text, /schema\.sql/);
      await call("remove_repo", { repo: REPO });
    }
    run.child.kill(signal);
    // "close" needs every process that shares stderr to have ended, including the worker.
    assert.deepEqual(await run.closed, [0, null]);
    await assert.rejects(once(connect(port, "127.0.0.1"), "connect"), { code: "ECONNREFUSED" });
    const output = (await run.stdout) + (await run.stderr);
    assert.match(output, /WEB_KEY no longer works/);
    assert.equal(/Nobody has a web key yet/.test(output), signal === "SIGINT");
    assert.ok(!output.includes(key));
    await client.close();
  }
});
