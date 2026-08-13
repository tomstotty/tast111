[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$InstanceRoot,

    [string]$SourceRoot
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-AbsolutePath {
    param([Parameter(Mandatory = $true)][string]$Path)
    return [System.IO.Path]::GetFullPath($Path)
}

function Assert-OrdinaryDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Description
    )
    if (-not [System.IO.Directory]::Exists($Path)) {
        throw "$Description does not exist: $Path"
    }
    $item = Get-Item -LiteralPath $Path -Force
    if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "$Description cannot be a link or reparse point: $Path"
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
        throw "$Description must be a JSON object: $Path"
    }
    return $value
}

function Copy-RequiredFile {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination
    )
    if (-not [System.IO.File]::Exists($Source)) {
        throw "Required update file missing: $Source"
    }
    $sourceItem = Get-Item -LiteralPath $Source -Force
    if (($sourceItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Update files must be ordinary files: $Source"
    }
    [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($Destination)) | Out-Null
    [System.IO.File]::Copy($Source, $Destination, $false)
}

function Write-Utf8Text {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Text
    )
    [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($Path)) | Out-Null
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Text, $encoding)
}

function Copy-FilteredTree {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination
    )
    Assert-OrdinaryDirectory -Path $Source -Description 'Required update directory'
    $sourceFull = (Get-Item -LiteralPath $Source -Force).FullName.TrimEnd('\', '/')
    [System.IO.Directory]::CreateDirectory($Destination) | Out-Null
    foreach ($item in Get-ChildItem -LiteralPath $sourceFull -Recurse -Force) {
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Update payload cannot contain links or reparse points: $($item.FullName)"
        }
        if ($item.PSIsContainer) {
            continue
        }
        if ($item.Extension -eq '.pyc' -or $item.FullName -match '[\\/]__pycache__[\\/]') {
            continue
        }
        $relative = $item.FullName.Substring($sourceFull.Length).TrimStart('\', '/')
        $target = Join-Path $Destination $relative
        [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($target)) | Out-Null
        [System.IO.File]::Copy($item.FullName, $target, $false)
    }
}

