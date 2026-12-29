import { mkdirSync, rmSync } from "node:fs";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { CHUNKER_VERSION, chunkText, decodeText, isGenerated, shouldIndex, splitLines, splitSections } from "./chunk.ts";
import type { Citation } from "./citation.ts";
import { fetchLatest, listFiles, readBlobs, repoId, repoUrl } from "./git.ts";
import { tryLock, waitForLock } from "./lock.ts";
import { UserError, type Embedder, type Repo, type SearchHit, type SearchMode } from "./types.ts";

type UpdateResult = { repo: Repo; changed: number; removed: number; files: number; skipped: number };

type Options = { dataDir: string; embedder: Embedder; onProgress?: (message: string) => void };

type ChunkRow = { id: number; path: string; start_line: number; end_line: number; text: string };

/** Pieces whose meaning is worked out in one go: a few seconds of work. */
const MEANING_GROUP = 12;
const MAX_READ_LINES = 400;
const MAX_FILES = 10_000;

/** Words that say nothing about which code a question is about. */
const FILLER = new Set(
  ("a an and any are as at be been before by can could did do does for from get gets had has have how i if in into is it its me my of on or " +
    "our should so some something that the their them then there these they this to was we were what when where which who why will with would you your").split(" "),
);

function withoutFiller(question: string): string {
  const words = question.match(/[\p{L}\p{N}_]+/gu) ?? [];
  return words.filter((word) => !FILLER.has(word.toLowerCase())).join(" ") || question;
}

/** Adds the parts of names like getUserName and user_name, so "user name" finds them. */
function nameParts(text: string): string {
  const parts = new Set<string>();
  for (const [name] of text.matchAll(/[\p{L}\p{N}_]+/gu)) {
    const split = name.replace(/([\p{Ll}\p{N}])(\p{Lu})/gu, "$1 $2").replace(/(\p{Lu})(\p{Lu}\p{Ll})/gu, "$1 $2").split(/[ _]+/);
    if (split.length > 1) for (const part of split) if (part) parts.add(part.toLowerCase());
  }
  return [...parts].join(" ");
}

/** The whole piece, then each section, whose meaning can be lost among unrelated neighbours. */
function meaningTexts(piece: { path: string; text: string }): string[] {
  const sections = splitSections(piece.text);
  return [piece.text, ...(sections.length > 1 ? sections : [])].map((text) => `${piece.path}\n${text}`);
}

export class CodebaseHelper {
  readonly #db: DatabaseSync;
  readonly #options: Options;

