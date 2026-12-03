$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing

$icoPath = Join-Path $PSScriptRoot 'wms-control.ico'
$size = 64
$bmp = New-Object System.Drawing.Bitmap $size, $size
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$g.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
$g.Clear([System.Drawing.Color]::Transparent)

# Rounded teal badge background
$rect = New-Object System.Drawing.Rectangle 3, 3, 58, 58
$radius = 14
$path = New-Object System.Drawing.Drawing2D.GraphicsPath
$path.AddArc($rect.X, $rect.Y, $radius, $radius, 180, 90)
$path.AddArc($rect.Right - $radius, $rect.Y, $radius, $radius, 270, 90)
$path.AddArc($rect.Right - $radius, $rect.Bottom - $radius, $radius, $radius, 0, 90)
$path.AddArc($rect.X, $rect.Bottom - $radius, $radius, $radius, 90, 90)
$path.CloseFigure()

$brush = New-Object System.Drawing.Drawing2D.LinearGradientBrush(
  (New-Object System.Drawing.Point 0, 0),
  (New-Object System.Drawing.Point 64, 64),
  ([System.Drawing.Color]::FromArgb(255, 15, 118, 110)),
  ([System.Drawing.Color]::FromArgb(255, 13, 148, 136))
)
$g.FillPath($brush, $path)

$pen = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(220, 255, 255, 255)), 2.5
$g.DrawPath($pen, $path)

$font = New-Object System.Drawing.Font('Segoe UI', 24, [System.Drawing.FontStyle]::Bold, [System.Drawing.GraphicsUnit]::Pixel)
$sf = New-Object System.Drawing.StringFormat
$sf.Alignment = [System.Drawing.StringAlignment]::Center
$sf.LineAlignment = [System.Drawing.StringAlignment]::Center
$textBrush = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::White)
$g.DrawString('W', $font, $textBrush, (New-Object System.Drawing.RectangleF 0, 1, 64, 62), $sf)

# Wrap PNG inside ICO container (supported by Windows Vista+)
$msPng = New-Object System.IO.MemoryStream
$bmp.Save($msPng, [System.Drawing.Imaging.ImageFormat]::Png)
$pngBytes = $msPng.ToArray()

$fs = [System.IO.File]::Create($icoPath)
$bw = New-Object System.IO.BinaryWriter($fs)
$bw.Write([UInt16]0)        # reserved
$bw.Write([UInt16]1)        # icon type
$bw.Write([UInt16]1)        # image count
$bw.Write([Byte]64)         # width
$bw.Write([Byte]64)         # height
$bw.Write([Byte]0)          # color count
$bw.Write([Byte]0)          # reserved
$bw.Write([UInt16]1)        # planes
$bw.Write([UInt16]32)       # bpp
$bw.Write([UInt32]$pngBytes.Length)
$bw.Write([UInt32]22)       # offset
$bw.Write($pngBytes)
$bw.Flush()
$bw.Close()
$fs.Close()

$msPng.Dispose()
$textBrush.Dispose()
$font.Dispose()
$pen.Dispose()
$brush.Dispose()
$path.Dispose()
$g.Dispose()
$bmp.Dispose()

Write-Output $icoPath
