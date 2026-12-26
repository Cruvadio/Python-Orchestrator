$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$build = New-Item -ItemType Directory -Force -Path (Join-Path $root 'build')
$icon = Join-Path $build.FullName 'orchestrator.ico'
$exe = Join-Path $root 'Python Orchestrator.exe'
$source = Join-Path $PSScriptRoot 'Launcher.cs'

# One 256px PNG entry in an ICO container.
$png = [IO.File]::ReadAllBytes((Join-Path $root 'orchestrator_ui\mark256.png'))
$header = [byte[]](0,0,1,0,1,0,0,0,0,0,1,0,32,0)
[IO.File]::WriteAllBytes($icon, $header + [BitConverter]::GetBytes($png.Length) + [BitConverter]::GetBytes(22) + $png)
& $compiler /nologo /target:winexe /codepage:65001 /optimize+ "/win32icon:$icon" "/out:$exe" /reference:System.Windows.Forms.dll $source
if ($LASTEXITCODE -ne 0) { throw 'Launcher build failed' }
Get-Item -LiteralPath $exe