function Resolve-InsideRoot {
    param(
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Relative,
        [Parameter(Mandatory = $true)][string]$Field
    )
    if ([string]::IsNullOrWhiteSpace($Relative) -or [System.IO.Path]::IsPathRooted($Relative)) {
        throw "$Field must be a relative path inside InstanceRoot"
    }
    $rootFull = [System.IO.Path]::GetFullPath($Root).TrimEnd('\', '/')
    $candidate = [System.IO.Path]::GetFullPath((Join-Path $rootFull $Relative))
    if (-not $candidate.StartsWith($rootFull + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "$Field escapes InstanceRoot"
    }
    return $candidate
}

function Invoke-Mode {
    param(
        [Parameter(Mandatory = $true)][string]$Launcher,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Description
    )
    $powershellExe = Join-Path $PSHOME 'powershell.exe'
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = & $powershellExe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $Launcher -InstanceRoot $Root -Action mode 2>&1
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
    $output = (($lines | ForEach-Object { [string]$_ }) -join [Environment]::NewLine)
    if ($code -ne 0) {
        throw "$Description failed: $output"
    }
    try {
        $value = $output | ConvertFrom-Json
    }
    catch {
        throw "$Description did not return JSON"
    }
    if ($null -eq $value.mode -or $value.mode.mode -ne 'maintenance') {
        $actual = if ($null -eq $value.mode) { 'unknown' } else { [string]$value.mode.mode }
        throw "Instance update requires maintenance mode; current mode is $actual"
    }
    return $value
}

function Enter-WorkerFileLock {
    param([Parameter(Mandatory = $true)][string]$Path)
    try {
        # This is the same path used by production_v2.worker. FileShare.None
        # conflicts with an active worker handle and also prevents begin-run or
        # another worker from opening the file until the update transaction ends.
        return [System.IO.File]::Open(
            $Path,
            [System.IO.FileMode]::OpenOrCreate,
            [System.IO.FileAccess]::ReadWrite,
            [System.IO.FileShare]::None
        )
    }
    catch {
        throw "Cannot acquire the instance worker lock immediately: $Path"
    }
}

function Remove-TemporaryDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Parent,
        [Parameter(Mandatory = $true)][string]$InstanceName,
        [Parameter(Mandatory = $true)][ValidateSet('staging', 'backup')][string]$Kind
    )
    if (-not [System.IO.Directory]::Exists($Path)) {
        return
    }
    $resolved = [System.IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
    $resolvedParent = [System.IO.Path]::GetDirectoryName($resolved)
    $leaf = [System.IO.Path]::GetFileName($resolved)
    $expected = '^\.' + [regex]::Escape($InstanceName) + '\.update-' + $Kind + '-[0-9a-f]{32}$'
    if (-not $resolvedParent.Equals([System.IO.Path]::GetFullPath($Parent).TrimEnd('\', '/'), [System.StringComparison]::OrdinalIgnoreCase) -or $leaf -notmatch $expected) {
        throw "Refusing to remove unexpected update directory: $resolved"
    }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

function Get-PreservedHashes {
    param(
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)]$Config
    )
    $paths = [ordered]@{
        instance = (Join-Path $Root 'instance.json')
        assignment = (Resolve-InsideRoot -Root $Root -Relative ([string]$Config.files.assignments) -Field 'files.assignments')
        lifecycle = (Join-Path $Root 'state\lifecycle\instance-mode.json')
        delivery_template = (Resolve-InsideRoot -Root $Root -Relative ([string]$Config.files.delivery_template) -Field 'files.delivery_template')
    }
    $hashes = [ordered]@{}
    foreach ($name in $paths.Keys) {
        $path = [string]$paths[$name]
        if (-not [System.IO.File]::Exists($path)) {
            throw "Preserved instance file missing: $path"
        }
        $hashes[$name] = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant()
    }
    return $hashes
}

$stageRoot = $null
$backupRoot = $null
$workerLock = $null
$transactionCommitted = $false
try {
    if ([string]::IsNullOrWhiteSpace($SourceRoot)) {
        $SourceRoot = Split-Path -Parent $PSScriptRoot
    }
    $source = Get-AbsolutePath $SourceRoot
    $instance = Get-AbsolutePath $InstanceRoot
    Assert-OrdinaryDirectory -Path $source -Description 'SourceRoot'
    Assert-OrdinaryDirectory -Path $instance -Description 'InstanceRoot'
    Assert-OrdinaryDirectory -Path (Join-Path $instance 'app') -Description 'Installed app directory'
    Assert-OrdinaryDirectory -Path (Join-Path $instance 'bin') -Description 'Installed bin directory'

    $instanceName = [System.IO.Path]::GetFileName($instance.TrimEnd('\', '/'))
    $instanceParent = [System.IO.Path]::GetDirectoryName($instance.TrimEnd('\', '/'))
    if ([string]::IsNullOrWhiteSpace($instanceName) -or [string]::IsNullOrWhiteSpace($instanceParent)) {
        throw 'InstanceRoot cannot be a volume root'
    }

    $currentLauncher = Join-Path $instance 'bin\run-v2-windows.ps1'
    if (-not [System.IO.File]::Exists($currentLauncher)) {
        throw "Installed launcher missing: $currentLauncher"
    }
    $beforeMode = Invoke-Mode -Launcher $currentLauncher -Root $instance -Description 'Maintenance state check'
    $instanceConfig = Read-JsonObject -Path (Join-Path $instance 'instance.json') -Description 'instance.json'
    if ($instanceConfig.schema_version -ne 2 -or $instanceConfig.platform -ne 'windows-native') {
        throw 'instance.json must use schema_version=2 and platform=windows-native'
    }
    $preservedBefore = Get-PreservedHashes -Root $instance -Config $instanceConfig

    $requiredSkills = @(
        'go-data-factory-controller',
        'go-repository-task-author',
        'go-trajectory-review',
        'go-task-acceptance'
    )
    $requiredFiles = @(
        (Join-Path $source 'factory_v2.py'),
        (Join-Path $source 'production_v2\windows_native.py'),
        (Join-Path $source 'config\production-v2.json'),
        (Join-Path $source 'config\windows-candidate-policy.json'),
        (Join-Path $source 'config\windows-offline-authoring-policy.json'),
        (Join-Path $source 'config\codex-model-catalog.json'),
        (Join-Path $source 'tools\build_delivery_workbooks_v2.mjs'),
        (Join-Path $source 'deploy\run-v2-windows.ps1'),
        (Join-Path $source 'deploy\update-v2-windows.ps1')
    )
    foreach ($skillName in $requiredSkills) {
        $requiredFiles += (Join-Path $source ('.agents\skills\' + $skillName + '\SKILL.md'))
    }
    foreach ($required in $requiredFiles) {
        if (-not [System.IO.File]::Exists($required)) {
            throw "Windows v2 update is missing required file: $required"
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
    if ($candidatePolicy.target_os -ne 'windows' -or $candidatePolicy.fail_closed -ne $true -or $candidatePolicy.windows_test.required_count -ne 2) {
        throw 'Windows candidate policy must target Windows, fail closed and use count=2'
    }
    $authoringPolicy = Read-JsonObject -Path (Join-Path $source 'config\windows-offline-authoring-policy.json') -Description 'Windows offline authoring policy'
    if ($authoringPolicy.kind -ne 'windows_offline_authoring_policy' -or $authoringPolicy.target_os -ne 'windows') {
        throw 'Windows offline authoring policy has an unexpected kind or target_os'
    }
    $modelCatalog = Read-JsonObject -Path (Join-Path $source 'config\codex-model-catalog.json') -Description 'Codex model catalog'
    $solverModel = @($modelCatalog.models | Where-Object { $_.slug -eq 'model_hub/glm-52-coding' })
    if ($solverModel.Count -ne 1 -or $solverModel[0].apply_patch_tool_type -ne 'freeform') {
        throw 'Codex model catalog must expose one GLM coding model with the native apply_patch tool'
    }

    $stageRoot = Join-Path $instanceParent ('.' + $instanceName + '.update-staging-' + [Guid]::NewGuid().ToString('N'))
    $backupRoot = Join-Path $instanceParent ('.' + $instanceName + '.update-backup-' + [Guid]::NewGuid().ToString('N'))
    [System.IO.Directory]::CreateDirectory($stageRoot) | Out-Null

    $candidateApp = Join-Path $stageRoot 'app'
    $candidateBin = Join-Path $stageRoot 'bin'
    [System.IO.Directory]::CreateDirectory($candidateApp) | Out-Null
    [System.IO.Directory]::CreateDirectory($candidateBin) | Out-Null
    Copy-RequiredFile -Source (Join-Path $source 'factory_v2.py') -Destination (Join-Path $candidateApp 'factory_v2.py')
    Copy-FilteredTree -Source (Join-Path $source 'production_v2') -Destination (Join-Path $candidateApp 'production_v2')
    Copy-RequiredFile -Source (Join-Path $source 'config\production-v2.json') -Destination (Join-Path $candidateApp 'config\production-v2.json')
    Copy-RequiredFile -Source (Join-Path $source 'config\windows-candidate-policy.json') -Destination (Join-Path $candidateApp 'config\windows-candidate-policy.json')
    Copy-RequiredFile -Source (Join-Path $source 'config\windows-offline-authoring-policy.json') -Destination (Join-Path $candidateApp 'config\windows-offline-authoring-policy.json')
    Copy-RequiredFile -Source (Join-Path $source 'config\codex-model-catalog.json') -Destination (Join-Path $candidateApp 'config\codex-model-catalog.json')
    Copy-RequiredFile -Source (Join-Path $source 'tools\build_delivery_workbooks_v2.mjs') -Destination (Join-Path $candidateApp 'tools\build_delivery_workbooks_v2.mjs')
    foreach ($skillName in $requiredSkills) {
        Copy-FilteredTree -Source (Join-Path $source ('.agents\skills\' + $skillName)) -Destination (Join-Path $candidateApp ('.agents\skills\' + $skillName))
    }
    Copy-RequiredFile -Source (Join-Path $source 'deploy\run-v2-windows.ps1') -Destination (Join-Path $candidateBin 'run-v2-windows.ps1')
    Copy-RequiredFile -Source (Join-Path $source 'deploy\update-v2-windows.ps1') -Destination (Join-Path $candidateBin 'update-v2-windows.ps1')

    # Build a disposable instance shell around the staged release.  This exercises
    # the new launcher, imports, policies, assignment binding and lifecycle reader
    # without touching the installed instance.
    Copy-RequiredFile -Source (Join-Path $instance 'instance.json') -Destination (Join-Path $stageRoot 'instance.json')
    Copy-FilteredTree -Source (Join-Path $instance 'assignment') -Destination (Join-Path $stageRoot 'assignment')
    Copy-FilteredTree -Source (Join-Path $instance 'config') -Destination (Join-Path $stageRoot 'config')
    Copy-FilteredTree -Source (Join-Path $instance 'state\lifecycle') -Destination (Join-Path $stageRoot 'state\lifecycle')
    foreach ($relative in @('source', 'work', 'cache', 'temp', 'delivery', 'state\workflows')) {
        [System.IO.Directory]::CreateDirectory((Join-Path $stageRoot $relative)) | Out-Null
    }
    $existingCliProfile = Join-Path $instance 'cli-profile'
    $candidateCliProfile = Join-Path $stageRoot 'cli-profile'
    $candidateCodexHome = Join-Path $candidateCliProfile '.codex'
    if ([System.IO.Directory]::Exists($existingCliProfile)) {
        Copy-FilteredTree -Source $existingCliProfile -Destination $candidateCliProfile
    }
    [System.IO.Directory]::CreateDirectory((Join-Path $candidateCodexHome 'sessions')) | Out-Null
    $credentialName = [string]$instanceConfig.credentials.cli_environment_variable
    if ($credentialName -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') {
        throw 'Existing instance CLI credential environment variable is invalid'
    }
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
env_key = "$credentialName"

[features]
js_repl = false
plugins = false
apps = false
remote_plugin = false
skill_search = false
skill_mcp_dependency_install = false
"@
    Write-Utf8Text -Path (Join-Path $candidateCodexHome 'config.toml') -Text ($minimalCodexConfig.Trim() + [Environment]::NewLine)
    if ([System.IO.Directory]::Exists((Join-Path $candidateCodexHome 'skills')) -or [System.IO.Directory]::Exists((Join-Path $candidateCliProfile '.agents'))) {
        throw 'Existing isolated Codex profile contains forbidden Skills'
    }

    # Parse both scripts before execution so syntax failures stay outside the
    # installed app/bin transaction.
    foreach ($scriptPath in @((Join-Path $candidateBin 'run-v2-windows.ps1'), (Join-Path $candidateBin 'update-v2-windows.ps1'))) {
        $null = [scriptblock]::Create((Get-Content -LiteralPath $scriptPath -Raw -Encoding UTF8))
    }
    $candidateMode = Invoke-Mode -Launcher (Join-Path $candidateBin 'run-v2-windows.ps1') -Root $stageRoot -Description 'Staged release validation'

    # Staging stays outside the lock. The commit boundary starts only after the
    # same instance lock used by begin-run and worker ticks is held, followed by
    # a second maintenance check while that lock remains held.
    $workerLock = Enter-WorkerFileLock -Path (Join-Path $instance '.worker.lock')
    try {
        $null = Invoke-Mode -Launcher $currentLauncher -Root $instance -Description 'Locked maintenance state check'
        $preservedAtCommit = Get-PreservedHashes -Root $instance -Config $instanceConfig
        foreach ($name in $preservedBefore.Keys) {
            if ([string]$preservedAtCommit[$name] -cne [string]$preservedBefore[$name]) {
                throw "Instance state changed while the release was staged: $name"
            }
        }

        $oldAppMoved = $false
        $newAppMoved = $false
        $oldBinMoved = $false
        $newBinMoved = $false
        $newProfileMoved = $false
        $oldProfileMoved = $false
        [System.IO.Directory]::CreateDirectory($backupRoot) | Out-Null
        try {
            [System.IO.Directory]::Move((Join-Path $instance 'app'), (Join-Path $backupRoot 'app'))
            $oldAppMoved = $true
            [System.IO.Directory]::Move((Join-Path $stageRoot 'app'), (Join-Path $instance 'app'))
            $newAppMoved = $true
            [System.IO.Directory]::Move((Join-Path $instance 'bin'), (Join-Path $backupRoot 'bin'))
            $oldBinMoved = $true
            [System.IO.Directory]::Move((Join-Path $stageRoot 'bin'), (Join-Path $instance 'bin'))
            $newBinMoved = $true
            if ([System.IO.Directory]::Exists((Join-Path $instance 'cli-profile'))) {
                [System.IO.Directory]::Move((Join-Path $instance 'cli-profile'), (Join-Path $backupRoot 'cli-profile'))
                $oldProfileMoved = $true
            }
            [System.IO.Directory]::Move((Join-Path $stageRoot 'cli-profile'), (Join-Path $instance 'cli-profile'))
            $newProfileMoved = $true

            $afterMode = Invoke-Mode -Launcher (Join-Path $instance 'bin\run-v2-windows.ps1') -Root $instance -Description 'Updated release validation'
            $preservedAfter = Get-PreservedHashes -Root $instance -Config $instanceConfig
            foreach ($name in $preservedBefore.Keys) {
                if ([string]$preservedAfter[$name] -cne [string]$preservedBefore[$name]) {
                    throw "Preserved instance file changed during update: $name"
                }
            }
            $transactionCommitted = $true
        }
        catch {
            $updateError = $_.Exception.Message
            $rollbackErrors = @()
            foreach ($operation in @(
                [pscustomobject]@{ Applied = $newProfileMoved; Source = (Join-Path $instance 'cli-profile'); Destination = (Join-Path $stageRoot 'cli-profile') },
                [pscustomobject]@{ Applied = $oldProfileMoved; Source = (Join-Path $backupRoot 'cli-profile'); Destination = (Join-Path $instance 'cli-profile') },
                [pscustomobject]@{ Applied = $newBinMoved; Source = (Join-Path $instance 'bin'); Destination = (Join-Path $stageRoot 'bin') },
                [pscustomobject]@{ Applied = $oldBinMoved; Source = (Join-Path $backupRoot 'bin'); Destination = (Join-Path $instance 'bin') },
                [pscustomobject]@{ Applied = $newAppMoved; Source = (Join-Path $instance 'app'); Destination = (Join-Path $stageRoot 'app') },
                [pscustomobject]@{ Applied = $oldAppMoved; Source = (Join-Path $backupRoot 'app'); Destination = (Join-Path $instance 'app') }
            )) {
                if (-not $operation.Applied) { continue }
                try {
                    if ([System.IO.Directory]::Exists($operation.Source)) {
                        [System.IO.Directory]::Move($operation.Source, $operation.Destination)
                    }
                }
                catch {
                    $rollbackErrors += $_.Exception.Message
                }
            }
            if ($rollbackErrors.Count -gt 0) {
                throw ("Update failed: $updateError. Rollback requires recovery from $backupRoot. " + ($rollbackErrors -join ' | '))
            }
            throw "Update failed and the previous app/bin were restored: $updateError"
        }
    }
    finally {
        if ($null -ne $workerLock) {
            $workerLock.Dispose()
            $workerLock = $null
        }
    }

    # The transaction is committed only after the new launcher reports the same
    # maintenance lifecycle and preserved identity files remain byte-identical.
    Remove-TemporaryDirectory -Path $backupRoot -Parent $instanceParent -InstanceName $instanceName -Kind 'backup'
    $backupRoot = $null
    Remove-TemporaryDirectory -Path $stageRoot -Parent $instanceParent -InstanceName $instanceName -Kind 'staging'
    $stageRoot = $null

    [ordered]@{
        ok = $true
        instance_id = [string]$instanceConfig.instance_id
        instance_root = $instance
        mode = 'maintenance'
        previous_application_sha256 = [string]$beforeMode.mode.current_application_sha256
        application_sha256 = [string]$afterMode.mode.current_application_sha256
        staged_application_sha256 = [string]$candidateMode.mode.current_application_sha256
        preserved = @('instance.json', 'assignment', 'state', 'source', 'work', 'cache', 'temp', 'delivery', 'config')
        created = @('cli-profile')
    } | ConvertTo-Json -Depth 8
    exit 0
}
catch {
    if ($null -ne $workerLock) {
        $workerLock.Dispose()
        $workerLock = $null
    }
    if (-not $transactionCommitted) {
        if ($null -ne $stageRoot -and [System.IO.Directory]::Exists($stageRoot)) {
            try { Remove-TemporaryDirectory -Path $stageRoot -Parent $instanceParent -InstanceName $instanceName -Kind 'staging' } catch { }
        }
        # A remaining backup means rollback could not prove recovery.  Keep it as
        # the explicit recovery source instead of deleting the previous release.
        if ($null -ne $backupRoot -and [System.IO.Directory]::Exists($backupRoot)) {
            $backupHasRelease = [System.IO.Directory]::Exists((Join-Path $backupRoot 'app')) -or [System.IO.Directory]::Exists((Join-Path $backupRoot 'bin'))
            if (-not $backupHasRelease) {
                try { Remove-TemporaryDirectory -Path $backupRoot -Parent $instanceParent -InstanceName $instanceName -Kind 'backup' } catch { }
            }
        }
    }
    [Console]::Error.WriteLine('update-v2-windows: ' + $_.Exception.Message)
    exit 2
}
