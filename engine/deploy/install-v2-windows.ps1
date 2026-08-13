[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$InstanceRoot,

    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')]
    [string]$InstanceId,

    [Parameter(Mandatory = $true)]
    [string]$PublicationRemote,

    [Parameter(Mandatory = $true)]
    [string]$AssignmentFile,

    [Parameter(Mandatory = $true)]
    [string]$DeliveryTemplate,

    [Parameter(Mandatory = $true)]
    [string]$ArtifactToolNodeModules,

    [string]$NodeExecutable = 'node',

    [string]$SourceRoot,

    [ValidatePattern('^[A-Za-z_][A-Za-z0-9_]*$')]
    [string]$CliCredentialEnvironmentVariable = 'SUPER_RELAY_KEY'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-AbsolutePath {
    param([Parameter(Mandatory = $true)][string]$Path)
    return [System.IO.Path]::GetFullPath($Path)
}

function Write-Utf8Json {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)]$Value
    )
    $json = $Value | ConvertTo-Json -Depth 24
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $json + [Environment]::NewLine, $encoding)
}

function Write-Utf8Text {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Text
    )
    $directory = [System.IO.Path]::GetDirectoryName($Path)
    [System.IO.Directory]::CreateDirectory($directory) | Out-Null
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Text, $encoding)
}

function Copy-RequiredFile {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination
    )
    if (-not [System.IO.File]::Exists($Source)) {
        throw "Required deployment file missing: $Source"
    }
    $destinationDirectory = [System.IO.Path]::GetDirectoryName($Destination)
    [System.IO.Directory]::CreateDirectory($destinationDirectory) | Out-Null
    [System.IO.File]::Copy($Source, $Destination, $false)
}

function Copy-FilteredTree {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination
    )
    if (-not [System.IO.Directory]::Exists($Source)) {
        throw "Required deployment directory missing: $Source"
    }
    $sourceFull = (Get-Item -LiteralPath $Source).FullName.TrimEnd('\', '/')
    [System.IO.Directory]::CreateDirectory($Destination) | Out-Null
    foreach ($file in Get-ChildItem -LiteralPath $sourceFull -Recurse -Force -File) {
        if ($file.Extension -eq '.pyc' -or $file.FullName -match '[\\/]__pycache__[\\/]') {
            continue
        }
        $relative = $file.FullName.Substring($sourceFull.Length).TrimStart('\', '/')
        $target = Join-Path $Destination $relative
        [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($target)) | Out-Null
        [System.IO.File]::Copy($file.FullName, $target, $false)
    }
}

function Read-JsonObject {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Description
    )
    if (-not [System.IO.File]::Exists($Path)) {
        throw "$Description does not exist: $Path"
    }
    try {
        $value = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
    }
    catch {
        throw "$Description is not valid JSON: $Path"
    }
    if ($null -eq $value -or $value -is [System.Array]) {
        throw "$Description must be a non-empty JSON object: $Path"
    }
    return $value
}

