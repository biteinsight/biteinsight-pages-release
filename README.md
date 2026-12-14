# BiteInsight menu releases

This controller builds and deploys static restaurant menus to the existing Cloudflare Pages Direct Upload project `biteinsight-menus` at `menus.biteinsight.com`. Its default branch is locked. The private renderer, assets, advertising code, historical menus and Bubble links are pinned to the accepted Git tree recorded in `tools/data_policy.py`. Routine menu edits go into the private website repository.

## Request a release

Work checks the evidence for the change, prepares a private source commit and obtains an independent technical review of its exact commit and tree in the private coordination hub. The two coordination roles share a GitHub account. GitHub enforces the data boundary and request identity. The independent review is a separate operating step.

Work opens a new issue in this controller with title `Release menu data`. The entire body is a JSON object with four string values:

| Field | Value |
|---|---|
| `source_sha` | Full Git commit of the candidate private source |
| `source_tree` | Full Git tree of that exact commit |
| `previous_source_sha` | Full private source commit recorded by the last verified production release, or the reconciled initial baseline |
| `expected_deployment` | Full lowercase UUID of the current canonical production deployment |

Only the original issue-opened event from the authorized account can start the release. Keep menu records, removal evidence, credentials and customer information out of the issue. A request has no field for execution mode, ad stage, destination, executable path or commands. GitHub environment settings determine whether the workflow verifies or publishes.

## What may change

Private data revisions may add menu snapshots, replace menu data using a sourced correction, and append a documented withdrawal. Store price evidence and capture dates with the snapshot. The controller checks that the candidate descends from the actual previous source and compares the entire tree to the approved renderer. It validates data as structured records, retains prior withdrawals and verifies the generated menu pages, sitemap, links and ad placements. Code, template, ad configuration, dependency, asset and protected route changes require separate authorization. The one-time advertising renderer transition accepts only the two pinned source commits and their direct parent relationship. The private operator guide gives the file formats and commissioning settings.

A release uses a standard GitHub-hosted Linux runner and pinned Wrangler dependencies. The build runs in a network-isolated process. Only the provider step receives the Pages token. It confirms the existing project, domain, previous source and exact deployment UUID and performs at most one upload. The controller records the observed target UUID and exact source/bundle receipt, verifies the reviewed documents on its immutable Pages hostname, then waits for both cache-bypassed and ordinary custom-domain document checks to match. Propagation retries are bounded (up to ten checks, six seconds apart, with a 60-second retry budget); the existing privacy checks remain mandatory. A changed canonical UUID, branch, or receipt, an immutable-content mismatch, or nonconvergence stops verification without another upload. If the expected predecessor UUID differs, investigate the current deployment before submitting another request. An ambiguous write requires read-only reconciliation. Every verified upload records the new UUID and source SHA for the next release.

Keep the last known-good production deployment and its source revision. Recovery needs specific authorization and a check for withdrawals since that revision. Public ad activation also remains a separate decision. The release verifier fetches raw documents without executing Google scripts.

