// A stand-in for GitHub, so that tests need no internet and no real account. It serves real Git repos over HTTP.
// Programs under test reach it because this file, loaded with --import, points github.com addresses at it.
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";
import { join } from "node:path";
import { text } from "node:stream/consumers";

const realFetch = globalThis.fetch;
globalThis.fetch = async (input, init) => {
  const url = String(input).replace(/^https:\/\/(api\.)?github\.com/, process.env.TEST_GITHUB!);
  if (!url.startsWith("http://127.0.0.1:")) throw new Error(`Tests must not use the internet: ${url}`);
  return realFetch(input instanceof Request ? input : url, init);
};

export class StandIn {
  /** Folder of each repo, and who can read it. No list means it is public. `gitNeedsLogin` turns away downloads too. */
  readonly repos = new Map<string, { dir: string; readers?: Set<string>; gitNeedsLogin?: boolean }>();
  /** GitHub account of each live token. */
  readonly tokens = new Map<string, string>();
  readonly revoked: string[] = [];
  /** "up" answers, "down" fails, and "silent" never answers. */
  state: "up" | "down" | "silent" = "up";
  /** Lets the next sign-in finish, as this account. */
  approve: string | undefined;
  /** How long new tokens last, in seconds. */
  lifetime = 8 * 3600;
  #codes = 0;
  readonly #server = createServer((req, res) => void this.#answer(req, res));

  async start(): Promise<string> {
    this.#server.listen(0, "127.0.0.1");
    await once(this.#server, "listening");
    return `http://127.0.0.1:${(this.#server.address() as AddressInfo).port}`;
  }

  stop(): void {
    this.#server.closeAllConnections();
    this.#server.close();
  }

  async #answer(req: IncomingMessage, res: ServerResponse): Promise<void> {
    if (this.state === "silent") return;
    if (this.state === "down") return void res.writeHead(503).end();
    const url = new URL(req.url!, "http://github");
    const send = (status: number, body: object = {}) => void res.writeHead(status, { "Content-Type": "application/json" }).end(JSON.stringify(body));
    if (url.pathname.startsWith("/login/") || url.pathname === "/credentials/revoke") {
      const body = await text(req);
      if (url.pathname === "/credentials/revoke") {
        if (req.headers.authorization) return send(403);
        for (const token of (JSON.parse(body) as { credentials: string[] }).credentials) this.tokens.delete(token), this.revoked.push(token);
        return send(202);
      }
      return send(200, this.#signIn(url.pathname, new URLSearchParams(body)));
    }
    const [, id, rest] = /^\/([^/]+\/[^/]+?)\.git(\/.*)$/.exec(url.pathname.toLowerCase()) ?? [];
    const repo = this.repos.get(id ?? "");
    const token = Buffer.from(req.headers.authorization?.replace("Basic ", "") ?? "", "base64").toString().replace("x-access-token:", "");
    // Git does not send the token here, because the token is only for github.com itself. So only the app's own checks are refused.
    const isGit = req.headers["user-agent"]?.startsWith("git/");
    if (isGit && repo?.gitNeedsLogin && !req.headers.authorization) return void res.writeHead(401, { "WWW-Authenticate": "Basic" }).end();
    if (!repo || (repo.readers && !isGit && !repo.readers.has(this.tokens.get(token) ?? ""))) return send(401);
    const backend = spawn("git", ["-c", "safe.directory=*", "http-backend"], {
      env: { PATH: process.env.PATH, GIT_PROJECT_ROOT: join(repo.dir, ".git"), GIT_HTTP_EXPORT_ALL: "1", PATH_INFO: rest, QUERY_STRING: url.search.slice(1), REQUEST_METHOD: req.method, CONTENT_TYPE: req.headers["content-type"] ?? "", HTTP_CONTENT_ENCODING: req.headers["content-encoding"] ?? "" },
      stdio: ["pipe", "pipe", "ignore"],
    });
    backend.stdin.on("error", () => {});
    req.pipe(backend.stdin);
    const parts: Buffer[] = [];
    for await (const part of backend.stdout) parts.push(part as Buffer);
    const output = Buffer.concat(parts);
    const end = output.indexOf("\r\n\r\n");
    const headers = output.toString("latin1", 0, end).split("\r\n").map((line) => line.split(": ") as [string, string]);
    const status = Number(headers.find(([name]) => name === "Status")?.[1].slice(0, 3) ?? 200);
    res.writeHead(status, Object.fromEntries(headers.filter(([name]) => name !== "Status"))).end(output.subarray(end + 4));
  }

  #signIn(path: string, fields: URLSearchParams): object {
    if (path === "/login/device/code") return { device_code: `device-${++this.#codes}`, user_code: `CODE-${this.#codes}`, interval: 5 };
    const renewing = fields.get("refresh_token");
    const account = renewing ? this.tokens.get(renewing) : this.approve;
    if (!account) return { error: renewing ? "bad_refresh_token" : "authorization_pending" };
    this.approve = undefined;
    if (renewing) this.tokens.delete(renewing);
    const id = `${account}-${++this.#codes}`;
    this.tokens.set(`ghu_${id}`, account).set(`ghr_${id}`, account);
    return { access_token: `ghu_${id}`, refresh_token: `ghr_${id}`, expires_in: this.lifetime };
  }
}
