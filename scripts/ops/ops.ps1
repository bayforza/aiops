<#
.SYNOPSIS
  Run the AIOps copilot from a Windows workstation against a live cluster (default: dc01-ops-rke2-vmw).

.DESCRIPTION
  Two kubectl identities are used on purpose:
    - AdminContext: your own context. Used only to apply the RBAC once, mint the copilot's token and
      open port-forwards to the monitoring services.
    - the copilot's kubeconfig (.secrets\<name>-ro.kubeconfig): ServiceAccount aiops-copilot-ro,
      read-only. This is the only identity the copilot itself uses.

  Commands, in order:
    setup       create .venv, install the copilot, copy environments\ops.example.yaml -> ops.yaml
    rbac        apply deploy\ops\rbac-readonly.yaml (the only change made to the cluster)
    kubeconfig  write the copilot's read-only kubeconfig with a short-lived token (default 24h)
    connect     port-forward Prometheus / Alertmanager (/ Loki) to localhost, reconnecting on drops
    doctor      preflight: sources reachable, cluster access read-only
    run         start the copilot (UI: http://localhost:8080/ui/)
    disconnect  stop the port-forwards
    status      show port-forward processes and token expiry

.EXAMPLE
  .\scripts\ops\ops.ps1 setup
  .\scripts\ops\ops.ps1 rbac
  .\scripts\ops\ops.ps1 kubeconfig
  .\scripts\ops\ops.ps1 connect
  .\scripts\ops\ops.ps1 doctor
  .\scripts\ops\ops.ps1 run

.EXAMPLE
  # Admin context goes through the Rancher proxy: give the RKE2 API endpoint directly.
  .\scripts\ops\ops.ps1 kubeconfig -ApiServer https://10.0.0.10:6443 -CaFile C:\certs\rke2-ca.crt
#>
[CmdletBinding()]
param(
  [Parameter(Position = 0, Mandatory = $true)]
  [ValidateSet('setup', 'rbac', 'kubeconfig', 'connect', 'disconnect', 'doctor', 'run', 'status')]
  [string]$Command,

  [string]$Cluster = 'dc01-ops-rke2-vmw',
  [string]$AdminContext = 'dc01-ops-rke2-vmw',
  [string]$Config = 'environments\ops.yaml',

  [string]$MonitoringNamespace = 'cattle-monitoring-system',
  [string]$PrometheusService = 'rancher-monitoring-prometheus',
  [int]$PrometheusPort = 9090,
  [string]$AlertmanagerService = 'rancher-monitoring-alertmanager',
  [int]$AlertmanagerPort = 9093,
  [string]$LokiNamespace = '',
  [string]$LokiService = '',
  [int]$LokiPort = 3100,

  [string]$TokenDuration = '24h',
  [string]$ApiServer = '',
  [string]$CaFile = ''
)

$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
Set-Location $Root
$Secrets = Join-Path $Root '.secrets'
$Kubeconfig = Join-Path $Secrets "$Cluster-ro.kubeconfig"
$RoContext = "$Cluster-ro"
$PidFile = Join-Path $Secrets "$Cluster-portforward.pids"
$Python = Join-Path $Root '.venv\Scripts\python.exe'

function Need([string]$exe) {
  if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { throw "$exe not found in PATH" }
}

function Kadmin { & kubectl --context $AdminContext @args; if ($LASTEXITCODE) { throw "kubectl $args failed" } }

function Ensure-Secrets {
  if (-not (Test-Path $Secrets)) {
    New-Item -ItemType Directory $Secrets | Out-Null
    # Only the current user may read the token.
    icacls $Secrets /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)F" | Out-Null
  }
}