$stageRoot = $null
try {
    if ([string]::IsNullOrWhiteSpace($PublicationRemote) -or $PublicationRemote -match '[\r\n]') {
        throw 'PublicationRemote must be a non-empty single-line address'
    }
    if ([string]::IsNullOrWhiteSpace($NodeExecutable) -or $NodeExecutable -match '[\r\n]') {
        throw 'NodeExecutable must be a non-empty single-line command or path'
    }
    if ([string]::IsNullOrWhiteSpace($SourceRoot)) {
        $SourceRoot = Split-Path -Parent $PSScriptRoot
    }
    $source = Get-AbsolutePath $SourceRoot
    $instance = Get-AbsolutePath $InstanceRoot
    $assignmentSource = Get-AbsolutePath $AssignmentFile
    $templateSource = Get-AbsolutePath $DeliveryTemplate
    $artifactModules = Get-AbsolutePath $ArtifactToolNodeModules

    if (-not [System.IO.Directory]::Exists($source)) {
        throw "SourceRoot does not exist: $source"
    }
    if ([System.IO.Directory]::Exists($instance) -or [System.IO.File]::Exists($instance)) {
        throw "InstanceRoot already exists; use a new empty path: $instance"
    }
    if (-not [System.IO.File]::Exists($assignmentSource)) {
        throw "AssignmentFile does not exist: $assignmentSource"
    }
    if (-not [System.IO.File]::Exists($templateSource) -or (Get-Item -LiteralPath $templateSource).Length -eq 0) {
        throw "DeliveryTemplate must be a non-empty file: $templateSource"
    }
    if (-not [System.IO.Directory]::Exists($artifactModules)) {
        throw "ArtifactToolNodeModules does not exist: $artifactModules"
    }
    $artifactPackage = Join-Path $artifactModules '@oai\artifact-tool\package.json'
    $artifactMetadata = Read-JsonObject -Path $artifactPackage -Description '@oai/artifact-tool package.json'
    $artifactExport = $artifactMetadata.exports.'.'
    if (-not ($artifactExport -is [string]) -or [string]::IsNullOrWhiteSpace($artifactExport)) {
        throw '@oai/artifact-tool package.json must declare string exports["."]'
    }
    $artifactEntry = Join-Path (Split-Path -Parent $artifactPackage) $artifactExport
    if (-not [System.IO.File]::Exists($artifactEntry)) {
        throw "@oai/artifact-tool main export does not exist: $artifactEntry"
    }

    $assignmentValue = Read-JsonObject -Path $assignmentSource -Description 'assignment file'
    if ($assignmentValue.schema_version -ne 1 -or [string]$assignmentValue.controller -ne $InstanceId) {
        throw 'AssignmentFile must use schema_version=1 and controller must equal InstanceId'
    }
    if ($assignmentValue.task_count -lt 1 -or $null -eq $assignmentValue.tasks -or $assignmentValue.tasks.Count -ne $assignmentValue.task_count) {
        throw 'AssignmentFile must contain at least one frozen task'
    }

    $requiredFiles = @(
        (Join-Path $source 'factory_v2.py'),
        (Join-Path $source 'production_v2\windows_native.py'),
        (Join-Path $source 'config\production-v2.json'),
        (Join-Path $source 'config\windows-candidate-policy.json'),
        (Join-Path $source 'config\windows-offline-authoring-policy.json'),
        (Join-Path $source 'config\codex-model-catalog.json'),
        (Join-Path $source 'deploy\run-v2-windows.ps1'),
        (Join-Path $source 'tools\build_delivery_workbooks_v2.mjs')
    )
    $requiredSkills = @(
        'go-data-factory-controller',
        'go-repository-task-author',
        'go-trajectory-review',
        'go-task-acceptance'
    )
    foreach ($skillName in $requiredSkills) {
        $requiredFiles += (Join-Path $source ('.agents\skills\' + $skillName + '\SKILL.md'))
    }
    foreach ($required in $requiredFiles) {
        if (-not [System.IO.File]::Exists($required)) {
            throw "Windows v2 install is missing required file: $required"
        }
    }

    $productionPolicy = Read-JsonObject -Path (Join-Path $source 'config\production-v2.json') -Description 'v2 production policy'
    if (
        $productionPolicy.profile -ne 'native-windows' -or
        $productionPolicy.platform -ne 'windows' -or
        $productionPolicy.testing.repeat -ne 2 -or
        $productionPolicy.inventory.capacity -ne 1000 -or
        $productionPolicy.inventory.controller_count -ne 4
    ) {
        throw 'config\production-v2.json must declare Windows, repeat=2, capacity=1000 and controller_count=4'
    }
    $candidatePolicy = Read-JsonObject -Path (Join-Path $source 'config\windows-candidate-policy.json') -Description 'Windows candidate policy'
    if ($candidatePolicy.target_os -ne 'windows' -or $candidatePolicy.fail_closed -ne $true) {
        throw 'Windows candidate policy must use target_os=windows and fail_closed=true'
    }
    $modelCatalog = Read-JsonObject -Path (Join-Path $source 'config\codex-model-catalog.json') -Description 'Codex model catalog'
    $solverModel = @($modelCatalog.models | Where-Object { $_.slug -eq 'model_hub/glm-52-coding' })
    if ($solverModel.Count -ne 1 -or $solverModel[0].apply_patch_tool_type -ne 'freeform') {
        throw 'Codex model catalog must expose one GLM coding model with the native apply_patch tool'
    }

    $instanceName = [System.IO.Path]::GetFileName($instance.TrimEnd('\', '/'))
    $instanceParent = [System.IO.Path]::GetDirectoryName($instance.TrimEnd('\', '/'))
    if ([string]::IsNullOrWhiteSpace($instanceName) -or [string]::IsNullOrWhiteSpace($instanceParent)) {
        throw 'InstanceRoot cannot be a volume root'
    }
    [System.IO.Directory]::CreateDirectory($instanceParent) | Out-Null
    $stageRoot = Join-Path $instanceParent ('.' + $instanceName + '.staging-' + [Guid]::NewGuid().ToString('N'))
    [System.IO.Directory]::CreateDirectory($stageRoot) | Out-Null

    $appRoot = Join-Path $stageRoot 'app'
    [System.IO.Directory]::CreateDirectory($appRoot) | Out-Null
    Copy-RequiredFile -Source (Join-Path $source 'factory_v2.py') -Destination (Join-Path $appRoot 'factory_v2.py')
    Copy-FilteredTree -Source (Join-Path $source 'production_v2') -Destination (Join-Path $appRoot 'production_v2')
    Copy-RequiredFile -Source (Join-Path $source 'config\production-v2.json') -Destination (Join-Path $appRoot 'config\production-v2.json')
    Copy-RequiredFile -Source (Join-Path $source 'config\windows-candidate-policy.json') -Destination (Join-Path $appRoot 'config\windows-candidate-policy.json')
    Copy-RequiredFile -Source (Join-Path $source 'config\windows-offline-authoring-policy.json') -Destination (Join-Path $appRoot 'config\windows-offline-authoring-policy.json')
    Copy-RequiredFile -Source (Join-Path $source 'config\codex-model-catalog.json') -Destination (Join-Path $appRoot 'config\codex-model-catalog.json')
    Copy-RequiredFile -Source (Join-Path $source 'tools\build_delivery_workbooks_v2.mjs') -Destination (Join-Path $appRoot 'tools\build_delivery_workbooks_v2.mjs')
    foreach ($skillName in $requiredSkills) {
        Copy-FilteredTree -Source (Join-Path $source ('.agents\skills\' + $skillName)) -Destination (Join-Path $appRoot ('.agents\skills\' + $skillName))
    }
    Copy-RequiredFile -Source (Join-Path $source 'deploy\run-v2-windows.ps1') -Destination (Join-Path $stageRoot 'bin\run-v2-windows.ps1')

    $relativeRoots = @('assignment', 'state', 'source', 'work', 'cache', 'temp', 'delivery', 'config', 'cli-profile')
    foreach ($relativeRoot in $relativeRoots) {
        [System.IO.Directory]::CreateDirectory((Join-Path $stageRoot $relativeRoot)) | Out-Null
    }
    $assignmentTarget = Join-Path $stageRoot 'assignment\assigned-tasks.json'
    Copy-RequiredFile -Source $assignmentSource -Destination $assignmentTarget
    $assignmentSha = (Get-FileHash -LiteralPath $assignmentTarget -Algorithm SHA256).Hash.ToLowerInvariant()
    $deliveryTemplateRelative = 'config\delivery-template.xlsx'
    Copy-RequiredFile -Source $templateSource -Destination (Join-Path $stageRoot $deliveryTemplateRelative)
    $isolatedCodexHome = Join-Path $stageRoot 'cli-profile\.codex'
    [System.IO.Directory]::CreateDirectory((Join-Path $isolatedCodexHome 'sessions')) | Out-Null
    $minimalCodexConfig = @"
include_apps_instructions = false
include_collaboration_mode_instructions = false

[skills]
include_instructions = false

[skills.bundled]
enabled = false

[orchestrator.skills]
enabled = false

[orchestrator.mcp]
enabled = false

[model_providers.super_relay]
name = "OpenAI"
base_url = "https://seed-code.bytedance.com/v1"
wire_api = "responses"
env_key = "$CliCredentialEnvironmentVariable"

[features]
js_repl = false
plugins = false
apps = false
remote_plugin = false
skill_search = false
skill_mcp_dependency_install = false
"@
    Write-Utf8Text -Path (Join-Path $isolatedCodexHome 'config.toml') -Text ($minimalCodexConfig.Trim() + [Environment]::NewLine)

    $instanceConfig = [ordered]@{
        schema_version = 2
        instance_id = $InstanceId
        platform = 'windows-native'
        paths = [ordered]@{
            assignment_root = 'assignment'
            state_root = 'state'
            source_root = 'source'
            work_root = 'work'
            cache_root = 'cache'
            temp_root = 'temp'
            delivery_root = 'delivery'
        }
        files = [ordered]@{
            factory = 'app\factory_v2.py'
            policy = 'app\config\production-v2.json'
            windows_candidate_policy = 'app\config\windows-candidate-policy.json'
            assignments = 'assignment\assigned-tasks.json'
            assignments_sha256 = $assignmentSha
            delivery_template = $deliveryTemplateRelative
            delivery_builder = 'app\tools\build_delivery_workbooks_v2.mjs'
        }
        publication = [ordered]@{
            remote = $PublicationRemote
        }
        credentials = [ordered]@{
            cli_environment_variable = $CliCredentialEnvironmentVariable
        }
        runtime = [ordered]@{
            node_executable = $NodeExecutable
            artifact_tool_node_modules = $artifactModules
        }
    }
    Write-Utf8Json -Path (Join-Path $stageRoot 'instance.json') -Value $instanceConfig

    # Installation always starts in maintenance.  Beginning production is an
    # explicit later action after this deployed copy has been reviewed.
    $pythonCommand = Get-Command -Name 'python' -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandType -eq 'Application' -or $_.CommandType -eq 'ExternalScript' } |
        Select-Object -First 1
    if ($null -eq $pythonCommand) {
        throw 'python is required to initialize the instance lifecycle'
    }
    $factoryPath = Join-Path $appRoot 'factory_v2.py'
    $policyPath = Join-Path $appRoot 'config\production-v2.json'
    $initializeOutput = & $pythonCommand.Source -B $factoryPath --policy $policyPath instance --root $stageRoot initialize 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw ('Instance lifecycle initialization failed: ' + (($initializeOutput | ForEach-Object { [string]$_ }) -join ' '))
    }

    $powershellExe = Join-Path $PSHOME 'powershell.exe'
    $doctorOutput = & $powershellExe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $stageRoot 'bin\run-v2-windows.ps1') -InstanceRoot $stageRoot -Action doctor 2>&1
    $doctorCode = $LASTEXITCODE
    if ($doctorCode -ne 0) {
        throw ('Windows v2 doctor failed: ' + (($doctorOutput | ForEach-Object { [string]$_ }) -join ' '))
    }

    # Stage and InstanceRoot share a parent, so Directory.Move is a same-volume rename.
    [System.IO.Directory]::Move($stageRoot, $instance)
    $stageRoot = $null
    [ordered]@{
        ok = $true
        instance_id = $InstanceId
        instance_root = $instance
        launcher = (Join-Path $instance 'bin\run-v2-windows.ps1')
        assignment_sha256 = $assignmentSha
        independent_roots = $relativeRoots
    } | ConvertTo-Json -Depth 8
    exit 0
}
catch {
    if ($null -ne $stageRoot -and [System.IO.Directory]::Exists($stageRoot)) {
        $resolvedStage = [System.IO.Path]::GetFullPath($stageRoot)
        if ($resolvedStage -match '[\\/]\.[^\\/]+\.staging-[0-9a-f]{32}$') {
            Remove-Item -LiteralPath $resolvedStage -Recurse -Force
        }
    }
    [Console]::Error.WriteLine('install-v2-windows: ' + $_.Exception.Message)
    exit 2
}
