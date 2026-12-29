import { latestCommit, repoId } from "./git.ts";
import type { CodebaseHelper } from "./helper.ts";
import { APP_LINK, SIGN_IN_PAGE, type People } from "./people.ts";
import { UserError, type Repo, type SearchHit, type SearchMode } from "./types.ts";

const MAX_ADDED_REPOS = 20;
const HOUR = 3_600_000;
/** On the web, a repo counts as public only if GitHub said so this recently. */
const PUBLIC_FOR_MS = 10 * 60_000;

function setting(name: string, normal: number): number {
  const value = Number(process.env[name] || normal);
  if (!(value > 0)) throw new Error(`${name} must be a number above 0.`);
  return value;
}

/** How long an unused repo that someone added through an AI app is kept. */
const keepFor = (repo: Repo) => (repo.publicAt ? setting("KEEP_PUBLIC_DAYS", 30) * 24 * HOUR : setting("KEEP_PRIVATE_HOURS", 24) * HOUR);

/**
 * What one person can do through an AI app. Everything here first checks that this person may see the repo.
 * A repo they may not see looks the same as one that was never added.
 */
export class Visitor {
  readonly #helper: CodebaseHelper;
  readonly #people: People;
  readonly #person: string;
  readonly #wakeWorker: () => void;
  readonly #isWeb: boolean;

  constructor(helper: CodebaseHelper, people: People, person: string, wakeWorker: () => void, isWeb: boolean) {
    this.#helper = helper;
    this.#people = people;
    this.#person = person;
    this.#wakeWorker = wakeWorker;
    this.#isWeb = isWeb;
  }

