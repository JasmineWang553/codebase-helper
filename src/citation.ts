/** Lines are 1-based and inclusive. The path is relative to the repo root. */
export type Citation = {
  repoId: string;
  commit: string;
  path: string;
  startLine: number;
  endLine: number;
};

/** A GitHub link to the exact lines, fixed to the indexed commit. */
export function citationUrl(citation: Citation): string {
  const path = citation.path.split("/").map(encodeURIComponent).join("/");
  // Without this, GitHub shows rendered documents, which have no line numbers.
  const plain = /\.(md|markdown|mdx|rst|adoc|ipynb)$/i.test(path) ? "?plain=1" : "";
  return `https://github.com/${citation.repoId}/blob/${citation.commit}/${path}${plain}#L${citation.startLine}-L${citation.endLine}`;
}

function numberLines(text: string, startLine: number): string {
  return text.split("\n").map((line, i) => `${startLine + i}: ${line}`).join("\n");
}

/** Code as people and AI apps see it: where it is, a link, then numbered lines. */
export function showCode({ citation, text }: { citation: Citation; text: string }): string {
  return `${citation.path}:${citation.startLine}-${citation.endLine}\n${citationUrl(citation)}\n${numberLines(text, citation.startLine)}`;
}
