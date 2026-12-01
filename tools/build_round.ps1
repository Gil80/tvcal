# Builds the missing round-level greys into C:\tvcal\staging\{Dolby Vision,HDR10,SDR}. Writes nothing else.
param([string]$Only = '')
$ErrorActionPreference = 'Stop'
$g = 'C:\Program Files\GPAC\gpac.exe'; $mp4box = 'C:\Program Files\GPAC\mp4box.exe'
$dt = 'C:\tvcal\tools\dovi_tool-2.3.4\dovi_tool.exe'
$w = 'C:\tvcal\dvwork\round'; New-Item -ItemType Directory -Force $w | Out-Null; Set-Location $w
$st = 'C:\tvcal\staging'
foreach ($d in 'Dolby Vision', 'HDR10', 'SDR') { New-Item -ItemType Directory -Force "$st\$d" | Out-Null }
$x265 = 'preset=ultrafast:crf=8:keyint=24:min-keyint=24:scenecut=0:open-gop=0:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:range=limited:hdr10=1:repeat-headers=1:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400'
$x264 = 'preset=veryfast:crf=8:keyint=24:min-keyint=24:scenecut=0:colorprim=bt709:transfer=bt709:colormatrix=bt709:range=tv:repeat-headers=1'
$pq = @{ 10 = 152; 15 = 195; 20 = 239; 25 = 283; 30 = 327; 45 = 458; 55 = 546; 75 = 721; 80 = 765 }
$jobs = @()
foreach ($p in 10, 15, 20, 25, 45, 55, 75, 80) { $nn = '{0:D2}' -f (2 + ($p - 10) / 5); $jobs += @{ fmt = 'DV'; dir = 'Dolby Vision'; name = "DV-$nn-Grey $p%"; code = $pq[$p] } }
foreach ($p in 10, 15, 20, 25, 30, 45, 55, 75, 80) { $nn = '{0:D2}' -f (2 + ($p - 10) / 5); $jobs += @{ fmt = 'HDR10'; dir = 'HDR10'; name = "HDR10-$nn-Grey $p%"; code = $pq[$p] } }
$labels = @(2.5, 5, 7.5, 10) + (15..100 | Where-Object { $_ % 5 -eq 0 })
$have = @(20, 30, 40, 50, 60, 80, 100)
for ($i = 0; $i -lt $labels.Count; $i++) {
  $v = $labels[$i]; if ($have -contains $v) { continue }
  $jobs += @{ fmt = 'SDR'; dir = 'SDR'; name = ('SDR-{0:D2}-Grey {1}%' -f ($i + 2), $v); code = [int][math]::Round(16 + 219 * $v / 100, [MidpointRounding]::AwayFromZero) }
}
foreach ($j in $jobs) {
  if ($Only -and $j.fmt -ne $Only) { continue }
  $c = $j.code; $tag = "$($j.fmt)$c"; $out = "$st\$($j.dir)\$($j.name).mp4"
  if (Test-Path -LiteralPath $out) { "skip (exists) $($j.name)"; continue }
  if ($j.fmt -eq 'SDR') {
    cmd /c "py -3 -I C:\tvcal\dvwork\make_grey8.py $c 240 | `"$g`" -i -:ext=yuv:size=1920x1080:spfmt=yuv420:fps=24/1 ffenc:c=libx264::x264-params=$x264 -o clip$tag.264" 2>&1 | Out-Null
    $ext = '264'
  } else {
    cmd /c "py -3 -I C:\tvcal\dvwork\make_grey.py $c 240 | `"$g`" -i -:ext=yuv:size=1920x1080:spfmt=yuv420_10:fps=24/1 ffenc:c=libx265::x265-params=$x265 -o clip$tag.hevc" 2>&1 | Out-Null
    $ext = 'hevc'
  }
  $clip = [IO.File]::ReadAllBytes("$w\clip$tag.$ext")
  $fs = [IO.File]::Create("$w\long$tag.$ext"); for ($i = 0; $i -lt 60; $i++) { $fs.Write($clip, 0, $clip.Length) }; $fs.Close()
  if ($j.fmt -eq 'DV') {
    & $mp4box -add "long$tag.hevc:fps=24" -new "tmp$tag.mp4" 2>&1 | Out-Null
    $n = [int]([regex]::Match((& $mp4box -info "tmp$tag.mp4" 2>&1 | Out-String), 'Media Samples: (\d+)').Groups[1].Value)
    Remove-Item "tmp$tag.mp4"
    @{ cm_version = 'V40'; profile = '8.1'; length = $n
       level6 = @{ max_display_mastering_luminance = 1000; min_display_mastering_luminance = 1; max_content_light_level = 1000; max_frame_average_light_level = 400 }
       default_metadata_blocks = @(@{ Level1 = @{ min_pq = 0; max_pq = 3079; avg_pq = 2048 } }) } | ConvertTo-Json -Depth 5 | Set-Content "rpu$tag.json" -Encoding utf8NoBOM
    & $dt generate -j "rpu$tag.json" -o "rpu$tag.bin" 2>&1 | Out-Null
    & $dt inject-rpu -i "long$tag.hevc" --rpu-in "rpu$tag.bin" -o "dv$tag.hevc" 2>&1 | Out-Null
    & $mp4box -add "dv$tag.hevc:dvp=8.1:fps=24" -brand mp42isom -ab dby1 -new $out 2>&1 | Out-Null
    Remove-Item "dv$tag.hevc", "rpu$tag.bin"
  } else {
    & $mp4box -add "long$tag.$($ext):fps=24" -new $out 2>&1 | Out-Null
  }
  Remove-Item "long$tag.$ext", "clip$tag.$ext"
  $pf = if ($j.fmt -eq 'SDR') { 'yuv420' } else { 'yuv420_10' }
  & $g -i $out reframer:xs=300:xe=300.05 -o "chk$tag.yuv:pfmt=$pf" 2>&1 | Out-Null
  $bits = if ($j.fmt -eq 'SDR') { 8 } else { 10 }
  $v = py -3 -I -c "import struct,collections; d=open(r'$w\chk$tag.yuv','rb').read(); W=1920; b=$bits; L=(lambda x,y: d[y*W+x]) if b==8 else (lambda x,y: struct.unpack('<H',d[(y*W+x)*2:(y*W+x)*2+2])[0]); print(collections.Counter(L(x,y) for y in range(368,709,4) for x in range(656,1262,4)).most_common(2), 'bg', L(100,100))"
  Remove-Item "chk$tag.yuv"
  $frames = [regex]::Match((& $mp4box -info $out 2>&1 | Out-String), 'Media Samples: (\d+)').Groups[1].Value
  "{0} | target code {1} | frames {2} | {3:N0} bytes | decoded {4}" -f $j.name, $c, $frames, (Get-Item -LiteralPath $out).Length, $v
}
"done"
