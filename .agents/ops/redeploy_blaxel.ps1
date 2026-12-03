# Deploy Conduence Blaxel services, then delete superseded image tags.
#
# There is no staging step. `bl deploy -d blaxel/<service>` packages the repo
# root as the build context (honouring the root .blaxelignore) and hoists that
# service's blaxel.toml + Dockerfile to the context root, so the committed
# directories under blaxel/ ARE the build contexts. Must run from the repo root.
param(
  [ValidateSet("mcp", "event-dispatcher", "orchestrator", "all")]
  [string]$Target = "all",
  [string]$EnvFile = ".env",
  [switch]$DryRun
)

# Continue: bl writes progress/warnings to stderr; Stop would abort on those ErrorRecords in Windows PowerShell 5.1.
$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $Root

function Get-JsonPayload([string]$Raw) {
  if (-not $Raw) { return $null }
  $text = ($Raw | Out-String).Trim()
  # bl sometimes prints a human line before/after JSON - extract the first JSON value.
  $startObj = $text.IndexOf("{")
  $startArr = $text.IndexOf("[")
  $start = -1
  if ($startObj -ge 0 -and ($startArr -lt 0 -or $startObj -lt $startArr)) { $start = $startObj }
  elseif ($startArr -ge 0) { $start = $startArr }
  if ($start -lt 0) { return $null }
  $slice = $text.Substring($start)
  try { return ($slice | ConvertFrom-Json) } catch { return $null }
}

function Get-ImageTags([string]$Ref) {
  $raw = bl get image $Ref -w conduence -o json --skip-version-warning 2>&1 | Out-String
  $d = Get-JsonPayload $raw
  if ($null -eq $d) { return @() }
  $items = if ($d -is [System.Array]) { @($d) } else { @($d) }
  $tags = @()
  foreach ($it in $items) {
    foreach ($t in @($it.spec.tags)) {
      if ($null -eq $t) { continue }
      if ($t -is [string]) { $tags += $t }
      else {
        $name = [string]$t.name
        if (-not $name) { $name = [string]$t.tag }
        if ($name) { $tags += $name }
      }
    }
  }
  return $tags
}

function Wait-Resource([string]$Kind, [string]$Name, [int]$TimeoutSec = 1200) {
  $deadline = (Get-Date).AddSeconds($TimeoutSec)
  while ((Get-Date) -lt $deadline) {
    $raw = bl get $Kind $Name -w conduence -o json --skip-version-warning 2>&1 | Out-String
    $d = Get-JsonPayload $raw
    if ($null -eq $d) {
      Write-Host "$(Get-Date -Format HH:mm:ss) $Kind/$Name waiting (no json yet)"
      Start-Sleep -Seconds 12
      continue
    }
    if ($d -is [System.Array]) { $d = $d[0] }
    $status = [string]$d.status
    $image = ""
    if ($d.spec -and $d.spec.runtime) { $image = [string]$d.spec.runtime.image }
    Write-Host "$(Get-Date -Format HH:mm:ss) $Kind/$Name $status $image"
    if ($status -eq "DEPLOYED" -or $status -eq "RUNNING" -or $status -eq "STANDBY") {
      return $image
    }
    if ($status -eq "FAILED") {
      throw "$Kind/$Name deploy FAILED"
    }
    Start-Sleep -Seconds 12
  }
  throw "$Kind/$Name deploy timed out"
}

function Get-ImageFromDeployLog([string]$LogText, [string]$ImagePrefix) {
  if (-not $LogText) { return "" }
  $m = [regex]::Matches($LogText, [regex]::Escape($ImagePrefix) + ':[A-Za-z0-9_-]+')
  if ($m.Count -eq 0) { return "" }
  return [string]$m[$m.Count - 1].Value
}

