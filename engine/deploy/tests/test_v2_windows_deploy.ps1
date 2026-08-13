[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$script:AssertionCount = 0

function Assert-True {
    param([bool]$Condition, [string]$Message)
    $script:AssertionCount += 1
    if (-not $Condition) { throw "Assertion failed: $Message" }
}

function Write-Utf8Text {
    param([string]$Path, [string]$Text)
    [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($Path)) | Out-Null
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Text, $encoding)
}

function Invoke-IsolatedPowerShell {
    param([string]$Script, [string[]]$ScriptArguments)
    $powershellExe = Join-Path $PSHOME 'powershell.exe'
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = & $powershellExe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $Script @ScriptArguments 2>&1
        $code = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $previousPreference }
    [pscustomobject]@{
        ExitCode = $code
        Output = (($lines | ForEach-Object { [string]$_ }) -join [Environment]::NewLine)
    }
}

function New-Assignment {
    param([string]$Path, [string]$Controller, [int]$Sequence)
    $suffix = $Sequence.ToString('000')
    $prompt = ('The current conversion logic returns inconsistent results for boundary values. Inspect the implementation and make valid inputs stable while preserving the existing error behavior for invalid inputs. Handle empty, minimum, and maximum values without changing the public API or unrelated behavior. Keep the implementation portable and review the affected call paths so ordinary and boundary inputs both behave consistently.')
    $value = [ordered]@{
        schema_version = 1
        controller = $Controller
        catalog_sha256 = ('a' * 64)
        task_count = 1
        repositories = @('https://github.com/example/sample')
        tasks = @([ordered]@{
            task_id = "task-$suffix"
            status = 'assigned'
            assigned_controller = $Controller
            repository = 'https://github.com/example/sample'
            base_commit = ('b' * 40)
            fix_commit = ('c' * 40)
            parent_count = 1
            repeat = 2
            task_type = 'bugfix'
            bug_category = 'other'
            title = 'Handle value boundary correctly'
            evidence = [ordered]@{
                windows_compatibility = [ordered]@{ eligible = $true; evidence_sha256 = ('d' * 64) }
                source_attestation = [ordered]@{ test_delta_sha256 = ('e' * 64) }
                task_definition = [ordered]@{
                    sample_id = "bugfix_sample_$suffix"
                    prompt = $prompt
                    gold_root_cause = 'The conversion function reused the ordinary calculation at the boundary and returned an overflowed result.'
                    success_criteria = 'Boundary results and regression pass'
                    expected_source_paths = @('value.go')
                    expected_hidden_test_paths = @('value_test.go')
                    verification = [ordered]@{
                        working_directory = '.'
                        target = @("go test . -run '^TestBoundary$' -count=2")
                        unit = @()
                        integration = @()
                        regression = @('go test ./... -count=2')
                    }
                }
            }
        })
    }
    $json = $value | ConvertTo-Json -Depth 20
    Write-Utf8Text -Path $Path -Text ($json + [Environment]::NewLine)
}

