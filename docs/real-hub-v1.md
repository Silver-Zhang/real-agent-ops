# Real Hub V1

Base `71a79e9b48c4f1b7d47deff946fb8e9f0a0ce73e`. Developed on `feature/real-hub-v1` in a separate worktree.

## Acceptance checklist

- [ ] Start a personal conversation from the GitLab global and project entries. Reopen it, submit a follow-up while work is running, attach authorized context, and open the same discussion from the existing Issue and MR entries. Verify isolation with a second account.
- [ ] Run a project task without a pre-existing Issue or MR. Reuse the installed Worker, Runtime and GitLab credentials. Verify code analysis, a source change, an actual RMC build or suitable case, an Issue update or creation, and an authorized Draft MR with remote readback.
- [ ] Verify queueing, stop, safe retry, and recovery across a service restart. Check that resubmission and lost receipts do not create extra tasks, branches or GitLab objects.
- [ ] Run regressions and preserve the GitLab object IDs, source SHA, execution output and access results. Obtain a review in a new Codex session on a separate checkout and bind the review to the final candidate SHA.

## Implementation progress

The existing GitLab session and Control bridge will authenticate the browser. A Hub conversation has an owner and a project scope. Project work will use the same durable queue, provisioned Worker and Runtime as comments. A GitLab discussion keeps its own visibility when opened from Hub. An authorized delivery can link a private conversation to a GitLab object without copying the private transcript.

Hub, Sub and Agent are contact roles for the same task history and queue. The selected executor receives the user's goal and chooses how to work. The platform verifies the scope of actions that change GitLab or remote Git state.