function Wait-SandboxTemplateImage([string]$ImageRef, [datetime]$Since, [int]$TimeoutSec = 1200) {
  # type=sandbox deploys a template image; there is often no persistent sandbox resource.
  $deadline = (Get-Date).AddSeconds($TimeoutSec)
  $prefix = ($ImageRef -split ":")[0]
  while ((Get-Date) -lt $deadline) {
    $raw = bl get image $prefix -w conduence -o json --skip-version-warning 2>&1 | Out-String
    $d = Get-JsonPayload $raw
    if ($null -eq $d) {
      Write-Host "$(Get-Date -Format HH:mm:ss) image/$prefix waiting (no json yet)"
      Start-Sleep -Seconds 12
      continue
    }
    if ($d -is [System.Array]) { $d = $d[0] }
    $metaStatus = ""
    if ($d.metadata) { $metaStatus = [string]$d.metadata.status }
    $status = [string]$d.status
    if (-not $status -or $status -eq "-") { $status = $metaStatus }
    $latestTag = ""
    $latestTime = $null
    foreach ($ev in @($d.metadata.events)) {
      if (-not $ev) { continue }
      $evStatus = [string]$ev.status
      if ($evStatus -ne "BUILT") { continue }
      $t = $null
      try { $t = [datetime]::Parse([string]$ev.time).ToUniversalTime() } catch { continue }
      if ($t -lt $Since.ToUniversalTime().AddMinutes(-2)) { continue }
      if ($null -eq $latestTime -or $t -gt $latestTime) {
        $latestTime = $t
      }
    }
    # Prefer explicit tags when present.
    foreach ($t in @($d.spec.tags)) {
      if ($null -eq $t) { continue }
      $name = ""
      if ($t -is [string]) { $name = $t }
      else {
        $name = [string]$t.name
        if (-not $name) { $name = [string]$t.tag }
      }
      if ($name) {
        $latestTag = if ($name -match "/") { $name } else { "${prefix}:$(($name -split ':')[-1])" }
      }
    }
    Write-Host "$(Get-Date -Format HH:mm:ss) image/$prefix $status latestBuilt=$latestTime tag=$latestTag"
    if ($status -eq "BUILT" -and $latestTime -ne $null -and $latestTime -ge $Since.ToUniversalTime().AddMinutes(-2)) {
      if ($latestTag) { return $latestTag }
      # tags API may be empty; caller should fall back to deploy-log parse
      return ""
    }
    if ($status -eq "FAILED") { throw "image/$prefix build FAILED" }
    Start-Sleep -Seconds 12
  }
  throw "image/$prefix build timed out"
}

function Update-EnvKey([string]$EnvPath, [string]$Key, [string]$Value) {
  if (-not (Test-Path $EnvPath)) { return }
  if (-not $Value) { return }
  $text = Get-Content $EnvPath -Raw
  $pattern = "(?m)^" + [regex]::Escape($Key) + "=.*$"
  $line = "$Key=$Value"
  if ($text -match $pattern) {
    $updated = [regex]::Replace($text, $pattern, $line)
  } else {
    $updated = $text.TrimEnd() + "`r`n$line`r`n"
  }
  if ($updated -ne $text) {
    Set-Content -Path $EnvPath -Value $updated -NoNewline
    Write-Host "Updated .env $line"
  }
}

function New-ServiceEnv([string]$Service) {
  # Relative path is required: `bl deploy -e C:\...` is silently ignored and
  # the revision ships with only blaxel.toml [env] (no Supabase / vendor keys).
  $outRel = ".env.blaxel.{0}" -f $Service
  $filter = Join-Path $PSScriptRoot "filter_blaxel_env.py"
  $source = if ([System.IO.Path]::IsPathRooted($EnvFile)) { $EnvFile } else { Join-Path $Root $EnvFile }
  if (-not (Test-Path $source)) { throw "env source not found: $source" }
  $pyArgs = @($filter, "--service", $Service, "--source", $source, "--out", $outRel)
  if ($DryRun) { $pyArgs += "--dry-run" }
  # filter_blaxel_env.py always prints a JSON report to stdout (even outside
  # --dry-run). PowerShell folds every line of external-process stdout into
  # this function's own return stream, so without Out-Null the caller gets
  # [reportLine1, reportLine2, ..., $out] instead of just $out - which then
  # fans out into bogus extra positional args on `bl deploy -e $mcpEnv` and
  # bogus non-path entries in $generated (breaking the cleanup Test-Path).
  & python @pyArgs | Out-Null
  if ($LASTEXITCODE -ne 0) { throw "filter_blaxel_env.py failed for $Service" }
  return $outRel
}

