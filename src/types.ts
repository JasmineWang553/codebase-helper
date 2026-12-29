import type { Citation } from "./citation.ts";

export type Repo = {
  /** "owner/name" in lower case. */
  id: string;
  /** Commit the index was built from. Empty until the repo has been added. */
  indexedCommit: string;
  /** The person who added it through an AI app, or null if the owner added it on this computer. */
  addedBy: string | null;
  /** When GitHub last showed it to someone who isn't signed in, or null if it didn't. */
  publicAt: number | null;
  /** Why it could not be added, if it could not. */
  problem: string | null;
};

/** "keyword" finds exact words. "meaning" finds code that does what the words describe. */
export type SearchMode = "keyword" | "meaning";

export type SearchHit = { citation: Citation; text: string };

/** A mistake in what was asked for. Its message is safe to show to anyone who may search. */
export class UserError extends Error {}

/** Turns text into vectors. Swappable so tests need no model download. */
export type Embedder = {
  /** Changing this rebuilds the index on the next update. */
  id: string;
  embed(texts: string[]): Promise<Float32Array[]>;
};
