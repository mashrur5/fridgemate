# Builds the Fridgemate KUMA evaluation image (Windows PowerShell). Run from anywhere:
#   powershell -ExecutionPolicy Bypass -File kuma\build.ps1
# 1. builds the Java bridge JAR, 2. copies it to course-demo\my-agent.jar,
# 3. stages the Python agent into course-demo\fridgemate, 4. builds the Docker image.
$ErrorActionPreference = 'Stop'
$kuma = $PSScriptRoot
$repo = Split-Path $kuma -Parent
$demo = Join-Path $kuma 'course-demo'

mvn -q -f (Join-Path $kuma 'fridgemate-eval\pom.xml') package
if ($LASTEXITCODE -ne 0) { throw 'Maven build failed' }
Copy-Item (Join-Path $kuma 'fridgemate-eval\target\my-agent.jar') (Join-Path $demo 'my-agent.jar') -Force

$stage = Join-Path $demo 'fridgemate'
if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory -Path $stage | Out-Null
Copy-Item (Join-Path $repo 'pyproject.toml') $stage
Copy-Item (Join-Path $repo 'server') $stage -Recurse
Copy-Item (Join-Path $repo 'cli') $stage -Recurse
Get-ChildItem $stage -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force

New-Item -ItemType Directory -Path (Join-Path $demo 'results') -Force | Out-Null
docker build -t java-agent-eval:course $demo
if ($LASTEXITCODE -ne 0) { throw 'Docker build failed' }
Write-Host 'Built image java-agent-eval:course'