function Get-DispatcherUrl() {
  $dispRaw = bl get agent conduence-event-dispatcher -w conduence -o json --skip-version-warning 2>&1 | Out-String
  $dispAgent = Get-JsonPayload $dispRaw
  if ($dispAgent -is [System.Array]) { $dispAgent = $dispAgent[0] }
  if ($dispAgent -and $dispAgent.metadata) { return [string]$dispAgent.metadata.url }
  return ""
}

function Get-LiveOrchestratorImage() {
  # Current image of the deployed orchestrator resource. This is the value the
  # dispatcher must bake when the orchestrator itself is not part of this run:
  # the pool fleet is created from the dispatcher-embedded tag, so a stale
  # local BLAXEL_ORCHESTRATOR_IMAGE would wake the fleet from an old image.
  $raw = bl get sandbox conduence-orchestrator -w conduence -o json --skip-version-warning 2>&1 | Out-String
  $d = Get-JsonPayload $raw
  if ($null -eq $d) { return "" }
  if ($d -is [System.Array]) { $d = $d[0] }
  if ($d.spec -and $d.spec.runtime) {
    $img = [string]$d.spec.runtime.image
    if ($img) { return $img }
  }
  return ""
}

function Remove-OldImageTags([string]$Ref, [string]$KeepTag) {
  if (-not $KeepTag) {
    Write-Host "Skipping prune for $Ref (no keep tag)"
    return
  }
  $keepShort = ($KeepTag -split ":")[-1]
  $tags = Get-ImageTags $Ref
  foreach ($t in $tags) {
    if (-not $t) { continue }
    $short = ($t -split ":")[-1]
    if ($short -eq $keepShort) { continue }
    $target = if ($t -match "/") { $t } else { "${Ref}:${short}" }
    Write-Host "Deleting old image tag $target"
    bl delete image $target -w conduence --skip-version-warning 2>&1 | Out-Host
  }
}

$Services = @{
  mcp            = "blaxel/unified-mcp"
  "event-dispatcher" = "blaxel/event-dispatcher"
  orchestrator   = "blaxel/orchestrator-worker"
}

# Fail early and clearly rather than letting bl package a half-present repo.
foreach ($key in $Services.Keys) {
  $dir = Join-Path $Root $Services[$key]
  foreach ($required in @("blaxel.toml", "Dockerfile", "requirements.txt")) {
    $path = Join-Path $dir $required
    if (-not (Test-Path $path)) { throw "missing $required in $($Services[$key])" }
  }
}
if (-not (Test-Path (Join-Path $Root ".blaxelignore"))) {
  throw "repo-root .blaxelignore missing - deploy would upload frontend/, evals/ and .env"
}

$deployed = @()
$generated = @()
$planned = @()
# Stage order is a dependency graph, not a preference:
#   mcp - the orchestrator env embeds UNIFIED_MCP_URL, refreshed at the end of
#         the MCP stage.
#   orchestrator - deploy before the dispatcher so the freshly built image tag
#         is written to .env before the dispatcher's env is generated.
#   event-dispatcher - its baked BLAXEL_ORCHESTRATOR_IMAGE is the tag the pool
#         fleet is created from; a dispatcher deployed first would bake the
#         previous tag and wake the fleet from the old image.
if ($Target -eq "all") { $planned = @("mcp", "orchestrator", "event-dispatcher") } else { $planned = @($Target) }

