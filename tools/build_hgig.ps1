# Builds the HGiG files (HDR10-27 to -30) into C:\tvcal\staging-hgig\HDR10. Writes nothing else.
$ErrorActionPreference = 'Stop'
$g = 'C:\Program Files\GPAC\gpac.exe'; $mp4box = 'C:\Program Files\GPAC\mp4box.exe'
$w = 'C:\tvcal\dvwork\hgig'; New-Item -ItemType Directory -Force $w | Out-Null; Set-Location $w
$out = 'C:\tvcal\staging-hgig\HDR10'; New-Item -ItemType Directory -Force $out | Out-Null
$common = 'preset=ultrafast:crf=8:keyint=24:min-keyint=24:scenecut=0:open-gop=0:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:range=limited:hdr10=1:repeat-headers=1:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)'
$meta1000 = "${common}L(10000000,1):max-cll=1000,400"
$meta4000 = "${common}L(40000000,1):max-cll=4000,400"
$gen = 'C:\tvcal\dvwork\make_hgig.py'

function Encode($cmd, $params, $hevc) {
  cmd /c "$cmd | `"$g`" -i -:ext=yuv:size=1920x1080:spfmt=yuv420_10:fps=24/1 ffenc:c=libx265::x265-params=$params -o $hevc" 2>&1 | Out-Null
  if (-not (Test-Path $hevc)) { throw "encode failed: $hevc" }
}
function Loop($clip, $long) {   # 10 s closed-GOP clip repeated 60 times at the bitstream level = 10 min
  $b = [IO.File]::ReadAllBytes("$w\$clip"); $fs = [IO.File]::Create("$w\$long"); for ($i = 0; $i -lt 60; $i++) { $fs.Write($b, 0, $b.Length) }; $fs.Close()
}
function Mux($hevc, $name) {
  $dst = "$out\$name.mp4"; if (Test-Path -LiteralPath $dst) { Remove-Item -LiteralPath $dst }
  & $mp4box -add "${hevc}:fps=24" -new $dst 2>&1 | Out-Null
  Remove-Item $hevc
  "{0} | frames {1} | {2:N0} bytes" -f $name, [regex]::Match((& $mp4box -info $dst 2>&1 | Out-String), 'Media Samples: (\d+)').Groups[1].Value, (Get-Item -LiteralPath $dst).Length
}

Encode "py -3 -I $gen clipfinder" $meta1000 'clipfind.hevc'; Mux 'clipfind.hevc' 'HDR10-27-Clip finder'
Encode "py -3 -I $gen clipchart 240" $meta1000 'cc.hevc'; Loop 'cc.hevc' 'cclong.hevc'; Remove-Item 'cc.hevc'; Mux 'cclong.hevc' 'HDR10-28-Clipping chart'
Encode "py -3 -I $gen nearblack 240" $meta1000 'nb.hevc'; Loop 'nb.hevc' 'nblong.hevc'; Remove-Item 'nb.hevc'; Mux 'nblong.hevc' 'HDR10-29-Near black chart'
Encode "py -3 -I C:\tvcal\dvwork\make_grey.py 940 240" $meta4000 'g4k.hevc'; Loop 'g4k.hevc' 'g4klong.hevc'; Remove-Item 'g4k.hevc'; Mux 'g4klong.hevc' 'HDR10-30-Grey 100% MaxCLL 4000'
"done"
