# Org CI Runner Routing & Advisory AI PR Review Guide

> **Audience**: Engineers and AI Coding Agents working in `machine-io/*` repositories.  
> **Design goal**: Zero hardcoded hostnames in business repos, automatic hosted-first / self-hosted fallback when monthly Actions quota runs out, pluggable per-repo fallback pools, and optional non-blocking AI PR review.

---

## 1. Architecture at a Glance (3-Layer Pluggable Abstraction)

Business repositories **never** hardcode a specific physical machine (such as `org-m1`) directly in `runs-on`. Instead, routing is decoupled into three layers:

1. **Logical Runner Pool Label**: Active org Linux self-hosted runners carry the hardware-agnostic label **`org-linux`** (any new host can join or replace the current host simply by registering with `org-linux`).
2. **Actions Variables (`CI_BILLING_USE_SELF_HOSTED` / `CI_SELF_HOSTED_LABELS`)**:
   - `CI_BILLING_USE_SELF_HOSTED`: `"true"` when monthly GitHub-hosted Actions compute allowance is exhausted; automatically resets to `"false"` next UTC month.
   - `CI_SELF_HOSTED_LABELS`: optional override JSON array for the fallback pool; default inside `resolve-runner.yml` is `'["self-hosted","org-linux"]'`.
   - `CI_AI_REVIEW_MODEL` / `CI_AI_REVIEW_API_BASE`: OpenAI-compatible gateway model & base URL for advisory AI review (vendor-agnostic; swap providers by updating these variables + `AI_REVIEW_API_KEY` without editing any workflow YAML).
   - `AI_REVIEW_API_KEY` (legacy alias `SONGKEY_API_KEY`): gateway API secret passed via `secrets: inherit`.
   - **GitHub Free Org note**: On GitHub Free organizations, org-level secrets/variables with `visibility: private` are not injected into private repositories at runtime. The org quota sync daemon therefore auto-discovers all active private repos and fans out `CI_BILLING_USE_SELF_HOSTED` to each repo automatically (and even before the first sync, `resolve-runner.yml` still works immediately via its live 2-minute hosted canary fallback). For `ai-review.yml` on private repos under a Free org, sync `AI_REVIEW_API_KEY`, `CI_AI_REVIEW_API_BASE`, and `CI_AI_REVIEW_MODEL` to the repository's Actions Secrets/Variables.
3. **Org Reusable Workflows (`machine-io/.github`)**:
   - `machine-io/.github/.github/workflows/resolve-runner.yml@main` — resolves the runner JSON array in priority order:
     1. Explicit input `override_labels` or repo/org variable `vars.CI_RUNNER_LABELS` (instant override without editing YAML).
     2. Explicit `mode: hosted` or `mode: self-hosted`.
     3. Org billing flag `vars.CI_BILLING_USE_SELF_HOSTED == 'true'` → skips hosted probe immediately (0s overhead) and routes to self-hosted pool.
     4. Live 2-minute canary probe on `hosted_labels` (`["ubuntu-latest"]`) → uses GitHub-hosted quota when available, automatically falls back to self-hosted pool if GitHub refuses allocation.
   - `machine-io/.github/.github/workflows/ai-review.yml@main` — non-blocking chunked AI PR review that inherits the same runner routing, skips Draft PRs & lockfiles/docs, caps chunks (`max_chunks: 6`), prevents chain-of-thought leaks, and updates one sticky PR comment.

> **Public repositories**: GitHub grants unlimited free hosted minutes to public repos, and self-hosted org variables/secrets are intentionally scoped to `private` repos only so untrusted public fork PRs never touch self-hosted hosts.

---

## 2. New Repository Onboarding (Template Repo or Copy-Paste)

