#!/usr/bin/env python3

import base64
import json
import os
import re
import subprocess
import sys
from urllib.parse import quote


MARKER = re.compile(r"<!-- release-sync-state:([A-Za-z0-9+/=]+) -->")
SHA = re.compile(r"[0-9a-f]{40}\Z")
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+\Z")
ISSUE_KEYS = ("id", "tag", "sourceBranch", "branch", "date", "status", "run", "pr")
DETAILS = {
    "pending": "Release sync pending.",
    "rebasing": "Rebasing fork changes.",
    "conflict": "Resolve and approve the conflict PR, then rerun the workflow.",
    "ready": "Preparing the target branch.",
    "pushed": "Branch pushed; see the workflow run for build results.",
    "failed": "Sync failed; see the workflow run for details.",
    "success": "Linux build and ./bin/gh --version succeeded.",
}


def command(*args):
    result = subprocess.run(args, text=True, capture_output=True)
    if result.returncode:
        raise subprocess.CalledProcessError(
            result.returncode, args, output=result.stdout, stderr=result.stderr
        )
    return result.stdout.strip()


def git(*args):
    return command("git", *args)


def api(path, *args):
    return json.loads(command("gh", "api", path, *args))


def pages(path):
    return [item for page in api(path, "--paginate", "--slurp") for item in page]


def output(name, value):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
            file.write(f"{name}={value}\n")


def valid_sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("Invalid commit SHA")
    return value


def valid_tag(value):
    if not isinstance(value, str) or not TAG.fullmatch(value):
        raise ValueError("Unexpected release tag")
    return value


def issue_body(state):
    recorded = {key: state[key] for key in ISSUE_KEYS if key in state}
    encoded = base64.b64encode(json.dumps(recorded).encode()).decode()
    lines = [
        f"Upstream release: **{state['tag']}**",
        f"Source branch: `{state['sourceBranch']}`",
        f"Target branch: `{state['branch']}`",
        f"Status: **{state['status']}**",
    ]
    if state.get("pr"):
        lines.append(f"Conflict PR: {state['pr']}")
    lines.append(f"Details: {DETAILS[state['status']]}")
    lines.extend((f"Workflow run: {state['run']}", f"<!-- release-sync-state:{encoded} -->"))
    return "\n".join(lines)


def parse_state(body):
    match = MARKER.search(body or "")
    return json.loads(base64.b64decode(match.group(1))) if match else None


def validate_state(state):
    if not isinstance(state, dict):
        raise ValueError("Invalid release state")
    valid_tag(state.get("tag"))
    if (
        type(state.get("id")) is not int
        or not 0 < state["id"] <= 9007199254740991
        or not re.fullmatch(r"chkp-trunk[0-9]+", state.get("branch", ""))
        or not re.fullmatch(r"[A-Za-z0-9._/-]+", state.get("sourceBranch", ""))
        or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", state.get("date", ""))
        or state.get("status") not in DETAILS
        or (state.get("pr") and not re.fullmatch(
            r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[0-9]+", state["pr"]
        ))
    ):
        raise ValueError("Invalid release state")


def update_issue(repo, issue, state):
    api(f"repos/{repo}/issues/{issue}", "-X", "PATCH", "-f", f"body={issue_body(state)}")


def create_issue(repo, title, body):
    return api(f"repos/{repo}/issues", "-X", "POST", "-f", f"title={title}", "-f", f"body={body}")


def find_issue(repo, release_id):
    for issue in pages(f"repos/{repo}/issues?state=all&per_page=100"):
        if issue.get("pull_request") or issue.get("user", {}).get("login") != "github-actions[bot]":
            continue
        try:
            state = parse_state(issue.get("body"))
            if state and state.get("id") == release_id:
                return issue
        except (ValueError, TypeError):
            continue
    return None


def next_branch(refs):
    numbers = [int(match.group(1)) for ref in refs if (match := re.fullmatch(r"origin/chkp-trunk([0-9]+)", ref))]
    number = max(numbers, default=0) + 1
    if number > 9007199254740991:
        raise ValueError("Branch number is too large")
    return f"chkp-trunk{number}"


def is_ancestor(ancestor, descendant):
    try:
        git("merge-base", "--is-ancestor", ancestor, descendant)
        return True
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return False
        raise


