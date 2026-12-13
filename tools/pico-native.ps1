# Native Windows bring-up for the Pico -> Bitwig bridge. No WSL, no usbipd,
# no admin shell.
#
#   Pico USB (WinUSB/libusbK driver, installed once via Zadig)
#     -> pico-udp-midi-bridge.exe (this window)
#     -> UDP 127.0.0.1:$UdpPort -> udp_midi_receiver.py -> loopMIDI "Pico In" -> Bitwig
#   Bitwig -> loopMIDI "Pico Out" -> receiver sink -> UDP 127.0.0.1:$LedPort -> exe -> LEDs
#
# One-time setup (see docs/reference/pico-native-windows.md):
#   - Zadig: WinUSB (or libusbK) driver on BOTH Pico USB identities
#     (pre-firmware 2139:0001 and post-firmware 2139:0101)
#   - usbipd unbind the Pico if it was bound for the WSL flow
#   - VC++ 2008 SP1 x86 redistributable (pico_decoder_1_0_0.dll needs MSVCR90)
#   - pico_decoder_1_0_0.dll next to pico-udp-midi-bridge.exe
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File pico-native.ps1 `
#       -BitwigInputPort "Pico In" -BitwigOutputPort "Pico Out"

param(
    [string]$BitwigInputPort = "",
    [string]$BitwigOutputPort = "",
    [int]$UdpPort = 5005,
    [int]$LedPort = 5006,
    [string]$BridgeExe = "",
    [string]$ReceiverPath = "",
    [string]$Mode = "stable",
    [string]$DeviceFilter = "pico",
    [string]$DebugScope = "all",
    [switch]$DebugBridge,
    [switch]$DebugReceiver,
    [switch]$SinkDebug,
    [switch]$SkipReceiver,
    [switch]$SkipSink,
    [switch]$SkipLedForward
)

$ErrorActionPreference = "Stop"

function Resolve-RepoRoot {
    $scriptDir = $PSScriptRoot
    return (Resolve-Path (Join-Path $scriptDir "..")).ProviderPath
}

function Add-CandidatePath([ref]$List, [string]$BasePath, [string]$ChildPath) {
    if ($BasePath) {
        $List.Value += (Join-Path $BasePath $ChildPath)
    }
}

function Resolve-FirstExisting([string[]]$Candidates, [string]$Label) {
    foreach ($candidate in $Candidates) {
        if ($candidate -and (Test-Path $candidate)) {
            return (Resolve-Path $candidate).ProviderPath
        }
    }
    throw "Could not find $Label. Checked: $($Candidates -join ', ')"
}

function Resolve-PythonCommand {
    foreach ($name in @("py", "python")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) {
            return $cmd.Name
        }
    }
    throw "Could not find a Python launcher. Install Python for Windows and ensure 'py' or 'python' is on PATH."
}

function Get-ManagedProcesses([string[]]$Patterns) {
    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue
    foreach ($proc in $procs) {
        $cmd = $proc.CommandLine
        if (-not $cmd) {
            continue
        }
        foreach ($pattern in $Patterns) {
            if ($cmd -like "*$pattern*") {
                $proc
                break
            }
        }
    }
}

function Stop-StaleReceiverProcesses() {
    $patterns = @("udp_midi_receiver.py")
    $procs = @(Get-ManagedProcesses -Patterns $patterns)
    if ($procs.Count -eq 0) {
        return
    }

    Write-Host "Stopping stale Windows MIDI receiver process(es)"
    foreach ($proc in $procs) {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 250
}

$scriptDir = (Resolve-Path $PSScriptRoot).ProviderPath
$repoRoot = ""
try { $repoRoot = Resolve-RepoRoot } catch { }

if (-not $BridgeExe) {
    $exeCandidates = @()
    Add-CandidatePath ([ref]$exeCandidates) $scriptDir "pico-udp-midi-bridge.exe"
    Add-CandidatePath ([ref]$exeCandidates) $repoRoot "build-win-native\release\bin\pico-udp-midi-bridge.exe"
    $BridgeExe = Resolve-FirstExisting $exeCandidates "pico-udp-midi-bridge.exe"
}

$exeDir = Split-Path -Parent $BridgeExe
if (-not (Test-Path (Join-Path $exeDir "pico_decoder_1_0_0.dll"))) {
    throw "pico_decoder_1_0_0.dll not found next to $BridgeExe (copy it from resources\picodecoder\windows\x86\)"
}

if (-not $ReceiverPath) {
    $receiverCandidates = @()
    Add-CandidatePath ([ref]$receiverCandidates) $scriptDir "udp_midi_receiver.py"
    Add-CandidatePath ([ref]$receiverCandidates) $repoRoot "tools\udp_midi_receiver.py"
    $ReceiverPath = Resolve-FirstExisting $receiverCandidates "udp_midi_receiver.py"
}

if (-not $BitwigInputPort) {
    throw "Pass -BitwigInputPort (the loopMIDI port Bitwig reads, e.g. 'Pico In')."
}
if ((-not $SkipSink) -and (-not $BitwigOutputPort)) {
    throw "Pass -BitwigOutputPort (the loopMIDI port Bitwig writes, e.g. 'Pico Out'), or -SkipSink."
}

# a leftover bridge instance holds the USB interface and stalls the new
# one's connect for tens of seconds -- always clear it first. Graceful
# close first: a hard kill mid-stream resets the Pico and firmware drops,
# turning the next start into a ~30s cold boot.
$staleBridges = @(Get-Process -Name "pico-udp-midi-bridge" -ErrorAction SilentlyContinue)
if ($staleBridges.Count -gt 0) {
    Write-Host "Stopping stale bridge process(es)"
    foreach ($proc in $staleBridges) {
        # via cmd so taskkill stderr can't trip $ErrorActionPreference=Stop
        # (a console bridge that refuses the graceful close must fall through to the force kill below)
        & cmd /c "taskkill /PID $($proc.Id) >nul 2>&1"
    }
    $deadline = (Get-Date).AddSeconds(6)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-Process -Name "pico-udp-midi-bridge" -ErrorAction SilentlyContinue)) {
            break
        }
        Start-Sleep -Milliseconds 250
    }
    $remaining = @(Get-Process -Name "pico-udp-midi-bridge" -ErrorAction SilentlyContinue)
    if ($remaining.Count -gt 0) {
        Write-Host "Bridge did not close gracefully; force killing"
        $remaining | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 500
    }
}

if (-not $SkipReceiver) {
    Stop-StaleReceiverProcesses
    $pythonCmd = Resolve-PythonCommand
    $quotedReceiver = $ReceiverPath.Replace("'", "''")
    $quotedPortName = $BitwigInputPort.Replace("'", "''")
    $command = "$pythonCmd '$quotedReceiver' --out '$quotedPortName' --port $UdpPort"
    if (-not $SkipSink) {
        $quotedSinkPortName = $BitwigOutputPort.Replace("'", "''")
        $command = "$command --sink-in '$quotedSinkPortName'"
        if (-not $SkipLedForward) {
            $command = "$command --forward-host 127.0.0.1 --forward-port $LedPort"
        }
    }
    if ($DebugReceiver) {
        $command = "$command --debug"
    }
    if ($SinkDebug) {
        $command = "$command --sink-debug"
    }
    Write-Host "Starting UDP MIDI receiver for '$BitwigInputPort' on UDP $UdpPort"
    # The receiver opens its MIDI ports again by itself when Windows drops them (2026-12-13) and writes
    # receiver-state.json beside itself. This loop only brings python back if it dies; exit 0 (Ctrl+C) ends it.
    # Single quotes only: the string crosses a Windows command line.
    $loop = "while (`$true) { $command; if (`$LASTEXITCODE -eq 0) { break }; Write-Host ('receiver exited (code ' + `$LASTEXITCODE + '); restarting in 2s'); Start-Sleep -Seconds 2 }"
    Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoExit", "-Command", $loop) | Out-Null
}

