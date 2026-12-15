param(
    [switch]$RunDashboard,
    [switch]$RunMonitor,
    [switch]$Uninstall,
    [string]$PythonExecutable
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonEnvironment = Join-Path $ProjectRoot ".venv"
$UseExternalPython = $false
if (-not $PythonExecutable -and $env:CONDA_PREFIX) {
    $PythonExecutable = Join-Path $env:CONDA_PREFIX "python.exe"
}
if ($PythonExecutable) {
    $EnvironmentPython = $PythonExecutable
    $UseExternalPython = $true
}
else {
    $EnvironmentPython = Join-Path $PythonEnvironment "Scripts\python.exe"
}
$DashboardScript = Join-Path $ProjectRoot "foundry_dashboard.py"
$MonitorScript = Join-Path $ProjectRoot "foundry_monitor.py"
$DashboardTaskName = "FoundryCostMonitor-Dashboard"
$MonitorTaskName = "FoundryCostMonitor-Worker"
$DashboardUrl = "http://127.0.0.1:5000"
$LogDirectory = Join-Path $env:LOCALAPPDATA "FoundryCostMonitor\logs"

function Invoke-LongRunningApp {
    param(
        [Parameter(Mandatory = $true)]
        [string]$ScriptPath,
        [Parameter(Mandatory = $true)]
        [string]$LogName
    )

    if (-not $UseExternalPython -and -not (Test-Path -LiteralPath $EnvironmentPython -PathType Leaf)) {
        throw "Python virtual environment not found: $EnvironmentPython. Run deploy.ps1 again."
    }

    New-Item -ItemType Directory -Path $LogDirectory -Force | Out-Null
    $stdoutLogPath = Join-Path $LogDirectory $LogName
    $stderrLogName = [System.IO.Path]::GetFileNameWithoutExtension($LogName) + ".stderr.log"
    $stderrLogPath = Join-Path $LogDirectory $stderrLogName
    foreach ($logPath in @($stdoutLogPath, $stderrLogPath)) {
        if (Test-Path -LiteralPath $logPath) {
            Move-Item -LiteralPath $logPath -Destination ($logPath + ".previous") -Force
        }
    }

    Set-Location $ProjectRoot
    $previousErrorActionPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $EnvironmentPython -u $ScriptPath 1>> $stdoutLogPath 2>> $stderrLogPath
        $processExitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    exit $processExitCode
}

if ($RunDashboard -and $RunMonitor) {
    throw "Use only one of -RunDashboard or -RunMonitor."
}

if ($RunDashboard) {
    Invoke-LongRunningApp -ScriptPath $DashboardScript -LogName "dashboard.log"
}

if ($RunMonitor) {
    Invoke-LongRunningApp -ScriptPath $MonitorScript -LogName "monitor.log"
}

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $DashboardTaskName -Confirm:$false -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $MonitorTaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed the Foundry dashboard and monitor logon tasks."
    Write-Host "Project files, Python virtual environment, and local configuration were not removed."
    exit 0
}

if (-not (Test-Path -LiteralPath $DashboardScript -PathType Leaf) -or
    -not (Test-Path -LiteralPath $MonitorScript -PathType Leaf) -or
    -not (Test-Path -LiteralPath (Join-Path $ProjectRoot "requirements.txt") -PathType Leaf)) {
    throw "Run deploy.ps1 from the application directory and verify the scripts and requirements.txt exist."
}

if (-not (Test-Path -LiteralPath $EnvironmentPython -PathType Leaf)) {
    $pythonLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pythonLauncher) {
        & $pythonLauncher.Source -3 -m venv $PythonEnvironment
    }
    else {
        $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
        if (-not $pythonCommand) {
            throw "Python was not found. Install Python 3.10 or later and enable the Python Launcher or add python.exe to PATH."
        }
        & $pythonCommand.Source -m venv $PythonEnvironment
    }
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $EnvironmentPython -PathType Leaf)) {
        throw "Could not create the Python virtual environment. Check the Python installation and execution permissions."
    }
}

$pythonVersionText = & $EnvironmentPython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
if ($LASTEXITCODE -ne 0 -or -not $pythonVersionText) {
    throw "Could not read the Python version in the virtual environment."
}
if ([version]$pythonVersionText -lt [version]"3.10") {
    throw "Python 3.10 or later is required; found $pythonVersionText."
}

Write-Host "Installing application dependencies..."
& $EnvironmentPython -m pip install -r (Join-Path $ProjectRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Dependency installation failed. Check network connectivity and Python package index settings."
}

$azureCli = Get-Command az.exe -ErrorAction SilentlyContinue
if (-not $azureCli) {
    $azureCli = Get-Command az -ErrorAction SilentlyContinue
}
if (-not $azureCli) {
    throw "Azure CLI was not found. Install Azure CLI and run this deployment script again."
}

& $azureCli.Source account show --output none 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Azure CLI is not logged in. Starting device-code sign-in."
    & $azureCli.Source login --use-device-code
    if ($LASTEXITCODE -ne 0) {
        throw "Azure CLI sign-in failed. Run az login and verify the account has Azure Monitor query permissions."
    }
}

$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskPowerShell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$taskTrigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
$taskSettings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries
$dashboardArguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}" -PythonExecutable "{1}" -RunDashboard' -f $PSCommandPath, $EnvironmentPython
$monitorArguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}" -PythonExecutable "{1}" -RunMonitor' -f $PSCommandPath, $EnvironmentPython
$dashboardAction = New-ScheduledTaskAction -Execute $taskPowerShell -Argument $dashboardArguments -WorkingDirectory $ProjectRoot
$monitorAction = New-ScheduledTaskAction -Execute $taskPowerShell -Argument $monitorArguments -WorkingDirectory $ProjectRoot

Register-ScheduledTask `
    -TaskName $DashboardTaskName `
    -Description "Starts the local Foundry cost dashboard when this user signs in." `
    -Action $dashboardAction `
    -Trigger $taskTrigger `
    -Principal $taskPrincipal `
    -Settings $taskSettings `
    -Force | Out-Null
Register-ScheduledTask `
    -TaskName $MonitorTaskName `
    -Description "Runs the Foundry cost and alert monitor when this user signs in." `
    -Action $monitorAction `
    -Trigger $taskTrigger `
    -Principal $taskPrincipal `
    -Settings $taskSettings `
    -Force | Out-Null

New-Item -ItemType Directory -Path $LogDirectory -Force | Out-Null
Start-ScheduledTask -TaskName $DashboardTaskName
Start-ScheduledTask -TaskName $MonitorTaskName

$dashboardReady = $false
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    Start-Sleep -Seconds 1
    try {
        $null = Invoke-WebRequest -Uri $DashboardUrl -UseBasicParsing -TimeoutSec 2
        $dashboardReady = $true
        break
    }
    catch {
        continue
    }
}

if ($dashboardReady) {
    Start-Process $DashboardUrl
    Write-Host "Deployment complete. Dashboard opened: $DashboardUrl"
}
else {
    Write-Warning "Logon tasks were registered, but the dashboard did not respond. Check logs: $LogDirectory"
}

Write-Host "The monitor task has started and will run when the current Windows user signs in."
Write-Host "For first-time setup, save the monitoring and notification settings from the dashboard."
Write-Host "Log directory: $LogDirectory"
Write-Host "Remove logon tasks: powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Uninstall"