**Fastest (recommended for both engineers & Coding Agents)** — create new private repos directly from the org template repository [`machine-io/repo-template`](https://github.com/machine-io/repo-template), which already includes `ci.yml`, `ai-review.yml`, `.github/review/prompt.md`, `AGENTS.md`, and `.gitignore`:

```bash
gh repo create machine-io/<repo-name> --private --template machine-io/repo-template --clone
```

Or in GitHub UI, click **Actions → New workflow** and select **`machine-io CI (Org Runner Routing)`** (and optionally **`machine-io Advisory AI PR Review`**), or commit the two minimal files below directly:

### `.github/workflows/ci.yml`

```yaml
name: CI

on:
  push:
    branches: [main]
  pull_request:
    branches: [main]
  workflow_dispatch:
    inputs:
      runner:
        description: "Runner pool mode"
        type: choice
        default: auto
        options: [auto, hosted, self-hosted]

permissions:
  contents: read

concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true

jobs:
  runner:
    uses: machine-io/.github/.github/workflows/resolve-runner.yml@main
    with:
      mode: ${{ inputs.runner || 'auto' }}
      use_self_hosted: ${{ vars.CI_BILLING_USE_SELF_HOSTED }}
      self_hosted_labels: ${{ vars.CI_SELF_HOSTED_LABELS }}
      override_labels: ${{ vars.CI_RUNNER_LABELS }}

  verify:
    needs: runner
    if: ${{ !cancelled() && needs.runner.outputs.labels != '' }}
    runs-on: ${{ fromJSON(needs.runner.outputs.labels) }}
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@v4
      # Add repo-specific lint / test / build steps here
```

### `.github/workflows/ai-review.yml` (Optional, 14 lines)

```yaml
name: AI PR Review

on:
  pull_request:
    types: [opened, ready_for_review, synchronize, reopened]

permissions:
  contents: read
  pull-requests: write

concurrency:
  group: ai-review-${{ github.ref }}
  cancel-in-progress: true

jobs:
  ai-review:
    uses: machine-io/.github/.github/workflows/ai-review.yml@main
    with:
      use_self_hosted: ${{ vars.CI_BILLING_USE_SELF_HOSTED }}
      self_hosted_labels: ${{ vars.CI_SELF_HOSTED_LABELS }}
      override_labels: ${{ vars.CI_RUNNER_LABELS }}
      api_base: ${{ vars.CI_AI_REVIEW_API_BASE }}
      model: ${{ vars.CI_AI_REVIEW_MODEL }}
    secrets: inherit
```

Optional repo-specific rules: add `.github/review/prompt.md` in your repo to inject domain invariants; if omitted, the org default prompt is used automatically.

---

## 3. Migrating Existing Repositories (3 Scenarios)

### Scenario A: Existing workflow hardcodes `runs-on: ubuntu-latest` / `ubuntu-22.04` (hits billing lock)

1. Add the `runner` job calling `machine-io/.github/.github/workflows/resolve-runner.yml@main`.
2. On every CI job, add `needs: runner` (or append `runner` to existing `needs:`), guard with `if: ${{ !cancelled() && needs.runner.outputs.labels != '' }}`, and replace `runs-on: ubuntu-latest` with:
   ```yaml
   runs-on: ${{ fromJSON(needs.runner.outputs.labels) }}
   ```
3. Do **not** hardcode `CI_BILLING_USE_SELF_HOSTED` manually in YAML; pass `use_self_hosted: ${{ vars.CI_BILLING_USE_SELF_HOSTED }}` so the org quota sync controls it automatically.

### Scenario B: Existing workflow hardcodes a repo-specific self-hosted runner (e.g. `runs-on: [self-hosted, custom-mac]`)

If a repo requires a specialized host (such as macOS / Rust / custom toolchains) as its fallback **instead of** the shared Linux pool, **still route through `resolve-runner.yml` without hardcoding `runs-on`**:

- **Option 1 (Recommended — keep hosted-first when free quota exists, fall back to custom host)**:
  ```yaml
  jobs:
    runner:
      uses: machine-io/.github/.github/workflows/resolve-runner.yml@main
      with:
        mode: ${{ inputs.runner || 'auto' }}
        self_hosted_labels: '["self-hosted","custom-mac"]'
  ```
- **Option 2 (Zero YAML edit — repo-level variable override)**:
  Use the standard zero-argument `resolve-runner.yml` call in YAML, and set repository variable:
  - `CI_SELF_HOSTED_LABELS = '["self-hosted","custom-mac"]'` (overrides fallback pool only), **or**
  - `CI_RUNNER_LABELS = '["self-hosted","custom-mac"]'` (forces that host unconditionally, even when hosted quota exists).
  Removing the repo variable immediately returns the repo to the org default pool.

### Scenario C: Swapping the Org Self-Hosted Machine Later (Zero Business Repo Edits)

To migrate CI from the current host to any new server/Mac/VPS:

- **Path 1 (Zero config changes)**: Register the new org runner under `machine-io` with label **`org-linux`** (and optionally legacy `org-m1` until old workflows migrate), verify it is `online`, then drain/remove the old host.
- **Path 2 (Canary / staged switch)**: Register the new host with a new label (e.g. `org-linux-v2`), test one repo via repo variable `CI_SELF_HOSTED_LABELS='["self-hosted","org-linux-v2"]'`, then update the single default label line in `machine-io/.github/.github/workflows/resolve-runner.yml` to switch every repo at once.

---

## 4. Prompt Template for Coding Agents (Copy & Paste)

Give the following prompt directly to Codex / Claude Code / Antigravity in any `machine-io/*` repository:

```text
Read https://github.com/machine-io/.github/blob/main/docs/ci-runner-and-ai-review.md and migrate this repository's GitHub Actions workflows to the org pluggable runner router:
1. Replace any hardcoded `runs-on: ubuntu-*` or hardcoded `runs-on: [self-hosted, ...]` with a `runner` job calling `machine-io/.github/.github/workflows/resolve-runner.yml@main`, and consume `runs-on: ${{ fromJSON(needs.runner.outputs.labels) }}`.
2. If this repo needs a specialized self-hosted fallback (e.g., macOS/Rust), pass `self_hosted_labels` via `with:` or document setting repo variable `CI_SELF_HOSTED_LABELS` instead of hardcoding `runs-on`.
3. Confirm no stale repo-level `CI_BILLING_USE_SELF_HOSTED` variable shadows the org variable.
4. Optionally add `.github/workflows/ai-review.yml` calling `machine-io/.github/.github/workflows/ai-review.yml@main` with `secrets: inherit` (do not copy any Python review scripts into this repo).
5. Enforce shared self-hosted runner concurrency hygiene: never bind fixed host ports in `services:` (use ephemeral ports like `ports: ['3306']` / `['5432']` + `${{ job.services.<name>.ports[<port>] }}`), and suffix any custom Docker container/volume/image names with `${{ github.run_id }}-${{ github.run_attempt }}` plus `if: always()` cleanup.
6. Validate YAML syntax and report the diff before pushing.
```

---

## 5. Shared Self-Hosted Runner Concurrency Hygiene (Mandatory for Multi-Runner Hosts)

Because multiple self-hosted runners (e.g. `macmini-m1-x64-org` and `macmini-m1-x64-org-2`) share the **same Linux host / Docker daemon**, two concurrent jobs (across PR + `main`, or across two repos) will collide if workflows hardcode host-global resources:

1. **Dynamic Service Ports Only**:
   - Never write `ports: ['3306:3306']` or `ports: ['5432:5432']`.
   - Always use ephemeral host ports (`ports: ['3306']` / `ports: ['5432']`) and reference the assigned port via `${{ job.services.mysql.ports[3306] }}` or `${{ job.services.postgres.ports[5432] }}`.
2. **Run-Scoped Docker Containers, Volumes & Image Tags**:
   - Never use bare global names like `--name office`, `docker volume create office-sock`, or `-t app:ci` when multiple jobs may run concurrently on one host.
   - Define `CI_RUN_KEY: ${{ github.run_id }}-${{ github.run_attempt }}` and suffix container names, volume names, and ephemeral CI image tags with `-${CI_RUN_KEY}` (BuildKit layer cache is still reused across runs).
   - Always pair with an `if: always()` cleanup step (`docker rm -f`, `docker volume rm`, `docker rmi -f`) so shared runner disk stays clean.
