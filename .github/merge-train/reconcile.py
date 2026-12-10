#!/usr/bin/env python3
"""
Merge train – koordinator.

Bezstavovy "reconcile": pri kazdem spusteni precte stav otevrenych PR a pro kazdou
cilovou vetev udela dalsi krok vlaku. Stav je jen v labelech:

  merge-train               – ceka ve fronte (poradi = cas posledniho pridani labelu)
  merge-train: in progress  – prave na rade (max. 1 na cilovou vetev)
  merge-train: failed       – vypadlo, viz komentar; znovu zaradit = pridat "merge-train"

Vlak bezi pro kazdou cilovou vetev, jejiz ruleset ma required status checks
se zapnutym "Require branches to be up to date before merging".

Pouze standardni knihovna Pythonu (3.9+), nic se neinstaluje.

Env:
  TRAIN_TOKEN                  token GitHub App
  APP_SLUG                     slug GitHub App
  GITHUB_REPOSITORY            owner/repo (nastavuje Actions)
  MERGE_TRAIN_TIMEOUT_MINUTES  default 120
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

L_QUEUED = "merge-train"
L_PROGRESS = "merge-train: in progress"
L_FAILED = "merge-train: failed"
LABEL_DEFS = [
    {"name": L_QUEUED, "color": "0e8a16", "description": "Čeká ve frontě merge vlaku"},
    {"name": L_PROGRESS, "color": "fbca04", "description": "Právě se rebasuje / testuje / merguje"},
    {"name": L_FAILED, "color": "d93f0b", "description": "Vypadlo z merge vlaku, viz komentář"},
]
MARKER = "<!-- merge-train -->"

OPEN_PRS = """
query($owner: String!, $repo: String!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, first: 50, after: $cursor, orderBy: {field: CREATED_AT, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id number baseRefName headRefName headRefOid isCrossRepository isDraft reviewDecision
        autoMergeRequest { enabledBy { login } }
        labels(first: 50) { nodes { name } }
        timelineItems(itemTypes: [LABELED_EVENT], last: 50) {
          nodes { ... on LabeledEvent { createdAt label { name } } }
        }
        reviewThreads(first: 100) { nodes { isResolved } }
        commits(last: 1) { nodes { commit { statusCheckRollup {
          state
          contexts(first: 100) { nodes {
            __typename
            ... on CheckRun { name conclusion detailsUrl }
            ... on StatusContext { context state targetUrl }
          } }
        } } } }
      }
    }
  }
}"""

CLOSED_WITH_LABELS = """
query($owner: String!, $repo: String!, $labels: [String!]) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: [MERGED, CLOSED], labels: $labels, first: 30,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes { number labels(first: 50) { nodes { name } } }
    }
  }
}"""

ENABLE_AUTO_MERGE = """mutation($id: ID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: MERGE}) { clientMutationId }
}"""
DISABLE_AUTO_MERGE = """mutation($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) { clientMutationId }
}"""
MINIMIZE = """mutation($id: ID!) {
  minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) { clientMutationId }
}"""


# ---------------------------------------------------------------- logovani (Actions)

def info(msg):
    print(msg, flush=True)


def warning(msg):
    print(f"::warning::{msg}", flush=True)


def error(msg):
    print(f"::error::{msg}", flush=True)


# ---------------------------------------------------------------- GitHub API klient

class GitHubError(Exception):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class GitHub:
    def __init__(self, token, api="https://api.github.com"):
        self.token = token
        self.api = api

    def _call(self, method, url, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "merge-train",
            **({"Content-Type": "application/json"} if data else {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                return (json.loads(raw) if raw else None), resp.headers
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")
            try:
                text = json.loads(text).get("message", text)
            except ValueError:
                pass
            raise GitHubError(e.code, text) from None

    def rest(self, method, path, body=None, params=None):
        url = f"{self.api}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return self._call(method, url, body)[0]

    def paginate(self, path, params=None):
        url = f"{self.api}{path}?" + urllib.parse.urlencode({"per_page": 100, **(params or {})})
        items = []
        while url:
            data, headers = self._call("GET", url)
            items.extend(data)
            m = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("Link") or "")
            url = m.group(1) if m else None
        return items

    def graphql(self, query, variables=None):
        data = self.rest("POST", "/graphql", {"query": query, "variables": variables or {}})
        if data.get("errors"):
            raise GitHubError(200, "; ".join(e.get("message", "") for e in data["errors"]))
        return data["data"]


# ---------------------------------------------------------------- pomocne funkce

def q(value):
    """URL-encode jedne casti cesty (napr. release/1.0 -> release%2F1.0)."""
    return urllib.parse.quote(value, safe="")


def has(pr, label):
    return any(n["name"] == label for n in pr["labels"]["nodes"])


def labeled_at(pr, label):
    events = [n for n in pr["timelineItems"]["nodes"] if (n.get("label") or {}).get("name") == label]
    if not events:
        return 0.0
    return datetime.fromisoformat(events[-1]["createdAt"].replace("Z", "+00:00")).timestamp()


def describe_failures(rollup):
    bad_checks = {"FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED"}
    lines = []
    for c in ((rollup or {}).get("contexts") or {}).get("nodes") or []:
        if c["__typename"] == "CheckRun" and c.get("conclusion") in bad_checks:
            lines.append(f"- [{c['name']}]({c['detailsUrl']}): {c['conclusion']}")
        elif c["__typename"] == "StatusContext" and c.get("state") in {"FAILURE", "ERROR"}:
            lines.append(f"- [{c['context']}]({c.get('targetUrl') or '#'}): {c['state']}")
    return "\n".join(lines) or "- (detail nedostupný, viz záložka Checks)"


# ---------------------------------------------------------------- rebase

def rebase_branch(url, base, head_ref, head_oid, bot_name, bot_email, workdir=None):
    """
    Rebase PR vetve na cilovou vetev v docasnem klonu a force-push s lease.
    Vraci dict: {"ok", "new_head"} | {"conflict", "files"} | {"raced"} | {"empty"}.
    """
    tmp = tempfile.mkdtemp(prefix="merge-train-", dir=workdir or os.environ.get("RUNNER_TEMP"))
    repo_dir = os.path.join(tmp, "repo")

    def git(*args, cwd=repo_dir):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)

    def must(r, what):
        if r.returncode != 0:
            raise RuntimeError(f"git {what} selhal: {r.stderr.strip()}")
        return r

    try:
        must(git("clone", "-q", "--filter=blob:none", "--no-checkout", "--single-branch",
                 "--branch", base, url, repo_dir, cwd=tmp), "clone")
        must(git("fetch", "-q", "origin", f"+refs/heads/{head_ref}:refs/remotes/origin/pr"), "fetch")
        if git("rev-parse", "refs/remotes/origin/pr").stdout.strip() != head_oid:
            return {"raced": True}

        git("config", "user.name", bot_name)
        git("config", "user.email", bot_email)
        must(git("checkout", "-q", "--detach", head_oid), "checkout")

        if git("rebase", f"origin/{base}").returncode != 0:
            files = [f for f in git("diff", "--name-only", "--diff-filter=U").stdout.splitlines() if f]
            git("rebase", "--abort")
            return {"conflict": True, "files": files}

        new_head = git("rev-parse", "HEAD").stdout.strip()
        if new_head == git("rev-parse", f"origin/{base}").stdout.strip():
            return {"empty": True}

        p = git("push", "-q", f"--force-with-lease=refs/heads/{head_ref}:{head_oid}",
                "origin", f"HEAD:refs/heads/{head_ref}")
        if p.returncode != 0:
            warning(f"push {head_ref} odmítnut (asi souběžný push): {p.stderr.strip()}")
            return {"raced": True}
        return {"ok": True, "new_head": new_head}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- vlak

class Train:
    def __init__(self, gh, owner, repo, slug, token, timeout_min=120, git_url=None):
        self.gh = gh
        self.owner = owner
        self.repo = repo
        self.r = f"/repos/{owner}/{repo}"
        self.slug = slug
        self.bot_login = f"{slug}[bot]"
        self.token = token
        self.timeout_min = timeout_min
        self.git_url = git_url or f"https://x-access-token:{token}@github.com/{owner}/{repo}.git"
        self.bot_email = None
        self.enabled_cache = {}

    def is_bot(self, actor):
        return bool(actor) and actor.get("login") in (self.slug, self.bot_login)

    # ---- drobne helpery
    def add_label(self, pr, name):
        if has(pr, name):
            return
        self.gh.rest("POST", f"{self.r}/issues/{pr['number']}/labels", {"labels": [name]})
        pr["labels"]["nodes"].append({"name": name})

    def remove_label(self, pr, name):
        if not has(pr, name):
            return
        try:
            self.gh.rest("DELETE", f"{self.r}/issues/{pr['number']}/labels/{q(name)}")
        except GitHubError as e:
            if e.status != 404:
                raise
        pr["labels"]["nodes"] = [n for n in pr["labels"]["nodes"] if n["name"] != name]

    def comment(self, pr, body):
        self.gh.rest("POST", f"{self.r}/issues/{pr['number']}/comments", {"body": f"{MARKER}\n{body}"})

    def minimize_old_comments(self, pr):
        for c in self.gh.paginate(f"{self.r}/issues/{pr['number']}/comments"):
            if (c.get("user") or {}).get("login") == self.bot_login and MARKER in (c.get("body") or ""):
                try:
                    self.gh.graphql(MINIMIZE, {"id": c["node_id"]})
                except GitHubError:
                    pass  # uz skryty

    def disable_auto_merge(self, pr):
        if not pr.get("autoMergeRequest"):
            return
        try:
            self.gh.graphql(DISABLE_AUTO_MERGE, {"id": pr["id"]})
        except GitHubError as e:
            warning(f"#{pr['number']}: vypnutí auto-merge selhalo: {e}")
        pr["autoMergeRequest"] = None

    def fail(self, pr, reason):
        info(f"#{pr['number']}: FAILED – {reason.splitlines()[0]}")
        self.disable_auto_merge(pr)
        self.remove_label(pr, L_PROGRESS)
        self.remove_label(pr, L_QUEUED)
        self.add_label(pr, L_FAILED)
        self.comment(pr, f"### 🚂 Merge train: PR vypadlo z vlaku\n\n{reason}\n\n"
                         f"Po opravě stačí znovu přidat label `{L_QUEUED}`, PR se zařadí na konec fronty.")
        return "next"

    def ensure_auto_merge(self, pr):
        """True = PR zmergovano hned, False = ceka se na auto-merge."""
        if pr.get("autoMergeRequest"):
            return False
        try:
            self.gh.graphql(ENABLE_AUTO_MERGE, {"id": pr["id"]})
            pr["autoMergeRequest"] = {"enabledBy": {"login": self.slug}}
            return False
        except GitHubError as e:
            # PR uz je mergovatelne (required checky zelene) -> auto-merge nejde zapnout, mergujeme rovnou
            if not re.search(r"clean status", str(e), re.I):
                raise
        try:
            self.gh.rest("PUT", f"{self.r}/pulls/{pr['number']}/merge",
                         {"merge_method": "merge", "sha": pr["headRefOid"]})
            info(f"#{pr['number']}: zmergováno")
            return True
        except GitHubError as e:
            warning(f"#{pr['number']}: přímý merge selhal ({e}), zkusí se znovu")
            return False

    def train_enabled(self, base):
        if base not in self.enabled_cache:
            rules = self.gh.paginate(f"{self.r}/rules/branches/{q(base)}")
            self.enabled_cache[base] = any(
                r.get("type") == "required_status_checks"
                and (r.get("parameters") or {}).get("strict_required_status_checks_policy")
                for r in rules)
        return self.enabled_cache[base]

    def needs_rebase(self, pr, base):
        base_sha = self.gh.rest("GET", f"{self.r}/branches/{q(base)}")["commit"]["sha"]
        cmp = self.gh.rest("GET", f"{self.r}/compare/{base_sha}...{pr['headRefOid']}", params={"per_page": 100})
        # za cilovou vetvi, nebo obsahuje merge commity (napr. "merge dev into feature") -> rebase
        return cmp["behind_by"] > 0 or any(len(c["parents"]) > 1 for c in cmp["commits"])

    # ---- jeden krok pro PR, ktere je na rade
    def process_head(self, pr, base):
        if pr["isCrossRepository"]:
            return self.fail(pr, "PR je z forku, bot do jeho větve nemůže pushnout rebase.")
        if pr["isDraft"]:
            return self.fail(pr, "PR je draft.")
        if pr.get("reviewDecision") in ("REVIEW_REQUIRED", "CHANGES_REQUESTED"):
            return self.fail(pr, "PR nemá potřebné approvy (nebo jsou požadované změny).")
        if any(not t["isResolved"] for t in pr["reviewThreads"]["nodes"]):
            return self.fail(pr, "PR má nevyřešené diskuze.")
        since = labeled_at(pr, L_PROGRESS)
        if not pr.get("_fresh") and since and time.time() - since > self.timeout_min * 60:
            return self.fail(pr, f"PR je ve vlaku déle než {self.timeout_min} min a nezmergovalo se "
                                 "(zaseknutá pipeline nebo nesplněné podmínky rulesetu).")

        if self.needs_rebase(pr, base):
            r = rebase_branch(self.git_url, base, pr["headRefName"], pr["headRefOid"],
                              self.bot_login, self.bot_email)
            if r.get("conflict"):
                files = "\n".join(f"- `{f}`" for f in r["files"]) or "- (soubory se nepodařilo zjistit)"
                return self.fail(pr, f"Rebase na `{base}` skončil konfliktem:\n\n{files}")
            if r.get("empty"):
                return self.fail(pr, f"Po rebase na `{base}` nezůstaly žádné změny (už jsou v cílové větvi?).")
            if r.get("raced"):
                return "wait"  # nekdo mezitim pushnul, dalsi beh to vyresi
            info(f"#{pr['number']}: rebasnuto na {base} -> {r['new_head']}, běží pipeline")
            self.ensure_auto_merge(pr)
            return "wait"

        commits = pr["commits"]["nodes"]
        rollup = commits[0]["commit"]["statusCheckRollup"] if commits else None
        if rollup and rollup["state"] in ("FAILURE", "ERROR"):
            return self.fail(pr, f"Pipeline na `{pr['headRefOid'][:8]}` selhala:\n\n{describe_failures(rollup)}")
        return "next" if self.ensure_auto_merge(pr) else "wait"

    def run_train(self, base, prs):
        if not self.train_enabled(base):
            for pr in prs:
                self.fail(pr, f"Cílová větev `{base}` nemá ruleset s „Require branches to be up to date "
                              "before merging“, takže pro ni vlak neběží.")
            return

        in_progress = sorted((p for p in prs if has(p, L_PROGRESS)), key=lambda p: labeled_at(p, L_PROGRESS))
        for p in in_progress:
            self.remove_label(p, L_QUEUED)
        # vic PR "in progress" (rucni zasah) -> nechat nejstarsi, ostatni zpet do fronty
        for extra in in_progress[1:]:
            self.disable_auto_merge(extra)
            self.remove_label(extra, L_PROGRESS)
            self.add_label(extra, L_QUEUED)
        queue = sorted((p for p in prs if has(p, L_QUEUED) and not has(p, L_PROGRESS)),
                       key=lambda p: (labeled_at(p, L_QUEUED), p["number"]))

        head = in_progress[0] if in_progress else None
        while True:
            if head is None:
                if not queue:
                    return
                head = queue.pop(0)
                self.remove_label(head, L_QUEUED)
                self.add_label(head, L_PROGRESS)
                head["_fresh"] = True
                info(f"[{base}] na řadě je #{head['number']}")
            if self.process_head(head, base) == "next":
                head = None
                continue
            info(f"[{base}] #{head['number']} čeká, ve frontě dalších {len(queue)}")
            return

    # ---- hlavni beh
    def run(self):
        bot_user = self.gh.rest("GET", f"/users/{q(self.bot_login)}")
        self.bot_email = f"{bot_user['id']}+{self.bot_login}@users.noreply.github.com"

        for d in LABEL_DEFS:
            try:
                self.gh.rest("GET", f"{self.r}/labels/{q(d['name'])}")
            except GitHubError as e:
                if e.status != 404:
                    raise
                self.gh.rest("POST", f"{self.r}/labels", d)

        # uklid labelu na zavrenych / zmergovanych PR
        closed = self.gh.graphql(CLOSED_WITH_LABELS,
                                 {"owner": self.owner, "repo": self.repo, "labels": [L_QUEUED, L_PROGRESS]})
        for pr in closed["repository"]["pullRequests"]["nodes"]:
            self.remove_label(pr, L_PROGRESS)
            self.remove_label(pr, L_QUEUED)

        prs, cursor = [], None
        while True:
            page = self.gh.graphql(OPEN_PRS, {"owner": self.owner, "repo": self.repo, "cursor": cursor})
            page = page["repository"]["pullRequests"]
            prs.extend(page["nodes"])
            if not page["pageInfo"]["hasNextPage"]:
                break
            cursor = page["pageInfo"]["endCursor"]

        for pr in prs:
            # PR vyrazene z vlaku rucne (odebrany label) -> vypnout auto-merge, ktery zapnul bot
            amr = pr.get("autoMergeRequest")
            if not has(pr, L_PROGRESS) and amr and self.is_bot(amr.get("enabledBy")):
                self.disable_auto_merge(pr)
            # znovu zarazene po selhani -> pryc s "failed" a skryt stare komentare
            if has(pr, L_QUEUED) and has(pr, L_FAILED):
                self.remove_label(pr, L_FAILED)
                self.minimize_old_comments(pr)

        by_base = {}
        for pr in prs:
            if has(pr, L_QUEUED) or has(pr, L_PROGRESS):
                by_base.setdefault(pr["baseRefName"], []).append(pr)

        errors = 0
        for base, group in by_base.items():
            try:
                self.run_train(base, group)
            except Exception as e:  # jedna vetev nesmi shodit ostatni
                errors += 1
                error(f"[{base}] {type(e).__name__}: {e}")
        return errors


def main():
    token = os.environ["TRAIN_TOKEN"]
    print(f"::add-mask::{token}", flush=True)
    owner, repo = os.environ["GITHUB_REPOSITORY"].split("/", 1)
    train = Train(
        gh=GitHub(token, os.environ.get("GITHUB_API_URL", "https://api.github.com")),
        owner=owner, repo=repo, slug=os.environ["APP_SLUG"], token=token,
        timeout_min=int(os.environ.get("MERGE_TRAIN_TIMEOUT_MINUTES") or 120),
    )
    errors = train.run()
    if errors:
        error(f"Vlak selhal u {errors} cílových větví, viz log.")
        sys.exit(1)


if __name__ == "__main__":
    main()
