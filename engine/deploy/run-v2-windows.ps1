[CmdletBinding()]
param(
    [string]$InstanceRoot,

    [ValidateSet('doctor', 'policy', 'mode', 'begin-run', 'finish-run', 'status', 'attention', 'wake', 'worker-once', 'worker-loop', 'decide', 'authorize-new-attempt', 'stop')]
    [string]$Action = 'doctor',

    [string]$Summary,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Arguments = @()
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Write-CompactJson {
    param([Parameter(Mandatory = $true)]$Value)
    $Value | ConvertTo-Json -Depth 16 -Compress
}

function Resolve-InstancePath {
    param(
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Relative,
        [Parameter(Mandatory = $true)][string]$Field
    )
    if ([string]::IsNullOrWhiteSpace($Relative) -or [System.IO.Path]::IsPathRooted($Relative)) {
        throw "$Field must be a relative path inside the instance"
    }
    $rootFull = [System.IO.Path]::GetFullPath($Root).TrimEnd('\', '/')
    $candidate = [System.IO.Path]::GetFullPath((Join-Path $rootFull $Relative))
    $prefix = $rootFull + [System.IO.Path]::DirectorySeparatorChar
    if (-not $candidate.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "$Field escapes InstanceRoot"
    }
    return $candidate
}

function Resolve-RuntimeDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Value,
        [Parameter(Mandatory = $true)][string]$Field
    )
    if ([string]::IsNullOrWhiteSpace($Value)) {
        throw "$Field cannot be empty"
    }
    if ([System.IO.Path]::IsPathRooted($Value)) {
        return [System.IO.Path]::GetFullPath($Value)
    }
    return Resolve-InstancePath -Root $Root -Relative $Value -Field $Field
}

function Find-Tool {
    param([Parameter(Mandatory = $true)][string]$Name)
    if ([string]::IsNullOrWhiteSpace($Name)) {
        return $null
    }
    $command = Get-Command -Name $Name -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandType -eq 'Application' -or $_.CommandType -eq 'ExternalScript' } |
        Select-Object -First 1
    return $command
}

function Get-ArtifactEntry {
    param([Parameter(Mandatory = $true)][string]$NodeModules)
    $packageJson = Join-Path $NodeModules '@oai\artifact-tool\package.json'
    if (-not [System.IO.File]::Exists($packageJson)) {
        return $null
    }
    try {
        $metadata = Get-Content -LiteralPath $packageJson -Raw -Encoding UTF8 | ConvertFrom-Json
        $export = $metadata.exports.'.'
    }
    catch {
        return $null
    }
    if (-not ($export -is [string]) -or [string]::IsNullOrWhiteSpace($export)) {
        return $null
    }
    $entry = Join-Path (Split-Path -Parent $packageJson) $export
    if (-not [System.IO.File]::Exists($entry)) {
        return $null
    }
    return [System.IO.Path]::GetFullPath($entry)
}

