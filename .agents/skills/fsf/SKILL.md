---
name: fsf
description: Install Free Studio Flow and run a local video demo with verification receipts, analyze reference footage and draft editable remakes, or plan and verify first-person viewpoint conversion.
---

# Free Studio Flow

Use this skill for these workflows:

- Reference film analysis and remake. Use `fsf reference --help` to analyze
  timing and cuts. Start with `fsf reference analyze source.mp4 --out analysis.json`.
  Then draft an editable remake and compare the delivery to the
  source. Return the editable plan, time-aligned comparison and evidence scope.
- First-person viewpoint conversion. Use `fsf production --help` to find
  `viewpoint-plan` and `viewpoint-verify`. Start with
  `fsf production viewpoint-plan brief.json adapter.json source.mp4` when those inputs exist.
  Bind the source, subject and target
  clock, run a compatible rendering adapter, then verify its output receipt.
  Report uncertain occlusion explicitly.
- Reproducible video production. Use the first-run demo to prove that the
  local workflow renders media and produces verifiable receipts.

In an isolated environment, run `python -m pip install --upgrade --pre free-studio-flow`
and record `fsf --version`. For candidate review, install the exact wheel
and verify its SHA-256 and version against the review manifest.
See the [agent setup guide](https://github.com/freestudioflow/free-studio-flow/blob/main/docs/GETTING_STARTED.md#agent-entry-point).
If the installed release lacks `fsf agent`, use `fsf check --json` and
`fsf demo --out <job-dir>`.

1. Run `fsf agent capabilities` to discover the supported entry points.
2. Run `fsf agent doctor`. If the user allows downloading missing media tools,
   run `fsf agent doctor --bootstrap-media` and repeat the check.
3. Run `fsf agent first-run --out <job-dir>` for the offline example. Return the
   playable MP4, demo receipt and assembly receipt. Verify an existing job with
   `fsf verify --job <job-dir>`.
4. For a real project, discover reference and production commands through
   `fsf reference --help` and `fsf production --help`. Require an approved
   provider profile and allocation before sending any paid work.

The first run renders a real synthetic MP4. Its score is technical conformance.
It does not establish model inference, narrative quality, review approval or
permissions for paid jobs.

## Other workflow entry points

| Task | Safe first command or handoff |
| --- | --- |
| Video production and editing | Run `fsf agent first-run --out demo-output`. For an existing edit, inspect `fsf edit --help`. |
| Original clip audio | Run `fsf edit plan --help`, then follow [original clip audio](https://github.com/freestudioflow/free-studio-flow/blob/main/docs/EDIT_AND_POST.md#keep-original-clip-audio). Return the playable delivery and receipt. |
| Production asset pack | Run `fsf production asset-snapshot --help`. Follow [snapshot, export and verify](https://github.com/freestudioflow/free-studio-flow/blob/main/docs/PRODUCTION_WORKFLOWS.md#snapshot-and-verify-a-production-asset-pack). |
| Direction and previsualization | Run `fsf director dag --help` for admission, compilation and Blender verification. |
| Remote dispatch and resume | Run `fsf remote prepare-v2 --help`. The job lifecycle is prepare-v2, preflight-v2, dispatch-v2, status-v2, fetch-v2 and artifact verification. Dispatch only an approved job. |
| Production quality review | Run `fsf director dag review-media --help`. Use configured, authorized review adapters for semantic checks. |
| PDX Local AI integration | Use the operator's PDX integration and FSF receipts. Confirm an authorized source and human approval before publication. There is no FSF command that approves or publishes PDX memory. |

Kaggle uses the Kaggle profile. Existing RunPod and AWS EC2 machines use the
SSH profile. S3 is an optional artifact store. Reachability or preflight alone
does not verify a provider job.

For remote restart evidence, retain the request digest and the same state
directory, then compare `submitted_count` across status receipts and keep the
verified fetch result. For a PDX access test, preserve the external
`PERMISSION_DENIED` response and zero unauthorized recall hits.
