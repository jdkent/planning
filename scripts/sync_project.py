#!/usr/bin/env python3
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

GITHUB_API = "https://api.github.com"
GRAPHQL_API = "https://api.github.com/graphql"

DISCUSSION_URL_RE = re.compile(r"https://github\.com/[^/]+/[^/]+/discussions/\d+")


def log(msg):
    print(msg, flush=True)


def die(msg):
    print(msg, file=sys.stderr, flush=True)
    sys.exit(1)


def env_bool(name, default=False):
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _request(method, url, token, data=None, headers=None, auth_type="token"):
    req_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "planning-sync",
    }
    if auth_type == "bearer":
        req_headers["Authorization"] = f"bearer {token}"
    else:
        req_headers["Authorization"] = f"token {token}"

    if headers:
        req_headers.update(headers)

    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else None
            return resp.headers, parsed
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8")
        raise RuntimeError(f"{method} {url} failed: {exc.code} {err_body}") from exc


def rest_get_all(path, token, params=None):
    url = f"{GITHUB_API}{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"

    results = []
    while url:
        headers, data = _request("GET", url, token)
        if isinstance(data, list):
            results.extend(data)
        else:
            return data
        url = _next_link(headers)
    return results


def rest_get_all_allow_404(path, token, params=None):
    try:
        return rest_get_all(path, token, params=params)
    except RuntimeError as exc:
        if "/discussions" in path and ("404" in str(exc) or "410" in str(exc)):
            log(f"Discussions not available for {path}; skipping.")
            return []
        raise


def graphql(token, query, variables=None):
    payload = {"query": query, "variables": variables or {}}
    _, data = _request("POST", GRAPHQL_API, token, data=payload, auth_type="bearer")
    if data.get("errors"):
        raise RuntimeError(f"GraphQL error: {data['errors']}")
    return data


def _next_link(headers):
    link = headers.get("Link")
    if not link:
        return None
    for part in link.split(","):
        if "rel=\"next\"" in part:
            url = part.split(";")[0].strip().strip("<>")
            return url
    return None


def load_repos(path):
    repos = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            repos.append(line)
    return repos


def get_project(owner, number, token):
    query = """
    query($login: String!, $number: Int!) {
      repositoryOwner(login: $login) {
        ... on User {
          projectV2(number: $number) {
            id
            title
            fields(first: 100) {
              nodes {
                __typename
                ... on ProjectV2Field {
                  id
                  name
                  dataType
                }
                ... on ProjectV2SingleSelectField {
                  id
                  name
                  options {
                    id
                    name
                  }
                }
                ... on ProjectV2IterationField {
                  id
                  name
                  configuration {
                    iterations {
                      id
                      title
                      startDate
                      duration
                    }
                  }
                }
              }
            }
          }
        }
        ... on Organization {
          projectV2(number: $number) {
            id
            title
            fields(first: 100) {
              nodes {
                __typename
                ... on ProjectV2Field {
                  id
                  name
                  dataType
                }
                ... on ProjectV2SingleSelectField {
                  id
                  name
                  options {
                    id
                    name
                  }
                }
                ... on ProjectV2IterationField {
                  id
                  name
                  configuration {
                    iterations {
                      id
                      title
                      startDate
                      duration
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
    """
    data = graphql(token, query, {"login": owner, "number": number})
    owner_data = data["data"]["repositoryOwner"]
    project = owner_data["projectV2"] if owner_data else None
    if not project:
        raise RuntimeError(f"Project {owner}/{number} not found")
    return project


def get_project_items(owner, number, token):
    query = """
    query($login: String!, $number: Int!, $after: String) {
      repositoryOwner(login: $login) {
        ... on User {
          projectV2(number: $number) {
            items(first: 100, after: $after) {
              pageInfo {
                hasNextPage
                endCursor
              }
              nodes {
                id
                content {
                  __typename
                  ... on Issue { id }
                  ... on PullRequest { id }
                  ... on DraftIssue { id title body }
                }
              }
            }
          }
        }
        ... on Organization {
          projectV2(number: $number) {
            items(first: 100, after: $after) {
              pageInfo {
                hasNextPage
                endCursor
              }
              nodes {
                id
                content {
                  __typename
                  ... on Issue { id }
                  ... on PullRequest { id }
                  ... on DraftIssue { id title body }
                }
              }
            }
          }
        }
      }
    }
    """

    content_map = {}
    draft_bodies = []
    cursor = None
    while True:
        data = graphql(token, query, {"login": owner, "number": number, "after": cursor})
        items = data["data"]["repositoryOwner"]["projectV2"]["items"]
        for node in items["nodes"]:
            content = node.get("content")
            if not content:
                continue
            content_type = content.get("__typename")
            if content_type in {"Issue", "PullRequest"} and content.get("id"):
                content_map[content["id"]] = node["id"]
            elif content_type == "DraftIssue" and content.get("body"):
                draft_bodies.append(content["body"])
        if not items["pageInfo"]["hasNextPage"]:
            break
        cursor = items["pageInfo"]["endCursor"]

    return content_map, draft_bodies


