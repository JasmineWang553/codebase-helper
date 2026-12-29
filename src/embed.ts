import { existsSync } from "node:fs";
import { availableParallelism } from "node:os";
import { join } from "node:path";
import type { Embedder } from "./types.ts";

// Trained on English plus about 30 programming languages.
const MODEL = "jinaai/jina-embeddings-v2-base-code";
/** All but one core, counting two threads as one core. In long runs on a laptop, heat makes the last core add nothing, and other programs need it. */
const THREADS = Math.max(1, Math.floor(availableParallelism() / 2) - 1);

/** Runs on this computer. The model is downloaded once, on first use; code is never uploaded. */
export function localEmbedder(cacheDir: string, onProgress: (message: string) => void = () => {}): Embedder {
  let loading: Promise<(text: string) => Promise<Float32Array>> | undefined;

  async function load() {
    const { env, pipeline } = await import("@huggingface/transformers");
    env.cacheDir = cacheDir;
    if (!existsSync(join(cacheDir, MODEL))) onProgress("Downloading the search model (about 160 MB, only the first time)");
    const extract = await pipeline("feature-extraction", MODEL, { dtype: "q8", session_options: { intraOpNumThreads: THREADS } }).catch((error: Error) => {
      throw new Error(`Could not load the search model. Check your internet connection, then try again.\n${error.message}`);
    });
    return async (text: string) => {
      const output = await extract(text, { pooling: "mean", normalize: true });
      return Float32Array.from(output.data as Float32Array);
    };
  }

  return {
    id: `${MODEL}:q8`,
    async embed(texts) {
      const embedOne = await (loading ??= load().catch((error: unknown) => {
        loading = undefined; // Let the next call try again.
        throw error;
      }));
      // One at a time is faster here than in groups, which pad short texts to match long ones, and uses less memory.
      const vectors: Float32Array[] = [];
      for (const text of texts) vectors.push(await embedOne(text));
      return vectors;
    },
  };
}