try {
    # Doctor imports validation modules too; never write bytecode into the deployed app.
    $env:PYTHONUTF8 = '1'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    if ([string]::IsNullOrWhiteSpace($InstanceRoot)) {
        $InstanceRoot = Split-Path -Parent $PSScriptRoot
    }
    $root = [System.IO.Path]::GetFullPath($InstanceRoot).TrimEnd('\', '/')
    $configPath = Join-Path $root 'instance.json'
    if (-not [System.IO.File]::Exists($configPath)) {
        throw "Instance configuration missing: $configPath"
    }
    try {
        $config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    }
    catch {
        throw "instance.json is not valid JSON: $configPath"
    }
    if ($config.schema_version -ne 2 -or $config.platform -ne 'windows-native') {
        throw 'instance.json must use schema_version=2 and platform=windows-native'
    }

    # Lifecycle observation and drain/recovery stay available when the task
    # assignment, workbook runtime, toolchain, or credentials need maintenance.
    $managementActions = @('mode', 'status', 'stop', 'finish-run')
    if ($Action -in $managementActions) {
        $python = Find-Tool -Name 'python'
        if ($null -eq $python) {
            throw "python is required for Action $Action"
        }
        $factory = Resolve-InstancePath -Root $root -Relative ([string]$config.files.factory) -Field 'files.factory'
        if (-not [System.IO.File]::Exists($factory)) {
            throw "Instance management entry missing: $factory"
        }
        $pythonArguments = @($factory, 'instance', '--root', $root, $Action)
        if ($Action -eq 'finish-run') {
            if ([string]::IsNullOrWhiteSpace($Summary)) {
                throw 'finish-run requires -Summary PATH'
            }
            $summaryPath = [System.IO.Path]::GetFullPath($Summary)
            if (-not [System.IO.File]::Exists($summaryPath)) {
                throw "Run summary does not exist: $summaryPath"
            }
            $pythonArguments += @('--summary', $summaryPath)
        }
        $pythonArguments += $Arguments
        Push-Location (Split-Path -Parent $factory)
        try {
            & $python.Source @pythonArguments
            $exitCode = $LASTEXITCODE
        }
        finally {
            Pop-Location
        }
        if ($null -eq $exitCode) { $exitCode = 2 }
        exit $exitCode
    }
    $resolvedPaths = [ordered]@{}
    foreach ($name in @('assignment_root', 'state_root', 'source_root', 'work_root', 'cache_root', 'temp_root', 'delivery_root')) {
        $relative = [string]$config.paths.$name
        $resolved = Resolve-InstancePath -Root $root -Relative $relative -Field ('paths.' + $name)
        if (-not [System.IO.Directory]::Exists($resolved)) {
            throw "Instance directory missing: $name"
        }
        $resolvedPaths[$name] = $resolved
    }
    $pathValues = @($resolvedPaths.Values | ForEach-Object { ([string]$_).TrimEnd('\', '/') })
    if (($pathValues | Select-Object -Unique).Count -ne 7) {
        throw 'The seven runtime directories must be distinct'
    }
    for ($left = 0; $left -lt $pathValues.Count; $left += 1) {
        for ($right = $left + 1; $right -lt $pathValues.Count; $right += 1) {
            $leftPrefix = $pathValues[$left] + [System.IO.Path]::DirectorySeparatorChar
            $rightPrefix = $pathValues[$right] + [System.IO.Path]::DirectorySeparatorChar
            if (
                $pathValues[$right].StartsWith($leftPrefix, [System.StringComparison]::OrdinalIgnoreCase) -or
                $pathValues[$left].StartsWith($rightPrefix, [System.StringComparison]::OrdinalIgnoreCase)
            ) {
                throw 'The seven runtime directories cannot be nested'
            }
        }
    }

    $factory = Resolve-InstancePath -Root $root -Relative ([string]$config.files.factory) -Field 'files.factory'
    $policy = Resolve-InstancePath -Root $root -Relative ([string]$config.files.policy) -Field 'files.policy'
    $windowsPolicy = Resolve-InstancePath -Root $root -Relative ([string]$config.files.windows_candidate_policy) -Field 'files.windows_candidate_policy'
    $modelCatalog = Resolve-InstancePath -Root $root -Relative 'app\config\codex-model-catalog.json' -Field 'Codex model catalog'
    $assignmentsFile = Resolve-InstancePath -Root $root -Relative ([string]$config.files.assignments) -Field 'files.assignments'
    $deliveryTemplate = Resolve-InstancePath -Root $root -Relative ([string]$config.files.delivery_template) -Field 'files.delivery_template'
    $deliveryBuilder = Resolve-InstancePath -Root $root -Relative ([string]$config.files.delivery_builder) -Field 'files.delivery_builder'
    foreach ($requiredFile in @($factory, $policy, $windowsPolicy, $modelCatalog, $assignmentsFile, $deliveryTemplate, $deliveryBuilder)) {
        if (-not [System.IO.File]::Exists($requiredFile)) {
            throw "Required instance file missing: $requiredFile"
        }
    }
    if ((Get-Item -LiteralPath $assignmentsFile).Length -eq 0 -or (Get-Item -LiteralPath $deliveryTemplate).Length -eq 0) {
        throw 'Assignment and delivery template must be non-empty files'
    }
    $expectedAssignmentSha = [string]$config.files.assignments_sha256
    if ($expectedAssignmentSha -notmatch '^[0-9a-f]{64}$') {
        throw 'files.assignments_sha256 is missing or invalid'
    }
    $actualAssignmentSha = (Get-FileHash -LiteralPath $assignmentsFile -Algorithm SHA256).Hash.ToLowerInvariant()
    $assignmentShaValid = $actualAssignmentSha -ceq $expectedAssignmentSha
    $modelCatalogValid = $false
    try {
        $modelCatalogValue = Get-Content -LiteralPath $modelCatalog -Raw -Encoding UTF8 | ConvertFrom-Json
        $solverModels = @($modelCatalogValue.models | Where-Object { $_.slug -eq 'model_hub/glm-52-coding' })
        $modelCatalogValid = $solverModels.Count -eq 1 -and $solverModels[0].apply_patch_tool_type -eq 'freeform'
    }
    catch {
        $modelCatalogValid = $false
    }
    if ([string]::IsNullOrWhiteSpace([string]$config.publication.remote)) {
        throw 'publication.remote cannot be empty'
    }
    $cliProfileRoot = Resolve-InstancePath -Root $root -Relative 'cli-profile' -Field 'cli_profile_root'
    $codexHome = Resolve-InstancePath -Root $root -Relative 'cli-profile\.codex' -Field 'codex_home'
    $codexConfig = Join-Path $codexHome 'config.toml'
    $codexConfigText = if ([System.IO.File]::Exists($codexConfig)) { Get-Content -LiteralPath $codexConfig -Raw -Encoding UTF8 } else { '' }
    $requiredIsolationLines = @(
        'include_apps_instructions = false',
        'include_collaboration_mode_instructions = false',
        '[skills]',
        'include_instructions = false',
        '[skills.bundled]',
        '[orchestrator.skills]',
        '[orchestrator.mcp]',
        'enabled = false'
    )
    $profileIsolationValid = (
        [System.IO.Directory]::Exists($cliProfileRoot) -and
        [System.IO.Directory]::Exists($codexHome) -and
        [System.IO.File]::Exists($codexConfig) -and
        (@($requiredIsolationLines | Where-Object { -not $codexConfigText.Contains($_) }).Count -eq 0) -and
        -not [System.IO.Directory]::Exists((Join-Path $codexHome 'skills')) -and
        -not [System.IO.Directory]::Exists((Join-Path $cliProfileRoot '.agents'))
    )

    $artifactModules = Resolve-RuntimeDirectory -Root $root -Value ([string]$config.runtime.artifact_tool_node_modules) -Field 'runtime.artifact_tool_node_modules'
    $artifactEntry = Get-ArtifactEntry -NodeModules $artifactModules
    $node = Find-Tool -Name ([string]$config.runtime.node_executable)
    $toolStatus = [ordered]@{}
    $allToolsPresent = $true
    foreach ($toolName in @('python', 'git', 'go', 'docker', 'codex')) {
        $present = $null -ne (Find-Tool -Name $toolName)
        $toolStatus[$toolName] = [ordered]@{ present = $present }
        if (-not $present) {
            $allToolsPresent = $false
        }
    }
    $nodePresent = $null -ne $node
    $toolStatus['node'] = [ordered]@{ present = $nodePresent }
    if (-not $nodePresent) {
        $allToolsPresent = $false
    }

    $artifactResolvable = $false
    if ($nodePresent -and $null -ne $artifactEntry) {
        $probeCode = "const {pathToFileURL}=require('url'); import(pathToFileURL(process.argv[1]).href).then(()=>process.exit(0)).catch(()=>process.exit(7));"
        $previousPreference = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $null = & $node.Source -e $probeCode $artifactEntry 2>&1
            $artifactResolvable = $LASTEXITCODE -eq 0
        }
        finally {
            $ErrorActionPreference = $previousPreference
        }
    }

    $python = Find-Tool -Name 'python'
    $assignmentValid = $false
    if ($null -ne $python -and $assignmentShaValid) {
        $validationCode = "import sys; from pathlib import Path; root=Path(sys.argv[1]); sys.path.insert(0,str(root/'app')); from production_v2.instance import load_instance; from production_v2.assignment import load_assignment; from production_v2.lifecycle import InstanceLifecycle; config=load_instance(root); load_assignment(config.assignment_file, expected_controller=config.instance_id, expected_sha256=config.assignment_sha256); InstanceLifecycle(root,instance_id=config.instance_id,assignment_sha256=config.assignment_sha256).status(verify_application=False)"
        $previousPreference = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $null = & $python.Source -c $validationCode $root 2>&1
            $assignmentValid = $LASTEXITCODE -eq 0
        }
        finally {
            $ErrorActionPreference = $previousPreference
        }
    }

    $credentialName = [string]$config.credentials.cli_environment_variable
    if ($credentialName -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') {
        throw 'Credential environment variable name is invalid'
    }
    $credentialValue = [Environment]::GetEnvironmentVariable($credentialName, 'Process')
    $credentialPresent = -not [string]::IsNullOrWhiteSpace($credentialValue)

    $lifecycleIntegrity = $false
    if ($null -ne $python -and $assignmentValid) {
        $integrityCode = "import sys; from pathlib import Path; root=Path(sys.argv[1]); sys.path.insert(0,str(root/'app')); from production_v2.instance import load_instance; from production_v2.lifecycle import InstanceLifecycle; config=load_instance(root); InstanceLifecycle(root,instance_id=config.instance_id,assignment_sha256=config.assignment_sha256).status()"
        $previousPreference = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $null = & $python.Source -B -c $integrityCode $root 2>&1
            $lifecycleIntegrity = $LASTEXITCODE -eq 0
        }
        finally {
            $ErrorActionPreference = $previousPreference
        }
    }

    $doctor = [ordered]@{
        ok = ($allToolsPresent -and $credentialPresent -and $assignmentShaValid -and $assignmentValid -and $artifactResolvable -and $lifecycleIntegrity -and $modelCatalogValid -and $profileIsolationValid)
        instance_id = [string]$config.instance_id
        platform = 'windows-native'
        tools = $toolStatus
        credential = [ordered]@{
            environment_variable = $credentialName
            present = $credentialPresent
        }
        checks = [ordered]@{
            assignment_sha256 = $assignmentShaValid
            assignment_valid = $assignmentValid
            delivery_template = $true
            delivery_builder = $true
            artifact_tool_resolvable = $artifactResolvable
            lifecycle_integrity = $lifecycleIntegrity
            codex_model_catalog = $modelCatalogValid
            codex_profile_isolation = $profileIsolationValid
        }
        paths = [ordered]@{
            independent = $true
            count = 8
        }
    }

    if ($Action -eq 'doctor') {
        Write-CompactJson $doctor
        if ($doctor.ok) { exit 0 } else { exit 2 }
    }
    if (-not $doctor.ok) {
        Write-CompactJson $doctor
        exit 2
    }
    if ($null -eq $python) {
        throw "python is required for Action $Action"
    }

    # Cache, temp, control state and the Codex CLI profile stay in this instance.
    # The Task Agent must never inherit the desktop Codex profile, sessions or Skills.
    if (-not $profileIsolationValid) {
        throw 'Isolated Codex CLI profile is incomplete'
    }
    foreach ($forbidden in @((Join-Path $codexHome 'skills'), (Join-Path $cliProfileRoot '.agents'))) {
        if ([System.IO.Directory]::Exists($forbidden) -or [System.IO.File]::Exists($forbidden)) {
            throw "Isolated Codex CLI profile must not contain Skills: $forbidden"
        }
    }
    $controllerCodexHome = if (-not [string]::IsNullOrWhiteSpace($env:CODEX_HOME)) {
        [System.IO.Path]::GetFullPath($env:CODEX_HOME)
    } elseif (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        Join-Path ([System.IO.Path]::GetFullPath($env:USERPROFILE)) '.codex'
    } else {
        $null
    }
    if ($null -ne $controllerCodexHome -and -not $controllerCodexHome.Equals($codexHome, [System.StringComparison]::OrdinalIgnoreCase)) {
        $env:GO_FACTORY_CONTROLLER_CODEX_HOME = $controllerCodexHome
    } else {
        Remove-Item Env:GO_FACTORY_CONTROLLER_CODEX_HOME -ErrorAction SilentlyContinue
    }
    $env:CODEX_HOME = $codexHome
    $env:USERPROFILE = $cliProfileRoot
    $env:HOME = $cliProfileRoot
    $env:HOMEDRIVE = [System.IO.Path]::GetPathRoot($cliProfileRoot).TrimEnd('\')
    $env:HOMEPATH = $cliProfileRoot.Substring($env:HOMEDRIVE.Length)
    $env:APPDATA = Join-Path $cliProfileRoot 'AppData\Roaming'
    $env:LOCALAPPDATA = Join-Path $cliProfileRoot 'AppData\Local'
    foreach ($profileDirectory in @($env:APPDATA, $env:LOCALAPPDATA, (Join-Path $codexHome 'sessions'))) {
        [System.IO.Directory]::CreateDirectory($profileDirectory) | Out-Null
    }
    $env:GO_FACTORY_INSTANCE_ROOT = $root
    $env:GO_FACTORY_INSTANCE_CONFIG = $configPath
    $env:GO_FACTORY_ASSIGNMENT_ROOT = [string]$resolvedPaths.assignment_root
    $env:GO_FACTORY_STATE_ROOT = [string]$resolvedPaths.state_root
    $env:GO_FACTORY_SOURCE_ROOT = [string]$resolvedPaths.source_root
    $env:GO_FACTORY_WORK_ROOT = [string]$resolvedPaths.work_root
    $env:GO_FACTORY_CACHE_ROOT = [string]$resolvedPaths.cache_root
    $env:GO_FACTORY_TEMP_ROOT = [string]$resolvedPaths.temp_root
    $env:GO_FACTORY_DELIVERY_ROOT = [string]$resolvedPaths.delivery_root
    $env:GO_FACTORY_ASSIGNMENTS_FILE = $assignmentsFile
    $env:GO_FACTORY_ASSIGNMENTS_SHA256 = $expectedAssignmentSha
    $env:GO_FACTORY_PUBLICATION_REMOTE = [string]$config.publication.remote
    $env:GO_FACTORY_DELIVERY_TEMPLATE = $deliveryTemplate
    $env:GO_FACTORY_DELIVERY_BUILDER = $deliveryBuilder
    $env:GO_FACTORY_NODE_MODULES = $artifactModules
    $env:GOCACHE = Join-Path ([string]$resolvedPaths.cache_root) 'go-build'
    $env:GOMODCACHE = Join-Path ([string]$resolvedPaths.cache_root) 'go-mod'
    $env:TEMP = [string]$resolvedPaths.temp_root
    $env:TMP = [string]$resolvedPaths.temp_root
    $env:PYTHONUTF8 = '1'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    foreach ($runtimeDirectory in @($env:GOCACHE, $env:GOMODCACHE)) {
        [System.IO.Directory]::CreateDirectory($runtimeDirectory) | Out-Null
    }

    $pythonArguments = @($factory, '--policy', $policy)
    switch ($Action) {
        'policy' {
            $pythonArguments += @('policy') + $Arguments
        }
        'begin-run' {
            $pythonArguments += @('instance', '--root', $root, 'begin-run') + $Arguments
        }
        'attention' {
            $pythonArguments += @('instance', '--root', $root, 'attention') + $Arguments
        }
        'wake' {
            $pythonArguments += @('instance', '--root', $root, 'wake') + $Arguments
        }
        'worker-once' {
            # wake is one bounded tick; worker-loop is the persistent instance loop.
            $pythonArguments += @('instance', '--root', $root, 'wake') + $Arguments
        }
        'worker-loop' {
            $pythonArguments += @('instance', '--root', $root, 'worker-loop') + $Arguments
        }
        'decide' {
            $pythonArguments += @('instance', '--root', $root, 'decide') + $Arguments
        }
        'authorize-new-attempt' {
            $pythonArguments += @('instance', '--root', $root, 'authorize-new-attempt') + $Arguments
        }
        default {
            throw "Unknown Action: $Action"
        }
    }

    Push-Location (Split-Path -Parent $factory)
    try {
        & $python.Source @pythonArguments
        $exitCode = $LASTEXITCODE
    }
    finally {
        Pop-Location
    }
    if ($null -eq $exitCode) {
        $exitCode = 2
    }
    exit $exitCode
}
catch {
    [Console]::Error.WriteLine('run-v2-windows: ' + $_.Exception.Message)
    exit 2
}
