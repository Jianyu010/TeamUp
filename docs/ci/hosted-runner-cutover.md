# TeamUp Actions runner cutover

The public TeamUp repository runs PR checks, the merge gate and merge worker, schedules, model-free tests, and publishing on standard GitHub-hosted Linux runners. Native Windows suites run in `pr.yml` on standard GitHub-hosted `windows-2025` runners; they are informational until each has 30 green runs (#599). Preserve workflow and job names consumed by the merge gate. GitHub's fork workflow approval remains separate from maintainer approval to merge.

The private worker repository owns execution of OpenCode review, issue auto-labeling, and the weekly real-agent scenarios. Its hp-laptop runners have access to the existing local model relay. Public workflows own dispatch, GitHub review publication, and weekly verdicts. During the rollout, the current model jobs continue to use their existing runners until replacement jobs pass acceptance.

## Cutover order

1. Move public non-model jobs to Ubuntu 24.04. Verify the 11 CI jobs and merge gate without changing branch protection. Split weekly benchmarks from agent scenarios and verify that the weekly report still requires both results for the tested commit.
2. Verify the private worker against a known collaborator PR and a release-disabled weekly run. Bind review results to the public run attempt, PR number, and head commit. Bind agent results to the public run attempt and trusted main commit. Use a credential scoped to Actions on the private repository for the public dispatcher. Treat returned artifacts as data.
3. Switch both model jobs to the private worker, then remove all TeamUp public runner registrations before relaxing any fork workflow approvals. Verify outside CI on the new runner fleet and ensure that an admin or maintainer's `ready` label still covers the tested head.

## Private worker handoff

The hosted workflow dispatches `model.yml` on the private worker's `main` branch using a credential limited to Actions on that repository. The dispatch returns the private run ID. The hosted job reads results only from that run's artifact whose name includes the public run ID and attempt. Private runner jobs expose the existing local relay and use no public repository write credential. The private worker accepts review requests only for open, non-draft collaborator PRs at the specified head and runs weekly sources only at commits on public `main`'s history.

The reviewer writes its existing dry-run review payload. Before posting with the public workflow token, the hosted workflow checks the latest PR head and restricts the payload to a comment review on that exact commit. If GitHub rejects inline positions, the hosted workflow includes those findings in the review body. Issues continue to use the existing hosted label validation and write path. The private issue worker handles only the model prompt and returns its raw text.

## Credentials and acceptance

Configure both tokens under the `Jianyu010` identity.

| Actions secret | Where to set it | Fine-grained repository scope |
| --- | --- | --- |
| `TEAMUP_MODEL_WORKER_TOKEN` | Public TeamUp repository | `teamup-model-worker`, Actions read/write |
| `TEAMUP_PUBLIC_READ_TOKEN` | Private worker repository | `TeamUp`, Contents, Issues, and Pull requests read-only |

The worker workflow is maintained at [model.yml](../../scripts/ci/hp-laptop/model.yml). Install it as `.github/workflows/model.yml` on the private repository's `main`. Register private runners with [register-runners.sh](../../scripts/ci/hp-laptop/register-runners.sh) and set `TEAMUP_REPO=Jianyu010/teamup-model-worker` for that command. The private runner instances use the `teamup-model-` prefix.

After setting the credentials, dispatch a review payload for a known collaborator head and a weekly agent payload for a trusted `main` commit. Verify the dispatcher can retrieve both artifacts. Confirm every required public CI job succeeds on standard hosted Linux, then merge the workflow change and remove the public self-hosted registrations. Keep the existing fork approval policy until the public runner list is empty. If there is a rollout failure, preserve the current public settings until the replacement path passes acceptance.

Provisioning on 2026-12-11 created the private repository and registered three review runners and one real-agent runner. GitHub reported all four online. The credential-dependent runs were deferred before production cutover.

The hosted workflow accepts schema 1 agent evidence only for the requested commit. All entries in `weekly_agent_scenarios` in [the CI policy](../../.github/ci/policy.json) are required, with one `pass`, `fail`, or `error` entry per scenario. Update the list when the required weekly scenario catalog changes.

Before merging an outside contribution, the worker rechecks the PR for the active `ready` label and requires a successful maintainer-route status for the current head. Automatic statuses produced under the previous documentation-assets exemption do not authorize these merges.
