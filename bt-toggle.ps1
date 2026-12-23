param([string]$State = "On")   # On | Off

[Windows.Devices.Radios.Radio,Windows.Devices.Radios,ContentType=WindowsRuntime] | Out-Null
Add-Type -AssemblyName System.Runtime.WindowsRuntime

$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]

function Await($WinRtTask, $ResultType) {
    $m = $asTask.MakeGenericMethod($ResultType)
    $netTask = $m.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

$access = Await ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) ([Windows.Devices.Radios.RadioAccessStatus])
if ($access -ne 'Allowed') { Write-Output "ACCESS_DENIED"; exit 2 }

$radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])

if ($State -eq 'Query') {
    foreach ($r in $radios) { if ($r.Kind -eq 'Bluetooth') { Write-Output "$($r.Name):$($r.State)" } }
    exit 0
}

$changed = @()
foreach ($r in $radios) {
    if ($r.Kind -eq 'Bluetooth' -and $r.State -ne $State) {
        $res = Await ($r.SetStateAsync([Windows.Devices.Radios.RadioState]::$State)) ([Windows.Devices.Radios.RadioAccessStatus])
        $changed += "$($r.Name):$res"
    }
}
if ($changed) { Write-Output ("OK " + ($changed -join ',')) } else { Write-Output "NOCHANGE" }
