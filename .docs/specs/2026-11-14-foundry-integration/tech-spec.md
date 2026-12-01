# Technical Specification

This is the technical specification for the spec detailed in
[spec.md](spec.md).

> Created: 2026-11-14
> Version: 1.0.0

## Technical Requirements

### Resource model

The existing generic Cognitive Services account module will be extended rather
than duplicated.

| Resource | API version | Required configuration |
|---|---|---|
| Foundry account | `Microsoft.CognitiveServices/accounts@2025-06-01` | `kind: AIServices`, SKU `S0`, system-assigned identity, custom subdomain, `allowProjectManagement: true` |
| Foundry project | `Microsoft.CognitiveServices/accounts/projects@2025-06-01` | Parent Foundry account, system-assigned identity, location, tags, display name, description |
| Embedding deployment | Existing child deployment module | `text-embedding-3-small`, model version `1`, `GlobalStandard`, capacity `30` |
| Azure AI Search | Existing Search module | System-assigned identity retained |

The Foundry account uses the existing `aisa-` naming abbreviation. The project
uses the existing `aihp-` abbreviation. Resource names continue to derive from the
shared `resourceToken`.

### Module changes

#### Cognitive Services account module

`infra/modules/cognitive-services/account/cognitive-services-account.bicep` must:

- Use the stable `2025-06-01` account API.
- Add `AIServices` to the allowed `kind` values.
- Accept `allowProjectManagement` with a default of `false`.
- Continue to enable a system-assigned identity for every account instance.
- Preserve `disableLocalAuth`, `customSubDomainName`, `publicNetworkAccess`,
  `restore`, and all current outputs.

#### Foundry project module

Add `infra/modules/cognitive-services/project/foundry-project.bicep`.

Parameters:

- `accountName`
- `name`
- `location`
- `tags`
- `displayName`
- `description`

Outputs:

- `id`
- `name`
- `systemAssignedIdentityPrincipalId`

No Azure Verified Module currently exposes the Foundry child project as a
standalone module, so this resource is authored directly against the stable
schema.

### Deployment composition

`infra/main.bicep` must:

1. Replace the `openAi` module instance with a `foundry` instance of the extended
   account module.
2. Set `kind: AIServices` and `allowProjectManagement: true`.
3. Create the `foundryProject` child module after the account.
4. Point `embeddingDeployment` at `foundry.outputs.name`.
5. Point the Function App's `azureOpenAiEndpoint` at
   `foundry.outputs.endpoint`.
6. Keep the existing `AZURE_OPENAI_*` app settings and outputs for runtime
   compatibility.
7. Add these deployment outputs:
   - `AZURE_AI_FOUNDRY_ACCOUNT_ID`
   - `AZURE_AI_FOUNDRY_ACCOUNT_NAME`
   - `AZURE_AI_FOUNDRY_ACCOUNT_PRINCIPAL_ID`
   - `AZURE_AI_FOUNDRY_PROJECT_ID`
   - `AZURE_AI_FOUNDRY_PROJECT_NAME`
   - `AZURE_AI_FOUNDRY_PROJECT_PRINCIPAL_ID`

The existing `openAiSku` parameter and `AZURE_OPENAI_SKU` parameter-file mapping
are retained as compatibility aliases for the SKU of the Foundry account that
hosts the Azure OpenAI model deployment.

### Managed identity RBAC matrix

All assignments use
`Microsoft.Authorization/roleAssignments@2022-04-01`, deterministic names based
on principal, role, and scope, and `principalType: ServicePrincipal`.

| Principal | Role | Scope | Role definition GUID | Purpose |
|---|---|---|---|---|
| Function App system MI | Cognitive Services OpenAI User | Foundry account | `5e0bd9bd-7b93-4f28-af87-19fc36ad61bd` | Invoke embeddings in push mode |
| Foundry account system MI | Search Index Data Contributor | Search service | `8ebe5a00-799e-43f5-93ac-243d3dce84a7` | Read/write index data through a keyless project connection |
| Foundry account system MI | Search Service Contributor | Search service | `7ca78c08-252a-4471-8644-bb5ff32d4ba0` | Manage Search objects through a keyless project connection |
| Search service system MI | Cognitive Services OpenAI User | Foundry account | `5e0bd9bd-7b93-4f28-af87-19fc36ad61bd` | Invoke embeddings for integrated vectorization |

The Foundry project identity is enabled and exported but receives no role in this
matrix. Microsoft Foundry's keyless Azure AI Search connection guidance identifies
the parent Foundry account identity as the principal.

### Dependency ordering

- The Foundry project and embedding deployment depend on the Foundry account
  output.
- Role assignments receive the Function App, Foundry account, and Search principal
  IDs, which creates the required deployment dependencies.
- No explicit `dependsOn` is needed when module outputs are passed as parameters.

### Compatibility and security

- `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_EMBEDDING_MODEL`, and
  `AZURE_OPENAI_EMBEDDING_MODEL_DIMS` remain unchanged at the application
  boundary.
- `disableLocalAuth: false` is preserved for the account and Search service to
  retain the DEC-005 local-development fallback. Cloud service-to-service paths
  use managed identity.
- No secrets, access keys, or connection strings are added.
- No broad `Owner` or `Contributor` assignments are added.

## Validation

1. Run Bicep formatting on all changed Bicep files.
2. Run `az bicep build --file infra/main.bicep`.
3. Confirm the compiled template contains:
   - One `AIServices` account with project management enabled.
   - One child project with a system-assigned identity.
   - The embedding deployment beneath the Foundry account.
   - The four assignments in the managed-identity RBAC matrix.
4. Run subscription deployment validation or what-if with
   `infra/main.parameters.json` when Azure authentication and permissions allow.
5. Report a live-validation limitation explicitly if only local compilation can
   be completed.
