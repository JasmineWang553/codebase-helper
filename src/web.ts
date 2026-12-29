import { once } from "node:events";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";
import { StreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/streamableHttp.js";
import { createMcpServer } from "./mcp.ts";
import type { Visitor } from "./visitor.ts";

const MAX_BODY_BYTES = 64 * 1024;
const MAX_REQUESTS = 16;
const MAX_CONNECTIONS = 100;
const HEADERS_TIMEOUT_MS = 10_000;
const REQUEST_TIMEOUT_MS = 30_000;
const ANSWER_TIMEOUT_MS = 120_000;
/** Longer than Tailscale keeps an idle connection (90 seconds), so it never reuses one just as we close it. */
const KEEP_ALIVE_MS = 120_000;
const SHUTDOWN_GRACE_MS = 3_000;

/** This computer, or the name Tailscale gives it. Any other name means a web page is posing as this server. */
const ALLOWED_HOST = /^(localhost|127\.0\.0\.1|\[::1\]|[a-z0-9-]+\.[a-z0-9-]+\.ts\.net)(:\d{1,5})?$/i;
/** Only browsers send an Origin. Claude connects from Anthropic's servers. */
const ALLOWED_ORIGINS = new Set(["https://claude.ai", "https://claude.com"]);

/** Serves the MCP tools over HTTP. Every request needs a key, which says who is asking. Each one is separate, so there are no sessions to steal or use up. */
export async function startWeb(
  visitorWith: (key: string) => Visitor | undefined,
  host: string,
  port: number,
): Promise<{ address: AddressInfo; stop: () => Promise<void> }> {
  const visitorFor = (req: IncomingMessage) => visitorWith(/^Bearer +(\S+)$/i.exec(req.headers.authorization ?? "")?.[1] ?? "");
  let active = 0;

  const handle = async (req: IncomingMessage, res: ServerResponse) => {
    // Before anything else, so that nobody without the key learns more than that there is one.
    const visitor = visitorFor(req);
    if (!visitor) return refuse(res, 401, "Unauthorized", { "WWW-Authenticate": "Bearer" });
    const { host, origin } = req.headers;
    if (!host || !ALLOWED_HOST.test(host) || (origin !== undefined && !ALLOWED_ORIGINS.has(origin))) return refuse(res, 403, "Forbidden");
    if (req.url !== "/mcp") return refuse(res, 404, "Not found");
    if (req.method !== "POST") return refuse(res, 405, "Method not allowed", { Allow: "POST" });
    if (active >= MAX_REQUESTS) return refuse(res, 503, "Too many requests at once", { "Retry-After": "1" });

    active++;
    res.once("close", () => active--);
    const body = await readBody(req);
    if (body === undefined) return refuse(res, 413, "Request too large");
    let message: unknown;
    try {
      message = JSON.parse(body);
    } catch {
      return refuse(res, 400, "Not valid JSON");
    }
    // A list would get many calls past the limit on requests at once.
    if (Array.isArray(message)) return refuse(res, 400, "Send one message at a time");

    const server = createMcpServer(visitor);
    const transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined, enableJsonResponse: true });
    const timer = setTimeout(() => refuse(res, 504, "Took too long"), ANSWER_TIMEOUT_MS);
    res.once("close", () => {
      clearTimeout(timer);
      void server.close();
    });
    await server.connect(transport);
    await transport.handleRequest(req, res, message);
  };

  const listener = (req: IncomingMessage, res: ServerResponse) => {
    handle(req, res).catch((error: unknown) => {
      if (req.destroyed && !req.complete) return; // The other side hung up.
      console.error("A web request failed:", error);
      refuse(res, 500, "Something went wrong");
    });
  };
  const server = createServer(
    {
      headersTimeout: HEADERS_TIMEOUT_MS,
      requestTimeout: REQUEST_TIMEOUT_MS,
      keepAliveTimeout: KEEP_ALIVE_MS,
      connectionsCheckingInterval: 5_000,
      requireHostHeader: false, // Checked above, after the key.
    },
    listener,
  );
  server.maxConnections = MAX_CONNECTIONS;
  // Node answers these itself unless told otherwise, without looking at the key.
  server.on("checkContinue", (req, res) => {
    if (visitorFor(req)) res.writeContinue();
    listener(req, res);
  });
  server.on("checkExpectation", listener);

  server.listen(port, host);
  await once(server, "listening");
  return {
    address: server.address() as AddressInfo,
    async stop() {
      const closed = once(server, "close");
      server.close();
      const timer = setTimeout(() => server.closeAllConnections(), SHUTDOWN_GRACE_MS);
      await closed;
      clearTimeout(timer);
    },
  };
}

/** Closing the connection avoids having to read the rest of a request that was turned away. */
function refuse(res: ServerResponse, status: number, text: string, headers: Record<string, string> = {}): void {
  if (res.headersSent) return void res.destroy();
  const body = `${text}\n`;
  res.writeHead(status, { "Content-Type": "text/plain", "Content-Length": body.length, Connection: "close", ...headers }).end(body);
}

/** Returns nothing if the body is too large, without reading the rest. */
async function readBody(req: IncomingMessage): Promise<string | undefined> {
  if (Number(req.headers["content-length"]) > MAX_BODY_BYTES) return undefined;
  const parts: Buffer[] = [];
  let size = 0;
  for await (const part of req.iterator({ destroyOnReturn: false }) as AsyncIterable<Buffer>) {
    size += part.length;
    if (size > MAX_BODY_BYTES) return undefined;
    parts.push(part);
  }
  return Buffer.concat(parts).toString("utf8");
}