$bridgeLedPort = $LedPort
if ($SkipSink -or $SkipLedForward) {
    $bridgeLedPort = 0
}
$debugFlag = 0
if ($DebugBridge) {
    $debugFlag = 1
}

Write-Host "Starting native bridge: $BridgeExe 127.0.0.1 $UdpPort $debugFlag $Mode $DebugScope $bridgeLedPort $DeviceFilter"
Write-Host "(Ctrl+C stops it; the receiver window stays up for reuse)"

# The EigenD-era USB teardown can crash the bridge when the Pico is
# unplugged while running. Recovery is process-level: relaunch on abnormal
# exit (clean Ctrl+C exits 0 and stops the loop). Repeated immediate
# failures abort so a broken setup doesn't spin forever.
$fastFailures = 0
while ($true) {
    $startedAt = Get-Date
    & $BridgeExe 127.0.0.1 $UdpPort $debugFlag $Mode $DebugScope $bridgeLedPort $DeviceFilter
    $exitCode = $LASTEXITCODE
    if ($exitCode -eq 0) {
        break
    }
    $ranSeconds = ((Get-Date) - $startedAt).TotalSeconds
    if ($ranSeconds -lt 10) {
        $fastFailures++
        if ($fastFailures -ge 3) {
            Write-Host "Bridge failed $fastFailures times within seconds of starting (last exit code $exitCode). Giving up."
            break
        }
    } else {
        $fastFailures = 0
    }
    Write-Host "Bridge exited abnormally (code $exitCode) - most likely a USB unplug. Restarting in 2s (Ctrl+C to stop)"
    Start-Sleep -Seconds 2
}
