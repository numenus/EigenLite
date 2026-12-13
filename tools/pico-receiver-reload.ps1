# Reload ONLY the Pico's UDP->MIDI receiver (python on UDP 5005), e.g. after a new udp_midi_receiver.py.
# Its window (pico-native.ps1) runs a restart loop: stop the python, the loop starts it again in ~2s.
# The bridge exe (UDP 5006, holds the Pico's USB) is never touched. Dry run unless -Go.
param([switch]$Go, [int]$Port = 5005)
$ErrorActionPreference = 'Stop'
$e = Get-NetUDPEndpoint -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $e) { "nothing holds UDP ${Port}: no receiver to reload (start it with pico-native.ps1)"; exit 1 }
$old = $e.OwningProcess
$p = Get-CimInstance Win32_Process -Filter "ProcessId=$old"
if ($p.Name -notlike 'python*' -or $p.CommandLine -notlike '*udp_midi_receiver.py*') {
  "UDP $Port is held by $old ($($p.Name)), which is not the receiver: nothing stopped"; exit 1
}
$bridge = @(Get-Process -Name 'pico-udp-midi-bridge' -ErrorAction SilentlyContinue)
"receiver: python $old"
"bridge before: " + (($bridge | ForEach-Object { "$($_.Id) started $($_.StartTime.ToString('MM-dd HH:mm:ss'))" }) -join ', ')
if (-not $Go) { "dry run: nothing stopped (add -Go)"; exit 0 }
Stop-Process -Id $old -Force
$new = $null
for ($i = 0; $i -lt 30 -and -not $new; $i++) {
  Start-Sleep -Milliseconds 500
  $n = Get-NetUDPEndpoint -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($n -and $n.OwningProcess -ne $old) { $new = $n.OwningProcess }
}
if ($new) { "receiver back: python $new after about $([math]::Round($i * 0.5, 1))s" }
else { "NO receiver on UDP ${Port} after 15s: its window was not running the restart loop; start it with pico-native.ps1"; exit 1 }
$bridge2 = @(Get-Process -Name 'pico-udp-midi-bridge' -ErrorAction SilentlyContinue)
"bridge after:  " + (($bridge2 | ForEach-Object { "$($_.Id) started $($_.StartTime.ToString('MM-dd HH:mm:ss'))" }) -join ', ')
