# Current trader's per-user WSL environment. All stdout is a single JSON object.
#requires -Version 5.1
[CmdletBinding()]
param([Parameter(Mandatory=$true)][ValidateSet('Check','Prepare','Start','Stop','Status')][string]$Action)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$utf8 = New-Object Text.UTF8Encoding($false)
$distro = 'Huaxia-Qidian'
$root = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'HuaxiaQidian'
$instance = Join-Path $root 'wsl'
$payload = Join-Path $PSScriptRoot 'payload'
$system = [Environment]::SystemDirectory
$wsl = Join-Path $system 'wsl.exe'
$helper = '/opt/huaxia/bin/hx-guest'
$kernelSha = '35a985bc223ff71d8bd0bee181a0325597bc265b09d16110f1e2ec59dec55662'
$markerPath = Join-Path $root 'bootstrap-state.json'
$result = [ordered]@{ ok=$false; action=$Action; status='BOOTSTRAP_FAILED'; registered=$false; features_ready=$null; wsl_installed=$false }
$exitCode = 1
$lock = $null

function Fail([string]$Code) { throw (New-Object InvalidOperationException($Code)) }

function Quote-Argument([string]$Value) {
    if ($Value -match '[\x00-\x1f]') { Fail 'INVALID_ARGUMENT' }
    # Older wsl.exe treats quoted standalone switches as Linux commands.
    if ($Value.Length -gt 0 -and $Value -notmatch '[\s"]') { return $Value }
    # Windows CommandLineToArgvW convention for embedded quotes and final backslashes.
    return '"' + (($Value -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
}

function Wsl-Text([byte[]]$Bytes) {
    if ($Bytes.Length -eq 0) { return '' }
    # WSL commands may be UTF-16LE while an executed Linux program prints UTF-8.
    $enc = if (([Array]::IndexOf($Bytes,[byte]0) -ge 0) -or
        ($Bytes.Length -ge 2 -and $Bytes[0] -eq 255 -and $Bytes[1] -eq 254)) { [Text.Encoding]::Unicode } else { $utf8 }
    return $enc.GetString($Bytes).TrimStart([char]0xFEFF).Trim()
}

function Invoke-WslOnce([string[]]$Argument, [int]$TimeoutSeconds=30) {
    if (-not [IO.File]::Exists($wsl)) { Fail 'WSL_UNAVAILABLE' }
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $wsl
    $info.Arguments = ($Argument | ForEach-Object { Quote-Argument $_ }) -join ' '
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = $utf8
    $info.StandardErrorEncoding = $utf8
    $info.EnvironmentVariables['WSL_UTF8'] = '1'
    $p = New-Object Diagnostics.Process
    $p.StartInfo = $info
    $stdout=[IO.MemoryStream]::new(); $stderr=[IO.MemoryStream]::new()
    try {
        if (-not $p.Start()) { Fail 'WSL_LAUNCH_FAILED' }
        $outTask = $p.StandardOutput.BaseStream.CopyToAsync($stdout)
        $errTask = $p.StandardError.BaseStream.CopyToAsync($stderr)
        if (-not $p.WaitForExit($TimeoutSeconds * 1000)) {
            # Only this wsl.exe client is closed. The shared WSL VM stays untouched.
            try { $p.Kill() } catch {}
            Fail 'WSL_COMMAND_TIMEOUT'
        }
        $null=$outTask.GetAwaiter().GetResult(); $null=$errTask.GetAwaiter().GetResult()
        return [pscustomobject]@{ Code=$p.ExitCode; Text=(Wsl-Text $stdout.ToArray()); ErrorText=(Wsl-Text $stderr.ToArray()) }
    } finally { $p.Dispose(); $stdout.Dispose(); $stderr.Dispose() }
}

function Invoke-Wsl([string[]]$Argument,[int]$TimeoutSeconds=30) {
    # Import has independent registry/VHD recovery; do not repeat it blindly.
    $canRetry = $Argument[0] -notin @('--import','--import-in-place')
    for ($attempt=0; $attempt -lt 3; $attempt++) {
        $call = Invoke-WslOnce $Argument $TimeoutSeconds
        $busy = ($call.Text+' '+$call.ErrorText) -match '(?i)503|HCS_E_SERVICE_NOT_AVAILABLE'
        if ($call.Code -eq 0 -or -not $canRetry -or -not $busy) { return $call }
        if ($attempt -lt 2) { Start-Sleep -Milliseconds (600 * ($attempt+1)) }
    }
    Fail 'WSL_SERVICE_UNAVAILABLE'
}

function Get-Registrations {
    $path = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss'
    if (Test-Path -LiteralPath $path) {
        foreach ($key in Get-ChildItem -LiteralPath $path -ErrorAction Stop) {
            $reg = Get-ItemProperty -LiteralPath $key.PSPath -ErrorAction Stop
            if ($reg.DistributionName) { $reg }
        }
    }
}

function Full-Path([string]$Path) {
    return [IO.Path]::GetFullPath(($Path -replace '^\\\\\?\\','')).TrimEnd('\')
}

function Inspect-Registrations {
    $all = @(Get-Registrations)
    $ours = @($all | Where-Object DistributionName -eq $distro)
    $result.registered = $ours.Count -gt 0
    if ($ours.Count -gt 1) { Fail 'DISTRO_NAME_CONFLICT' }
    if ($ours.Count -eq 1) {
        if ((Full-Path $ours[0].BasePath) -ne (Full-Path $instance) -or -not [IO.File]::Exists($markerPath)) { Fail 'DISTRO_NAME_CONFLICT' }
        if ($ours[0].Version -ne 2) { Fail 'DISTRO_VERSION_CONFLICT' }
    }
    return ($all.Count - $ours.Count)
}

function Wsl-IsCurrent {
    $pf = [Environment]::GetFolderPath('ProgramFiles')
    $known = Test-Path -LiteralPath (Join-Path $pf 'WSL\wsl.exe') -PathType Leaf
    if (-not $known) {
        try { $known = $null -ne (Get-AppxPackage -Name MicrosoftCorporationII.WindowsSubsystemForLinux -ErrorAction Stop | Select-Object -First 1) } catch {}
    }
    if (-not $known -or -not [IO.File]::Exists($wsl)) { return $false }
    $v = Invoke-Wsl @('--version') 15
    return ($v.Code -eq 0 -and $v.Text -match '(?m)(\d+\.\d+\.\d+(?:\.\d+)?)' -and ([version]$Matches[1] -ge [version]'2.5.9'))
}

function Features-Ready {
    try {
        $f = @(Get-CimInstance -ClassName Win32_OptionalFeature -Filter "Name='VirtualMachinePlatform' OR Name='Microsoft-Windows-Subsystem-Linux'" -ErrorAction Stop)
        if ($f.Count -eq 2) { return (@($f | Where-Object InstallState -ne 1).Count -eq 0) }
    } catch {}
    return $null
}

function Has-RunningWsl2 {
    $versionTwo = @(Get-Registrations | Where-Object Version -eq 2)
    if ($versionTwo.Count -eq 0) { return $false }
    $listing = Invoke-Wsl @('--list','--running','--quiet') 20
    if ($listing.Code -ne 0) { return $false }
    $names = @($listing.Text -split '\r?\n' | ForEach-Object { $_.Trim() })
    foreach ($registration in $versionTwo) {
        if ($names -contains $registration.DistributionName) { return $true }
    }
    return $false
}

function Read-State {
    if ([IO.File]::Exists($markerPath)) {
        try { $state = [IO.File]::ReadAllText($markerPath) | ConvertFrom-Json -ErrorAction Stop } catch { Fail 'STATE_INVALID' }
        if ($state.owner -ne 'huaxia-qidian-v1' -or $state.phase -notin @('new','importing','imported','ready')) { Fail 'STATE_INVALID' }
        if ($null -eq $state.PSObject.Properties['wait_kernel']) { $state | Add-Member -NotePropertyName wait_kernel -NotePropertyValue $false }
        return $state
    }
    return [pscustomobject]@{ owner='huaxia-qidian-v1'; phase='new'; wait_boot=''; wait_kernel=$false }
}

function Save-State($State) {
    $tmp = Join-Path $root ('bootstrap-' + [guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($tmp, ($State | ConvertTo-Json -Compress), $utf8)
        if ([IO.File]::Exists($markerPath)) { [IO.File]::Replace($tmp,$markerPath,(Join-Path $root 'bootstrap-state.previous.json')) }
        else { [IO.File]::Move($tmp,$markerPath) }
    } finally { if ([IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) } }
}

function Boot-Stamp {
    $os = Get-CimInstance -ClassName Win32_OperatingSystem -Property LastBootUpTime -ErrorAction Stop
    return $os.LastBootUpTime.ToUniversalTime().Ticks.ToString()
}

function Test-WaitKernel($State) {
    if (-not $State.wait_kernel) { return $false }
    $pending = if ($State.wait_kernel -is [string]) {
        ($State.wait_kernel -eq (Boot-Stamp)) -and (Has-RunningWsl2)
    } else {
        [bool](Has-RunningWsl2)
    }
    if ($pending) { return $true }
    $State.wait_kernel = $false
    try { Save-State $State } catch {}
    return $false
}

function Ensure-System($State) {
    if ($State.wait_boot -and $State.wait_boot -eq (Boot-Stamp)) { Fail 'REBOOT_REQUIRED' }
    if ($result.features_ready -eq $true -and $result.wsl_installed) { return }
    $trusted = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'Huaxia\HuaxiaQidian'
    if ((Full-Path $PSScriptRoot) -ne (Full-Path $trusted)) { Fail 'SYSTEM_HELPER_REQUIRES_INSTALLED_LOCATION' }
    $tool = Join-Path $trusted 'bootstrap-system.ps1'
    if (-not [IO.File]::Exists($tool)) { Fail 'SYSTEM_HELPER_MISSING' }
    $vector = @('-NoProfile','-NonInteractive','-ExecutionPolicy','RemoteSigned','-File',$tool)
    $argsText = ($vector | ForEach-Object { Quote-Argument $_ }) -join ' '
    try {
        $proc = Start-Process -FilePath (Join-Path $system 'WindowsPowerShell\v1.0\powershell.exe') -ArgumentList $argsText -Verb RunAs -Wait -PassThru
    } catch {
        if ($_.Exception.NativeErrorCode -eq 1223 -or $_.Exception.HResult -eq -2147023673) { Fail 'ELEVATION_DECLINED' }
        Fail 'SYSTEM_HELPER_LAUNCH_FAILED'
    }
    switch ($proc.ExitCode) {
        0 { $result.features_ready=$true; $result.wsl_installed=Wsl-IsCurrent; if (-not $result.wsl_installed) { Fail 'WSL_INSTALL_UNCONFIRMED' } }
        10 { $State.wait_boot=Boot-Stamp; Save-State $State; Fail 'REBOOT_REQUIRED' }
        20 { Fail 'ELEVATION_DECLINED' }
        21 { Fail 'SYSTEM_HELPER_PATH_INVALID' }
        22 { Fail 'WSL_MSI_HASH_MISMATCH' }
        23 { Fail 'WSL_MSI_INSTALL_FAILED' }
        24 { Fail 'WINDOWS_INSTALLER_BUSY' }
        default { Fail 'WINDOWS_FEATURE_SETUP_FAILED' }
    }
}

function Guest([string[]]$Cmd, [int]$Seconds=30) {
    return Invoke-Wsl (@('-d',$distro,'-u','root','--exec') + $Cmd) $Seconds
}

function Probe-Binder {
    $probe = Guest @('/bin/sh','-c','grep -qw binder /proc/filesystems || test -d /sys/module/binder_linux')
    if ($probe.Code -notin @(0,1)) { Fail 'DISTRO_START_FAILED' }
    return ($probe.Code -eq 0)
}

function Kernel-Config {
    $f = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.wslconfig'
    $enc=$utf8; $s=''; $bytes=$null
    if ([IO.File]::Exists($f)) {
        $item=Get-Item -LiteralPath $f -Force
        if ($item.Length -gt 1048576 -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { Fail 'WSLCONFIG_UNSUPPORTED' }
        $bytes=[IO.File]::ReadAllBytes($f)
        $reader=[IO.StreamReader]::new([IO.MemoryStream]::new([byte[]]$bytes), [Text.UTF8Encoding]::new($false,$true), $true)
        try { $s=$reader.ReadToEnd(); $enc=$reader.CurrentEncoding } catch { Fail 'WSLCONFIG_ENCODING_UNSUPPORTED' } finally { $reader.Dispose() }
    }
    $sections=[regex]::Matches($s,'(?im)^[ \t]*\[wsl2\][ \t]*(?:[#;][^\r\n]*)?\r?$')
    if ($sections.Count -gt 1) { Fail 'WSLCONFIG_AMBIGUOUS' }
    $at=$s.Length; $kernel=$null
    if ($sections.Count) {
        $at=$sections[0].Index+$sections[0].Length
        $body=($s.Substring($at) -split '(?m)^[ \t]*\[',2)[0]
        $matchesK=[regex]::Matches($body,'(?im)^[ \t]*kernel[ \t]*=[ \t]*([^\r\n]*)')
        if ($matchesK.Count -gt 1) { Fail 'WSLCONFIG_AMBIGUOUS' }
        if ($matchesK.Count) { $kernel=$matchesK[0].Groups[1].Value.Trim() }
    }
    return [pscustomobject]@{ File=$f; Text=$s; Bytes=$bytes; Encoding=$enc; HasSection=($sections.Count -gt 0); Position=$at; Kernel=$kernel }
}

function Install-Kernel {
    $cfg=Kernel-Config
    $dir=Join-Path $root 'kernel'
    $dest=Join-Path $dir ('bzImage-' + $kernelSha)
    $encoded=$dest.Replace('\','\\')
    if ($null -ne $cfg.Kernel) {
        if ($cfg.Kernel -eq $encoded -and [IO.File]::Exists($dest) -and (Get-FileHash -LiteralPath $dest).Hash -eq $kernelSha) { return }
        Fail 'BINDER_KERNEL_CONFLICT'
    }
    if ((Inspect-Registrations) -ne 0) { Fail 'BINDER_KERNEL_CONFLICT' }
    [void][IO.Directory]::CreateDirectory($dir)
    $src=Join-Path $payload 'bzImage'
    if ((Get-FileHash -LiteralPath $src).Hash -ne $kernelSha) { Fail 'KERNEL_HASH_MISMATCH' }
    if (-not [IO.File]::Exists($dest)) {
        $pending=Join-Path $dir ([guid]::NewGuid().ToString('N') + '.tmp')
        try { [IO.File]::Copy($src,$pending); [IO.File]::Move($pending,$dest) }
        finally { if ([IO.File]::Exists($pending)) { [IO.File]::Delete($pending) } }
    }
    if ((Get-FileHash -LiteralPath $dest).Hash -ne $kernelSha) { Fail 'KERNEL_HASH_MISMATCH' }
    $nl=if ($cfg.Text.Contains("`r`n") -or -not $cfg.Text.Contains("`n")) { "`r`n" } else { "`n" }
    if ($cfg.HasSection) {
        $index=$cfg.Position
        if ($index -gt 0 -and $cfg.Text[$index-1] -eq "`r") { $index-- }
        $new=$cfg.Text.Insert($index, $nl+'kernel='+$encoded)
    } else {
        $sep=if ($cfg.Text.Length -gt 0 -and -not $cfg.Text.EndsWith("`n")) { $nl } else { '' }
        $new=$cfg.Text+$sep+'[wsl2]'+$nl+'kernel='+$encoded+$nl
    }
    $temp=$cfg.File+'.huaxia-'+[guid]::NewGuid().ToString('N')+'.tmp'
    try {
        [IO.File]::WriteAllText($temp,$new,$cfg.Encoding)
        if ($null -ne $cfg.Bytes) {
            if ([Convert]::ToBase64String([IO.File]::ReadAllBytes($cfg.File)) -ne [Convert]::ToBase64String($cfg.Bytes)) { Fail 'WSLCONFIG_CHANGED' }
            $backup=$cfg.File+'.huaxia-before-'+[guid]::NewGuid().ToString('N')+'.bak'
            [IO.File]::Replace($temp,$cfg.File,$backup)
        } else { [IO.File]::Move($temp,$cfg.File) }
    } finally { if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) } }
}

function Wsl-Path([string]$WindowsPath) {
    $v=Guest @('/usr/bin/wslpath','-u',$WindowsPath)
    if ($v.Code -ne 0 -or -not $v.Text.StartsWith('/') -or $v.Text -match '[\r\n]') { Fail 'PAYLOAD_PATH_UNAVAILABLE' }
    return $v.Text
}

function Invoke-GuestAction([string]$Name,[string[]]$Arguments=@(),[int]$Seconds=300) {
    $r=Guest (@($helper,$Name)+$Arguments) $Seconds
    $fields=[ordered]@{}
    $allow=@{ HX_INIT='^ready$'; HX_START='^ready$'; HX_STOP='^stopped$'; HX_SERVICE='^(active|inactive)$'; HX_ANDROID='^(ready|starting|stopped)$'; HX_APP='^(installed|missing|unknown)$'; HX_ADB='^(ready|unavailable)$'; HX_ERROR='^[A-Z][A-Z0-9_]{0,64}$' }
    foreach ($line in ($r.Text -split '\r?\n')) {
        if ($line -match '^([A-Z_]+)=([A-Za-z0-9_]+)$') {
            $k=$Matches[1]; $v=$Matches[2]
            if ($allow.ContainsKey($k) -and $v -cmatch $allow[$k]) { $fields[$k]=$v }
        }
    }
    $result.guest=$fields
    if ($r.Code -ne 0) {
        if ($fields.Contains('HX_ERROR')) { Fail ('GUEST_'+$fields.HX_ERROR) }
        if (($r.Text+' '+$r.ErrorText) -match '(?i)0x80370102|HCS_E_HYPERV_NOT_INSTALLED') { Fail 'VIRTUALIZATION_UNAVAILABLE' }
        if (($r.Text+' '+$r.ErrorText) -match '(?i)503|HCS_E_SERVICE_NOT_AVAILABLE') { Fail 'WSL_SERVICE_UNAVAILABLE' }
        Fail 'GUEST_ACTION_FAILED'
    }
    $expected=@{ 'init'='HX_INIT'; 'start'='HX_START'; 'stop'='HX_STOP'; 'status'='HX_SERVICE' }
    if (-not $fields.Contains($expected[$Name])) { Fail 'GUEST_ACK_MISSING' }
}

function Is-Running {
    $r=Invoke-Wsl @('--list','--running','--quiet')
    if ($r.Code -ne 0) { Fail 'WSL_STATUS_UNAVAILABLE' }
    return (($r.Text -split '\r?\n' | ForEach-Object { $_.Trim() }) -contains $distro)
}

function Prepare-Environment($State,[int]$Others) {
    foreach ($file in @('wsl.msi','bzImage','guest-rootfs.tar.gz','redroid-11.tar','qidian.apk')) {
        if (-not [IO.File]::Exists((Join-Path $payload $file))) { Fail 'PAYLOAD_MISSING' }
    }
    Ensure-System $State
    if (-not $result.registered) {
        if ($State.phase -in @('imported','ready')) { Fail 'DISTRO_REGISTRATION_MISSING' }
        if ($Others -eq 0) {
            $current=Kernel-Config
            if ($null -eq $current.Kernel) { Install-Kernel }
        }
        $hasFiles=[IO.Directory]::Exists($instance) -and $null -ne (Get-ChildItem -LiteralPath $instance -Force | Select-Object -First 1)
        if ($hasFiles -and $State.phase -ne 'importing') { Fail 'DISTRO_DIRECTORY_CONFLICT' }
        if ($hasFiles) {
            $vhd=Join-Path $instance 'ext4.vhdx'
            if (-not [IO.File]::Exists($vhd)) { Fail 'IMPORT_RECOVERY_REQUIRED' }
            $r=Invoke-Wsl @('--import-in-place',$distro,$vhd) 300
        } else {
            $State.phase='importing'; Save-State $State
            [void][IO.Directory]::CreateDirectory($instance)
            $r=Invoke-Wsl @('--import',$distro,$instance,(Join-Path $payload 'guest-rootfs.tar.gz'),'--version','2') 1800
        }
        if ($r.Code -ne 0) {
            if (($r.Text+' '+$r.ErrorText) -match '(?i)0x80370102|HCS_E_HYPERV_NOT_INSTALLED') { Fail 'VIRTUALIZATION_UNAVAILABLE' }
            if (($r.Text+' '+$r.ErrorText) -match '(?i)503|HCS_E_SERVICE_NOT_AVAILABLE') { Fail 'WSL_SERVICE_UNAVAILABLE' }
            Fail 'DISTRO_IMPORT_FAILED'
        }
        $null=Inspect-Registrations
        if (-not $result.registered) { Fail 'DISTRO_IMPORT_UNCONFIRMED' }
    }
    $check=Guest @('/usr/bin/test','-x',$helper)
    if ($check.Code -ne 0) { Fail 'DISTRO_CONTENTS_UNVERIFIED' }
    if (-not (Probe-Binder)) {
        if ((Inspect-Registrations) -gt 0) { Fail 'BINDER_KERNEL_CONFLICT' }
        Install-Kernel
        $State.wait_kernel=(Boot-Stamp); Save-State $State
        Fail 'WSL_KERNEL_RESTART_REQUIRED'
    }
    $State.phase='imported'; $State.wait_kernel=$false; Save-State $State
    $image=Wsl-Path (Join-Path $payload 'redroid-11.tar')
    $apk=Wsl-Path (Join-Path $payload 'qidian.apk')
    Invoke-GuestAction 'init' @($image,'redroid/redroid:11.0.0-latest',$apk) 1800
    $State.phase='ready'; $State.wait_boot=''; Save-State $State
}

try {
    if (-not [Environment]::Is64BitProcess -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') { Fail 'WINDOWS_X64_REQUIRED' }
    $identity=[Security.Principal.WindowsIdentity]::GetCurrent()
    if ((New-Object Security.Principal.WindowsPrincipal($identity)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { Fail 'STANDARD_USER_REQUIRED' }
    $others=Inspect-Registrations
    $state=Read-State
    $result.features_ready=Features-Ready
    $result.wsl_installed=Wsl-IsCurrent
    if ($result.wsl_installed -and $result.features_ready -ne $true -and (Has-RunningWsl2)) { $result.features_ready=$true }
    if ($Action -in @('Prepare','Start','Stop')) {
        [void][IO.Directory]::CreateDirectory($root)
        try { $lock=[IO.File]::Open((Join-Path $root 'bootstrap.lock'),'OpenOrCreate','ReadWrite','None') } catch [IO.IOException] { Fail 'OPERATION_BUSY' }
        $others=Inspect-Registrations; $state=Read-State
    }
    switch ($Action) {
        'Check' {
            if ($state.wait_boot -and $state.wait_boot -eq (Boot-Stamp)) { Fail 'REBOOT_REQUIRED' }
            if (Test-WaitKernel $state) { Fail 'WSL_KERNEL_RESTART_REQUIRED' }
            $result.status=if ($state.phase -eq 'ready' -and $result.registered) { 'PREPARED' } else { 'PREPARE_REQUIRED' }
        }
        'Prepare' { Prepare-Environment $state $others; $result.status='PREPARED' }
        'Start' {
            if (-not $result.registered -or $state.phase -ne 'ready') { Fail 'PREPARE_REQUIRED' }
            Invoke-GuestAction 'start' @() 600; $result.status='STARTED'
        }
        'Stop' {
            if ($result.registered -and (Is-Running)) { Invoke-GuestAction 'stop' @() 180 }
            $result.status='STOPPED'
        }
        'Status' {
            if ($state.wait_boot -and $state.wait_boot -eq (Boot-Stamp)) { Fail 'REBOOT_REQUIRED' }
            if (Test-WaitKernel $state) { Fail 'WSL_KERNEL_RESTART_REQUIRED' }
            $result.prepared=($state.phase -eq 'ready' -and $result.registered)
            if (-not $result.registered) { $result.status='NOT_REGISTERED' }
            elseif (-not (Is-Running)) { $result.status='STOPPED' }
            else { Invoke-GuestAction 'status'; $result.status='STATUS_OK' }
        }
    }
    $result.ok=$true; $exitCode=0
} catch {
    $reason=$_.Exception.Message
    if ($reason -cmatch '^[A-Z][A-Z0-9_]{1,85}$') { $result.status=$reason }
    if ($result.status -in @('REBOOT_REQUIRED','WSL_KERNEL_RESTART_REQUIRED')) { $exitCode=10 }
} finally { if ($null -ne $lock) { $lock.Dispose() } }
[Console]::WriteLine(($result | ConvertTo-Json -Compress -Depth 3))
exit $exitCode