try {
if ($DryRun) {
  Write-Host "Dry run: selected env key names only (no deploy, no values)."
  foreach ($svc in $planned) { New-ServiceEnv $svc | Out-Null }
  return
}

if ($Target -eq "mcp" -or $Target -eq "all") {
  $mcpEnv = New-ServiceEnv "mcp"
  $generated += $mcpEnv
  bl deploy -y -d $Services.mcp -e $mcpEnv --timeout 45m --skip-version-warning 2>&1 |
    ForEach-Object { "$_" } | Out-Host
  if ($LASTEXITCODE -ne 0) { throw "MCP bl deploy failed with exit $LASTEXITCODE" }
  $img = Wait-Resource "function" "conduence-unified-mcp-2"
  $tag = ($img -split ":")[-1]
  Remove-OldImageTags "function/conduence-unified-mcp-2" $tag
  $deployed += @{ name = "mcp"; image = $img }

  # Write back to the env file this run deploys from, not always .env: with
  # -EnvFile .env.prod the next stages generate their env from .env.prod.
  $envPathEarly = if ([System.IO.Path]::IsPathRooted($EnvFile)) { $EnvFile } else { Join-Path $Root $EnvFile }
  $fnRaw = bl get function conduence-unified-mcp-2 -w conduence -o json --skip-version-warning 2>&1 | Out-String
  $fn = Get-JsonPayload $fnRaw
  if ($fn -is [System.Array]) { $fn = $fn[0] }
  $mcpUrl = ""
  if ($fn -and $fn.metadata) { $mcpUrl = [string]$fn.metadata.url }
  Update-EnvKey $envPathEarly "UNIFIED_MCP_URL" $mcpUrl
}

$envPath = if ([System.IO.Path]::IsPathRooted($EnvFile)) { $EnvFile } else { Join-Path $Root $EnvFile }

if ($Target -eq "orchestrator" -or $Target -eq "all") {
  # The orchestrator bakes EVENT_DISPATCHER_URL for workers' completion
  # reports. The endpoint is stable across revisions, so when the dispatcher
  # resource already exists, refresh .env from the live resource first.
  $existingDispUrl = Get-DispatcherUrl
  if ($existingDispUrl) { Update-EnvKey $envPath "EVENT_DISPATCHER_URL" $existingDispUrl }

  $orchEnv = New-ServiceEnv "orchestrator"
  $generated += $orchEnv
  $orchSince = (Get-Date).ToUniversalTime()
  $orchLog = bl deploy -y -d $Services.orchestrator -e $orchEnv --timeout 45m --skip-version-warning 2>&1 |
    ForEach-Object { "$_" } | Out-String
  $orchLog | Out-Host
  if ($LASTEXITCODE -ne 0) { throw "orchestrator bl deploy failed with exit $LASTEXITCODE" }

  # Prefer the sandbox resource - it only reports the image after THIS deploy finishes.
  $img = ""
  try { $img = Wait-Resource "sandbox" "conduence-orchestrator" } catch { $img = "" }
  if (-not $img) {
    $img = Get-ImageFromDeployLog $orchLog "sandbox/conduence-orchestrator"
  }
  if (-not $img) {
    $img = Wait-SandboxTemplateImage "sandbox/conduence-orchestrator" $orchSince
  }
  if (-not $img) {
    throw "Could not resolve new BLAXEL_ORCHESTRATOR_IMAGE from deploy log or image API"
  }
  $tag = ($img -split ":")[-1]
  Remove-OldImageTags "sandbox/conduence-orchestrator" $tag
  $deployed += @{ name = "orchestrator"; image = $img }

  # Write the fresh tag BEFORE the dispatcher stage generates its env: the
  # dispatcher provisions the pool fleet from this baked value, so it must be
  # the image this run just built, never the previous one.
  Update-EnvKey $envPath "BLAXEL_ORCHESTRATOR_IMAGE" $img
  # SANDBOX_POOL_IMAGE outranks BLAXEL_ORCHESTRATOR_IMAGE in sandbox_pool.pool_image;
  # leaving a stale pin there would build the fleet from the previous image.
  Update-EnvKey $envPath "SANDBOX_POOL_IMAGE" $img
}

if ($Target -eq "event-dispatcher" -or $Target -eq "all") {
  if ($Target -ne "all") {
    # Deploying the dispatcher alone (orchestrator not part of this run):
    # refresh BLAXEL_ORCHESTRATOR_IMAGE from the live orchestrator resource so
    # the dispatcher bakes the platform's current image, not a stale local tag.
    $liveOrch = Get-LiveOrchestratorImage
    if ($liveOrch) {
      Update-EnvKey $envPath "BLAXEL_ORCHESTRATOR_IMAGE" $liveOrch
      Update-EnvKey $envPath "SANDBOX_POOL_IMAGE" $liveOrch
    } else {
      Write-Host "No live conduence-orchestrator resource; keeping .env BLAXEL_ORCHESTRATOR_IMAGE as-is"
    }
  }

  # An existing public endpoint is stable across a revision, so put it into
  # the dispatcher before this boot provisions or reconciles workers.
  $priorDispUrl = Get-DispatcherUrl
  if ($priorDispUrl) { Update-EnvKey $envPath "EVENT_DISPATCHER_URL" $priorDispUrl }
  $dispEnv = New-ServiceEnv "event-dispatcher"
  $generated += $dispEnv
  $dispLog = bl deploy -y -d $Services."event-dispatcher" -e $dispEnv --timeout 45m --skip-version-warning 2>&1 |
    ForEach-Object { "$_" } | Out-String
  $dispLog | Out-Host
  if ($LASTEXITCODE -ne 0) { throw "event-dispatcher bl deploy failed with exit $LASTEXITCODE" }
  $img = Wait-Resource "agent" "conduence-event-dispatcher"
  if (-not $img) {
    $img = Get-ImageFromDeployLog $dispLog "agent/conduence-event-dispatcher"
  }
  $dispUrl = Get-DispatcherUrl
  if (-not $dispUrl) { throw "event-dispatcher deployed without a public URL" }
  Update-EnvKey $envPath "EVENT_DISPATCHER_URL" $dispUrl

  # First deployment has no known endpoint until after it exists. Redeploy the
  # dispatcher once with that resolved URL; every wake envelope then carries it
  # to pool workers (runtime_env), with no worker restart.
  if ($dispUrl -ne $priorDispUrl) {
    $dispEnv = New-ServiceEnv "event-dispatcher"
    $generated += $dispEnv
    $dispLog = bl deploy -y -d $Services."event-dispatcher" -e $dispEnv --timeout 45m --skip-version-warning 2>&1 |
      ForEach-Object { "$_" } | Out-String
    $dispLog | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "event-dispatcher URL-configured redeploy failed with exit $LASTEXITCODE" }
    $img = Wait-Resource "agent" "conduence-event-dispatcher"
    if (-not $img) {
      $img = Get-ImageFromDeployLog $dispLog "agent/conduence-event-dispatcher"
    }
    $finalDispUrl = Get-DispatcherUrl
    if ($finalDispUrl -ne $dispUrl) {
      throw "event-dispatcher URL changed during its URL-configured redeploy"
    }
  }
  $tag = ($img -split ":")[-1]
  Remove-OldImageTags "agent/conduence-event-dispatcher" $tag
  $deployed += @{ name = "event-dispatcher"; image = $img }

  # A dispatcher deploy IS the pool-fleet deploy: the dispatcher only LISTS the
  # fleet (fleet installed at boot: nodes=<whatever Blaxel has>), it never
  # creates VMs - provisioning lives in the ops provisioner. Run it here so the
  # ten standby sandboxes exist as soon as the dispatcher is up. Idempotent:
  # deterministic names + create_if_not_exists make a repeat run a no-op. It
  # reads the root .env, which this run has already updated with the fresh
  # BLAXEL_ORCHESTRATOR_IMAGE, so the fleet is created from this run's image.
  Write-Host ""
  Write-Host "Provisioning standby pool from BLAXEL_ORCHESTRATOR_IMAGE (research + book)..."
  & python (Join-Path $PSScriptRoot "provision_sandbox_pool.py") --env-file $envPath 2>&1 |
    ForEach-Object { "$_" } | Out-Host
  if ($LASTEXITCODE -ne 0) {
    Write-Host "WARNING: pool provisioning exited $LASTEXITCODE - the dispatcher is deployed but the standby fleet is incomplete. Re-run: python .agents/ops/provision_sandbox_pool.py"
  }
}

Write-Host ""
Write-Host "Deploy complete:"
$deployed | ForEach-Object { Write-Host ("  {0}: {1}" -f $_.name, $_.image) }
Write-Host "Redeploy agents from the UI so per-agent sandboxes pick up the new orchestrator image."
}
finally {
  foreach ($f in $generated) {
    if ($f -and (Test-Path $f)) { Remove-Item $f -Force }
  }
}