def add_project_item(project_id, content_id, token, dry_run=False):
    if dry_run:
        return None

    mutation = """
    mutation($projectId: ID!, $contentId: ID!) {
      addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {
        item {
          id
        }
      }
    }
    """
    data = graphql(token, mutation, {"projectId": project_id, "contentId": content_id})
    return data["data"]["addProjectV2ItemById"]["item"]["id"]


def add_draft_item(project_id, title, body, token, dry_run=False):
    if dry_run:
        return None

    mutation = """
    mutation($projectId: ID!, $title: String!, $body: String) {
      addProjectV2DraftIssue(input: {projectId: $projectId, title: $title, body: $body}) {
        projectItem {
          id
        }
      }
    }
    """
    data = graphql(token, mutation, {"projectId": project_id, "title": title, "body": body})
    return data["data"]["addProjectV2DraftIssue"]["projectItem"]["id"]


def update_single_select(project_id, item_id, field_id, option_id, token, dry_run=False):
    if dry_run:
        return

    mutation = """
    mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
      updateProjectV2ItemFieldValue(
        input: {
          projectId: $projectId,
          itemId: $itemId,
          fieldId: $fieldId,
          value: {singleSelectOptionId: $optionId}
        }
      ) {
        projectV2Item { id }
      }
    }
    """
    graphql(
        token,
        mutation,
        {"projectId": project_id, "itemId": item_id, "fieldId": field_id, "optionId": option_id},
    )


def update_iteration(project_id, item_id, field_id, iteration_id, token, dry_run=False):
    if dry_run:
        return

    mutation = """
    mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $iterationId: String!) {
      updateProjectV2ItemFieldValue(
        input: {
          projectId: $projectId,
          itemId: $itemId,
          fieldId: $fieldId,
          value: {iterationId: $iterationId}
        }
      ) {
        projectV2Item { id }
      }
    }
    """
    graphql(
        token,
        mutation,
        {"projectId": project_id, "itemId": item_id, "fieldId": field_id, "iterationId": iteration_id},
    )


def fetch_open_pr_closing_issue_ids(owner, repo, token):
    query = """
    query($owner: String!, $name: String!, $after: String) {
      repository(owner: $owner, name: $name) {
        pullRequests(states: OPEN, first: 50, after: $after) {
          pageInfo {
            hasNextPage
            endCursor
          }
          nodes {
            id
            closingIssuesReferences(first: 50) {
              nodes { id }
            }
          }
        }
      }
    }
    """
    issue_ids = set()
    cursor = None
    while True:
        data = graphql(token, query, {"owner": owner, "name": repo, "after": cursor})
        prs = data["data"]["repository"]["pullRequests"]
        for pr in prs["nodes"]:
            for issue in pr["closingIssuesReferences"]["nodes"]:
                issue_ids.add(issue["id"])
        if not prs["pageInfo"]["hasNextPage"]:
            break
        cursor = prs["pageInfo"]["endCursor"]
    return issue_ids


def parse_due_month(due_on):
    if not due_on:
        return None
    try:
        if due_on.endswith("Z"):
            due_on = due_on.replace("Z", "+00:00")
        return dt.datetime.fromisoformat(due_on).date()
    except ValueError:
        return None


