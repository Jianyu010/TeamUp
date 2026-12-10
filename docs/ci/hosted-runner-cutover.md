# TeamUp Actions runner cutover

The public TeamUp repository runs PR checks, the merge gate and merge worker, schedules, model-free tests, and publishing on standard GitHub-hosted Linux runners. Preserve workflow and job names consumed by the merge gate. GitHub's fork workflow approval remains separate from maintainer approval to merge.

The private worker repository owns execution of OpenCode review, issue auto-labeling, and the weekly real-agent scenarios. Its hp-laptop runners have access to the existing local model relay. Public workflows own dispatch, GitHub review publication, and weekly verdicts. During the rollout, the current model jobs continue to use their existing runners until replacement jobs pass acceptance.

## Cutover order

1. Move public non-model jobs to Ubuntu 24.04. Verify the 11 CI jobs and merge gate without changing branch protection. Split weekly benchmarks from agent scenarios and verify that the weekly report still requires both results for the tested commit.
2. Verify the private worker against a known collaborator PR and a release-disabled weekly run. Bind review results to the public run attempt, PR number, and head commit. Bind agent results to the public run attempt and trusted main commit. Use a credential scoped to Actions on the private repository for the public dispatcher. Treat returned artifacts as data.
3. Switch both model jobs to the private worker, then remove all TeamUp public runner registrations before relaxing any fork workflow approvals. Verify outside CI on the new runner fleet and ensure that an admin or maintainer's `ready` label still covers the tested head.
