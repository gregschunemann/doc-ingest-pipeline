# Spec Requirements Document

> Spec: Microsoft Foundry Infrastructure Integration
> Created: 2026-11-14
> Status: In Progress
> Spec ID: 0004

## Overview

Replace the solution's standalone Azure OpenAI account with a Microsoft Foundry
resource and child project while preserving the existing embedding runtime
contract. Configure system-assigned managed identities and least-privilege RBAC so
Microsoft Foundry and Azure AI Search can integrate without service keys.

## User Stories

### Deploy a Foundry project with the ingestion stack

As a **solution maintainer**, I want the infrastructure deployment to create a
Microsoft Foundry account and child project, so that the ingestion solution can be
extended with Foundry-native capabilities without manual Portal provisioning.

The Foundry account must host the existing `text-embedding-3-small` model
deployment. The Function App must continue to receive the same
`AZURE_OPENAI_ENDPOINT`, deployment name, and dimensions settings so the
infrastructure change does not require an application-code migration.

### Use managed identity between Foundry and Search

As a **security-conscious operator**, I want Foundry and Azure AI Search to
authenticate to one another with managed identities, so that a Foundry project
connection and Search integrated vectorization do not require API keys.

The Foundry account identity must receive Search data-plane and service-management
roles on the Search service. The Search identity must receive permission to invoke
the Foundry-hosted Azure OpenAI model. Role assignments must be deterministic,
least privilege, and deployed by Bicep per
[DEC-005](../../product/decisions.md#dec-005).

### Preserve project identity for future integrations

As a **platform engineer**, I want the Foundry child project to have its own
system-assigned identity and exported principal ID, so that future project-native
integrations can use it without recreating the project.

Current Microsoft guidance uses the parent Foundry account identity for keyless
Azure AI Search connections. The child project identity must therefore not receive
duplicate Search roles in this spec.

## Spec Scope

1. **Foundry account** - Deploy a `Microsoft.CognitiveServices/accounts` resource
   with `kind: AIServices`, system-assigned identity, custom subdomain, and project
   management enabled.
2. **Foundry project** - Deploy a
   `Microsoft.CognitiveServices/accounts/projects` child resource with a
   system-assigned identity, display name, description, tags, and deployment
   outputs.
3. **Embedding deployment** - Move the existing `text-embedding-3-small`
   deployment beneath the Foundry account without changing its model version,
   deployment name, SKU, capacity, or vector dimensions.
4. **Function App compatibility** - Preserve existing `AZURE_OPENAI_*` application
   settings and outputs, now backed by the Foundry account.
5. **Foundry-to-Search RBAC** - Grant the Foundry account identity `Search Index
   Data Contributor` and `Search Service Contributor` on Azure AI Search.
6. **Search-to-Foundry RBAC** - Grant the Azure AI Search identity `Cognitive
   Services OpenAI User` on the Foundry account.
7. **Function-to-Foundry RBAC** - Retain `Cognitive Services OpenAI User` for the
   Function App identity, scoped to the Foundry account.
8. **Deployment outputs** - Expose Foundry account and project IDs, names, and
   managed-identity principal IDs.
9. **Documentation and validation** - Update infrastructure documentation and
   compile/lint the resulting Bicep.

## Out of Scope

- Foundry agents, prompt flows, evaluations, or chat orchestration.
- A web or administrative UI.
- Creating a Foundry project connection object or Azure AI Search indexes at the
  data plane.
- Granting duplicate Search roles to the Foundry project identity.
- Changing Search SKU, authentication options, networking, or index definitions.
- Removing the existing local-auth fallback posture; this spec adds managed
  identity integration without changing the break-glass policy in DEC-005.
- Private endpoints and network isolation, which remain deferred to the roadmap's
  hardening phase.

## Expected Deliverable

1. `az bicep build --file infra/main.bicep` succeeds with one Foundry account, one
   child project, and the existing embedding deployment beneath the account.
2. The standalone `kind: OpenAI` account is no longer deployed.
3. The Foundry account and project both have system-assigned managed identities.
4. Bicep deploys the complete RBAC matrix in
   [tech-spec.md](tech-spec.md#managed-identity-rbac-matrix).
5. The Function App retains its existing embedding endpoint and deployment
   settings contract.
6. Deployment outputs expose the Foundry resources and identities.
7. Documentation accurately describes the new resource topology and trust
   relationships.