  constructor(options: Options) {
    this.#options = options;
    mkdirSync(options.dataDir, { recursive: true });
    this.#db = new DatabaseSync(join(options.dataDir, "index.db"));
    this.#db.exec(`
      PRAGMA busy_timeout = 10000;
      PRAGMA journal_mode = WAL;
      PRAGMA secure_delete = ON; -- Overwrites what is deleted, instead of only marking it as free.
      CREATE TABLE IF NOT EXISTS repos (
        id TEXT PRIMARY KEY, url TEXT NOT NULL, indexed_commit TEXT NOT NULL, index_version TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS files (
        repo_id TEXT NOT NULL, path TEXT NOT NULL, sha TEXT NOT NULL, PRIMARY KEY (repo_id, path)
      );
      CREATE TABLE IF NOT EXISTS chunks (
        id INTEGER PRIMARY KEY, repo_id TEXT NOT NULL, path TEXT NOT NULL,
        start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, text TEXT NOT NULL, vector BLOB NOT NULL
      );
      CREATE INDEX IF NOT EXISTS chunks_by_file ON chunks (repo_id, path);
      CREATE INDEX IF NOT EXISTS chunks_without_meaning ON chunks (repo_id) WHERE length(vector) = 0;
      CREATE TABLE IF NOT EXISTS uses (
        repo_id TEXT NOT NULL, person TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (repo_id, person)
      );
      CREATE VIRTUAL TABLE IF NOT EXISTS chunk_words USING fts5 (path, text, parts, tokenize = "unicode61 tokenchars '_'");
    `);
    // Columns that older indexes don't have. Empty means the owner added the repo, so it is never cleaned up.
    this.#write(() => {
      const columns = this.#db.prepare("PRAGMA table_info(repos)").all().map((column) => column.name);
      for (const column of ["added_by TEXT", "public_at INTEGER", "problem TEXT"]) {
        if (!columns.includes(column.split(" ")[0]!)) this.#db.exec(`ALTER TABLE repos ADD COLUMN ${column}`);
      }
    });
  }

  close(): void {
    this.#db.close();
  }

  listRepos(): Repo[] {
    return this.#db
      .prepare("SELECT id, indexed_commit AS indexedCommit, added_by AS addedBy, public_at AS publicAt, problem FROM repos ORDER BY id")
      .all()
      .map((row) => ({ ...row }) as Repo);
  }

  /** Accepts "owner/name" or the repo's link. */
  findRepo(idOrUrl: string): Repo | undefined {
    const id = repoId(idOrUrl);
    return this.listRepos().find((repo) => repo.id === id);
  }

  getRepo(idOrUrl: string): Repo {
    const repo = this.findRepo(idOrUrl);
    if (!repo) throw new UserError(`"${idOrUrl}" has not been added here, or was deleted after a time without use. Add it first.`);
    return repo;
  }

  /** Notes a repo for the worker to add. It has no commit until then. */
  request(id: string, person: string): void {
    this.#db
      .prepare(
        `INSERT INTO repos (id, url, indexed_commit, index_version, added_by) VALUES (?, ?, '', '', ?)
         ON CONFLICT (id) DO UPDATE SET problem = NULL`,
      )
      .run(id, repoUrl(id), person);
    this.noteUse(id, person);
  }

  setProblem(id: string, problem: string): void {
    this.#db.prepare("UPDATE repos SET problem = ? WHERE id = ?").run(problem, id);
  }

  /** Records what a check without any sign-in found. */
  setPublic(id: string, isPublic: boolean): void {
    this.#db.prepare("UPDATE repos SET public_at = ? WHERE id = ?").run(isPublic ? Date.now() : null, id);
  }

  /** Makes someone responsible for a repo. Nobody (null) means it stays until the owner removes it. */
  setAddedBy(id: string, person: string | null): void {
    this.#db.prepare("UPDATE repos SET added_by = ? WHERE id = ?").run(person, id);
  }

  noteUse(id: string, person: string): void {
    this.#db.prepare("INSERT INTO uses VALUES (?1, ?2, ?3) ON CONFLICT (repo_id, person) DO UPDATE SET at = ?3").run(id, person, Date.now());
  }

  forgetUse(id: string, person: string): void {
    this.#db.prepare("DELETE FROM uses WHERE repo_id = ? AND person = ?").run(id, person);
  }

  /** Who used a repo after a point in time, latest first. */
  usersSince(id: string, since: number): string[] {
    return this.#db.prepare("SELECT person FROM uses WHERE repo_id = ? AND at >= ? ORDER BY at DESC").all(id, since).map((row) => row.person as string);
  }

  /**
   * Deletes the download and the index of a repo that is still unwanted once no update of it is running.
   * Returns false if one is running.
   */
  remove(id: string, stillUnwanted: () => boolean = () => true): boolean {
    const release = tryLock(this.#lockFile(id));
    if (!release) return false;
    try {
      this.#write(() => {
        if (!stillUnwanted()) return;
        rmSync(this.#gitDir(id), { recursive: true, force: true });
        this.#db.prepare("DELETE FROM chunk_words WHERE rowid IN (SELECT id FROM chunks WHERE repo_id = ?)").run(id);
        for (const table of ["chunks", "files", "uses"]) this.#db.prepare(`DELETE FROM ${table} WHERE repo_id = ?`).run(id);
        this.#db.prepare("DELETE FROM repos WHERE id = ?").run(id);
        this.#db.exec("INSERT INTO chunk_words (chunk_words) VALUES ('optimize')"); // Drops deleted words, which FTS5 keeps for a while.
      });
    } finally {
      release();
    }
    this.erase();
    return true;
  }

  /** Empties the write-ahead log, which can still hold deleted text. If another process is reading, the next call does it. */
  erase(): void {
    this.#db.exec("PRAGMA wal_checkpoint(TRUNCATE)");
  }

  #lockFile(id: string): string {
    return `${this.#gitDir(id)}.update.lock`;
  }

  /** All the changes in `change`, or none of them. */
  #write(change: () => void): void {
    this.#db.exec("BEGIN IMMEDIATE");
    try {
      change();
      this.#db.exec("COMMIT");
    } catch (error) {
      this.#db.exec("ROLLBACK");
      throw error;
    }
  }

  /** Runs reads against one unchanging view of the index, even if another process updates it. */
  #snapshot<T>(read: () => T): T {
    this.#db.exec("BEGIN");
    try {
      return read();
    } finally {
      this.#db.exec("COMMIT");
    }
  }

