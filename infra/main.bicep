// PA AI POC: minimum Azure footprint.
// One App Service plan running two apps from the same code (BFF + worker),
// Service Bus (Basic, one queue), one Storage account (Blob + Table),
// Azure OpenAI and Azure AI Document Intelligence. Managed identity everywhere;
// local (key) auth is disabled on Service Bus, Storage and both AI services.

@description('Short lowercase prefix for resource names (letters and digits, 3-12).')
@minLength(3)
@maxLength(12)
param prefix string

param location string = resourceGroup().location

@description('App Service plan SKU. B1 is enough for a POC.')
param appServiceSku string = 'B1'

@description('Create Azure OpenAI and Document Intelligence. Set false to use existing ones.')
param createAiServices bool = true

@description('Region for Azure OpenAI; model availability and quota vary by region.')
param aiLocation string = location

@description('gpt-5.4-mini (2026-03-17) is GA until Sep 2027. Check the Azure model retirement schedule before changing.')
param chatModel string = 'gpt-5.4-mini'
param chatModelVersion string = '2026-03-17'
param embeddingModel string = 'text-embedding-3-small'
param embeddingModelVersion string = '1'

@description('Deployment type. DataZoneStandard keeps processing in the US data zone (preferred for PHI); GlobalStandard has the widest availability.')
@allowed(['GlobalStandard', 'DataZoneStandard', 'Standard'])
param deploymentSku string = 'GlobalStandard'

@description('Capacity in thousands of tokens per minute.')
param chatCapacity int = 30
param embeddingCapacity int = 30

@description('Used only when createAiServices is false.')
param existingOpenAiEndpoint string = ''
param existingDocIntelEndpoint string = ''

@description('Roles given to signed-in users who have no app role assigned (single-user POC). Empty = none.')
param pocDefaultRoles string = ''

var suffix = uniqueString(resourceGroup().id)
var names = {
  plan: '${prefix}-plan'
  bff: '${prefix}-bff-${substring(suffix, 0, 6)}'
  worker: '${prefix}-worker-${substring(suffix, 0, 6)}'
  serviceBus: '${prefix}-sb-${substring(suffix, 0, 6)}'
  storage: toLower('${prefix}st${substring(suffix, 0, 8)}')
  openai: '${prefix}-aoai-${substring(suffix, 0, 6)}'
  docintel: '${prefix}-di-${substring(suffix, 0, 6)}'
}
var openAiEndpoint = createAiServices ? 'https://${names.openai}.openai.azure.com/' : existingOpenAiEndpoint
var docIntelEndpoint = createAiServices ? 'https://${names.docintel}.cognitiveservices.azure.com/' : existingDocIntelEndpoint

// Built-in role definition IDs
var roles = {
  blobDataContributor: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  tableDataContributor: '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
  serviceBusSender: '69a216fc-b8fb-44d8-bc22-1f3c2cd27a39'
  serviceBusReceiver: '4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0'
  openAiUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
  cognitiveServicesUser: 'a97b65f3-24c7-4388-baec-2e87135dc908'
}

// ---------------------------------------------------------------- Storage ----
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: names.storage
  location: location
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false // Entra ID only
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    isVersioningEnabled: true
    deleteRetentionPolicy: { enabled: true, days: 7 }
  }
}

resource container 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'pa'
  properties: { publicAccess: 'None' }
}

resource tableService 'Microsoft.Storage/storageAccounts/tableServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource tables 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = [for t in ['cases', 'audit', 'phivault']: {
  parent: tableService
  name: t
}]

// ------------------------------------------------------------- Service Bus ----
resource serviceBus 'Microsoft.ServiceBus/namespaces@2022-10-01-preview' = {
  name: names.serviceBus
  location: location
  sku: { name: 'Basic', tier: 'Basic' }
  properties: {
    disableLocalAuth: true
    minimumTlsVersion: '1.2'
  }
}

resource queue 'Microsoft.ServiceBus/namespaces/queues@2022-10-01-preview' = {
  parent: serviceBus
  name: 'cases-to-process'
  properties: {
    maxDeliveryCount: 5 // then dead-letter; matches QUEUE_MAX_DELIVERY
    lockDuration: 'PT1M' // the worker renews the lock while processing
    defaultMessageTimeToLive: 'P7D'
    deadLetteringOnMessageExpiration: true
  }
}

