// A small repo on the stand-in GitHub, and the app's parts pointed at it.
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { text } from "node:stream/consumers";
import { localEmbedder } from "../src/embed.ts";
import { CodebaseHelper } from "../src/helper.ts";
import { People } from "../src/people.ts";
import type { Embedder, SearchMode } from "../src/types.ts";
import { StandIn } from "./github.ts";

export const REPO = "acme/shop";

// A tiny stand-in for the real model: words with the same meaning share a slot.
const MEANINGS = [["login", "signin", "authenticate", "password"], ["money", "price", "invoice", "total"], ["picture", "image", "resize"]];
export const fakeEmbedder = {
  // The real model's name, so that programs started by tests accept indexes made here.
  id: localEmbedder("").id,
  /** How many texts were embedded. */
  count: 0,
  async embed(texts: string[]) {
    this.count += texts.length;
    return texts.map((text) => {
      const vector = new Float32Array(MEANINGS.length + 1).fill(0.01);
      MEANINGS.forEach((words, i) => words.forEach((word) => text.toLowerCase().includes(word) && (vector[i]! += 1)));
      const length = Math.hypot(...vector);
      return vector.map((value) => value / length);
    });
  },
} satisfies Embedder & { count: number };

export const FILES: Record<string, string> = {
  "auth.py": "import hashlib\n\ndef authenticate(user, password):\n    return hashlib.sha256(password).hexdigest() == user.digest\n",
  "billing/Invoice.java": "class Invoice {\n  int invoiceTotal() {\n    return 42;\n  }\n}\n",
  "media/resize.go": "package media\n\nfunc ResizeImage(width int) int {\n\treturn width / 2\n}\n",
  "db/schema.sql": "CREATE TABLE customers (\n  id INTEGER,\n  loyalty_tier TEXT\n);\n",
  "scripts/deploy.sh": "#!/bin/sh\nrsync_release production\n",
  "lib/Mailer.rb": "class Mailer\n  def deliver_newsletter\n    :sent\n  end\nend\n",
  "src/core.rs": "pub fn checksum_block(data: &[u8]) -> u32 {\n    data.len() as u32\n}\n",
  "src/build/plan.ts": Array.from({ length: 40 }, (_, i) => `export function step${i}() {\n  return "marker_${i}_end";\n}\n`).join("\n"),
  "docs/guide.md": "# Guide\n\nHow to frobnicate.\n",
  "logo.bin": "binary_blob\0\0",
  "prod.env": "SECRET=do_not_index_me\n",
  "Parser.cs": "class Parser {\n  void ParseHeader() { }\n}\n",
  ".env": "SECRET=do_not_index_me\n",
  "node_modules/x/index.js": "do_not_index_me()\n",
};

export async function makeShop() {
  const root = mkdtempSync(join(tmpdir(), "codebase-helper-"));
  const dataDir = join(root, "data");
  const github = new StandIn();
  const address = await github.start();
  const gitconfig = join(root, "gitconfig");
  writeFileSync(gitconfig, `[url "${address}/"]\n\tinsteadOf = https://github.com/\n`);
  Object.assign(process.env, { TEST_GITHUB: address, GIT_CONFIG_GLOBAL: gitconfig });

  /** Makes a repo on the stand-in. Without readers, it is public. */
  function makeRepo(id: string, files: Record<string, string>, readers?: string[]) {
    const dir = join(root, "github", id);
    mkdirSync(dir, { recursive: true });
    const git = (...args: string[]) =>
      execFileSync("git", ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", ...args], { cwd: dir, encoding: "utf8" }).trim();
    const write = (path: string, content: string) => {
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      writeFileSync(join(dir, path), content);
    };
    const commit = () => {
      git("add", "-A", "-f");
      git("commit", "-qm", "change");
      return git("rev-parse", "HEAD");
    };
    git("init", "-q", "-b", "main");
    for (const [path, content] of Object.entries(files)) write(path, content);
    github.repos.set(id, { dir, readers: readers && new Set(readers) });
    return { dir, git, write, commit };
  }

  writeFileSync(join(root, "outside.txt"), "outside_secret\n");
  const source = makeRepo(REPO, FILES);
  symlinkSync(join(root, "outside.txt"), join(source.dir, "link.txt"));
  source.commit();

  /** Opens the data folder, as another process would, and records its messages. */
  const open = (embedder: Embedder = fakeEmbedder, folder = dataDir) => {
    const messages: string[] = [];
    return { helper: new CodebaseHelper({ dataDir: folder, embedder, onProgress: (message) => messages.push(message) }), messages };
  };
  const { helper } = open();
  const people = new People(dataDir);

  /** Adds or updates a repo, and waits until all of it can be searched. */
  const update = async (id = REPO) => {
    const result = await helper.update(id);
    while (await helper.fillMeaning());
    return result;
  };
  const paths = async (query: string, mode: SearchMode = "keyword") => (await helper.search(REPO, query, mode)).map((hit) => hit.citation.path);

  /** Runs a real command of the app on this data. */
  const program = (args: string[], env: Record<string, string> = {}) => {
    const child = spawn(process.execPath, [join(import.meta.dirname, "../src/index.ts"), ...args], {
      env: { ...process.env, DATA_DIR: dataDir, NODE_OPTIONS: `--import=${join(import.meta.dirname, "github.ts")}`, WEB_KEY: "", WEB_HOST: "", WEB_PORT: "0", ...env },
    });
    return { child, stdout: text(child.stdout), stderr: text(child.stderr), closed: once(child, "close") };
  };
  /** Runs a command to its end. */
  const command = async (args: string[], env?: Record<string, string>) => {
    const run = program(args, env);
    run.child.stdin.end();
    return { stdout: await run.stdout, stderr: await run.stderr, code: (await run.closed)[0] as number };
  };

  const stop = () => {
    helper.close();
    people.close();
    github.stop();
    rmSync(root, { recursive: true, force: true });
  };
  return { root, dataDir, github, source, makeRepo, helper, people, open, update, paths, program, command, stop };
}
