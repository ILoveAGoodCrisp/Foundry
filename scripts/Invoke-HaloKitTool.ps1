<#
.SYNOPSIS
Runs an editing kit executable from a regular Windows PowerShell terminal.

.DESCRIPTION
Uses the kit directory as the working directory. Captures stdout and stderr
under output\halo-kit and returns the executable's exit code.

.EXAMPLE
.\scripts\Invoke-HaloKitTool.ps1 -KitRoot 'G:\Halo\Modding\Main\HREK'

.EXAMPLE
.\scripts\Invoke-HaloKitTool.ps1 -KitRoot 'G:\Halo\Modding\Main\HREK' -Executable tool_fast.exe -ToolArguments @('help')
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$KitRoot,

    [ValidatePattern('^[^\\/:*?"<>|]+\.exe$')]
    [string]$Executable = 'tool.exe',

    [AllowEmptyCollection()]
    [AllowEmptyString()]
    [string[]]$ToolArguments
)

$ErrorActionPreference = 'Stop'
$kit = Get-Item -LiteralPath $KitRoot
if ($kit -isnot [System.IO.DirectoryInfo]) {
    throw "The kit path must be a directory. Received '$KitRoot'."
}
$toolPath = Join-Path $kit.FullName $Executable
if (-not (Test-Path -LiteralPath $toolPath -PathType Leaf)) {
    throw "The kit executable '$toolPath' was not found."
}
if (-not $PSBoundParameters.ContainsKey('ToolArguments') -and $Executable -in @('tool.exe', 'tool_fast.exe')) {
    $ToolArguments = @('help')
}

$logRoot = Join-Path (Split-Path -Parent $PSScriptRoot) 'output\halo-kit'
$runId = '{0}-{1}' -f (Get-Date -Format 'yyyyMMdd-HHmmss'), [guid]::NewGuid().ToString('N')
$logDirectory = (New-Item -ItemType Directory -Path (Join-Path $logRoot $runId)).FullName
$startInfo = [System.Diagnostics.ProcessStartInfo]@{
    FileName = $toolPath
    WorkingDirectory = $kit.FullName
    UseShellExecute = $false
    RedirectStandardOutput = $true
    RedirectStandardError = $true
}

if ($ToolArguments.Count -gt 0) {
    # Quote each Windows command-line argument, doubling backslashes before
    # embedded and closing quotes.
    $quotedArguments = foreach ($argument in $ToolArguments) {
        '"' + ($argument -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
    }
    $startInfo.Arguments = $quotedArguments -join ' '
}

Write-Host "Running $Executable in $($kit.FullName). Logs will be written to $logDirectory."
$process = [System.Diagnostics.Process]::new()
$process.StartInfo = $startInfo
$stdoutLog = $null
$stderrLog = $null
try {
    $stdoutLog = [System.IO.File]::Create((Join-Path $logDirectory 'stdout.log'))
    $stderrLog = [System.IO.File]::Create((Join-Path $logDirectory 'stderr.log'))
    $null = $process.Start()
    $stdoutCopy = $process.StandardOutput.BaseStream.CopyToAsync($stdoutLog)
    $stderrCopy = $process.StandardError.BaseStream.CopyToAsync($stderrLog)
    $process.WaitForExit()
    [System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($stdoutCopy, $stderrCopy))
    $exitCode = $process.ExitCode
}
catch {
    $cause = $_.Exception.GetBaseException()
    if ($cause -is [System.ComponentModel.Win32Exception] -and $cause.NativeErrorCode -eq 623) {
        [Console]::Error.WriteLine('Windows rejected the launch with error 623 (Illegal System DLL Relocation). Run this script from a regular PowerShell window opened from the Windows Start menu.')
        exit 623
    }
    throw
}
finally {
    $process.Dispose()
    if ($stdoutLog) { $stdoutLog.Dispose() }
    if ($stderrLog) { $stderrLog.Dispose() }
}

Write-Host "$Executable exited with code $exitCode."
exit $exitCode