  async #maySee(repo: Repo): Promise<boolean> {
    // On the owner's computer the last known answer is enough, so that searches work without internet.
    const known = repo.publicAt !== null && (!this.#isWeb || repo.publicAt > Date.now() - PUBLIC_FOR_MS);
    return known || (await isPublicNow(this.#helper, repo.id)) || this.#people.canRead(this.#person, repo.id);
  }

  /** Finds a repo this person may see, and counts it as used. */
  async #find(idOrUrl: string): Promise<Repo> {
    const repo = this.#helper.findRepo(idOrUrl);
    if (!repo || !(await this.#maySee(repo))) {
      throw new UserError(`"${idOrUrl}" has not been added, or this person can't read it. Add it with add_repo.`);
    }
    this.#helper.noteUse(repo.id, this.#person);
    return repo;
  }

  async #findReady(idOrUrl: string): Promise<Repo> {
    const repo = await this.#find(idOrUrl);
    if (!repo.indexedCommit) throw new UserError(`${repo.id}: ${this.#state(repo)}.`);
    return repo;
  }

  async list(): Promise<string[]> {
    const repos = this.#helper.listRepos();
    const visible = await Promise.all(repos.map((repo) => this.#maySee(repo)));
    return repos.filter((_, i) => visible[i]).map((repo) => `${repo.id}: ${this.#state(repo)}`);
  }

  #state(repo: Repo): string {
    if (!repo.indexedCommit) return repo.problem ? `could not be added. ${repo.problem}` : "still being downloaded. Try again in a moment";
    const percent = this.#helper.percentReady(repo.id);
    return percent === 100 ? "ready" : `ready to search by keyword. Search by meaning is ${percent}% ready`;
  }

  async search(idOrUrl: string, query: string, mode: SearchMode, limit: number): Promise<{ hits: SearchHit[]; note: string }> {
    const { id } = await this.#findReady(idOrUrl);
    const hits = await this.#helper.search(id, query, mode, limit);
    const percent = this.#helper.percentReady(id);
    const note = mode === "meaning" && percent < 100 ? `Search by meaning is only ${percent}% ready for this repo, so the answer may be missing. Tell the person so if you don't find it. Keyword search is complete.` : "";
    return { hits, note };
  }

  async read(idOrUrl: string, path: string, startLine?: number, endLine?: number) {
    const { id } = await this.#findReady(idOrUrl);
    return this.#helper.readFile(id, path, startLine, endLine);
  }

  /** Starts adding a repo and says what happens next. The worker does the slow part. */
  async add(link: string): Promise<string> {
    const id = repoId(link);
    const found = await this.#people.find(this.#person, id);
    if (!found) return this.#askToSignIn(id);

    const known = this.#helper.findRepo(id);
    if (known && !known.problem) {
      this.#helper.noteUse(id, this.#person);
      return `${id} was already added: ${this.#state(known)}.`;
    }
    const added = this.#helper.listRepos().filter((repo) => repo.addedBy !== null && repo.id !== id);
    if (added.some((repo) => !repo.indexedCommit && !repo.problem)) throw new UserError("Another repo is being added. Try again in a minute.");
    if (added.length >= MAX_ADDED_REPOS) throw new UserError(`No more than ${MAX_ADDED_REPOS} repos can be added this way. Remove one first.`);
    this.#helper.request(id, this.#person);
    this.#helper.setPublic(id, !found.token);
    this.#wakeWorker();
    return `Adding ${id}. Keyword search is usually ready within a minute. Search by meaning takes minutes, or hours for a big repo. list_repos shows progress.`;
  }

  /** Says the same whether or not a private repo exists. */
  async #askToSignIn(id: string): Promise<string> {
    const code = this.#people.isSignedIn(this.#person) ? undefined : await this.#people.signIn(this.#person);
    if (code) {
      return `GitHub shows no public repo at ${id}. If it is private, the person must sign in to GitHub. Tell them exactly this:
Open ${SIGN_IN_PAGE} and enter the code ${code}. Only do this if you asked to add a repo just now.
Once they say it is done, call add_repo again.`;
    }
    if (await this.#people.find(this.#person, id)) return this.add(id);
    return `This person's GitHub sign-in can't read ${id}. The link may be wrong, or the app has no access to that repo yet. Its owner can allow it at ${APP_LINK}`;
  }

  /** Only the person who added a repo can remove it here. */
  async remove(idOrUrl: string): Promise<string> {
    const { id, addedBy } = await this.#find(idOrUrl);
    if (addedBy !== this.#person) throw new UserError(`Only the person who added ${id} can remove it.`);
    return giveUp(this.#helper, id, this.#person);
  }

  async signOut(): Promise<string> {
    await signOut(this.#helper, this.#people, this.#person);
    return "Signed out of GitHub.";
  }
}

async function isPublicNow(helper: CodebaseHelper, id: string): Promise<boolean> {
  const commit = await latestCommit(id).catch(() => undefined);
  if (commit !== undefined) helper.setPublic(id, commit !== null);
  return Boolean(commit);
}

/** Deletes a repo that this person added, unless someone else still uses it. Then that person becomes responsible for it. */
function giveUp(helper: CodebaseHelper, id: string, person: string): string {
  helper.forgetUse(id, person);
  const [other] = helper.usersSince(id, Date.now() - keepFor(helper.getRepo(id)));
  if (other) helper.setAddedBy(id, other);
  else if (!helper.remove(id)) return `${id} is being updated. Try again in a minute.`;
  return `Removed ${id}. If someone else here still uses it, it stays for them.`;
}

/** Deletes a person's GitHub sign-in and the private repos they added. */
export async function signOut(helper: CodebaseHelper, people: People, person: string): Promise<void> {
  for (const repo of helper.listRepos()) if (repo.addedBy === person && !repo.publicAt) giveUp(helper, repo.id, person);
  await people.signOut(person);
}

/** Deletes repos and sign-ins that nobody has used for a while. Repos the owner added on this computer stay. */
export async function cleanUp(helper: CodebaseHelper, people: People): Promise<void> {
  for (const { id } of helper.listRepos()) {
    const isUnwanted = () => {
      const repo = helper.findRepo(id);
      return Boolean(repo?.addedBy) && helper.usersSince(id, Date.now() - keepFor(repo!)).length === 0;
    };
    if (isUnwanted()) helper.remove(id, isUnwanted);
  }
  await people.signOutUnused(Date.now() - setting("KEEP_PRIVATE_HOURS", 24) * HOUR);
  helper.erase();
}
