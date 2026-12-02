# doc-ingest-pipeline

Headless Azure document ingestion pipeline. Watches a Blob container, parses documents with Azure AI Document Intelligence, chunks and embeds the content, and indexes the result in Azure AI Search. Intended as a reusable foundation for downstream RAG, search, and agent solutions.

This product is **carved out** of [Azure-Samples/chat-with-your-data-solution-accelerator](https://github.com/Azure-Samples/chat-with-your-data-solution-accelerator). It reuses that repo's ingestion code while excluding chat, orchestration, chat history, PostgreSQL, Content Safety, Speech, and any UI surface.

## Architecture Overview

The pipeline is an **event-driven, headless ingestion service** on Azure. A document landing in Blob Storage raises an Event Grid event, which is delivered to a Storage Queue. A queue-triggered Azure Function then parses, chunks, embeds, and indexes the document into Azure AI Search. A small HTTP surface allows on-demand (re)processing and URL ingestion.

```mermaid
flowchart LR
    subgraph Ingest
        BLOB["Blob Storage<br/>documents container"]
        EG["Event Grid<br/>System Topic"]
        Q["Storage Queue<br/>doc-processing"]
    end
    subgraph Compute
        FUNC["Function App<br/>Python v2 worker"]
    end
    subgraph AI_Services["AI Services"]
        DI["Document Intelligence"]
        FOUNDRY["Microsoft Foundry<br/>account + project<br/>text-embedding-3-small"]
        SEARCH["Azure AI Search<br/>index"]
    end

    USER["Client / uploader"] -->|upload| BLOB
    BLOB -->|"BlobCreated"| EG
    EG -->|event| Q
    Q -->|queue trigger| FUNC
    FUNC -->|"1. parse"| DI
    FUNC -->|"2. embed"| FOUNDRY
    FUNC -->|"3. index"| SEARCH
    FOUNDRY <-->|"managed identity + RBAC"| SEARCH

    HTTP["HTTP clients"] -.->|"BatchStartProcessing / AddURLEmbeddings"| FUNC
    SEARCH -.->|"WebApiSkill: combine_pages_and_chunknos"| FUNC
```

A detailed, editable version of the diagram lives at [.docs/architecture.drawio](.docs/architecture.drawio) (open with the Draw.io VS Code extension).

## Pipeline Workflow Execution

The service supports two embedding modes (selected by the `AZURE_SEARCH_USE_INTEGRATED_VECTORIZATION` setting) and three entry points.

### 1. Event-driven blob ingestion (primary path)

1. **Upload** — A document is written to the `documents` container in Blob Storage.
2. **Event** — Blob Storage emits `Microsoft.Storage.BlobCreated` and `Microsoft.Storage.BlobDeleted` events to the Event Grid **system topic**. The template routes both events from the `documents` container.
3. **Enqueue** — The Event Grid subscription delivers the event to the `doc-processing` Storage Queue. Messages that fail repeatedly land in the `doc-processing-poison` queue.
4. **Trigger** — The `doc-processing` queue trigger fires `batch_push_results`, which inspects `eventType`:
   - `BlobCreated` → process/create flow.
  - `BlobDeleted` → remove matching chunks from the general and contract indexes.
  Wait for processing to finish before deleting or recreating a blob with the same name. Delayed or duplicate events and in-flight writes are not generation-fenced, so this is not a concurrency guarantee. Deletion events whose blob URL contains percent-encoded paths fail closed and require manual reconciliation of the matching index chunks.
5. **Parse** — `EmbedderFactory` returns a `PushEmbedder`, whose `embed_file()` calls the document-loading layer. The configured loading strategy (`layout`, `read`, or `contract`) invokes **Azure AI Document Intelligence** to extract page text, structure, and (for contracts) entities.
6. **Chunk** — Extracted pages are split into overlapping chunks by the document-chunking layer.
7. **Embed** — Each chunk is embedded through the Azure OpenAI API on the
   **Microsoft Foundry account** (`text-embedding-3-small`, 1536 dims).
8. **Index** — Chunks + vectors are uploaded to **Azure AI Search**. Layout documents go to the general index (`AZURE_SEARCH_INDEX`); contract-mode documents go to the separate contract index (`AZURE_SEARCH_CONTRACT_INDEX`).
9. **Mark** — The source blob is stamped with `embeddings_added=true` metadata as an idempotency marker.

### 2. Batch (re)processing — HTTP

`POST /api/BatchStartProcessing` (`batch_start_processing`) enumerates every blob in the container and, in push mode, enqueues one `doc-processing` message per file to drive a full re-index. In Integrated Vectorization mode it triggers the AI Search indexer instead.

### 3. URL ingestion — HTTP

`POST /api/AddURLEmbeddings` (`add_url_embeddings`) ingests content reachable by URL:

- **Push mode:** the URL content is parsed, chunked, embedded, and indexed inline.
- **Integrated Vectorization mode:** the page is fetched, reduced to text (BeautifulSoup), and uploaded to Blob Storage, where the standard indexer/skillset handles embedding.

### Embedding modes

| Mode | Selected by | Who embeds | Notes |
| --- | --- | --- | --- |
| **Push** (default) | `AZURE_SEARCH_USE_INTEGRATED_VECTORIZATION=false` | The Function App (`PushEmbedder` → Microsoft Foundry) | Full control over parsing/chunking/embedding in code. |
| **Integrated Vectorization** | `AZURE_SEARCH_USE_INTEGRATED_VECTORIZATION=true` | The AI Search indexer/skillset | The `combine_pages_and_chunknos` HTTP function is invoked by an AI Search **WebApiSkill** to zip page text with chunk numbers. |

### Push Embedding Rate Limits

Push embedding requests use one bounded retry policy. On a transient error it
honors `retry-after-ms` or `retry-after`; otherwise it uses exponential backoff
with jitter. A server-requested delay longer than the remaining retry budget is
not shortened: the request fails and the queue host handles the failure.

| Application setting | Default | Allowed range |
| --- | --- | --- |
| `AZURE_OPENAI_EMBEDDING_MIN_INTERVAL_SECONDS` | `1` | 0-60 seconds |
| `AZURE_OPENAI_EMBEDDING_RETRY_MAX_ATTEMPTS` | `6` | 1-10 total attempts |
| `AZURE_OPENAI_EMBEDDING_RETRY_BUDGET_SECONDS` | `180` | 1-3600 seconds |
| `AZURE_OPENAI_EMBEDDING_REQUEST_TIMEOUT_SECONDS` | `30` | 1-300 seconds per request |

Pacing is per helper instance, not a deployment-wide limiter. Tune it using the
deployment's effective request and token limits, other consumers, and rate-limit
headers. Inspect Application Insights for retry status and wait times; success
header diagnostics are logged at debug level. Do not include document contents
or credentials in diagnostics.

An exhausted embedding failure is retried by the queue host from the beginning
of the document and can eventually reach `doc-processing-poison`; the host's
queue retry policy is separate and may retry before a long server-requested
delay. Inspect the poison message and underlying error before manually
re-enqueueing it. Existing Search uploads are not atomic and the pipeline does
not checkpoint completed embeddings. Pacing increases processing time, so
documents must fit within the Function execution timeout. HTTP URL ingestion
also has a separate response-time limit.

## Solution Components

### Application (Azure Functions — Python v2 worker)

Entry point: [src/functions/function_app.py](src/functions/function_app.py). It registers four blueprints (the parent's chat blueprint is intentionally **not** registered — this service is headless):

| Component | Trigger | Responsibility |
| --- | --- | --- |
| `batch_push_results` | Queue (`doc-processing`) | Core pipeline: parse → chunk → embed → index; handles blob create/delete events. |
| `batch_start_processing` | HTTP (`BatchStartProcessing`) | Enqueue all blobs for (re)processing, or kick off the indexer in IV mode. |
| `add_url_embeddings` | HTTP (`AddURLEmbeddings`) | Ingest content from a URL (inline embed or upload-to-blob). |
| `combine_pages_and_chunknos` | HTTP (`combine_pages_and_chunknos`) | AI Search **WebApiSkill** helper used in Integrated Vectorization mode. |

Supporting utility layers (under [src/utilities/](src/utilities/)):

- **Embedders** (`helpers/embedders/`) — `EmbedderFactory`, `PushEmbedder`, `IntegratedVectorizationEmbedder`.
- **Document loading** (`document_loading/`) — `read`, `layout`, `contract`, and `web` strategies wrapping Document Intelligence and HTML parsing.
- **Document chunking** (`document_chunking/`) — fixed-size-overlap, layout, page, paragraph, and JSON strategies.
- **Helpers** (`helpers/`) — Blob/Queue clients, Document Intelligence client, AI Search helper, `EnvHelper`/`ConfigHelper`, and `azure_credential_utils` (Managed Identity first, key fallback for local dev).

### Azure resources (provisioned by [infra/main.bicep](infra/main.bicep))

| Resource | Role in the solution |
| --- | --- |
| **Storage Account** | Hosts the `documents` blob container, the `doc-processing` and `doc-processing-poison` queues, and `AzureWebJobsStorage` for the Function runtime. |
| **Event Grid System Topic** | Emits blob lifecycle events and routes them to the processing queue. |
| **Function App + App Service Plan** (Linux Flex Consumption, FC1, Python 3.11) | Runs the ingestion code with a system-assigned managed identity. |
| **Azure AI Document Intelligence** (`FormRecognizer`) | Parses documents (`prebuilt-read` / `prebuilt-layout` / `prebuilt-contract`). |
| **Microsoft Foundry account** (`AIServices`) + `text-embedding-3-small` deployment | Hosts the Azure OpenAI-compatible embedding endpoint and generates 1536-dim embeddings. |
| **Microsoft Foundry project** | Provides the project boundary for future Foundry development and has a system-assigned managed identity. Search integration uses the parent Foundry account identity, as required by the service connection model. |
| **Azure AI Search** | Stores chunks and vectors; serves the document and contract indexes. Its managed identity can call the Foundry embedding endpoint. |
| **Key Vault** (RBAC mode) | Secrets backing Function App app settings. |
| **Log Analytics + Application Insights** | Telemetry, logs, and monitoring for the Function App. |
| **Role assignments** | Least-privilege RBAC for the Function App plus bidirectional managed-identity trust between the Foundry account and AI Search (managed-identity-first per DEC-005). |

The resource group and all resources that support Azure tags receive the template's default tags and any custom tags supplied through the `tags` parameter. Child resources that do not support tags, such as blob containers, queues, and role assignments, are not tagged.

## Features

### Document Analysis Models

The pipeline supports multiple Azure AI Document Intelligence models for different document types:

- **`prebuilt-layout`** (default): General-purpose document parsing with table detection, paragraph roles, and structure preservation
- **`prebuilt-read`**: Optimized for text extraction from simple documents
- **`prebuilt-contract`**: Specialized model for contract documents that extracts:
  - Contract type (NDA, employment agreement, lease, etc.)
  - Parties entering into the contract
  - Key dates (effective date, expiration, renewal)
  - Clauses (payment terms, termination, liability, confidentiality, indemnification)
  - Monetary amounts and payment terms
  - Addresses referenced in the contract

Configure the model using the `DOCUMENT_LOADING_STRATEGY` environment variable (values: `layout`, `read`, `contract`).
The deployment template defaults to `layout`. An active configuration loaded
from Blob Storage can specify its own PDF loading strategy.

### Contract Processing

When using `DOCUMENT_LOADING_STRATEGY=contract`, documents are analyzed with the `prebuilt-contract` model and indexed in a separate contract-specific index (`AZURE_SEARCH_CONTRACT_INDEX`). This index includes specialized fields for contract entities, enabling:
- Filtering by contract type, parties, or dates
- Semantic search over contract clauses
- Faceted navigation by contract attributes

## Status

> **Spec 0004 / Foundry integration** -- the full ingestion pipeline is ported and the Bicep modules provision the complete Azure footprint (Storage, Event Grid, Function App, Document Intelligence, a Microsoft Foundry account and project, the Foundry-hosted embedding deployment, AI Search, Key Vault, and monitoring). Foundry and Search use system-assigned managed identities with least-privilege cross-service RBAC.

> **First time in this repo?** Read [HANDOFF.md](HANDOFF.md) before doing anything else. It walks through `poetry install`, lockfile generation, local verification, and picking the next spec.

## Documentation

- Product mission: [.docs/product/mission.md](.docs/product/mission.md)
- Tech stack: [.docs/product/tech-stack.md](.docs/product/tech-stack.md)
- Roadmap: [.docs/product/roadmap.md](.docs/product/roadmap.md)
- Decisions log (override authority): [.docs/product/decisions.md](.docs/product/decisions.md)
- Code style: [.docs/standards/code-style.md](.docs/standards/code-style.md)
- Best practices: [.docs/standards/best-practices.md](.docs/standards/best-practices.md)
- Component reuse map (what is copied from the parent and at what SHA): [component-reuse-map.md](component-reuse-map.md)
- Active specs: [.docs/specs/](.docs/specs/)

## Local Development

Prerequisites: Python 3.10+, Poetry, Azure Functions Core Tools (`func`).

```pwsh
poetry install
poetry run pre-commit install
poetry run pytest -q
```

To start the function host locally:

```pwsh
cd src/functions
func host start
```

Per [decisions.md](.docs/product/decisions.md) (DEC-005), service-to-service auth uses Managed Identity. For local development, sign in with `az login` so `DefaultAzureCredential` can acquire tokens.

## Deploy to Azure

For a browser-only deployment with customer-specific environment and Bicep
parameter files, see [Configure in vscode.dev and deploy to Azure](.docs/cloud-shell-deployment.md).
That guide uses the browser editor plus a few Bash commands in Cloud Shell;
the workstation instructions below use PowerShell 7.

These instructions deploy the ingestion service in this checkout, using
[azure.yaml](azure.yaml) and [infra/main.bicep](infra/main.bicep). No web UI or
assessment agent is deployed. Provisioning and document processing incur Azure
charges.

Run the examples from the **repository root in PowerShell 7**, in the same
terminal. Stop on any failed command. If you open a new terminal, restore the
variables and virtual-environment PATH before continuing.

### 1. Check prerequisites and Azure permissions

- Install [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli),
  [Azure Developer CLI (`azd`)](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd),
  Python **3.11** (matching the deployed runtime), and PowerShell 7 through your
  approved software channel. Poetry is needed for the development checks above,
  but not for the runtime dependency installation below.
- Use a subscription where you can create resource groups and resources **and
  assign Azure roles**: for example, Contributor plus User Access Administrator
  at subscription scope, or equivalent approved permissions. Contributor alone
  cannot create the template's role assignments.
- Have your subscription administrator confirm registration of
  `Microsoft.Web`, `Microsoft.Storage`, `Microsoft.EventGrid`,
  `Microsoft.CognitiveServices`, `Microsoft.Search`, `Microsoft.KeyVault`,
  `Microsoft.Insights`, and `Microsoft.OperationalInsights`.
- Confirm your target region is allowed by organizational policy and supports
  Flex Consumption, AI Search, Document Intelligence, and the Microsoft Foundry
  `text-embedding-3-small` model, version `1`, with **GlobalStandard capacity 30**.
  Model availability and quota vary by subscription and region. East US 2 is
  an option only if these checks pass; no region is guaranteed to work.
- Review the template's public network access with your administrator.
  This template does not configure private endpoints or VNET integration.
  GlobalStandard embeddings do not guarantee processing stays in the resource's
  region.

```powershell
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion.Major -lt 7) {
    throw 'Open PowerShell 7 (pwsh) before continuing.'
}
az version
if ($LASTEXITCODE -ne 0) { throw 'Azure CLI is unavailable.' }
azd version
if ($LASTEXITCODE -ne 0) { throw 'Azure Developer CLI is unavailable.' }
py -3.11 --version
if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 is unavailable.' }
```

### 2. Prepare the Python environment and deployment files

Use the public Python Package Index (PyPI):

```powershell
$env:PIP_CONFIG_FILE = 'NUL'
$env:PIP_INDEX_URL = 'https://pypi.org/simple'
$env:PIP_EXTRA_INDEX_URL = ''

if (-not (Test-Path .\.venv\Scripts\python.exe)) {
    py -3.11 -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Virtual environment creation failed.' }
}
$env:PATH = "$(Join-Path $PWD '.venv\Scripts');$env:PATH"
python --version
python -m pip install -r .\src\functions\requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Runtime dependency installation failed.' }
python -m pip check
if ($LASTEXITCODE -ne 0) { throw 'Dependency validation failed.' }
```

Ensure an existing virtual environment also uses Python 3.11. If Windows reports
an access-denied error for a loaded package, stop the local Function host or
debugger using that environment before retrying.
The pip variables apply to this terminal, including pip-based pre-commit hook
environment creation. Poetry's primary source is configured separately in
`pyproject.toml`. The runtime `requirements.txt` also specifies the proxy so
Azure-hosted builds use it. The build environment must be able to reach the
proxy; resolve access or authentication errors rather than adding a public-feed
fallback. Pre-commit hook source repositories remain on GitHub.

**Copy utilities before every package/deploy.** The service root is
`src/functions`, but canonical utilities live in `src/utilities`; this checkout
has no automatic synchronization hook. Refresh only the ignored deployment copy:

```powershell
if (Test-Path .\src\functions\utilities) {
    Remove-Item .\src\functions\utilities -Recurse -Force
}
Copy-Item .\src\utilities -Destination .\src\functions -Recurse -Force
if (-not (Test-Path .\src\functions\utilities\helpers\env_helper.py)) {
    throw 'Deployment utilities are missing.'
}
```

Do not edit or commit the generated copy. Never remove the canonical
`src/utilities` directory.

### 3. Sign in and select the deployment environment

These commands assume an interactive **user** login. For service-principal
automation, supply its object ID and set `AZURE_PRINCIPAL_TYPE=ServicePrincipal`
instead of resolving a signed-in user.

```powershell
$TenantId = Read-Host 'Azure tenant ID'
$SubscriptionId = Read-Host 'Azure subscription ID'
$Environment = 'doc-ingest-dev'
$Location = Read-Host 'Approved Azure region (for example eastus2 or northcentralus)'

az login --tenant $TenantId
if ($LASTEXITCODE -ne 0) { throw 'Azure CLI sign-in failed.' }
az account set --subscription $SubscriptionId
if ($LASTEXITCODE -ne 0) { throw 'Subscription selection failed.' }
azd auth login --tenant-id $TenantId
if ($LASTEXITCODE -ne 0) { throw 'Azure Developer CLI sign-in failed.' }

$PrincipalId = az ad signed-in-user show --query id --output tsv
if ($LASTEXITCODE -ne 0 -or -not $PrincipalId) {
    throw 'Unable to resolve the signed-in user object ID.'
}

azd env new $Environment --subscription $SubscriptionId --location $Location
if ($LASTEXITCODE -ne 0) { throw 'Environment creation failed.' }
azd env set AZURE_PRINCIPAL_ID $PrincipalId
if ($LASTEXITCODE -ne 0) { throw 'Principal configuration failed.' }
azd env set AZURE_PRINCIPAL_TYPE User
if ($LASTEXITCODE -ne 0) { throw 'Principal type configuration failed.' }
azd env set AZURE_SEARCH_USE_INTEGRATED_VECTORIZATION false
if ($LASTEXITCODE -ne 0) { throw 'Ingestion mode configuration failed.' }
az account show --query '{subscription:id,tenant:tenantId,name:name}' --output json
```

If the environment already exists, use `azd env select $Environment` **instead
of** `azd env new`. Check its subscription and location using
`azd env get-value AZURE_SUBSCRIPTION_ID` and
`azd env get-value AZURE_LOCATION`. Do not change the location of an existing
deployment casually: resource names depend on it. New environments must set a
location explicitly; the parameter-file fallback is `swedencentral`.

### 4. Preview, provision, and deploy

Review the preview before creating resources. The current defaults are Push
mode, layout extraction, Basic AI Search, Standard LRS Storage, and S0
cognitive services. Layout results go to `doc-ingest-index`; existing contract
results remain in `doc-ingest-contracts` until separately reconciled.

```powershell
azd provision --preview --environment $Environment
if ($LASTEXITCODE -ne 0) { throw 'Infrastructure preview failed.' }
```

After approving the proposed changes:

```powershell
azd provision --environment $Environment
if ($LASTEXITCODE -ne 0) { throw 'Infrastructure provisioning failed.' }
azd deploy function --environment $Environment
if ($LASTEXITCODE -ne 0) { throw 'Function deployment failed.' }
```

`azd up --environment $Environment` combines provisioning and deployment, but the
separate commands make it easier to review changes and diagnose failures.
`azd env set` changes local deployment inputs; it does not immediately update
Function App settings. Provisioning reconciles those settings and can overwrite
Portal changes.

For code-only updates, refresh the utility copy in step 2 and run
`azd deploy function --environment $Environment`; do not reprovision unnecessarily.
Before updating an existing environment, retain a known-working deployment
package and a securely stored settings backup. Flex Consumption does not provide
deployment slots for rollback.

### 5. Configure post-deployment RBAC

The deployment provisions the runtime managed-identity assignments needed by the
pipeline. The signed-in operator still needs data-plane access to configure
Microsoft Foundry and Azure AI Search after deployment. Use the narrowest
resource scopes below; do not grant subscription-level Owner or Contributor just
to complete this setup. These assignments require `Owner` or `User Access
Administrator` at the relevant scope.

Resolve the deployed resource IDs and the signed-in user's object ID:

```powershell
$ResourceGroup = azd env get-value AZURE_RESOURCE_GROUP --environment $Environment
$FoundryAccountId = azd env get-value AZURE_AI_FOUNDRY_ACCOUNT_ID --environment $Environment
$FoundryProjectId = azd env get-value AZURE_AI_FOUNDRY_PROJECT_ID --environment $Environment
$SearchServiceName = azd env get-value AZURE_SEARCH_SERVICE_NAME --environment $Environment
$SearchServiceId = az resource show --resource-group $ResourceGroup `
    --name $SearchServiceName --resource-type Microsoft.Search/searchServices `
    --subscription $SubscriptionId --query id --output tsv
$OperatorObjectId = az ad signed-in-user show --query id --output tsv
if (-not $FoundryAccountId -or -not $FoundryProjectId -or -not $SearchServiceId -or -not $OperatorObjectId) {
    throw 'Unable to resolve the deployed resource IDs or signed-in user object ID.'
}
```

Grant the operator access to the Foundry account and project:

```powershell
# Use the Foundry account for model, connection, and inference configuration.
az role assignment create --assignee-object-id $OperatorObjectId `
    --assignee-principal-type User `
    --role 'Foundry User' --scope $FoundryAccountId `
    --subscription $SubscriptionId
if ($LASTEXITCODE -ne 0) { throw 'Foundry account role assignment failed.' }

# Use the project scope for project-level administration and configuration.
az role assignment create --assignee-object-id $OperatorObjectId `
    --assignee-principal-type User `
    --role 'Foundry Project Manager' --scope $FoundryProjectId `
    --subscription $SubscriptionId
if ($LASTEXITCODE -ne 0) { throw 'Foundry project role assignment failed.' }
```

Grant the operator permission to create and manage Foundry IQ (Azure AI Search)
knowledge sources and knowledge bases:

```powershell
az role assignment create --assignee-object-id $OperatorObjectId `
    --assignee-principal-type User `
    --role 'Search Service Contributor' --scope $SearchServiceId `
    --subscription $SubscriptionId
if ($LASTEXITCODE -ne 0) { throw 'AI Search configuration role assignment failed.' }
```

If a knowledge base uses a model through Microsoft Entra ID, also grant
**Cognitive Services User** on the model-provider resource to the AI Search
service's managed identity. For local testing with the operator's identity,
grant the same role to the operator instead. The model-provider resource must be
the Foundry account (or Azure OpenAI resource) hosting the deployment, not the
Search service or Foundry project:

```powershell
$SearchPrincipalId = az resource show --ids $SearchServiceId `
    --query identity.principalId --output tsv
if (-not $SearchPrincipalId) {
    throw 'The AI Search service does not have a managed identity.'
}

az role assignment create --assignee-object-id $SearchPrincipalId `
    --assignee-principal-type ServicePrincipal `
    --role 'Cognitive Services User' --scope $FoundryAccountId `
    --subscription $SubscriptionId
if ($LASTEXITCODE -ne 0) { throw 'Search model-access role assignment failed.' }
```

Allow several minutes for RBAC propagation, then create or configure the
knowledge source and knowledge base. The runtime assignments created by the
template (including the Function App's Search roles and the Foundry account
identity's Search roles) are separate from these operator assignments and
should not be replaced with API keys.

See Microsoft's guidance for [Foundry RBAC](https://learn.microsoft.com/azure/foundry/concepts/rbac-foundry),
[search index knowledge sources](https://learn.microsoft.com/en-us/azure/search/agentic-knowledge-source-how-to-search-index),
and [knowledge bases](https://learn.microsoft.com/en-us/azure/search/agentic-retrieval-how-to-create-knowledge-base)
for role names and authentication details.

### 6. Verify deployment with one approved PDF

Load resource names from deployment outputs, not from examples in another
environment:

```powershell
$ResourceGroup = azd env get-value AZURE_RESOURCE_GROUP --environment $Environment
if ($LASTEXITCODE -ne 0) { throw 'Resource group output lookup failed.' }
$FunctionApp = azd env get-value SERVICE_FUNCTION_NAME --environment $Environment
if ($LASTEXITCODE -ne 0) { throw 'Function App output lookup failed.' }
$Storage = azd env get-value AZURE_BLOB_ACCOUNT_NAME --environment $Environment
if ($LASTEXITCODE -ne 0) { throw 'Storage output lookup failed.' }
az functionapp function list --resource-group $ResourceGroup `
    --name $FunctionApp --subscription $SubscriptionId --query '[].name' --output table
if ($LASTEXITCODE -ne 0) { throw 'Function registration lookup failed.' }
```

Expected: `batch_push_results`, `batch_start_processing`, `add_url_embeddings`,
and `combine_pages_and_chunknos`. An empty list or worker/import error is a failed
deployment, not a successful ingestion test.

Upload exactly one small, approved, non-sensitive PDF. This invokes paid parsing
and embedding. Use a simple unique filename for the initial smoke test:

```powershell
$Fixture = Read-Host 'Full local path to the approved test PDF'
if (-not (Test-Path -LiteralPath $Fixture -PathType Leaf)) {
    throw 'Test PDF does not exist.'
}
$BlobName = 'deployment-smoke/' + (Get-Date -Format 'yyyyMMddHHmmss') + '/policy.pdf'
az storage blob upload --account-name $Storage --container-name documents `
    --name $BlobName --file $Fixture --auth-mode login --overwrite false --output none
if ($LASTEXITCODE -ne 0) { throw 'Test upload failed.' }
```

Allow a few minutes, then inspect metadata:

```powershell
az storage blob show --account-name $Storage --container-name documents `
    --name $BlobName --auth-mode login --query metadata --output json
if ($LASTEXITCODE -ne 0) { throw 'Source metadata lookup failed.' }
```

Success requires **both** `embeddings_added: "true"` and matching document chunks
in AI Search. In Azure Portal, open the Search service's **Search explorer** and
inspect `doc-ingest-index` for the test document. The application creates the
index during processing; an absent index before the first upload is not itself a
provisioning failure.

If metadata is `{}`, completion is unconfirmed. Inspect Function App Application
Insights failures and use **Peek**, not Dequeue, on `doc-processing-poison`.
Stop if processing fails; do not repeatedly upload, drain the queue, invoke
`BatchStartProcessing` (which processes the whole container), or manually set the
completion marker.

Most ingestion HTTP endpoints require a Function key in the `x-functions-key`
header; `az login` does not authenticate these requests. Obtain the appropriate
key from **Function App > App keys**, enter it securely, and never put keys in
source, URLs, logs, or chat. The `combine_pages_and_chunknos` helper is anonymous;
do not treat all endpoints as protected.

### Troubleshooting and cleanup

- **Policy, region, or model/quota failure:** resolve the specific deployment
  error with your Azure administrator. Do not bypass policy or blindly move an
  existing environment to a different region.
- **403 during provisioning/deployment/upload:** verify role-assignment
  permissions and the deploying principal ID. The template grants the deploying
  principal Storage Blob Data Contributor and Search Index Data Reader. Allow
  time for RBAC propagation; do not switch to account keys to bypass it.
- **Worker import failure:** confirm the utility copy exists in the deployed
  package and that dependencies installed successfully.
- **Processing failure:** inspect the actual invocation exception before
  retrying. A poison event identifies the document but does not contain the
  processing exception.
- **Teardown:** only for an environment you intentionally want to destroy, run
  `azd down --environment $Environment` and review the confirmation. It deletes
  resources and ingested data. Do not use teardown as a routine retry; Key Vault
  purge protection can prevent immediate permanent deletion.

For command details, see the
[Azure Developer CLI reference](https://learn.microsoft.com/azure/developer/azure-developer-cli/reference).

## License

[MIT](LICENSE.md) -- matches the parent accelerator per DEC-006.
