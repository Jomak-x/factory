# Publish drafts from Factory as a GitHub user

An owner-published run builds and verifies a candidate in Factory. The source chat then shows the diff and a **Publish as** action. The owner approves that exact commit before Factory pushes a branch and opens a draft. Factory follows required GitHub checks on the published commit. GitHub uses the authenticated account as the pull request author.

## Configure the VPS publisher

Sign into GitHub CLI on the VPS using a dedicated `GH_CONFIG_DIR`. Keep that directory private to the controller's Unix user and outside the Factory data, build workspaces, and worker spool. Complete GitHub's device authorization in a browser. The account and repository IDs below are numeric identifiers from GitHub's API.

```json
{
  "live": {
    "repository": "owner/repository",
    "base_branch": "main",
    "github_user": {
      "login": "owner",
      "id": 123456,
      "repository_id": 789012,
      "gh_binary": "/home/factory/.local/bin/gh",
      "config_dir": "/home/factory/.config/factory/github-user"
    },
    "required_ci_checks": [
      {"name": "Factory acceptance (head)", "app_id": 15368}
    ]
  }
}
```

Use the repository's actual required check name and check publisher ID. Combine these fields with the controller's existing trusted worker, verifier, and account configuration. Run `python -m deploy.manage preflight --config PATH --data PATH --check-github` from the deployed Factory environment. Use either the user publisher or the GitHub App settings for that controller.

## Review and publish

1. Open the source chat, review the plan, and choose **Send off**.
2. Wait for the offline verifier and independent review. Open the candidate diff in the source chat.
3. Select **Publish as** for the displayed GitHub identity. Factory pushes the reviewed SHA to a managed branch, opens or updates its draft, and records the result.
4. Wait for the required head checks. Marking the PR ready ends automatic CI repair. The approved merge policy still applies. With manual merging, the owner merges in GitHub. With automatic merging, Factory can merge the exact verified head once the required checks and GitHub protections permit it.

The publisher targets branches in the configured repository. Contributions through a fork require a separate publication path. Commit authorship is recorded when Git creates the verified commit. GitHub attributes the draft itself to the configured GitHub user.