function New-UpdateSourcePayload {
    param(
        [string]$EngineRoot,
        [string]$Destination,
        [string]$Marker,
        [string]$FailOnInstanceName,
        [string]$BeginRunTargetRoot
    )
    [System.IO.Directory]::CreateDirectory($Destination) | Out-Null
    foreach ($relative in @(
        'factory_v2.py',
        'config\production-v2.json',
        'config\windows-candidate-policy.json',
        'config\windows-offline-authoring-policy.json',
        'config\codex-model-catalog.json',
        'tools\build_delivery_workbooks_v2.mjs',
        'deploy\run-v2-windows.ps1',
        'deploy\update-v2-windows.ps1'
    )) {
        $target = Join-Path $Destination $relative
        [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($target)) | Out-Null
        Copy-Item -LiteralPath (Join-Path $EngineRoot $relative) -Destination $target
    }
    Copy-Item -LiteralPath (Join-Path $EngineRoot 'production_v2') -Destination (Join-Path $Destination 'production_v2') -Recurse
    foreach ($skill in @('go-data-factory-controller', 'go-repository-task-author', 'go-trajectory-review', 'go-task-acceptance')) {
        $skillParent = Join-Path $Destination '.agents\skills'
        [System.IO.Directory]::CreateDirectory($skillParent) | Out-Null
        Copy-Item -LiteralPath (Join-Path $EngineRoot ('.agents\skills\' + $skill)) -Destination (Join-Path $skillParent $skill) -Recurse
    }
    Add-Content -LiteralPath (Join-Path $Destination 'production_v2\MEMORY.md') -Value $Marker
    if (-not [string]::IsNullOrWhiteSpace($FailOnInstanceName)) {
        $launcherPath = Join-Path $Destination 'deploy\run-v2-windows.ps1'
        $launcherText = Get-Content -LiteralPath $launcherPath -Raw -Encoding UTF8
        $needle = 'Set-StrictMode -Version Latest'
        $guard = @"
$needle
if (-not [string]::IsNullOrWhiteSpace(`$InstanceRoot)) {
    `$updateProbeLeaf = [System.IO.Path]::GetFileName([System.IO.Path]::GetFullPath(`$InstanceRoot).TrimEnd('\', '/'))
    if (`$Action -eq 'mode' -and `$updateProbeLeaf -eq '$FailOnInstanceName') {
        [Console]::Error.WriteLine('intentional post-swap validation failure')
        exit 9
    }
}
"@
        if (-not $launcherText.Contains($needle)) {
            throw 'test launcher injection point missing'
        }
        Write-Utf8Text -Path $launcherPath -Text ($launcherText.Replace($needle, $guard))
    }
    if (-not [string]::IsNullOrWhiteSpace($BeginRunTargetRoot)) {
        $launcherPath = Join-Path $Destination 'deploy\run-v2-windows.ps1'
        $launcherText = Get-Content -LiteralPath $launcherPath -Raw -Encoding UTF8
        $needle = 'Set-StrictMode -Version Latest'
        $targetRoot = [System.IO.Path]::GetFullPath($BeginRunTargetRoot)
        $targetLauncher = Join-Path $targetRoot 'bin\run-v2-windows.ps1'
        $escapedRoot = $targetRoot.Replace("'", "''")
        $escapedLauncher = $targetLauncher.Replace("'", "''")
        $guard = @"
$needle
if (-not [string]::IsNullOrWhiteSpace(`$InstanceRoot)) {
    `$updateProbeLeaf = [System.IO.Path]::GetFileName([System.IO.Path]::GetFullPath(`$InstanceRoot).TrimEnd('\', '/'))
    if (`$Action -eq 'mode' -and `$updateProbeLeaf -like '.*.update-staging-*') {
        `$testPowerShell = Join-Path `$PSHOME 'powershell.exe'
        `$null = & `$testPowerShell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File '$escapedLauncher' -InstanceRoot '$escapedRoot' -Action begin-run 2>&1
        if (`$LASTEXITCODE -ne 0) { throw 'test begin-run transition failed' }
    }
}
"@
        if (-not $launcherText.Contains($needle)) {
            throw 'test race injection point missing'
        }
        Write-Utf8Text -Path $launcherPath -Text ($launcherText.Replace($needle, $guard))
    }
}

$testRoot = Join-Path ([System.IO.Path]::GetTempPath()) ('go-harness-v2-windows-test-' + [Guid]::NewGuid().ToString('N'))
$originalPath = $env:PATH
$originalCredential = $env:SUPER_RELAY_KEY
$realPython = (Get-Command python -ErrorAction Stop | Select-Object -First 1).Source
$realNode = (Get-Command node -ErrorAction Stop | Select-Object -First 1).Source
try {
    [System.IO.Directory]::CreateDirectory($testRoot) | Out-Null
    $toolRoot = Join-Path $testRoot 'tools'
    [System.IO.Directory]::CreateDirectory($toolRoot) | Out-Null
    Write-Utf8Text -Path (Join-Path $toolRoot 'python.cmd') -Text ("@`"" + $realPython + "`" %*`r`n@exit /b %ERRORLEVEL%`r`n")
    Write-Utf8Text -Path (Join-Path $toolRoot 'node.cmd') -Text ("@`"" + $realNode + "`" %*`r`n@exit /b %ERRORLEVEL%`r`n")
    foreach ($tool in @('git', 'go', 'docker', 'codex')) {
        Write-Utf8Text -Path (Join-Path $toolRoot ($tool + '.cmd')) -Text "@exit /b 0`r`n"
    }
    $env:PATH = $toolRoot
    $secret = 'unit-test-secret-that-must-not-be-printed'
    $env:SUPER_RELAY_KEY = $secret

    $engineRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
    $installer = Join-Path $engineRoot 'deploy\install-v2-windows.ps1'
    $updater = Join-Path $engineRoot 'deploy\update-v2-windows.ps1'
    $template = Join-Path $testRoot 'delivery-template.xlsx'
    Write-Utf8Text -Path $template -Text 'test workbook placeholder'
    $nodeModules = Join-Path $testRoot 'node_modules'
    $artifactRoot = Join-Path $nodeModules '@oai\artifact-tool'
    Write-Utf8Text -Path (Join-Path $artifactRoot 'package.json') -Text '{"type":"module","exports":{".":"index.js"}}'
    Write-Utf8Text -Path (Join-Path $artifactRoot 'index.js') -Text 'export const ready = true;'
    $assignmentOne = Join-Path $testRoot 'assignment-01.json'
    $assignmentTwo = Join-Path $testRoot 'assignment-02.json'
    New-Assignment -Path $assignmentOne -Controller 'go-harness-01' -Sequence 1
    New-Assignment -Path $assignmentTwo -Controller 'go-harness-02' -Sequence 2
    $updateMarker = 'maintenance-update-marker-' + [Guid]::NewGuid().ToString('N')
    $updateSource = Join-Path $testRoot 'update-source'
    New-UpdateSourcePayload -EngineRoot $engineRoot -Destination $updateSource -Marker $updateMarker

    $common = @(
        '-PublicationRemote', 'git@example.invalid:owner/tasks.git',
        '-DeliveryTemplate', $template,
        '-ArtifactToolNodeModules', $nodeModules,
        '-NodeExecutable', 'node'
    )
    $instanceOne = Join-Path $testRoot 'instance-01'
    $installOne = Invoke-IsolatedPowerShell -Script $installer -ScriptArguments (@(
        '-InstanceRoot', $instanceOne, '-InstanceId', 'go-harness-01', '-AssignmentFile', $assignmentOne
    ) + $common)
    Assert-True ($installOne.ExitCode -eq 0) ('first install failed: ' + $installOne.Output)
    Assert-True (-not $installOne.Output.Contains($secret)) 'install leaked credential'

    $instanceTwo = Join-Path $testRoot 'instance-02'
    $installTwo = Invoke-IsolatedPowerShell -Script $installer -ScriptArguments (@(
        '-InstanceRoot', $instanceTwo, '-InstanceId', 'go-harness-02', '-AssignmentFile', $assignmentTwo
    ) + $common)
    Assert-True ($installTwo.ExitCode -eq 0) ('second install failed: ' + $installTwo.Output)

    foreach ($instance in @($instanceOne, $instanceTwo)) {
        foreach ($relative in @('assignment', 'state', 'source', 'work', 'cache', 'temp', 'delivery')) {
            Assert-True (Test-Path -LiteralPath (Join-Path $instance $relative) -PathType Container) "$instance missing $relative"
        }
        Assert-True (Test-Path -LiteralPath (Join-Path $instance 'app\factory_v2.py') -PathType Leaf) 'missing v2 entry'
        Assert-True (Test-Path -LiteralPath (Join-Path $instance 'app\production_v2\windows_native.py') -PathType Leaf) 'missing Windows module'
        Assert-True (Test-Path -LiteralPath (Join-Path $instance 'app\tools\build_delivery_workbooks_v2.mjs') -PathType Leaf) 'missing v2 workbook builder'
        Assert-True (Test-Path -LiteralPath (Join-Path $instance 'app\config\windows-offline-authoring-policy.json') -PathType Leaf) 'missing offline authoring policy'
        Assert-True (Test-Path -LiteralPath (Join-Path $instance 'app\config\codex-model-catalog.json') -PathType Leaf) 'missing Codex model catalog'
        $isolatedCodexHome = Join-Path $instance 'cli-profile\.codex'
        Assert-True (Test-Path -LiteralPath $isolatedCodexHome -PathType Container) 'missing isolated Codex home'
        Assert-True (Test-Path -LiteralPath (Join-Path $isolatedCodexHome 'sessions') -PathType Container) 'missing isolated Codex sessions'
        Assert-True (Test-Path -LiteralPath (Join-Path $isolatedCodexHome 'config.toml') -PathType Leaf) 'missing minimal Codex config'
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $isolatedCodexHome 'skills'))) 'isolated Codex home inherited Skills'
        $isolatedCodexConfig = Get-Content -LiteralPath (Join-Path $isolatedCodexHome 'config.toml') -Raw -Encoding UTF8
        foreach ($requiredIsolation in @(
            'include_instructions = false',
            'include_apps_instructions = false',
            'include_collaboration_mode_instructions = false',
            '[skills.bundled]',
            '[orchestrator.skills]',
            '[orchestrator.mcp]'
        )) {
            Assert-True ($isolatedCodexConfig.Contains($requiredIsolation)) ("missing Codex isolation config: $requiredIsolation")
        }
        foreach ($skill in @('go-data-factory-controller', 'go-repository-task-author', 'go-trajectory-review', 'go-task-acceptance')) {
            Assert-True (Test-Path -LiteralPath (Join-Path $instance ('app\.agents\skills\' + $skill + '\SKILL.md')) -PathType Leaf) ("missing runtime skill: $skill")
        }
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $instance 'app\factory.py'))) 'legacy factory copied'
        Assert-True (-not (Get-ChildItem -LiteralPath $instance -Recurse -Force -File | Where-Object { $_.Extension -in @('.db', '.sqlite', '.sqlite3', '.sh') })) 'database or Linux shell file copied'
        Assert-True (-not (Get-ChildItem -LiteralPath (Join-Path $instance 'app') -Recurse -Force -Directory | Where-Object { $_.Name -eq '__pycache__' })) 'Python cache copied into app payload'
        $installedPolicy = Get-Content -LiteralPath (Join-Path $instance 'app\config\production-v2.json') -Raw -Encoding UTF8 | ConvertFrom-Json
        Assert-True ($installedPolicy.inventory.capacity -eq 1000) 'installed production capacity drifted'
        Assert-True ($installedPolicy.inventory.controller_count -eq 4) 'installed production topology is not four instances'
        $modeState = Get-Content -LiteralPath (Join-Path $instance 'state\lifecycle\instance-mode.json') -Raw -Encoding UTF8 | ConvertFrom-Json
        Assert-True ($modeState.mode -eq 'maintenance') 'new instance did not start in maintenance'
    }

    $configOne = Get-Content -LiteralPath (Join-Path $instanceOne 'instance.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $configTwo = Get-Content -LiteralPath (Join-Path $instanceTwo 'instance.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    Assert-True ($configOne.instance_id -ne $configTwo.instance_id) 'instance IDs collided'
    Assert-True ($configOne.files.delivery_builder -eq 'app\tools\build_delivery_workbooks_v2.mjs') 'builder not frozen'
    Assert-True ($configOne.runtime.node_executable -eq 'node') 'node not frozen'
    Assert-True ($configOne.runtime.artifact_tool_node_modules -eq [System.IO.Path]::GetFullPath($nodeModules)) 'artifact runtime not frozen'
    $assignmentCopy = Join-Path $instanceOne $configOne.files.assignments
    $assignmentCopySha = (Get-FileHash -LiteralPath $assignmentCopy -Algorithm SHA256).Hash.ToLowerInvariant()
    Assert-True ($assignmentCopySha -ceq $configOne.files.assignments_sha256) 'assignment hash not bound'

    $launcher = Join-Path $instanceOne 'bin\run-v2-windows.ps1'
    $doctorSuccess = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', 'doctor')
    Assert-True ($doctorSuccess.ExitCode -eq 0) ('doctor failed: ' + $doctorSuccess.Output)
    Assert-True (-not $doctorSuccess.Output.Contains($secret)) 'doctor leaked credential'
    $doctorJson = $doctorSuccess.Output | ConvertFrom-Json
    Assert-True ($doctorJson.tools.go.present -eq $true) 'go shim not found'
    Assert-True ($doctorJson.tools.docker.present -eq $true) 'docker shim not found'
    Assert-True ($doctorJson.tools.node.present -eq $true) 'node shim not found'
    Assert-True ($doctorJson.checks.artifact_tool_resolvable -eq $true) 'artifact tool not resolved'
    Assert-True ($doctorJson.checks.assignment_valid -eq $true) 'assignment not validated'
    Assert-True ($doctorJson.checks.codex_model_catalog -eq $true) 'Codex model catalog not validated'
    Assert-True ($doctorJson.credential.present -eq $true) 'credential not detected'

    $initialMode = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', 'mode')
    Assert-True ($initialMode.ExitCode -eq 0) ('mode failed: ' + $initialMode.Output)
    Assert-True (($initialMode.Output | ConvertFrom-Json).mode.mode -eq 'maintenance') 'installed mode is not maintenance'
    $attentionRead = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', 'attention')
    Assert-True ($attentionRead.ExitCode -eq 0) ('launcher did not expose attention: ' + $attentionRead.Output)
    Assert-True ($null -eq ($attentionRead.Output | ConvertFrom-Json).attention) 'fresh instance unexpectedly has attention'
    $authorizationProbe = Join-Path $testRoot 'authorization-probe.json'
    Write-Utf8Text -Path $authorizationProbe -Text '{"reason":"transport recovery"}'
    $authorizationForward = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @(
        '-Action', 'authorize-new-attempt', '-Arguments', 'wf-missing', '--authorization', $authorizationProbe
    )
    Assert-True ($authorizationForward.ExitCode -ne 0) 'missing workflow authorization unexpectedly succeeded'
    Assert-True (-not $authorizationForward.Output.Contains('Unknown Action')) 'launcher did not forward authorize-new-attempt'

    $assignmentHold = $assignmentCopy + '.hold'
    Move-Item -LiteralPath $assignmentCopy -Destination $assignmentHold
    try {
        $degradedMode = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', 'mode')
        Assert-True ($degradedMode.ExitCode -eq 0) ('missing assignment blocked mode: ' + $degradedMode.Output)
        $degradedStatus = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', 'status')
        Assert-True ($degradedStatus.ExitCode -eq 0) ('missing assignment blocked status: ' + $degradedStatus.Output)
        $degradedStatusJson = $degradedStatus.Output | ConvertFrom-Json
        Assert-True ($null -eq $degradedStatusJson.status) 'degraded status fabricated worker state'
        Assert-True ($null -ne $degradedStatusJson.worker_error) 'degraded status omitted worker error'
        $degradedStop = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', 'stop')
        Assert-True ($degradedStop.ExitCode -eq 0) ('missing assignment blocked stop: ' + $degradedStop.Output)
        Assert-True (($degradedStop.Output | ConvertFrom-Json).drain_requested -eq $true) 'degraded stop did not register drain'
    }
    finally {
        Move-Item -LiteralPath $assignmentHold -Destination $assignmentCopy
    }
    $maintenanceWake = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', 'wake')
    Assert-True ($maintenanceWake.ExitCode -ne 0) 'maintenance wake unexpectedly advanced work'
    $workflowChildren = @(Get-ChildItem -LiteralPath (Join-Path $instanceOne 'state\workflows') -Force -Directory)
    Assert-True ($workflowChildren.Count -eq 0) 'maintenance wake created a workflow'

    $launcherTwo = Join-Path $instanceTwo 'bin\run-v2-windows.ps1'
    $beginRun = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'begin-run')
    Assert-True ($beginRun.ExitCode -eq 0) ('begin-run failed: ' + $beginRun.Output)
    Assert-True (($beginRun.Output | ConvertFrom-Json).mode.mode -eq 'running') 'begin-run did not enter running'
    $summaryPath = Join-Path $testRoot 'run-summary.json'
    Write-Utf8Text -Path $summaryPath -Text '{"overview":"维护切换测试","observations":[],"recommended_changes":[]}'
    $finishRun = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'finish-run', '-Summary', $summaryPath)
    Assert-True ($finishRun.ExitCode -eq 0) ('finish-run failed: ' + $finishRun.Output)
    Assert-True (($finishRun.Output | ConvertFrom-Json).mode.mode -eq 'maintenance') 'finish-run did not enter maintenance'

    $secondBegin = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'begin-run')
    Assert-True ($secondBegin.ExitCode -eq 0) ('second begin-run failed: ' + $secondBegin.Output)
    $runningAppHash = (Get-FileHash -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Algorithm SHA256).Hash
    $runningUpdate = Invoke-IsolatedPowerShell -Script $updater -ScriptArguments @('-InstanceRoot', $instanceTwo, '-SourceRoot', $updateSource)
    Assert-True ($runningUpdate.ExitCode -ne 0) 'running instance accepted a Harness update'
    Assert-True (((Get-FileHash -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Algorithm SHA256).Hash -ceq $runningAppHash)) 'rejected running update changed app bytes'
    Add-Content -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Value 'drift probe'
    $driftDoctor = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'doctor')
    Assert-True ($driftDoctor.ExitCode -ne 0) 'doctor accepted a changed running Harness'
    $driftMode = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'mode')
    Assert-True ($driftMode.ExitCode -eq 0) ('mode could not inspect drift: ' + $driftMode.Output)
    $driftModeJson = $driftMode.Output | ConvertFrom-Json
    Assert-True ($driftModeJson.mode.mode -eq 'running') 'drift changed lifecycle implicitly'
    Assert-True ($driftModeJson.mode.application_integrity -eq $false) 'mode did not report drift'
    $driftSummary = Join-Path $testRoot 'drift-summary.json'
    Write-Utf8Text -Path $driftSummary -Text '{"overview":"running release drift","observations":["application hash changed"],"recommended_changes":["review and seal a new release"]}'
    $null = Get-Content -LiteralPath $driftSummary -Raw -Encoding UTF8 | ConvertFrom-Json
    $driftFinish = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'finish-run', '-Summary', $driftSummary)
    Assert-True ($driftFinish.ExitCode -eq 0) ('drift could not enter maintenance: ' + $driftFinish.Output)
    Assert-True (($driftFinish.Output | ConvertFrom-Json).mode.mode -eq 'maintenance') 'drift finish did not enter maintenance'

    $env:SUPER_RELAY_KEY = $null
    $maintenanceMode = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'mode')
    Assert-True ($maintenanceMode.ExitCode -eq 0) 'missing production credential blocked maintenance mode'
    $env:SUPER_RELAY_KEY = $secret

    # The updater must use the worker's own lock path and fail immediately when
    # another process already owns an exclusive handle.
    $preConcurrencyAppHash = (Get-FileHash -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Algorithm SHA256).Hash
    $heldWorkerLock = [System.IO.File]::Open(
        (Join-Path $instanceTwo '.worker.lock'),
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::ReadWrite,
        [System.IO.FileShare]::None
    )
    try {
        $lockedUpdate = Invoke-IsolatedPowerShell -Script $updater -ScriptArguments @('-InstanceRoot', $instanceTwo, '-SourceRoot', $updateSource)
    }
    finally {
        $heldWorkerLock.Dispose()
    }
    Assert-True ($lockedUpdate.ExitCode -ne 0) 'update acquired an already-held worker lock'
    Assert-True ($lockedUpdate.Output.Contains('worker lock')) 'lock contention did not report its cause'
    Assert-True (((Get-FileHash -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Algorithm SHA256).Hash -ceq $preConcurrencyAppHash)) 'lock contention changed app bytes'

    # The staged candidate changes the real instance to running only after the
    # updater's first mode read. The locked second read must catch that race and
    # leave app/bin untouched.
    $raceMarker = 'mode-race-candidate-' + [Guid]::NewGuid().ToString('N')
    $raceSource = Join-Path $testRoot 'mode-race-source'
    New-UpdateSourcePayload -EngineRoot $engineRoot -Destination $raceSource -Marker $raceMarker -BeginRunTargetRoot $instanceTwo
    $raceAppHash = (Get-FileHash -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Algorithm SHA256).Hash
    $racedUpdate = Invoke-IsolatedPowerShell -Script $updater -ScriptArguments @('-InstanceRoot', $instanceTwo, '-SourceRoot', $raceSource)
    Assert-True ($racedUpdate.ExitCode -ne 0) 'update ignored a maintenance-to-running transition during staging'
    Assert-True (((Get-FileHash -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Algorithm SHA256).Hash -ceq $raceAppHash)) 'mode race changed app bytes'
    Assert-True (-not (Get-Content -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Raw -Encoding UTF8).Contains($raceMarker)) 'mode-race candidate was installed'
    $modeAfterRace = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'mode')
    Assert-True ($modeAfterRace.ExitCode -eq 0) ('mode after staging race failed: ' + $modeAfterRace.Output)
    Assert-True (($modeAfterRace.Output | ConvertFrom-Json).mode.mode -eq 'running') 'test did not create the intended staging race'
    $raceSummary = Join-Path $testRoot 'mode-race-summary.json'
    Write-Utf8Text -Path $raceSummary -Text '{"overview":"staging mode race","observations":[],"recommended_changes":[]}'
    $raceFinish = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'finish-run', '-Summary', $raceSummary)
    Assert-True ($raceFinish.ExitCode -eq 0) ('race cycle could not return to maintenance: ' + $raceFinish.Output)
    $maintenanceMode = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'mode')
    Assert-True ($maintenanceMode.ExitCode -eq 0) 'maintenance mode unavailable after race cycle'

    # A maintenance update replaces only the staged app/bin release.  Instance
    # identity, assignment, lifecycle, work data and delivery bytes stay intact.
    $preservedSentinels = [ordered]@{}
    foreach ($relative in @('source', 'work', 'cache', 'temp', 'delivery')) {
        $sentinel = Join-Path $instanceTwo ($relative + '\update-preservation.txt')
        Write-Utf8Text -Path $sentinel -Text ('preserve-' + $relative)
        $preservedSentinels[$relative] = $sentinel
    }
    $preservedFiles = [ordered]@{
        instance = (Join-Path $instanceTwo 'instance.json')
        assignment = (Join-Path $instanceTwo 'assignment\assigned-tasks.json')
        lifecycle = (Join-Path $instanceTwo 'state\lifecycle\instance-mode.json')
        delivery_template = (Join-Path $instanceTwo 'config\delivery-template.xlsx')
    }
    foreach ($name in $preservedSentinels.Keys) {
        $preservedFiles['sentinel_' + $name] = $preservedSentinels[$name]
    }
    $preservedHashes = [ordered]@{}
    foreach ($name in $preservedFiles.Keys) {
        $preservedHashes[$name] = (Get-FileHash -LiteralPath $preservedFiles[$name] -Algorithm SHA256).Hash
    }
    $modeBeforeUpdate = ($maintenanceMode.Output | ConvertFrom-Json).mode
    $frozenBeforeUpdate = [string]$modeBeforeUpdate.application_sha256
    $updateResult = Invoke-IsolatedPowerShell -Script $updater -ScriptArguments @('-InstanceRoot', $instanceTwo, '-SourceRoot', $updateSource)
    Assert-True ($updateResult.ExitCode -eq 0) ('maintenance update failed: ' + $updateResult.Output)
    $updateJson = $updateResult.Output | ConvertFrom-Json
    Assert-True ($updateJson.mode -eq 'maintenance') 'maintenance update changed lifecycle mode'
    Assert-True ($updateJson.application_sha256 -eq $updateJson.staged_application_sha256) 'staged and installed release hashes differ'
    Assert-True ((Get-Content -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Raw -Encoding UTF8).Contains($updateMarker)) 'updated app marker missing'
    Assert-True (Test-Path -LiteralPath (Join-Path $instanceTwo 'bin\update-v2-windows.ps1') -PathType Leaf) 'deployed updater missing from bin'
    Assert-True (@(Get-ChildItem -LiteralPath $testRoot -Force -Directory | Where-Object { $_.Name -like '.instance-02.update-*' }).Count -eq 0) 'successful update left staging or backup directories'
    foreach ($name in $preservedFiles.Keys) {
        $actualHash = (Get-FileHash -LiteralPath $preservedFiles[$name] -Algorithm SHA256).Hash
        Assert-True ($actualHash -ceq $preservedHashes[$name]) ("maintenance update changed preserved file: $name")
    }

    $beginUpdatedRun = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'begin-run')
    Assert-True ($beginUpdatedRun.ExitCode -eq 0) ('updated begin-run failed: ' + $beginUpdatedRun.Output)
    $updatedRunMode = ($beginUpdatedRun.Output | ConvertFrom-Json).mode
    Assert-True ($updatedRunMode.application_sha256 -eq $updateJson.application_sha256) 'begin-run did not freeze the updated release'
    Assert-True ($updatedRunMode.application_sha256 -ne $frozenBeforeUpdate) 'begin-run reused the previous release SHA'
    $updatedSummary = Join-Path $testRoot 'updated-run-summary.json'
    Write-Utf8Text -Path $updatedSummary -Text '{"overview":"updated release cycle","observations":[],"recommended_changes":[]}'
    $finishUpdatedRun = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'finish-run', '-Summary', $updatedSummary)
    Assert-True ($finishUpdatedRun.ExitCode -eq 0) ('updated finish-run failed: ' + $finishUpdatedRun.Output)

    # A candidate that passes the disposable staged-root check but fails only at
    # the installed root exercises the post-swap rollback transaction.
    $rollbackMarker = 'rollback-candidate-' + [Guid]::NewGuid().ToString('N')
    $rollbackSource = Join-Path $testRoot 'rollback-source'
    New-UpdateSourcePayload -EngineRoot $engineRoot -Destination $rollbackSource -Marker $rollbackMarker -FailOnInstanceName ([System.IO.Path]::GetFileName($instanceTwo))
    $appBeforeRollback = (Get-FileHash -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Algorithm SHA256).Hash
    $launcherBeforeRollback = (Get-FileHash -LiteralPath (Join-Path $instanceTwo 'bin\run-v2-windows.ps1') -Algorithm SHA256).Hash
    $failedUpdate = Invoke-IsolatedPowerShell -Script $updater -ScriptArguments @('-InstanceRoot', $instanceTwo, '-SourceRoot', $rollbackSource)
    Assert-True ($failedUpdate.ExitCode -ne 0) 'post-swap validation failure unexpectedly succeeded'
    Assert-True (((Get-FileHash -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Algorithm SHA256).Hash -ceq $appBeforeRollback)) 'rollback did not restore app'
    Assert-True (((Get-FileHash -LiteralPath (Join-Path $instanceTwo 'bin\run-v2-windows.ps1') -Algorithm SHA256).Hash -ceq $launcherBeforeRollback)) 'rollback did not restore bin'
    Assert-True (-not (Get-Content -LiteralPath (Join-Path $instanceTwo 'app\production_v2\MEMORY.md') -Raw -Encoding UTF8).Contains($rollbackMarker)) 'failed candidate remained installed'
    Assert-True (@(Get-ChildItem -LiteralPath $testRoot -Force -Directory | Where-Object { $_.Name -like '.instance-02.update-*' }).Count -eq 0) 'rolled-back update left staging or backup directories'
    $modeAfterRollback = Invoke-IsolatedPowerShell -Script $launcherTwo -ScriptArguments @('-Action', 'mode')
    Assert-True ($modeAfterRollback.ExitCode -eq 0) ('restored launcher is unusable: ' + $modeAfterRollback.Output)
    Assert-True (($modeAfterRollback.Output | ConvertFrom-Json).mode.mode -eq 'maintenance') 'rollback changed lifecycle mode'

    $policyShow = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', 'policy', '-Arguments', 'show')
    Assert-True ($policyShow.ExitCode -eq 0) ('v2 policy show failed: ' + $policyShow.Output)
    $policyJson = $policyShow.Output | ConvertFrom-Json
    Assert-True ($policyJson.platform -eq 'windows') 'policy is not Windows'
    Assert-True ($policyJson.repeat -eq 2) 'policy repeat is not two'

    # Replace the copied factory with an argv capture to verify instance-local forwarding.
    $captureFactory = Join-Path $instanceOne 'app\factory_v2.py'
    $capturePath = Join-Path $instanceOne 'state\captured-argv.json'
    $captureCode = "import json,sys; from pathlib import Path; Path(r'$($capturePath.Replace("'", "''"))').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')"
    Write-Utf8Text -Path $captureFactory -Text $captureCode
    $forwardCases = @(
        [pscustomobject]@{ Action = 'mode'; Policy = $false; Tail = @('instance', '--root', $instanceOne, 'mode') },
        [pscustomobject]@{ Action = 'begin-run'; Policy = $true; Tail = @('instance', '--root', $instanceOne, 'begin-run') },
        [pscustomobject]@{ Action = 'status'; Policy = $false; Tail = @('instance', '--root', $instanceOne, 'status') },
        [pscustomobject]@{ Action = 'attention'; Policy = $true; Tail = @('instance', '--root', $instanceOne, 'attention') },
        [pscustomobject]@{ Action = 'wake'; Policy = $true; Tail = @('instance', '--root', $instanceOne, 'wake') },
        [pscustomobject]@{ Action = 'worker-once'; Policy = $true; Tail = @('instance', '--root', $instanceOne, 'wake') },
        [pscustomobject]@{ Action = 'worker-loop'; Policy = $true; Tail = @('instance', '--root', $instanceOne, 'worker-loop') },
        [pscustomobject]@{ Action = 'decide'; Policy = $true; Tail = @('instance', '--root', $instanceOne, 'decide') },
        [pscustomobject]@{ Action = 'authorize-new-attempt'; Policy = $true; Tail = @('instance', '--root', $instanceOne, 'authorize-new-attempt') },
        [pscustomobject]@{ Action = 'stop'; Policy = $false; Tail = @('instance', '--root', $instanceOne, 'stop') }
    )
    foreach ($case in $forwardCases) {
        $result = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', $case.Action)
        Assert-True ($result.ExitCode -eq 0) ("Action $($case.Action) forwarding failed: $($result.Output)")
        $actual = Get-Content -LiteralPath $capturePath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($case.Policy) {
            Assert-True ($actual[0] -eq '--policy') ("Action $($case.Action) missed policy")
            $tail = @($actual[2..($actual.Count - 1)])
        }
        else {
            $tail = @($actual)
        }
        Assert-True (($tail -join '|') -eq ($case.Tail -join '|')) ("Action $($case.Action) forwarding mismatch: " + ($actual -join ' '))
    }

    # Doctor fails closed before any runtime action.
    Remove-Item -LiteralPath (Join-Path $toolRoot 'go.cmd') -Force
    $doctorWithoutGo = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', 'doctor')
    Assert-True ($doctorWithoutGo.ExitCode -ne 0) 'missing go did not fail doctor'
    Assert-True (-not $doctorWithoutGo.Output.Contains($secret)) 'failed doctor leaked credential'
    $missingGo = $doctorWithoutGo.Output | ConvertFrom-Json
    Assert-True ($missingGo.tools.go.present -eq $false) 'missing go evidence wrong'
    Write-Utf8Text -Path (Join-Path $toolRoot 'go.cmd') -Text "@exit /b 0`r`n"
    Remove-Item -LiteralPath (Join-Path $toolRoot 'docker.cmd') -Force
    $doctorWithoutDocker = Invoke-IsolatedPowerShell -Script $launcher -ScriptArguments @('-Action', 'doctor')
    Assert-True ($doctorWithoutDocker.ExitCode -ne 0) 'missing docker did not fail doctor'
    $missingDocker = $doctorWithoutDocker.Output | ConvertFrom-Json
    Assert-True ($missingDocker.tools.docker.present -eq $false) 'missing docker evidence wrong'

    # Required inputs are explicit; no empty assignment or template is synthesized.
    $failedMissingAssignment = Invoke-IsolatedPowerShell -Script $installer -ScriptArguments @(
        '-InstanceRoot', (Join-Path $testRoot 'missing-assignment'),
        '-InstanceId', 'go-harness-03',
        '-PublicationRemote', 'git@example.invalid:owner/tasks.git',
        '-DeliveryTemplate', $template,
        '-ArtifactToolNodeModules', $nodeModules
    )
    Assert-True ($failedMissingAssignment.ExitCode -ne 0) 'missing AssignmentFile did not fail'
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $testRoot 'missing-assignment'))) 'parameter failure left instance'

    [ordered]@{
        ok = $true
        assertions = $script:AssertionCount
        tested = @(
            'two-independent-instances', 'four-instance-production-policy', 'required-frozen-assignment', 'required-template',
            'builder-copy', 'node-artifact-runtime', 'doctor-fail-closed',
            'instance-lifecycle', 'maintenance-only-atomic-update', 'update-lock-and-mode-race', 'update-rollback',
            'instance-cli-forwarding', 'no-credential-output'
        )
    } | ConvertTo-Json -Depth 6
    exit 0
}
catch {
    [Console]::Error.WriteLine('test_v2_windows_deploy: ' + $_.Exception.Message + ' @ ' + $_.ScriptStackTrace)
    exit 1
}
finally {
    $env:PATH = $originalPath
    $env:SUPER_RELAY_KEY = $originalCredential
    if ([System.IO.Directory]::Exists($testRoot)) {
        $resolvedTestRoot = [System.IO.Path]::GetFullPath($testRoot)
        if ($resolvedTestRoot -match '[\\/]go-harness-v2-windows-test-[0-9a-f]{32}$') {
            Remove-Item -LiteralPath $resolvedTestRoot -Recurse -Force
        }
    }
}
