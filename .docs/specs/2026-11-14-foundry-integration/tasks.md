# Spec Tasks

These are the tasks to be completed for the spec detailed in
[spec.md](spec.md).

> Created: 2026-11-14
> Status: Complete

## Tasks

### [x] T0004-01: Extend the Cognitive Services account module

**Description:** Update the shared account module to the stable `2025-06-01` API,
support `AIServices`, and expose `allowProjectManagement` without changing the
existing Document Intelligence behavior.

**Acceptance:**

- `AIServices` is an allowed account kind.
- Project management can be enabled by callers and defaults to disabled.
- Existing identity, authentication, networking, restore, and outputs remain
  intact.

### [x] T0004-02: Add the Foundry project module

**Description:** Add the stable Foundry child-project resource with a
system-assigned identity and reusable inputs/outputs.

**Acceptance:**

- The project is parented to a named Foundry account.
- Location, tags, display name, and description are configurable.
- Resource ID, name, and principal ID are exported.

### [x] T0004-03: Replace the OpenAI account in the main composition

**Description:** Deploy the Foundry account and child project, move the embedding
deployment beneath the Foundry account, preserve Function App compatibility
settings, and expose Foundry outputs.

**Acceptance:**

- No standalone `kind: OpenAI` account remains in `infra/main.bicep`.
- The existing embedding model configuration is unchanged.
- Existing `AZURE_OPENAI_*` application settings remain functional.
- Foundry account/project IDs, names, and principal IDs are output.

### [x] T0004-04: Configure Foundry and Search RBAC

**Description:** Extend the centralized role-assignment module with the
least-privilege bidirectional Foundry/Search role matrix.

**Acceptance:**

- Function App MI has `Cognitive Services OpenAI User` on Foundry.
- Foundry account MI has `Search Index Data Contributor` and `Search Service
  Contributor` on Search.
- Search MI has `Cognitive Services OpenAI User` on Foundry.
- The project MI receives no duplicate Search role.
- Assignment names remain deterministic and principal types explicit.

### [x] T0004-05: Update infrastructure documentation

**Description:** Update resource inventory, architecture wording, RBAC guidance,
and component reuse tracking for Foundry.

**Acceptance:**

- The README describes the Foundry account/project and managed-identity trust
  paths.
- The component reuse map records the extended module and new direct-schema
  project module.
- Directly related deployment/RBAC documentation no longer describes the
  provisioned resource as a standalone OpenAI account.

### [x] T0004-06: Format and validate the infrastructure

**Description:** Format the changed Bicep, compile the entry point, run applicable
repository checks, and perform Azure validation/what-if when available.

**Acceptance:**

- Changed Bicep files are formatted.
- `az bicep build --file infra/main.bicep` exits successfully.
- Any available deployment validation succeeds, or its credential/permission
  blocker is recorded without being represented as a successful deployment test.
