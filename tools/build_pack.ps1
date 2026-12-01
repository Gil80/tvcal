# Builds DV profile 8.1 copies of the HDR10 pattern files: a static RPU is injected with dovi_tool
# (no re-encode) and the result muxed with MP4Box. The source files are read, never changed.
# Usage: pwsh -File tools\build_pack.ps1 -Source <folder with HDR10-*.mp4> -Dest <output folder>
param([Parameter(Mandatory)][string]$Source, [Parameter(Mandatory)][string]$Dest,
      [string]$Work = 'C:\tvcal\dvwork\pack',
      [string]$DoviTool = 'C:\tvcal\tools\dovi_tool-2.3.4\dovi_tool.exe',
      [string]$Mp4Box = 'C:\Program Files\GPAC\mp4box.exe')
$ErrorActionPreference = 'Stop'
$srcDir = $Source; $dstDir = $Dest; $work = $Work; $dt = $DoviTool; $mp4box = $Mp4Box
New-Item -ItemType Directory -Force $work | Out-Null
Get-ChildItem -LiteralPath $srcDir -Filter 'HDR10-*.mp4' | ForEach-Object {
    $dvName = 'DV' + $_.Name.Substring(5)
    $base = Join-Path $work ($_.BaseName -replace '[^A-Za-z0-9]', '_')
    Copy-Item -LiteralPath $_.FullName "$base.src.mp4"
    $info = & $mp4box -info "$base.src.mp4" 2>&1 | Out-String
    $n = [int]([regex]::Match($info, 'Media Samples: (\d+)').Groups[1].Value)
    $fps = [regex]::Match($info, 'CFR (\d+)/sec').Groups[1].Value
    if (-not $fps) { $fps = '24' }
    & $mp4box -raw 1 "$base.src.mp4" -out "$base.hevc" 2>&1 | Out-Null
    $cfg = @{ cm_version = 'V40'; profile = '8.1'; length = $n
              level6 = @{ max_display_mastering_luminance = 1000; min_display_mastering_luminance = 1
                          max_content_light_level = 1000; max_frame_average_light_level = 400 }
              default_metadata_blocks = @(@{ Level1 = @{ min_pq = 0; max_pq = 3079; avg_pq = 2048 } }) }
    $cfg | ConvertTo-Json -Depth 5 | Set-Content "$base.json" -Encoding utf8NoBOM
    & $dt generate -j "$base.json" -o "$base.rpu" 2>&1 | Out-Null
    & $dt inject-rpu -i "$base.hevc" --rpu-in "$base.rpu" -o "$base.dv.hevc" 2>&1 | Out-Null
    $out = Join-Path $work $dvName
    if (Test-Path -LiteralPath $out) { Remove-Item -LiteralPath $out }
    & $mp4box -add "$base.dv.hevc:dvp=8.1:fps=$fps" -brand mp42isom -ab dby1 -new $out 2>&1 | Out-Null
    Remove-Item "$base.hevc", "$base.dv.hevc", "$base.rpu", "$base.src.mp4"
    "{0}  frames {1} fps {2}  -> {3} ({4:N0} bytes)" -f $_.Name, $n, $fps, $dvName, (Get-Item -LiteralPath $out).Length
}

# then copy $Work\DV-*.mp4 to $Dest
