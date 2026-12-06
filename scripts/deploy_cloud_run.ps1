<#
Deploy WarrantyLens to Google Cloud Run + Cloud SQL (Postgres), Gemini via Vertex AI. Idempotent: safe to re-run.

  .\scripts\deploy_cloud_run.ps1                      # full setup + deploy
  .\scripts\deploy_cloud_run.ps1 -SkipInfra           # redeploy code only

Secrets (DB password, demo access code) are generated here, stored in Secret Manager, and saved locally under
%LOCALAPPDATA%\WarrantyLens\ - they are never written to the repository or printed.
#>
param(
    [string]$Project = "warrantylens-516815",
    [string]$Region = "asia-south1",
    [string]$Service = "warrantylens",
    [string]$SqlInstance = "warrantylens-db",
    [string]$DbName = "warrantylens",
    [string]$DbUser = "warrantylens_app",
    [switch]$SkipInfra
)
$ErrorActionPreference = "Stop"
# Project root (holds backend/ and frontend/); the root Dockerfile builds both into one image.
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$localDir = Join-Path $env:LOCALAPPDATA "WarrantyLens"
New-Item -ItemType Directory -Force $localDir | Out-Null
$sa = "warrantylens-run@$Project.iam.gserviceaccount.com"
$connection = "${Project}:${Region}:${SqlInstance}"

function Invoke-Gcloud { & gcloud @args --project=$Project --quiet; if ($LASTEXITCODE -ne 0) { throw "gcloud $($args -join ' ') failed" } }
function Test-Gcloud { & gcloud @args --project=$Project --quiet 2>$null | Out-Null; return ($LASTEXITCODE -eq 0) }
function New-Secret([int]$len) { -join ((48..57) + (65..90) + (97..122) | Get-Random -Count $len | ForEach-Object { [char]$_ }) }
function Get-OrCreateLocalSecret([string]$name, [int]$len) {
    $path = Join-Path $localDir $name
    if (-not (Test-Path $path)) { Set-Content -Path $path -Value (New-Secret $len) -NoNewline -Encoding ascii }
    return (Get-Content $path -Raw).Trim()
}
function Set-SecretValue([string]$name, [string]$value) {
    $tmp = New-TemporaryFile
    try {
        Set-Content -Path $tmp -Value $value -NoNewline -Encoding ascii
        if (-not (Test-Gcloud secrets describe $name)) { Invoke-Gcloud secrets create $name --replication-policy=automatic }
        Invoke-Gcloud secrets versions add $name --data-file=$tmp
    } finally { Remove-Item $tmp -Force }
}

if (-not $SkipInfra) {
    Write-Host "== Enabling APIs"
    Invoke-Gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com `
        sqladmin.googleapis.com secretmanager.googleapis.com aiplatform.googleapis.com

    Write-Host "== Cloud SQL instance $SqlInstance (smallest shared-core tier; first creation takes ~10 minutes)"
    if (-not (Test-Gcloud sql instances describe $SqlInstance)) {
        Invoke-Gcloud sql instances create $SqlInstance --database-version=POSTGRES_16 --edition=ENTERPRISE `
            --tier=db-f1-micro --region=$Region --storage-size=10 --storage-type=HDD --no-backup
    }
    if (-not (Test-Gcloud sql databases describe $DbName --instance=$SqlInstance)) {
        Invoke-Gcloud sql databases create $DbName --instance=$SqlInstance
    }
    $dbPassword = Get-OrCreateLocalSecret "cloudsql_password.txt" 28
    if (Test-Gcloud sql users describe $DbUser --instance=$SqlInstance) {
        Invoke-Gcloud sql users set-password $DbUser --instance=$SqlInstance --password=$dbPassword
    } else {
        Invoke-Gcloud sql users create $DbUser --instance=$SqlInstance --password=$dbPassword
    }

    Write-Host "== Secrets"
    $dbUrl = "postgresql+asyncpg://${DbUser}:${dbPassword}@/${DbName}?host=/cloudsql/$connection"
    Set-SecretValue "wl-database-url" $dbUrl
    $demoCode = Get-OrCreateLocalSecret "demo_access_code.txt" 10
    Set-SecretValue "wl-demo-access-code" $demoCode

    Write-Host "== Service account $sa (least privilege)"
    if (-not (Test-Gcloud iam service-accounts describe $sa)) {
        Invoke-Gcloud iam service-accounts create warrantylens-run --display-name="WarrantyLens Cloud Run"
    }
    foreach ($role in "roles/aiplatform.user", "roles/cloudsql.client") {
        Invoke-Gcloud projects add-iam-policy-binding $Project --member="serviceAccount:$sa" --role=$role --condition=None | Out-Null
    }
    foreach ($secret in "wl-database-url", "wl-demo-access-code") {
        Invoke-Gcloud secrets add-iam-policy-binding $secret --member="serviceAccount:$sa" --role=roles/secretmanager.secretAccessor | Out-Null
    }
}

Write-Host "== Building and deploying $Service to Cloud Run ($Region)"
$envVars = @(
    "APP_ENV=production", "GEMINI_BACKEND=vertex", "GOOGLE_CLOUD_PROJECT=$Project",
    "GOOGLE_CLOUD_LOCATION=global", "GOOGLE_CLOUD_LIVE_LOCATION=$Region",
    "GEMINI_LIVE_MODEL=gemini-3.8-live", "GEMINI_TEXT_MODEL=gemini-3.8-flash", "SEED_ON_STARTUP=true",
    "VOICE_SESSION_MAX_SECONDS=300", "DATABASE_POOL_SIZE=5", "DATABASE_MAX_OVERFLOW=5"
) -join ","
Push-Location $root
try {
    # max-instances=1: the voice session registry and live dashboard bus are in-process (and it caps spend).
    Invoke-Gcloud run deploy $Service --source=. --region=$Region --service-account=$sa `
        --add-cloudsql-instances=$connection `
        --set-env-vars=$envVars `
        --set-secrets="DATABASE_URL=wl-database-url:latest,AUTH_SECRET=wl-demo-access-code:latest" `
        --min-instances=0 --max-instances=1 --cpu=1 --memory=1Gi --timeout=900 --session-affinity `
        --allow-unauthenticated
} finally { Pop-Location }

$url = (& gcloud run services describe $Service --region=$Region --project=$Project --format="value(status.url)")
Write-Host ""
Write-Host "Deployed: $url"
Write-Host "Health:   $url/health"
Write-Host "Login token secret is saved in $localDir\demo_access_code.txt (demo logins are shown on the login page)"
