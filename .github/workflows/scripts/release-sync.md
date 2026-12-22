# Upstream release sync

The workflow must be on the repository's default branch. Each Monday it checks
the latest stable `cli/cli` release; it can also be started manually. It updates
fork `trunk` by fast-forward only and creates a numbered branch from the current
default branch. It does not update the default branch. To include subsequent
changes from a generated branch, first make that branch the default or otherwise
include its changes in the default branch.

## Setup

- The workflow uses `GITHUB_TOKEN` for checkout and Git pushes. It cannot push
  commits that create or update workflow files; those runs will fail and report
  the error. The runner cannot access your local `gh` login.
- Allow Actions to create pull requests. Branch rules must allow `GITHUB_TOKEN`
  to fast-forward `trunk` and create generated and conflict-handoff branches.
- Subscribe to the repository's issues if GitHub notifications are desired.
  Each release's issue records its status and links to the Actions run.
- For Copilot conflict assistance, enable the repository's Copilot automations
  policy and Agent Merge conflict resolution where available. Opening a PR
  alone does not guarantee Agent Merge starts; the PR provides instructions
  to enable **Watch and fix**. See [GitHub's prerequisites and instructions](https://docs.github.com/en/copilot/how-tos/copilot-on-github/use-copilot-agents/watch-and-fix-pull-requests).

If a conflict occurs, resolve the workflow-created PR against its release-base
branch, approve the resolved PR head, and rerun the workflow. Do not merge the
PR. If the branch was pushed but the build failed, rerun to retry. The workflow
recomputes the expected branch; if the default branch has changed and the result
differs, it stops rather than replacing the existing branch. The release issue
records branch names and outcomes, not commit IDs.
