# Start the three demo merchants on the ports the agent's merchants.json expects.
# Each runs in its own window. Stop them with Stop-Process or by closing the windows.
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

$merchants = @(
    @{ menu = "trattoria-north-beach"; port = 8090 },
    @{ menu = "sakura-izakaya";        port = 8091 },
    @{ menu = "casa-verde-mex";        port = 8092 }
)

foreach ($m in $merchants) {
    Write-Host "Starting $($m.menu) on port $($m.port)"
    $env:UCP_MENU = $m.menu
    $env:UCP_SERVER_PORT = "$($m.port)"
    Start-Process -FilePath "uv" -ArgumentList @("run", "python", "server.py") -WorkingDirectory $here
    Start-Sleep -Milliseconds 400
}

Write-Host "All three merchants launched (8090/8091/8092)."