def pick_iteration_id(due_date, current_iteration, next_iteration):
    if not due_date:
        return None

    today = dt.date.today()
    current_month = (today.year, today.month)
    next_month_date = (today.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
    next_month = (next_month_date.year, next_month_date.month)
    issue_month = (due_date.year, due_date.month)

    if current_iteration and issue_month == current_month:
        return current_iteration["id"]
    if next_iteration and issue_month == next_month:
        return next_iteration["id"]
    return None


def get_iteration_window(iterations):
    if not iterations:
        return None, None

    parsed = []
    for it in iterations:
        try:
            start = dt.date.fromisoformat(it["startDate"])
        except ValueError:
            continue
        parsed.append((start, it))

    parsed.sort(key=lambda x: x[0])
    if not parsed:
        return None, None

    today = dt.date.today()
    current = None
    for start, it in parsed:
        end = start + dt.timedelta(days=it["duration"])
        if start <= today < end:
            current = it
            break

    next_it = None
    if current:
        current_start = dt.date.fromisoformat(current["startDate"])
        for start, it in parsed:
            if start > current_start:
                next_it = it
                break
    else:
        for start, it in parsed:
            if start > today:
                next_it = it
                break

    return current, next_it


def main():
    token = os.getenv("PLANNING_PAT")
    if not token:
        die("PLANNING_PAT is required")

    repo_path = os.getenv("REPOS_PATH", "repos.txt")
    project_owner = os.getenv("PROJECT_OWNER", "jdkent")
    project_number = int(os.getenv("PROJECT_NUMBER", "4"))
    include_prs = env_bool("INCLUDE_PRS", True)
    sync_pr_status = env_bool("SYNC_PR_STATUS", True)
    dry_run = env_bool("DRY_RUN", False)

    status_field_name = os.getenv("STATUS_FIELD_NAME", "Status")
    status_backlog = os.getenv("STATUS_BACKLOG", "Backlog")
    status_ready = os.getenv("STATUS_READY", "Ready")
    status_in_progress = os.getenv("STATUS_IN_PROGRESS", "In progress")
    status_in_review = os.getenv("STATUS_IN_REVIEW", "In review")
    status_done = os.getenv("STATUS_DONE", "Done")

    sync_discussions = env_bool("SYNC_DISCUSSIONS", True)
    discussion_status = os.getenv("DISCUSSION_STATUS", status_backlog)
    discussion_repos_raw = os.getenv("DISCUSSIONS_REPOS", "").strip()

    iteration_field_name = os.getenv("ITERATION_FIELD_NAME", "Iteration")
    milestone_repos_raw = os.getenv("MILESTONE_REPOS", "").strip()

    repos = load_repos(repo_path)
    if not repos:
        die(f"No repos found in {repo_path}")

    if milestone_repos_raw:
        milestone_repos = [r.strip() for r in milestone_repos_raw.split(",") if r.strip()]
    else:
        milestone_repos = list(dict.fromkeys(repos))

    project = get_project(project_owner, project_number, token)
    project_id = project["id"]
    log(f"Project: {project['title']} ({project_id})")

    status_field = None
    iteration_field = None
    for field in project["fields"]["nodes"]:
        if field["name"] == status_field_name and field.get("options"):
            status_field = field
        if field["name"] == iteration_field_name and field["__typename"] == "ProjectV2IterationField":
            iteration_field = field

    if not status_field:
        die(f"Status field '{status_field_name}' not found")

    status_options = {opt["name"]: opt["id"] for opt in status_field["options"]}
    for name in [status_backlog, status_ready, status_in_progress, status_in_review, status_done]:
        if name not in status_options:
            die(f"Status option '{name}' not found in field '{status_field_name}'")

    current_iteration, next_iteration = (None, None)
    if iteration_field:
        iterations = iteration_field.get("configuration", {}).get("iterations", [])
        current_iteration, next_iteration = get_iteration_window(iterations)
        if current_iteration:
            log(f"Current iteration: {current_iteration['title']}")
        if next_iteration:
            log(f"Next iteration: {next_iteration['title']}")
    else:
        log("Iteration field not found; milestone-to-iteration sync disabled")

    content_map, draft_bodies = get_project_items(project_owner, project_number, token)
    existing_discussion_urls = set()
    for body in draft_bodies:
        for match in DISCUSSION_URL_RE.findall(body):
            existing_discussion_urls.add(match)

    closing_issue_ids = set()
    for repo in repos:
        owner, name = repo.split("/", 1)
        closing_issue_ids.update(fetch_open_pr_closing_issue_ids(owner, name, token))

    issues_added = 0
    issues_updated = 0
    prs_added = 0
    prs_updated = 0
    discussions_added = 0
    iteration_updated = 0

    for repo in repos:
        owner, name = repo.split("/", 1)
        issues = rest_get_all(
            f"/repos/{owner}/{name}/issues",
            token,
            params={"state": "all", "per_page": 100},
        )
        for issue in issues:
            if "pull_request" in issue:
                continue

            content_id = issue["node_id"]
            item_id = content_map.get(content_id)
            if not item_id:
                item_id = add_project_item(project_id, content_id, token, dry_run=dry_run)
                if item_id:
                    content_map[content_id] = item_id
                issues_added += 1

            if not item_id:
                continue

            if issue["state"] == "closed":
                update_single_select(
                    project_id,
                    item_id,
                    status_field["id"],
                    status_options[status_done],
                    token,
                    dry_run=dry_run,
                )
                issues_updated += 1
            elif content_id in closing_issue_ids:
                update_single_select(
                    project_id,
                    item_id,
                    status_field["id"],
                    status_options[status_in_progress],
                    token,
                    dry_run=dry_run,
                )
                issues_updated += 1

            if repo in milestone_repos and iteration_field and issue.get("milestone"):
                due_date = parse_due_month(issue["milestone"].get("due_on"))
                iteration_id = pick_iteration_id(due_date, current_iteration, next_iteration)
                if iteration_id:
                    update_iteration(
                        project_id,
                        item_id,
                        iteration_field["id"],
                        iteration_id,
                        token,
                        dry_run=dry_run,
                    )
                    iteration_updated += 1

        if not include_prs:
            continue

        prs = rest_get_all(
            f"/repos/{owner}/{name}/pulls",
            token,
            params={"state": "all", "per_page": 100},
        )
        for pr in prs:
            content_id = pr["node_id"]
            item_id = content_map.get(content_id)
            if not item_id:
                item_id = add_project_item(project_id, content_id, token, dry_run=dry_run)
                if item_id:
                    content_map[content_id] = item_id
                prs_added += 1

            if not item_id:
                continue

            if sync_pr_status:
                if pr["state"] == "open":
                    update_single_select(
                        project_id,
                        item_id,
                        status_field["id"],
                        status_options[status_in_review],
                        token,
                        dry_run=dry_run,
                    )
                    prs_updated += 1
                elif pr["state"] == "closed":
                    update_single_select(
                        project_id,
                        item_id,
                        status_field["id"],
                        status_options[status_done],
                        token,
                        dry_run=dry_run,
                    )
                    prs_updated += 1

            if repo in milestone_repos and iteration_field and pr.get("milestone"):
                due_date = parse_due_month(pr["milestone"].get("due_on"))
                iteration_id = pick_iteration_id(due_date, current_iteration, next_iteration)
                if iteration_id:
                    update_iteration(
                        project_id,
                        item_id,
                        iteration_field["id"],
                        iteration_id,
                        token,
                        dry_run=dry_run,
                    )
                    iteration_updated += 1

    if sync_discussions:
        if discussion_repos_raw:
            discussion_repos = [r.strip() for r in discussion_repos_raw.split(",") if r.strip()]
        else:
            discussion_repos = list(dict.fromkeys(repos))

        for repo in discussion_repos:
            d_owner, d_name = repo.split("/", 1)
            discussions = rest_get_all_allow_404(
                f"/repos/{d_owner}/{d_name}/discussions",
                token,
                params={"state": "all", "per_page": 100},
            )
            for discussion in discussions:
                url = discussion.get("html_url")
                if not url or url in existing_discussion_urls:
                    continue

                title = f"Discussion: {discussion.get('title', 'Untitled')}"
                body = f"{url}\n\nUpdated: {discussion.get('updated_at', 'unknown')}"
                item_id = add_draft_item(project_id, title, body, token, dry_run=dry_run)
                if item_id:
                    update_single_select(
                        project_id,
                        item_id,
                        status_field["id"],
                        status_options[discussion_status],
                        token,
                        dry_run=dry_run,
                    )
                discussions_added += 1

    log(
        "Sync complete: "
        f"issues added {issues_added}, issues updated {issues_updated}, "
        f"PRs added {prs_added}, PRs updated {prs_updated}, "
        f"discussions added {discussions_added}, iterations updated {iteration_updated}."
    )


if __name__ == "__main__":
    main()
