# Planning Sync

Syncs issues, pull requests, and discussions into a GitHub Project, with milestone-driven iteration updates.

## Setup

- Add `PLANNING_PAT` as a repository secret.
- Populate `repos.txt` with `owner/repo` lines.

Required PAT scopes for a classic token:
- `repo`
- `project`
- `read:org`
- `read:discussion`

If your org uses SSO, authorize the token for that org.

## Behavior

- Adds issues and PRs from all repos in `repos.txt` to Project 4.
- Sets issue status to `In progress` when an open PR references it with closing keywords.
- Sets issue status to `Done` when the issue is closed.
- Sets PR status to `In review` when open and `Done` when closed.
- Adds discussions from repos in `repos.txt` as draft items in the project.
- Maps issues and PRs with milestones due this month to the current iteration and next month to the next iteration.

## Local run

```bash
PLANNING_PAT=... python3 scripts/sync_project.py
```

## Configuration

All options are provided via environment variables. See `.github/workflows/sync-project.yml` for defaults.

To limit discussion imports, set `DISCUSSIONS_REPOS` to a comma-separated list of repos.
To limit milestone iteration updates, set `MILESTONE_REPOS` to a comma-separated list of repos.