  #gitDir(id: string): string {
    return join(this.#options.dataDir, "repos", `${id}.git`);
  }

  /** Downloads a repo and indexes its words. Adds it if it is new. `fillMeaning` does the slow rest. */
  async update(id: string, token?: string): Promise<UpdateResult> {
    const { embedder, onProgress = () => {} } = this.#options;
    const release = await waitForLock(this.#lockFile(id), () => onProgress(`Waiting for another update of ${id}`));
    try {
      return await this.#index(id, `${CHUNKER_VERSION}:${embedder.id}`, token);
    } finally {
      release();
    }
  }

  /** The caller holds the repo's lock, so nothing else changes its download or its files in the index meanwhile. */
  async #index(id: string, version: string, token?: string): Promise<UpdateResult> {
    const dir = this.#gitDir(id);
    this.#options.onProgress?.(`Downloading ${id}`);
    const commit = await fetchLatest(dir, id, token);
    const all = await listFiles(dir, commit);
    const wanted = all.filter((file) => shouldIndex(file.path, file.size));
    if (wanted.length > MAX_FILES) {
      if (!this.findRepo(id)?.indexedCommit) rmSync(dir, { recursive: true, force: true });
      throw new UserError(`${id} is too big. It has ${wanted.length} files to index, and the limit is ${MAX_FILES}.`);
    }

    const old = this.#db.prepare("SELECT index_version FROM repos WHERE id = ?").get(id);
    const sameVersion = old?.index_version === version;
    const known = new Map(
      this.#db.prepare("SELECT path, sha FROM files WHERE repo_id = ?").all(id).map((row) => [row.path as string, row.sha as string]),
    );
    const changed = wanted.filter((file) => !sameVersion || known.get(file.path) !== file.sha);
    const wantedPaths = new Set(wanted.map((file) => file.path));
    const removed = [...known.keys()].filter((path) => !wantedPaths.has(path));
    const blobs = await readBlobs(dir, changed.map((file) => file.sha));

    this.#write(() => {
      const stale = sameVersion ? [...removed, ...changed.map((file) => file.path)] : [...known.keys()];
      const dropWords = this.#db.prepare("DELETE FROM chunk_words WHERE rowid IN (SELECT id FROM chunks WHERE repo_id = ? AND path = ?)");
      const dropChunks = this.#db.prepare("DELETE FROM chunks WHERE repo_id = ? AND path = ?");
      const dropFile = this.#db.prepare("DELETE FROM files WHERE repo_id = ? AND path = ?");
      for (const path of stale) for (const statement of [dropWords, dropChunks, dropFile]) statement.run(id, path);

      const addFile = this.#db.prepare("INSERT INTO files (repo_id, path, sha) VALUES (?, ?, ?)");
      const addChunk = this.#db.prepare("INSERT INTO chunks (repo_id, path, start_line, end_line, text, vector) VALUES (?, ?, ?, ?, ?, x'')");
      const addWords = this.#db.prepare("INSERT INTO chunk_words (rowid, path, text, parts) VALUES (?, ?, ?, ?)");
      changed.forEach((file, i) => {
        addFile.run(id, file.path, file.sha);
        const text = decodeText(blobs[i]!);
        if (text === null || isGenerated(text)) return;
        for (const piece of chunkText(text)) {
          const { lastInsertRowid } = addChunk.run(id, file.path, piece.startLine, piece.endLine, piece.text);
          addWords.run(lastInsertRowid, file.path, piece.text, nameParts(`${file.path} ${piece.text}`));
        }
      });
      this.#db
        .prepare(
          `INSERT INTO repos (id, url, indexed_commit, index_version) VALUES (?, ?, ?, ?)
           ON CONFLICT (id) DO UPDATE SET indexed_commit = excluded.indexed_commit, index_version = excluded.index_version, problem = NULL`,
        )
        .run(id, repoUrl(id), commit, version);
    });
    return { repo: this.getRepo(id), changed: changed.length, removed: removed.length, files: wanted.length, skipped: all.length - wanted.length };
  }

  /**
   * Works out the meaning of the next few pieces that don't have it yet. Returns false if there are none, or if another
   * process is doing it. Stopping at any moment loses only those few pieces.
   */
  async fillMeaning(): Promise<boolean> {
    const release = tryLock(join(this.#options.dataDir, "meaning.lock"));
    if (!release) return false;
    try {
      const pieces = this.#db.prepare("SELECT id, path, text FROM chunks WHERE length(vector) = 0 LIMIT ?").all(MEANING_GROUP) as unknown as ChunkRow[];
      if (pieces.length === 0) return false; // Before the model is loaded, which can mean a long download.
      const texts = pieces.map(meaningTexts);
      const vectors = await this.#options.embedder.embed(texts.flat());
      // A piece may have been replaced meanwhile, and its number used again, so its text must still match.
      const save = this.#db.prepare("UPDATE chunks SET vector = ? WHERE id = ? AND path = ? AND text = ?");
      let next = 0;
      this.#write(() => {
        pieces.forEach((piece, i) => {
          const bytes = texts[i]!.map(() => {
            const vector = vectors[next++]!;
            return new Uint8Array(vector.buffer, vector.byteOffset, vector.byteLength);
          });
          save.run(Buffer.concat(bytes), piece.id, piece.path, piece.text);
        });
      });
      return true;
    } finally {
      release();
    }
  }

  /** How much of a repo can be searched by meaning, from 0 to 100. */
  percentReady(id: string): number {
    const count = (where: string) => this.#db.prepare(`SELECT count(*) AS n FROM chunks WHERE repo_id = ? ${where}`).get(id)!.n as number;
    const all = count("");
    return all === 0 ? 100 : Math.floor(((all - count("AND length(vector) = 0")) / all) * 100);
  }

  /**
   * A search by meaning takes turns between three lists, so the best of each always gets in: pieces closest in
   * meaning as a whole, pieces with the closest section, and pieces that share words with the query.
   */
  async search(id: string, query: string, mode: SearchMode, limit = 10): Promise<SearchHit[]> {
    this.getRepo(id); // Fail before loading the model.
    if (!query.trim()) return [];
    // Until something is ready to be compared by meaning, don't make anyone wait for the model.
    if (mode === "keyword" || this.percentReady(id) === 0) return this.#snapshot(() => this.#keyword(this.getRepo(id), mode === "keyword" ? query : withoutFiller(query), limit));
    const target = await this.#embedQuery(query);
    const lists = this.#snapshot(() => {
      const repo = this.getRepo(id);
      const { whole, sections } = this.#meaning(repo, target, limit);
      return [this.#keyword(repo, withoutFiller(query), limit), whole, sections];
    });
    const merged = new Map<string, SearchHit>();
    for (let rank = 0; rank < limit; rank++) {
      for (const list of lists) {
        const hit = list[rank];
        const key = hit && `${hit.citation.path}:${hit.citation.startLine}`;
        if (key && !merged.has(key)) merged.set(key, hit);
      }
    }
    return [...merged.values()].slice(0, limit);
  }

  async #embedQuery(query: string): Promise<Float32Array> {
    const [vector] = await this.#options.embedder.embed([query]);
    return vector!;
  }

  #keyword(repo: Repo, query: string, limit: number): SearchHit[] {
    const words = [...new Set(query.match(/[\p{L}\p{N}_]+/gu) ?? [])];
    if (words.length === 0) return [];
    // Quoted, so nothing in the query is treated as search syntax.
    const match = words.map((word) => `"${word}"`).join(" OR ");
    return this.#db
      .prepare(
        `SELECT chunks.id, chunks.path, start_line, end_line, chunks.text, bm25(chunk_words, 2.0, 1.0, 0.5) AS rank
         FROM chunk_words JOIN chunks ON chunks.id = chunk_words.rowid
         WHERE chunk_words MATCH ? AND repo_id = ? ORDER BY rank LIMIT ?`,
      )
      .all(match, repo.id, limit)
      .map((row) => toHit(repo, row as unknown as ChunkRow));
  }

  /** Ranks pieces by their meaning as a whole, and by their closest section. */
  #meaning(repo: Repo, target: Float32Array, limit: number): { whole: SearchHit[]; sections: SearchHit[] } {
    const scored: { id: number; whole: number; section: number }[] = [];
    for (const row of this.#db.prepare("SELECT id, vector FROM chunks WHERE repo_id = ? AND length(vector) > 0").iterate(repo.id)) {
      const vectors = new Float32Array((row.vector as Uint8Array).slice().buffer);
      const [whole, ...sections] = Array.from({ length: vectors.length / target.length }, (_, i) => similarity(vectors, i * target.length, target));
      scored.push({ id: row.id as number, whole: whole!, section: sections.length ? Math.max(...sections) : whole! });
    }
    const byId = this.#db.prepare("SELECT id, path, start_line, end_line, text FROM chunks WHERE id = ?");
    const top = (by: "whole" | "section") =>
      scored
        .sort((a, b) => b[by] - a[by])
        .slice(0, limit)
        .map((piece) => toHit(repo, byId.get(piece.id) as unknown as ChunkRow));
    return { whole: top("whole"), sections: top("section") };
  }

  /** Only files listed in this repo's index can be read; anything else, including ../, is refused. */
  async readFile(id: string, path: string, startLine = 1, endLine = startLine + MAX_READ_LINES - 1) {
    const { repo, file } = this.#snapshot(() => {
      const repo = this.getRepo(id);
      return { repo, file: this.#db.prepare("SELECT sha FROM files WHERE repo_id = ? AND path = ?").get(repo.id, path) };
    });
    if (!file) throw new UserError(`"${path}" is not an indexed file in ${repo.id}`);
    const [bytes] = await readBlobs(this.#gitDir(repo.id), [file.sha as string]);
    const text = decodeText(bytes!);
    if (text === null) throw new UserError(`"${path}" is not a text file`);
    const lines = splitLines(text);
    if (startLine < 1 || startLine > lines.length || endLine < startLine) {
      throw new UserError(`Lines ${startLine}-${endLine} are not valid; "${path}" has ${lines.length} lines`);
    }
    const end = Math.min(endLine, lines.length, startLine + MAX_READ_LINES - 1);
    const citation: Citation = { repoId: repo.id, commit: repo.indexedCommit, path, startLine, endLine: end };
    return { citation, text: lines.slice(startLine - 1, end).join("\n"), totalLines: lines.length };
  }
}

function similarity(vectors: Float32Array, start: number, target: Float32Array): number {
  let sum = 0;
  for (let i = 0; i < target.length; i++) sum += vectors[start + i]! * target[i]!;
  return sum;
}

function toHit(repo: { id: string; indexedCommit: string }, row: ChunkRow): SearchHit {
  return {
    citation: { repoId: repo.id, commit: repo.indexedCommit, path: row.path, startLine: row.start_line, endLine: row.end_line },
    text: row.text,
  };
}