// --------------------------------------------------------------------- AI ----
resource openai 'Microsoft.CognitiveServices/accounts@2024-10-01' = if (createAiServices) {
  name: names.openai
  location: aiLocation
  kind: 'OpenAI'
  sku: { name: 'S0' }
  properties: {
    customSubDomainName: names.openai
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

resource chatDeployment 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = if (createAiServices) {
  parent: openai
  name: chatModel
  sku: { name: deploymentSku, capacity: chatCapacity }
  properties: {
    model: { format: 'OpenAI', name: chatModel, version: chatModelVersion }
  }
}

resource embeddingDeployment 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = if (createAiServices) {
  parent: openai
  name: embeddingModel
  sku: { name: deploymentSku, capacity: embeddingCapacity }
  properties: {
    model: { format: 'OpenAI', name: embeddingModel, version: embeddingModelVersion }
  }
  dependsOn: [chatDeployment] // deployments on one account must be created one at a time
}

resource docintel 'Microsoft.CognitiveServices/accounts@2024-10-01' = if (createAiServices) {
  name: names.docintel
  location: location
  kind: 'FormRecognizer'
  sku: { name: 'S0' }
  properties: {
    customSubDomainName: names.docintel
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

// ------------------------------------------------------------ App Service ----
resource plan 'Microsoft.Web/serverfarms@2023-12-01' = {
  name: names.plan
  location: location
  kind: 'linux'
  sku: { name: appServiceSku }
  properties: { reserved: true }
}

var commonSettings = [
  { name: 'ENVIRONMENT', value: 'azure' }
  { name: 'SCM_DO_BUILD_DURING_DEPLOYMENT', value: 'true' } // Oryx installs requirements.txt on deploy
  { name: 'STORAGE_ACCOUNT_URL', value: storage.properties.primaryEndpoints.blob }
  { name: 'TABLE_ACCOUNT_URL', value: storage.properties.primaryEndpoints.table }
  { name: 'SERVICEBUS_NAMESPACE', value: '${serviceBus.name}.servicebus.windows.net' }
  { name: 'SERVICEBUS_QUEUE', value: queue.name }
  { name: 'QUEUE_MAX_DELIVERY', value: '5' }
]

var siteBase = {
  linuxFxVersion: 'PYTHON|3.12'
  alwaysOn: true
  minTlsVersion: '1.2'
  ftpsState: 'Disabled'
  http20Enabled: true
}

// Backend for frontend: serves the React UI and /api; Easy Auth is enabled by deploy.sh.
resource bff 'Microsoft.Web/sites@2023-12-01' = {
  name: names.bff
  location: location
  kind: 'app,linux'
  identity: { type: 'SystemAssigned' }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    siteConfig: union(siteBase, {
      appCommandLine: 'gunicorn -w 2 -k uvicorn_worker.UvicornWorker --timeout 120 -b 0.0.0.0:8000 app.bff.main:app'
      healthCheckPath: '/api/health'
      appSettings: concat(commonSettings, [
        { name: 'AUTH_MODE', value: 'easyauth' }
        { name: 'POC_DEFAULT_ROLES', value: pocDefaultRoles }
        { name: 'RUN_WORKER_IN_PROCESS', value: 'false' }
      ])
    })
  }
}

// Worker: same code, consumes the queue and runs the AI pipeline. Only /health is exposed.
resource worker 'Microsoft.Web/sites@2023-12-01' = {
  name: names.worker
  location: location
  kind: 'app,linux'
  identity: { type: 'SystemAssigned' }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    siteConfig: union(siteBase, {
      appCommandLine: 'gunicorn -w 1 -k uvicorn_worker.UvicornWorker --timeout 600 -b 0.0.0.0:8000 app.worker.main:app'
      healthCheckPath: '/health'
      appSettings: concat(commonSettings, [
        { name: 'LLM_PROVIDER', value: 'azure_openai' }
        { name: 'AZURE_OPENAI_ENDPOINT', value: openAiEndpoint }
        { name: 'CHAT_DEPLOYMENT', value: chatModel }
        { name: 'EMBEDDING_DEPLOYMENT', value: embeddingModel }
        { name: 'REASONING_EFFORT', value: 'low' }
        { name: 'DOCINTEL_PROVIDER', value: 'azure' }
        { name: 'DOCINTEL_ENDPOINT', value: docIntelEndpoint }
      ])
    })
  }
}

// ------------------------------------------------------- Role assignments ----
// BFF: store uploads and read results; send queue messages. No AI access.
resource bffBlob 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, bff.id, roles.blobDataContributor)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.blobDataContributor)
    principalId: bff.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource bffTable 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, bff.id, roles.tableDataContributor)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.tableDataContributor)
    principalId: bff.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource bffSender 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(serviceBus.id, bff.id, roles.serviceBusSender)
  scope: serviceBus
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.serviceBusSender)
    principalId: bff.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

// Worker: read documents, write results; receive messages; call AI services.
resource workerBlob 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, worker.id, roles.blobDataContributor)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.blobDataContributor)
    principalId: worker.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource workerTable 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, worker.id, roles.tableDataContributor)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.tableDataContributor)
    principalId: worker.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource workerReceiver 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(serviceBus.id, worker.id, roles.serviceBusReceiver)
  scope: serviceBus
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.serviceBusReceiver)
    principalId: worker.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource workerOpenAi 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (createAiServices) {
  name: guid(resourceGroup().id, names.openai, worker.id, roles.openAiUser)
  scope: openai
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.openAiUser)
    principalId: worker.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource workerDocIntel 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (createAiServices) {
  name: guid(resourceGroup().id, names.docintel, worker.id, roles.cognitiveServicesUser)
  scope: docintel
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.cognitiveServicesUser)
    principalId: worker.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

output bffName string = bff.name
output workerName string = worker.name
output bffUrl string = 'https://${bff.properties.defaultHostName}'
output workerUrl string = 'https://${worker.properties.defaultHostName}'
output workerPrincipalId string = worker.identity.principalId
output openAiEndpoint string = openAiEndpoint
output docIntelEndpoint string = docIntelEndpoint