def remote_head(branch):
    result = git("ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    return valid_sha(result.split()[0]) if result else ""


def ensure_new_branch(branch, sha):
    existing = remote_head(branch)
    if existing == sha:
        return
    if existing:
        raise ValueError(f"Branch {branch} already exists at a different commit")
    git("push", f"--force-with-lease=refs/heads/{branch}:", "origin", f"{sha}:refs/heads/{branch}")


def conflict_pulls(repo, state):
    base = f"release-sync-{state['id']}-base"
    head = f"release-sync-{state['id']}-changes"
    owner_head = quote(f"{repo.split('/')[0]}:{head}", safe="")
    return pages(f"repos/{repo}/pulls?state=open&head={owner_head}&base={base}&per_page=100")


def conflict_pr(repo, state):
    base = f"release-sync-{state['id']}-base"
    head = f"release-sync-{state['id']}-changes"
    pulls = conflict_pulls(repo, state)
    if pulls:
        return pulls[0]["html_url"]
    ensure_new_branch(base, state["release"])
    ensure_new_branch(head, state["squash"])
    pr = api(
        f"repos/{repo}/pulls", "-X", "POST",
        "-f", f"title=Resolve release sync conflicts for {state['tag']}",
        "-f", f"head={head}", "-f", f"base={base}",
        "-f", "body=Resolve the conflicts with the release base. Enable Copilot Watch and fix if available, then review and approve the resolved head. Rerun the release sync workflow to continue. Do not merge this PR.",
    )
    return pr["html_url"]


def resolved_commit(repo, state):
    head_branch = f"release-sync-{state['id']}-changes"
    pulls = conflict_pulls(repo, state)
    if len(pulls) != 1:
        raise ValueError("Conflict PR is missing; resolve it and rerun")
    pr = api(f"repos/{repo}/pulls/{pulls[0]['number']}")
    head = valid_sha(pr["head"]["sha"])
    if pr["base"]["sha"] != state["release"] or pr["mergeable"] is not True:
        raise ValueError("Conflict PR is not resolved against the pinned release")
    reviews = pages(f"repos/{repo}/pulls/{pr['number']}/reviews?per_page=100")
    latest = {}
    for review in reviews:
        if review["state"] != "COMMENTED" and review.get("user", {}).get("type") == "User":
            latest[review["user"]["login"]] = review
    if not any(review["state"] == "APPROVED" and review["commit_id"] == head for review in latest.values()):
        raise ValueError("The resolved conflict PR needs human approval of its current head")
    git("fetch", "--no-tags", "origin", f"refs/heads/{head_branch}")
    if git("rev-parse", "FETCH_HEAD") != head or not is_ancestor(state["release"], head):
        raise ValueError("Conflict PR head changed or does not contain the release")
    return valid_sha(git("commit-tree", f"{head}^{{tree}}", "-p", state["release"], "-m",
                         f"Rebase fork changes onto {state['tag']}"))


def squash_changes(state):
    git("switch", "--detach", state["source"])
    state["base"] = valid_sha(git("merge-base", "HEAD", "origin/trunk"))
    git("reset", "--soft", state["base"])
    if not git("diff", "--cached", "--name-only"):
        raise ValueError("No fork changes to squash")
    git("commit", "-m", f"Rebase fork changes onto {state['tag']}")
    state["squash"] = valid_sha(git("rev-parse", "HEAD"))


def prepare():
    repo = os.environ["REPOSITORY"]
    release = api("repos/cli/cli/releases/latest")
    tag = valid_tag(release["tag_name"])
    if type(release["id"]) is not int or release["id"] <= 0 or release["draft"] or release["prerelease"]:
        raise ValueError("Invalid latest stable release")
    prior = find_issue(repo, release["id"])
    state = None
    if prior:
        issue = prior["number"]
        stored = parse_state(prior["body"])
        if not isinstance(stored, dict):
            raise ValueError("Invalid release state")
        state = {key: stored[key] for key in ISSUE_KEYS if key in stored}
        validate_state(state)
        if state["tag"] != tag:
            raise ValueError("Release tag changed since the previous run")
        output("issue", issue)
        if any(key not in ISSUE_KEYS for key in stored):
            state["run"] = os.environ["RUN_URL"]
            update_issue(repo, issue, state)
        if state["status"] == "success":
            return

    git("fetch", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*")
    git("fetch", "--no-tags", "https://github.com/cli/cli.git", "+refs/heads/trunk:refs/remotes/upstream/trunk")
    git("fetch", "--no-tags", "https://github.com/cli/cli.git", f"refs/tags/{tag}")
    release_sha = valid_sha(git("rev-parse", "FETCH_HEAD^{commit}"))
    source_branch = os.environ["DEFAULT_BRANCH"]
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", source_branch):
        raise ValueError("Invalid default branch")
    if not state:
        state = {
            "id": release["id"], "tag": tag,
            "sourceBranch": source_branch,
            "branch": next_branch(git("for-each-ref", "--format=%(refname:short)", "refs/remotes/origin/").splitlines()),
            "date": release["published_at"], "status": "pending", "run": os.environ["RUN_URL"],
        }
        validate_state(state)
        issue = create_issue(repo, f"Release sync: {tag}", issue_body(state))["number"]
        output("issue", issue)

    state["sourceBranch"] = source_branch
    state["source"] = valid_sha(git("rev-parse", f"refs/remotes/origin/{source_branch}^{{commit}}"))
    state["upstream"] = valid_sha(git("rev-parse", "refs/remotes/upstream/trunk^{commit}"))
    state["release"] = release_sha
    state["date"] = release["published_at"]
    validate_state(state)
    state["run"] = os.environ["RUN_URL"]
    os.environ["GIT_AUTHOR_DATE"] = state["date"]
    os.environ["GIT_COMMITTER_DATE"] = state["date"]
    try:
        remote = remote_head(state["branch"])
        if not remote and state["status"] == "pushed":
            raise ValueError("Generated branch was removed since the previous run")
        trunk = valid_sha(git("rev-parse", "refs/remotes/origin/trunk^{commit}"))
        if not is_ancestor(trunk, state["upstream"]):
            raise ValueError("Fork trunk has diverged from upstream trunk")
        if trunk != state["upstream"]:
            git("push", f"--force-with-lease=refs/heads/trunk:{trunk}", "origin",
                f"{state['upstream']}:refs/heads/trunk")
        git("update-ref", "refs/remotes/origin/trunk", state["upstream"])
        if state["status"] == "conflict" or state.get("pr"):
            if not state.get("pr"):
                squash_changes(state)
                state["pr"] = conflict_pr(repo, state)
                update_issue(repo, issue, state)
            state["commit"] = resolved_commit(repo, state)
        else:
            squash_changes(state)
            state["status"] = "rebasing"
            update_issue(repo, issue, state)
            try:
                git("rebase", "--onto", state["release"], state["base"])
            except subprocess.CalledProcessError as error:
                conflicts = git("diff", "--name-only", "--diff-filter=U")
                git("rebase", "--abort")
                if not conflicts:
                    raise ValueError(f"Rebase failed without conflicts: {error.stderr.strip()}") from error
                state["status"] = "conflict"
                update_issue(repo, issue, state)
                state["pr"] = conflict_pr(repo, state)
                raise ValueError("Rebase conflict; see the conflict PR") from error
            state["commit"] = valid_sha(git("rev-parse", "HEAD"))
            if git("rev-parse", "HEAD^") != state["release"]:
                raise ValueError("Rebased commit has an unexpected parent")
        state["status"] = "ready"
        update_issue(repo, issue, state)
        ensure_new_branch(state["branch"], state["commit"])
        state["status"] = "pushed"
        update_issue(repo, issue, state)
        output("sha", state["commit"])
        output("build", "true")
    except Exception:
        if state["status"] != "conflict":
            state["status"] = "failed"
        update_issue(repo, issue, state)
        raise


def report():
    repo = os.environ["REPOSITORY"]
    issue = os.environ.get("ISSUE_NUMBER")
    prepare_result = os.environ.get("PREPARE_RESULT")
    build_result = os.environ.get("BUILD_RESULT")
    build_requested = os.environ.get("BUILD_REQUESTED")
    if not issue:
        if prepare_result != "success":
            create_issue(repo, "Release sync failed before release state was saved",
                         f"The workflow failed before it could record release state. See {os.environ['RUN_URL']}")
        return
    state = parse_state(api(f"repos/{repo}/issues/{issue}")["body"])
    validate_state(state)
    if prepare_result == "success" and build_requested != "true":
        return
    state["run"] = os.environ["RUN_URL"]
    if prepare_result == "success" and build_result == "success":
        state["status"] = "success"
    elif build_requested == "true":
        state["status"] = "pushed"
    comment_marker = f"<!-- release-sync-run:{state['run']} -->"
    comments = pages(f"repos/{repo}/issues/{issue}/comments?per_page=100")
    if not any(comment.get("user", {}).get("login") == "github-actions[bot]" and
               comment_marker in (comment.get("body") or "") for comment in comments):
        body = f"Release sync **{state['status']}**. {DETAILS[state['status']]}\n\n{state['run']}\n\n{comment_marker}"
        api(f"repos/{repo}/issues/{issue}/comments", "-X", "POST", "-f", f"body={body}")
    update_issue(repo, issue, state)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["prepare"]:
            prepare()
        elif sys.argv[1:] == ["report"]:
            report()
        else:
            raise ValueError("Expected prepare or report")
    except Exception as error:
        print(error.stderr.strip() if isinstance(error, subprocess.CalledProcessError) else error, file=sys.stderr)
        sys.exit(1)