switch ($Command) {

  'setup' {
    Need py
    if (-not (Test-Path $Python)) { & py -3 -m venv .venv }
    & $Python -m pip install -q --upgrade pip
    & $Python -m pip install -q -e '.[dev]'
    if (-not (Test-Path $Config)) {
      Copy-Item environments\ops.example.yaml $Config
      Write-Host "created $Config - review namespaces, gitops.repo_path and llm before 'doctor'"
    }
    Write-Host 'setup done'
  }

  'rbac' {
    Need kubectl
    Write-Host "Applying the read-only ServiceAccount/ClusterRole to $AdminContext (namespace aiops-system)."
    Kadmin apply -f deploy\ops\rbac-readonly.yaml
  }

  'kubeconfig' {
    Need kubectl
    Ensure-Secrets
    $token = (& kubectl --context $AdminContext -n aiops-system create token aiops-copilot-ro --duration $TokenDuration)
    if ($LASTEXITCODE -or -not $token) { throw "could not create a token (did you run 'rbac'?)" }

    $server = $ApiServer
    $caData = ''
    if (-not $server) {
      $server = (& kubectl config view --minify --context $AdminContext -o "jsonpath={.clusters[0].cluster.server}")
      $caData = (& kubectl config view --raw --minify --context $AdminContext -o "jsonpath={.clusters[0].cluster.certificate-authority-data}")
    }
    if ($server -match '/k8s/clusters/') {
      throw "$AdminContext goes through the Rancher proxy ($server), which does not accept ServiceAccount tokens. " +
            "Pass -ApiServer https://<rke2-api>:6443 (and -CaFile) or use Rancher's authorized cluster endpoint."
    }

    if (Test-Path $Kubeconfig) { Remove-Item $Kubeconfig }
    $kc = @('--kubeconfig', $Kubeconfig)
    if ($CaFile) {
      & kubectl config @kc set-cluster $Cluster --server $server --certificate-authority $CaFile --embed-certs=true | Out-Null
    } elseif ($caData) {
      $tmp = New-TemporaryFile
      [IO.File]::WriteAllBytes($tmp.FullName, [Convert]::FromBase64String($caData))
      & kubectl config @kc set-cluster $Cluster --server $server --certificate-authority $tmp.FullName --embed-certs=true | Out-Null
      Remove-Item $tmp
    } else {
      throw "no CA for ${server}: pass -CaFile (TLS verification is never switched off)"
    }
    & kubectl config @kc set-credentials aiops-copilot-ro --token $token | Out-Null
    & kubectl config @kc set-context $RoContext --cluster $Cluster --user aiops-copilot-ro | Out-Null
    & kubectl config @kc use-context $RoContext | Out-Null
    $minutes = if ($TokenDuration -match '^(\d+)h$') { [int]$Matches[1] * 60 }
               elseif ($TokenDuration -match '^(\d+)m$') { [int]$Matches[1] } else { 0 }
    if ($minutes) { (Get-Date).AddMinutes($minutes).ToString('o') | Set-Content (Join-Path $Secrets "$Cluster-token.expires") }

    Write-Host "wrote $Kubeconfig (context $RoContext, token valid $TokenDuration)"
    Write-Host 'can the copilot write? (every line must be "no"):'
    foreach ($probe in 'create pods', 'delete pods', 'patch deployments', 'get secrets') {
      $verb, $res = $probe -split ' '
      $answer = (& kubectl --kubeconfig $Kubeconfig auth can-i $verb $res -A 2>$null)
      Write-Host ("  {0,-18} {1}" -f $probe, $answer)
    }
  }

  'connect' {
    Need kubectl
    Ensure-Secrets
    if (Test-Path $PidFile) { Write-Host "already connected (run 'disconnect' first)"; break }
    $forwards = @(
      @{ ns = $MonitoringNamespace; svc = $PrometheusService; local = 19090; remote = $PrometheusPort },
      @{ ns = $MonitoringNamespace; svc = $AlertmanagerService; local = 19093; remote = $AlertmanagerPort }
    )
    if ($LokiService) {
      $forwards += @{ ns = ($(if ($LokiNamespace) { $LokiNamespace } else { $MonitoringNamespace }));
                      svc = $LokiService; local = 13100; remote = $LokiPort }
    }
    $pids = @()
    foreach ($f in $forwards) {
      Kadmin -n $f.ns get svc $f.svc -o name | Out-Null   # fail early on a wrong service name
      # Restart the forward when it drops (pod restart, VPN blip).
      $loop = "while (`$true) { kubectl --context $AdminContext -n $($f.ns) port-forward svc/$($f.svc) " +
              "$($f.local):$($f.remote) --address 127.0.0.1; Start-Sleep -Seconds 3 }"
      $p = Start-Process powershell -ArgumentList '-NoProfile', '-WindowStyle', 'Hidden', '-Command', $loop -PassThru
      $pids += $p.Id
      Write-Host ("  {0}/{1}:{2} -> http://localhost:{3}" -f $f.ns, $f.svc, $f.remote, $f.local)
    }
    $pids -join "`n" | Set-Content $PidFile
  }

  'disconnect' {
    if (-not (Test-Path $PidFile)) { Write-Host 'not connected'; break }
    foreach ($id in Get-Content $PidFile) {
      Get-CimInstance Win32_Process -Filter "ParentProcessId=$id" -ErrorAction SilentlyContinue |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
      Stop-Process -Id $id -Force -ErrorAction SilentlyContinue
    }
    Remove-Item $PidFile
    Write-Host 'port-forwards stopped'
  }

  'status' {
    if (Test-Path $PidFile) {
      foreach ($id in Get-Content $PidFile) {
        $alive = [bool](Get-Process -Id $id -ErrorAction SilentlyContinue)
        Write-Host ("  port-forward loop pid {0}: {1}" -f $id, $(if ($alive) { 'running' } else { 'gone' }))
      }
    } else { Write-Host '  port-forwards: not connected' }
    $exp = Join-Path $Secrets "$Cluster-token.expires"
    if (Test-Path $exp) {
      $t = [DateTime]::Parse((Get-Content $exp))
      Write-Host ("  copilot token expires {0:u}{1}" -f $t, $(if ($t -lt (Get-Date)) { "  (EXPIRED: run 'kubeconfig')" } else { '' }))
    } else { Write-Host "  copilot token: none (run 'kubeconfig')" }
  }

  'doctor' { & $Python -m aiops_copilot.cli -c $Config doctor; exit $LASTEXITCODE }

  'run' {
    & $Python -m aiops_copilot.cli -c $Config doctor
    if ($LASTEXITCODE) { throw "doctor failed: fix the checks above first" }
    & $Python -m aiops_copilot.cli -c $Config serve
  }
}
