// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

@description('Name of the parent Microsoft Foundry account')
param accountName string

@description('Name of the Microsoft Foundry project')
param name string

@description('Azure region for the project')
param location string = resourceGroup().location

@description('Tags to apply to the project')
param tags object = {}

@description('Display name for the Microsoft Foundry project')
param displayName string = name

@description('Description of the Microsoft Foundry project')
param projectDescription string = ''

resource foundryAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: accountName
}

resource foundryProject 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: foundryAccount
  name: name
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    displayName: displayName
    description: projectDescription
  }
}

output id string = foundryProject.id
output name string = foundryProject.name
output systemAssignedIdentityPrincipalId string = foundryProject.identity.principalId
