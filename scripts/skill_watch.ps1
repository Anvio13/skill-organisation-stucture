# Windows PowerShell 5.1+. Explicit action only, never invoked by setup.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Install','Status','Remove')][string]$Action,
    [Parameter(Mandatory)][string]$Config,
    [Parameter(Mandatory)][string]$PythonExe,
    [Parameter(Mandatory)][string]$Project,
    [switch]$StartNow
)
$ErrorActionPreference = 'Stop'
if ($StartNow -and $Action -ne 'Install') { throw 'StartNow is only valid for Install.' }

function Get-LocalFilePath([string]$Value) {
    if ($Value -notmatch '^[A-Za-z]:\\' -or $Value -match '[%"\r\n]' -or
        $Value.Substring(2).Contains(':') -or $Value.EndsWith('\')) {
        throw 'Supply a complete, unambiguous local file path.'
    }
    $full = [IO.Path]::GetFullPath($Value)
    if ([IO.DriveInfo]::new($full.Substring(0,3)).DriveType -ne 'Fixed') {
        throw "Expected a local fixed drive: $full"
    }
    return $full
}

function Get-WatchId([string]$Value) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes($Value.ToUpperInvariant())
        return [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-','').Substring(0,24)
    } finally { $sha.Dispose() }
}

$who = [Security.Principal.WindowsIdentity]::GetCurrent()
$Config = Get-LocalFilePath $Config
$PythonExe = Get-LocalFilePath $PythonExe
$scriptFile = Get-LocalFilePath (Join-Path $PSScriptRoot 'department_skills.py')
if ([IO.Path]::GetFileName($PythonExe) -ne 'python.exe') { throw 'Specify python.exe, not a launcher.' }
if ($Project -notmatch '^(?:[A-Za-z]:\\|\\\\[^\\]+\\[^\\]+\\).+' -or $Project -match '[%"/\r\n]') {
    throw 'Specify an absolute Windows project path. For a network share use UNC.'
}
$Project = [IO.Path]::GetFullPath($Project).TrimEnd('\')
$sid = $who.User.Value
$taskName = 'CompanySkillWatch-' + (Get-WatchId "$sid|$Project")
$description = "CompanySkillWatch v1 | $sid | $Config"
$arguments = '-B "{0}" --config "{1}" watch --interval 30' -f $scriptFile, $Config

function Get-VerifiedWatch {
    $found = @(Get-ScheduledTask | Where-Object {
        $_.TaskPath -eq '\' -and ($_.TaskName -eq $taskName -or $_.Description -eq $description)
    })
    if ($found.Count -eq 0) { return }
    $task = $found[0]
    if ($found.Count -ne 1 -or $task.TaskName -ne $taskName -or
        $task.Description -ne $description -or @($task.Actions).Count -ne 1 -or
        $task.Actions[0].Execute -ne $PythonExe -or $task.Actions[0].Arguments -cne $arguments -or
        $task.Actions[0].WorkingDirectory -ne $PSScriptRoot -or
        $task.Principal.UserId -notin @($who.Name, $sid) -or
        $task.Principal.RunLevel -ne 'Limited' -or $task.Principal.LogonType -ne 'Interactive' -or
        @($task.Triggers).Count -ne 1 -or
        $task.Triggers[0].CimClass.CimClassName -ne 'MSFT_TaskLogonTrigger' -or
        $task.Triggers[0].UserId -notin @($who.Name, $sid)) {
        throw "Conflicting task or changed binding: $taskName. Inspect Task Scheduler; nothing replaced."
    }
    return $task
}

$existing = Get-VerifiedWatch
if ($Action -eq 'Remove') {
    if ($existing) {
        if ($existing.State -in @('Running','Queued')) {
            Stop-ScheduledTask -InputObject $existing
        }
        Unregister-ScheduledTask -InputObject $existing -Confirm:$false
        if (Get-VerifiedWatch) { throw 'Removal not confirmed.' }
    }
    Write-Output "Not registered: $taskName. Local files and pending snapshots retained."
    return
}

if ($Action -eq 'Install') {
    foreach ($file in @($Config, $PythonExe, $scriptFile)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing: $file" }
        $entry = Get-Item -LiteralPath $file
        while ($null -ne $entry) {
            if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Link or reparse point: $($entry.FullName)"
            }
            if ($entry -is [IO.DirectoryInfo]) { $entry = $entry.Parent } else { $entry = $entry.Directory }
        }
    }
    $profileData = Get-Content -LiteralPath $Config -Raw -Encoding UTF8 | ConvertFrom-Json
    if (([string]$profileData.project).TrimEnd('\') -ne $Project) {
        throw 'The profile is bound to another project.'
    }
    & $PythonExe -I -B -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)'
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.10+ required.' }
    & $PythonExe -B $scriptFile --config $Config status
    if ($LASTEXITCODE -ne 0) { throw 'Resolve preflight errors or outstanding queue before installation.' }
    if (-not $existing) {
        $run = New-ScheduledTaskAction -Execute $PythonExe -Argument $arguments -WorkingDirectory $PSScriptRoot
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $who.Name
        $principal = New-ScheduledTaskPrincipal -UserId $who.Name -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
            -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 2)
        Register-ScheduledTask -TaskName $taskName -TaskPath '\' -Action $run -Trigger $trigger `
            -Principal $principal -Settings $settings -Description $description | Out-Null
        $existing = Get-VerifiedWatch
        if (-not $existing) { throw 'Registration not confirmed.' }
    }
    if ($existing.State -eq 'Disabled' -or -not $existing.Triggers[0].Enabled) {
        throw 'The existing task or trigger is disabled. Inspect it before changing anything.'
    }
    if ($StartNow -and $existing.State -notin @('Running','Queued')) {
        Start-ScheduledTask -InputObject $existing
        $existing = Get-VerifiedWatch
    }
}
if (-not $existing) { Write-Output "Not registered: $taskName"; return }
$info = Get-ScheduledTaskInfo -TaskPath '\' -TaskName $taskName
[PSCustomObject]@{
    Task = $taskName
    State = $existing.State
    TriggerEnabled = $existing.Triggers[0].Enabled
    LastRun = $info.LastRunTime
    LastResult = $info.LastTaskResult
    LastReport = "$Config.local\last-run.json"
    Command = ('"{0}" {1}' -f $PythonExe, $arguments)
}
