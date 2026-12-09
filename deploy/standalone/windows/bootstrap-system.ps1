# Machine-wide prerequisites only. Invoked through a normal UAC prompt.
# No caller-supplied commands, paths, distribution names, or credentials.
#requires -Version 5.1
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PSModulePath = [IO.Path]::Combine($PSHOME, 'Modules')
try {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { exit 20 }
    if (-not [Environment]::Is64BitProcess) { exit 21 }
    $pf = [Environment]::GetFolderPath([Environment+SpecialFolder]::ProgramFiles)
    $trusted = Join-Path $pf 'Huaxia\HuaxiaQidian'
    if ([IO.Path]::GetFullPath($PSScriptRoot) -ne $trusted) { exit 21 }
    foreach ($path in @((Join-Path $pf 'Huaxia'), $trusted, (Join-Path $trusted 'payload'))) {
        if ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { exit 21 }
    }
    $system = [Environment]::SystemDirectory
    $reboot = $false
    # A fully qualified system module avoids user-scoped PowerShell module discovery.
    Import-Module (Join-Path $system 'WindowsPowerShell\v1.0\Modules\Dism\Dism.psd1') -ErrorAction Stop
    foreach ($name in @('Microsoft-Windows-Subsystem-Linux', 'VirtualMachinePlatform')) {
        $s = (Get-WindowsOptionalFeature -Online -FeatureName $name).State.ToString()
        if ($s -eq 'EnablePending' -or $s -eq 'DisablePending') { $reboot = $true; continue }
        if ($s -ne 'Enabled') {
            $r = Enable-WindowsOptionalFeature -Online -FeatureName $name -All -LimitAccess -NoRestart -ErrorAction Stop
            if ($r.RestartNeeded) { $reboot = $true }
        }
    }
    if ($reboot) { exit 10 }
    # Keep newer MSI/Store WSL. --version is a local query on the installed package.
    $knownInstall = [IO.File]::Exists((Join-Path $pf 'WSL\wsl.exe'))
    if (-not $knownInstall) {
        try {
            Import-Module (Join-Path $system 'WindowsPowerShell\v1.0\Modules\Appx\Appx.psd1') -ErrorAction Stop
            $store = @(Get-AppxPackage -AllUsers -Name MicrosoftCorporationII.WindowsSubsystemForLinux -ErrorAction Stop)
            if (@($store | Where-Object { $_.Version -ge [version]'2.5.9' }).Count -gt 0) { exit 0 }
        } catch {}
    }
    if ($knownInstall) {
        $version = (& (Join-Path $pf 'WSL\wsl.exe') --version 2>$null | Out-String).Replace([string][char]0, '').Trim()
        if ($LASTEXITCODE -eq 0 -and $version -match '(?m)(\d+\.\d+\.\d+(?:\.\d+)?)' -and
            ([version]$Matches[1] -ge [version]'2.5.9')) { exit 0 }
    }
    $msi = Join-Path $trusted 'payload\wsl.msi'
    if ((Get-Item -LiteralPath $msi).Attributes -band [IO.FileAttributes]::ReparsePoint) { exit 21 }
    $file = [IO.File]::Open($msi, 'Open', 'Read', 'Read')
    try {
        $algorithm = [Security.Cryptography.SHA256]::Create()
        try { $hash = [BitConverter]::ToString($algorithm.ComputeHash($file)).Replace('-', '') }
        finally { $algorithm.Dispose() }
        if ($hash -ne 'FFC88065B767806451B2EADB92C3AD3D4031F2D34B5C93E84250B17CC00DBBF7') { exit 22 }
        $proc = Start-Process -FilePath (Join-Path $system 'msiexec.exe') -ArgumentList ('/i "' + $msi + '" /qn /norestart') -Wait -PassThru
        if ($proc.ExitCode -in @(3010,1641)) { exit 10 }
        if ($proc.ExitCode -eq 1618) { exit 24 }
        if ($proc.ExitCode -ne 0) { exit 23 }
    } finally { $file.Dispose() }
    exit 0
} catch { exit 25 }
