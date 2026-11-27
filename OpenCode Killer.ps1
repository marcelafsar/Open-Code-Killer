# OpenCode Killer - usage reset console
# Glassmorphism shell around reset_usage.py.
#
# There is no CSS in WinForms, so the frosted glass is rendered by hand:
#   1. a mesh-gradient backdrop (base + soft radial orbs via PathGradientBrush)
#   2. a blurred copy of that backdrop (downscale / upscale, HighQualityBicubic)
#   3. every card blits the blurred copy through a rounded clip, then layers
#      rgba(255,255,255,0.09) and a 1px rgba(255,255,255,0.20) border
# That is the same stack as backdrop-filter: blur(16px) + translucent border.
#
# github.com/marcelafsar

param(
    # Debug aid: run the window without the UAC self-elevation. The MAC write
    # will fail with Win32 error 5, but the UI is fully testable.
    [switch]$NoElevate
)

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$ErrorActionPreference = 'Stop'

trap {
    try {
        [System.Windows.Forms.MessageBox]::Show(
            "$($_.Exception.Message)`n`n$($_.InvocationInfo.PositionMessage)",
            'OpenCode Killer - startup error') | Out-Null
    } catch { }
    exit 1
}

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class OKWin {
    [DllImport("dwmapi.dll", PreserveSig = true)]
    public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);
    [DllImport("user32.dll")]
    public static extern bool ReleaseCapture();
    [DllImport("user32.dll")]
    public static extern IntPtr SendMessage(IntPtr hWnd, int msg, IntPtr wParam, IntPtr lParam);
}
'@

$srcLog = @'
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Text;
using System.Windows.Forms;

// A TextBox cannot be transparent and its scrollbar follows the system theme,
// which put a white bar in the middle of a dark glass panel. This paints the
// log itself: monospace rows, a thin scrollbar, wheel scrolling, no flicker.
public sealed class GlassLog : Control
{
    private readonly List<string> _lines = new List<string>();
    private int _top;

    public Font Mono;
    public Color Ink   = Color.FromArgb(214, 198, 240);
    public Color Faint = Color.FromArgb(125, 170, 150, 210);
    public Color Bar   = Color.FromArgb(80, 255, 255, 255);

    public GlassLog()
    {
        SetStyle(ControlStyles.AllPaintingInWmPaint |
                 ControlStyles.OptimizedDoubleBuffer |
                 ControlStyles.UserPaint, true);
    }

    public void SetText(string text)
    {
        _lines.Clear();
        if (!string.IsNullOrEmpty(text))
            _lines.AddRange(text.Replace("\r\n", "\n").Replace('\r', '\n').Split('\n'));
        _top = Math.Max(0, _lines.Count - Rows());
        Invalidate();
    }

    private int LineHeight { get { return Mono == null ? 14 : (int)Math.Ceiling(Mono.GetHeight()); } }
    private int Rows() { return Math.Max(1, (Height - 12) / LineHeight); }

    protected override void OnMouseWheel(MouseEventArgs e)
    {
        int max = Math.Max(0, _lines.Count - Rows());
        _top = Math.Max(0, Math.Min(max, _top - Math.Sign(e.Delta) * 3));
        Invalidate();
        base.OnMouseWheel(e);
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        Graphics g = e.Graphics;
        g.TextRenderingHint = TextRenderingHint.ClearTypeGridFit;

        using (SolidBrush bg = new SolidBrush(Color.FromArgb(150, 9, 4, 20)))
            g.FillRectangle(bg, ClientRectangle);

        if (Mono == null) return;

        int lh = LineHeight;
        int rows = Rows();
        int max = Math.Max(0, _lines.Count - rows);
        if (_top > max) _top = max;

        using (SolidBrush ink = new SolidBrush(Ink))
        using (SolidBrush faint = new SolidBrush(Faint))
        {
            StringFormat fmt = new StringFormat(StringFormat.GenericTypographic);
            fmt.FormatFlags |= StringFormatFlags.NoWrap;
            fmt.Trimming = StringTrimming.None;
            for (int i = 0; i < rows; i++)
            {
                int idx = _top + i;
                if (idx >= _lines.Count) break;
                string line = _lines[idx];
                Brush brush = (line.Length == 0 || line.StartsWith("  ")) ? faint : ink;
                g.DrawString(line, Mono, brush, 8f, 6f + i * lh, fmt);
            }
            fmt.Dispose();
        }

        if (_lines.Count > rows)
        {
            int trackTop = 6;
            int trackH = Height - 12;
            int thumbH = Math.Max(18, (int)(trackH * ((float)rows / _lines.Count)));
            int travel = trackH - thumbH;
            int thumbY = trackTop + (max == 0 ? 0 : (int)(travel * ((float)_top / max)));
            using (SolidBrush bar = new SolidBrush(Bar))
                g.FillRectangle(bar, Width - 9, thumbY, 3, thumbH);
        }
    }
}
'@
Add-Type -TypeDefinition $srcLog -ReferencedAssemblies 'System.Windows.Forms', 'System.Drawing', 'System', 'System.Core'

# The MAC rotation uses Set-NetAdapterAdvancedProperty, which the network stack
# gates behind elevation (Win32 error 5 otherwise). One UAC prompt at launch is
# cheaper than a button that silently fails.
$principal = New-Object Security.Principal.WindowsPrincipal(
    [Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $NoElevate -and -not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    try {
        Start-Process powershell -Verb RunAs -ArgumentList @(
            '-NoProfile', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass',
            '-File', ('"' + $PSCommandPath + '"')
        ) | Out-Null
    } catch { }
    exit
}

$script:Root    = Split-Path -Parent $MyInvocation.MyCommand.Path
$script:Engine  = Join-Path $script:Root 'reset_usage.py'
$script:LogPath = Join-Path $env:TEMP 'opencode_reset.log'
$script:Job     = $null
$script:Running = $false
$script:LastLog = ''
$script:Hover   = -1
$script:Pulse   = 0
$script:State   = 'ready'   # ready | busy | cleared | failed
$script:Detail  = 'pick an option'

# ------------------------------------------------------------------ geometry

$W = 940
$H = 700

function New-Rect([double]$rx, [double]$ry, [double]$rw, [double]$rh) {
    return New-Object System.Drawing.RectangleF(
        [single]$rx, [single]$ry, [single]$rw, [single]$rh)
}

$script:rCardA  = New-Rect 32 110 876 286
$script:rCardB  = New-Rect 32 412 876 228
$script:rBtn1   = New-Rect 54 168 832 60
$script:rBtn2   = New-Rect 54 240 832 60
$script:rBtn3   = New-Rect 54 312 832 60
$script:rGit    = New-Rect 596 22 268 36
$script:rClose  = New-Rect 894 18 30 30
$script:rExit   = New-Rect 836 646 72 32
$script:rLog    = New-Rect 54 470 832 152

# ------------------------------------------------------------------ palette

function C([int]$a, [int]$r, [int]$g, [int]$b) {
    return [System.Drawing.Color]::FromArgb($a, $r, $g, $b)
}

$script:White   = C 255 255 255 255
$script:Text    = C 255 244 240 255
$script:Dim     = C 190 214 190 240
$script:Faint   = C 120 210 190 240
$script:Accent  = C 255 196 132 255
$script:Ok      = C 255 126 240 176
$script:Bad     = C 255 255 120 150
$script:BusyCol = C 255 255 214 120
$script:EdgeCol = C 51  255 255 255   # rgba(255,255,255,0.20)

# ------------------------------------------------------------------ assets

function Build-Backdrop {
    $bmp = New-Object System.Drawing.Bitmap($W, $H)
    $g   = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = 'AntiAlias'

    $base = New-Object System.Drawing.Drawing2D.LinearGradientBrush(
        (New-Rect 0 0 $W $H),
        (C 255 18 6 31), (C 255 10 4 20), 45.0)
    $g.FillRectangle($base, 0, 0, $W, $H)

    $orbs = @(
        @{ X = -120; Y = -160; S = 720; Col = (C 210 124  58 237) },
        @{ X =  520; Y = -200; S = 640; Col = (C 170  79  70 229) },
        @{ X =  620; Y =  250; S = 700; Col = (C 165 217  70 239) },
        @{ X = -200; Y =  380; S = 760; Col = (C 150  59  46 246) },
        @{ X =  180; Y =  150; S = 520; Col = (C 110  34 211 238) }
    )

    foreach ($o in $orbs) {
        $path = New-Object System.Drawing.Drawing2D.GraphicsPath
        $path.AddEllipse([single]$o.X, [single]$o.Y, [single]$o.S, [single]$o.S)
        $pgb = New-Object System.Drawing.Drawing2D.PathGradientBrush($path)
        $pgb.CenterPoint = New-Object System.Drawing.PointF(
            [single]($o.X + $o.S / 2), [single]($o.Y + $o.S / 2))
        $pgb.CenterColor = $o.Col
        $edge = [System.Drawing.Color]::FromArgb(0, $o.Col.R, $o.Col.G, $o.Col.B)
        $pgb.SurroundColors = [System.Drawing.Color[]]@($edge)
        $g.FillEllipse($pgb, [single]$o.X, [single]$o.Y, [single]$o.S, [single]$o.S)
        $pgb.Dispose()
        $path.Dispose()
    }

    $g.Dispose()
    return $bmp
}

function Build-Blur([System.Drawing.Bitmap]$src, [int]$divisor) {
    $sw = [int][Math]::Max(1, [Math]::Round($src.Width / $divisor))
    $sh = [int][Math]::Max(1, [Math]::Round($src.Height / $divisor))

    $small = New-Object System.Drawing.Bitmap($sw, $sh)
    $gs = [System.Drawing.Graphics]::FromImage($small)
    $gs.InterpolationMode = 'HighQualityBilinear'
    $gs.PixelOffsetMode   = 'HighQuality'
    $gs.DrawImage($src, (New-Rect 0 0 $sw $sh))
    $gs.Dispose()

    $out = New-Object System.Drawing.Bitmap($src.Width, $src.Height)
    $go  = [System.Drawing.Graphics]::FromImage($out)
    $go.InterpolationMode = 'HighQualityBicubic'
    $go.PixelOffsetMode   = 'HighQuality'
    $go.DrawImage($small, (New-Rect 0 0 $src.Width $src.Height))
    $go.Dispose()
    $small.Dispose()
    return $out
}

$script:Bg     = Build-Backdrop
$script:BgBlur = Build-Blur $script:Bg 9

# ------------------------------------------------------------------ drawing

function New-RoundPath([System.Drawing.RectangleF]$r, [single]$radius) {
    $p = New-Object System.Drawing.Drawing2D.GraphicsPath
    $d = [single]($radius * 2)
    $p.AddArc([single]$r.X, [single]$r.Y, $d, $d, 180, 90)
    $p.AddArc([single]($r.Right - $d), [single]$r.Y, $d, $d, 270, 90)
    $p.AddArc([single]($r.Right - $d), [single]($r.Bottom - $d), $d, $d, 0, 90)
    $p.AddArc([single]$r.X, [single]($r.Bottom - $d), $d, $d, 90, 90)
    $p.CloseFigure()
    return $p
}

function Draw-Shadow($g, [System.Drawing.RectangleF]$r, [single]$radius, [int]$strength) {
    for ($i = 6; $i -ge 1; $i--) {
        $grow = $i * 3
        $rr = New-Rect ($r.X - $grow) ($r.Y - $grow + 6) ($r.Width + $grow * 2) ($r.Height + $grow * 2)
        $p  = New-RoundPath $rr ($radius + $grow)
        $br = New-Object System.Drawing.SolidBrush(
            (C ([int]($strength / ($i * 1.6))) 0 0 0))
        $g.FillPath($br, $p)
        $br.Dispose(); $p.Dispose()
    }
}

function Draw-Glass($g, [System.Drawing.RectangleF]$r, [single]$radius, [int]$glow = 0, [single]$lift = 0) {
    # 1. blurred backdrop through a rounded clip  == backdrop-filter: blur(16px)
    $path = New-RoundPath $r $radius
    $g.SetClip($path)
    $g.DrawImage($script:BgBlur, $r, $r, [System.Drawing.GraphicsUnit]::Pixel)

    # 2. translucent white fill  == background: rgba(255,255,255,0.09)
    $fill = New-Object System.Drawing.SolidBrush((C ([int](24 + 46 * $lift)) 255 255 255))
    $g.FillPath($fill, $path)
    $fill.Dispose()

    # 3. inner highlight across the top edge
    $hi = New-Object System.Drawing.Drawing2D.LinearGradientBrush(
        $r, (C 20 255 255 255), (C 0 255 255 255), 90.0)
    $g.FillPath($hi, $path)
    $hi.Dispose()
    $g.ResetClip()

    # 4. hover glow outside the edge
    if ($glow -gt 0) {
        for ($i = 4; $i -ge 1; $i--) {
            $rr = New-Rect ($r.X - $i * 2) ($r.Y - $i * 2) ($r.Width + $i * 4) ($r.Height + $i * 4)
            $p  = New-RoundPath $rr ($radius + $i * 2)
            $pen = New-Object System.Drawing.Pen(
                (C ([int](($glow / 6) * (5 - $i) / 4)) 196 132 255), [single]($i * 2))
            $g.DrawPath($pen, $p)
            $pen.Dispose(); $p.Dispose()
        }
    }

    # 5. 1px translucent border  == border: 1px solid rgba(255,255,255,0.20)
    $pen = New-Object System.Drawing.Pen((C ([int](51 + 110 * $lift)) 255 255 255), [single]1)
    $g.DrawPath($pen, $path)
    $pen.Dispose()
    $path.Dispose()
}

function Draw-Text($g, [string]$text, $font, $color, [System.Drawing.RectangleF]$r, [string]$align) {
    $fmt = New-Object System.Drawing.StringFormat
    $fmt.Alignment     = $align
    $fmt.LineAlignment = 'Center'
    $fmt.Trimming      = 'EllipsisCharacter'
    $fmt.FormatFlags   = [System.Drawing.StringFormatFlags]::NoWrap
    $br = New-Object System.Drawing.SolidBrush($color)
    $g.DrawString($text, $font, $br, $r, $fmt)
    $br.Dispose(); $fmt.Dispose()
}

$script:fTitle = New-Object System.Drawing.Font('Segoe UI', [single]23, [System.Drawing.FontStyle]::Bold)
$script:fSub   = New-Object System.Drawing.Font('Segoe UI', [single]9.5)
$script:fLabel = New-Object System.Drawing.Font('Segoe UI', [single]8, [System.Drawing.FontStyle]::Bold)
$script:fBtn   = New-Object System.Drawing.Font('Segoe UI', [single]12, [System.Drawing.FontStyle]::Bold)
$script:fBtnS  = New-Object System.Drawing.Font('Segoe UI', [single]9)
$script:fStat  = New-Object System.Drawing.Font('Segoe UI', [single]12, [System.Drawing.FontStyle]::Bold)
$script:fSmall = New-Object System.Drawing.Font('Segoe UI', [single]8.5)

# ------------------------------------------------------------------ compose

$script:Cache = @{}

function Compose {
    # Frames are cached per visual state. Rebuilding a 940x700 bitmap on every
    # mouse move is what made hovering lag; a cache hit is a hashtable lookup.
    $key = "$($script:State)|$($script:Hover)|$($script:Detail)"
    if (-not $script:Cache.ContainsKey($key)) {
        if ($script:Cache.Count -ge 32) {
            # Drop the live reference before the sweep, otherwise the paint
            # handler can be holding a bitmap this loop is about to dispose.
            $script:Frame = $null
            foreach ($v in $script:Cache.Values) { try { $v.Dispose() } catch { } }
            $script:Cache.Clear()
        }
        try {
            $script:Cache[$key] = Compose-Core
        } catch {
            try {
                "$(Get-Date -f 'HH:mm:ss')  $($_.Exception.ToString())`n$($_.ScriptStackTrace)`n" |
                    Out-File -FilePath (Join-Path $env:TEMP 'killer_compose_err.txt') -Append -Encoding utf8
            } catch { }
            return
        }
    }
    $script:Frame = $script:Cache[$key]
    $form.Invalidate()
}

function Compose-Core {
    $bmp = New-Object System.Drawing.Bitmap($W, $H)
    $g   = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode     = 'AntiAlias'
    $g.TextRenderingHint = 'AntiAliasGridFit'
    $g.InterpolationMode = 'HighQualityBicubic'

    $g.DrawImageUnscaled($script:Bg, 0, 0)

    # ---- header
    Draw-Text $g 'OPENCODE KILLER' $script:fTitle $script:Text (New-Rect 32 24 460 38) 'Near'
    Draw-Text $g 'usage reset console   /   glass build' $script:fSub $script:Dim (New-Rect 34 62 460 20) 'Near'

    # ---- github pill
    $gitHot = ($script:Hover -eq 4)
    Draw-Glass $g $script:rGit 18 $(if ($gitHot) { 60 } else { 0 }) $(if ($gitHot) { 0.8 } else { 0 })
    Draw-Text $g 'github.com/marcelafsar' $script:fBtnS $script:Text `
        (New-Rect 616 22 214 36) 'Near'
    Draw-Text $g ([char]0x2197) $script:fBtnS $script:Accent (New-Rect 834 22 18 36) 'Center'

    # ---- close
    if ($script:Hover -eq 5) {
        $cp = New-RoundPath $script:rClose 10
        $cb = New-Object System.Drawing.SolidBrush((C 40 255 255 255))
        $g.FillPath($cb, $cp); $cb.Dispose(); $cp.Dispose()
    }
    Draw-Text $g ([char]0x2715) $script:fBtn $script:Dim (New-Rect 894 18 30 30) 'Center'

    # ---- card A : actions
    Draw-Shadow $g $script:rCardA 22 110
    Draw-Glass  $g $script:rCardA 22 0
    Draw-Text $g 'ACTIONS' $script:fLabel $script:Faint (New-Rect 54 126 300 18) 'Near'

    $buttons = @(
        @{ R = $script:rBtn1; T = 'FULL CLEAR';   S = 'close  +  wipe identity and caches  +  relaunch'; I = 0 },
        @{ R = $script:rBtn2; T = 'CLEAR ONLY';   S = 'close  +  wipe, leave OpenCode closed';           I = 1 },
        @{ R = $script:rBtn3; T = 'CACHES ONLY';  S = 'no identity reset, no network touch';              I = 2 }
    )
    foreach ($b in $buttons) {
        $hot = ($script:Hover -eq $b.I)
        Draw-Glass $g $b.R 16 $(if ($hot) { 90 } else { 0 }) $(if ($hot) { 0.85 } else { 0 })
        Draw-Text $g $b.T $script:fBtn $script:Text (New-Rect 78 $b.R.Y 320 $b.R.Height) 'Near'
        Draw-Text $g $b.S $script:fBtnS $script:Dim `
            (New-Rect 400 $b.R.Y ($b.R.Width - 350) $b.R.Height) 'Far'
    }

    # ---- card B : status + log
    Draw-Shadow $g $script:rCardB 22 110
    Draw-Glass  $g $script:rCardB 22 0

    $statusText  = 'READY'
    $statusColor = $script:Accent
    $detail      = $script:Detail
    switch ($script:State) {
        'busy'    { $statusText = 'CLEARING ...';              $statusColor = $script:BusyCol }
        'cleared' { $statusText = 'CLEARED';                   $statusColor = $script:Ok }
        'partial' { $statusText = 'CLEARED  -  IP UNCHANGED';  $statusColor = $script:BusyCol }
        'failed'  { $statusText = 'FINISHED WITH ERRORS';      $statusColor = $script:Bad }
    }

    # the status dot is painted live in the Paint handler, never cached
    Draw-Text $g $statusText $script:fStat $statusColor (New-Rect 78 424 400 34) 'Near'
    Draw-Text $g $detail $script:fSmall $script:Dim (New-Rect 500 424 362 34) 'Far'

    # inset border behind the log box - the fill is painted by the control
    $inset = New-RoundPath $script:rLog 14
    $ip = New-Object System.Drawing.Pen((C 26 255 255 255), [single]1)
    $g.DrawPath($ip, $inset); $ip.Dispose(); $inset.Dispose()

    # ---- footer
    Draw-Text $g 'admin required for the MAC write   /   log: %TEMP%\opencode_reset.log' `
        $script:fSmall $script:Faint (New-Rect 54 648 600 28) 'Near'

    $exitHot = ($script:Hover -eq 3)
    Draw-Glass $g $script:rExit 16 $(if ($exitHot) { 70 } else { 0 }) $(if ($exitHot) { 0.8 } else { 0 })
    Draw-Text $g 'EXIT' $script:fSmall $script:Text $script:rExit 'Center'

    $g.Dispose()
    return $bmp
}

# ------------------------------------------------------------------ engine

function Update-Job {
    if (-not $script:Running) { return }

    if (Test-Path -LiteralPath $script:LogPath) {
        try {
            $txt = [System.IO.File]::ReadAllText($script:LogPath)
            if ($txt -ne $script:LastLog) {
                $script:LastLog   = $txt
                $script:LogBox.SetText($txt)
            }
        } catch { }
    }

    if ($null -eq $script:Job) { return }
    if ($script:Job.State -eq 'Running' -or $script:Job.State -eq 'NotStarted') { return }

    $code = 1
    try {
        $out = Receive-Job -Job $script:Job -ErrorAction SilentlyContinue
        if ($null -ne $out) { $code = [int]($out | Select-Object -Last 1) }
    } catch { }
    Remove-Job -Job $script:Job -Force -ErrorAction SilentlyContinue
    $script:Job     = $null
    $script:Running = $false
    $script:timer.Stop()
    $script:tPulse.Stop()

    if ($code -eq 0) {
        $script:State  = 'cleared'
        $script:Detail = 'done - pick the next option'
    } elseif ($code -eq 2) {
        $script:State  = 'partial'
        $script:Detail = 'ran, but the source IP did not move'
    } else {
        $script:State  = 'failed'
        $script:Detail = $script:LogPath
    }
    Compose

    $script:resetTimer.Start()
}

function Start-Clear([string]$Flags, [string]$Line) {
    if ($script:Running) { return }

    $py = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $py) {
        $script:State = 'failed'
        $script:Detail = 'python not found on PATH'
        Compose
        return
    }

    $script:Running   = $true
    $script:State     = 'busy'
    $script:Detail    = $Line
    $script:LastLog   = ''
    $script:LogBox.SetText('')
    Remove-Item -LiteralPath $script:LogPath -Force -ErrorAction SilentlyContinue

    $script:Job = Start-Job -ScriptBlock {
        param($py, $eng, $flags)
        $argv = @('--detached')
        if ($flags) { $argv += ($flags -split ' ' | Where-Object { $_ }) }
        & $py $eng @argv 2>&1 | Out-Null
        return $LASTEXITCODE
    } -ArgumentList $py, $script:Engine, $Flags

    Compose
    $script:timer.Start()
    $script:tPulse.Start()
}

# ------------------------------------------------------------------ window

$form                 = New-Object System.Windows.Forms.Form
$form.Text            = 'OpenCode Killer'
$form.ClientSize      = New-Object System.Drawing.Size($W, $H)
$form.FormBorderStyle = 'None'
$form.StartPosition   = 'CenterScreen'
$form.BackColor       = (C 255 12 5 22)
$form.MaximizeBox     = $false
$form.KeyPreview      = $true

# Double buffering is a protected Control property; reflection is the only way
# in from PowerShell. Without it every Invalidate erases to BackColor first,
# which is the black flash between frames.
try {
    [System.Windows.Forms.Control].GetProperty(
        'DoubleBuffered',
        [System.Reflection.BindingFlags]'Instance,NonPublic'
    ).SetValue($form, $true)
} catch { }

$script:Frame = $null

$form.Add_Paint({
    param($s, $e)
    $e.Graphics.InterpolationMode = 'NearestNeighbor'
    if ($script:Frame) {
        $e.Graphics.DrawImageUnscaled($script:Frame, 0, 0)
    }
    # status dot lives outside the frame cache so the pulse costs one ellipse
    $dot = $script:Accent
    if ($script:State -eq 'busy' -or $script:State -eq 'partial') {
        $a = 90 + (($script:Pulse % 8) * 20)
        if ($a -gt 255) { $a = 255 }
        $dot = C $a 255 214 120
    } elseif ($script:State -eq 'cleared') { $dot = $script:Ok }
      elseif ($script:State -eq 'failed')  { $dot = $script:Bad }
    $db = New-Object System.Drawing.SolidBrush($dot)
    $e.Graphics.FillEllipse($db, [single]58, [single]437, [single]10, [single]10)
    $db.Dispose()
})

$script:LogBox           = New-Object GlassLog
$script:LogBox.Mono      = New-Object System.Drawing.Font('Consolas', [single]8.5)
$script:LogBox.SetBounds(66, 482, 808, 128)
$form.Controls.Add($script:LogBox)

function Hit-Test([int]$x, [int]$y) {
    if ($script:rBtn1.Contains($x, $y)) { return 0 }
    if ($script:rBtn2.Contains($x, $y)) { return 1 }
    if ($script:rBtn3.Contains($x, $y)) { return 2 }
    if ($script:rExit.Contains($x, $y)) { return 3 }
    if ($script:rGit.Contains($x, $y))  { return 4 }
    if ($script:rClose.Contains($x, $y)) { return 5 }
    return -1
}

$form.Add_MouseMove({
    param($s, $e)
    $hit = Hit-Test $e.X $e.Y
    if ($hit -ne $script:Hover) {
        $script:Hover = $hit
        $form.Cursor = if ($hit -ge 0) { [System.Windows.Forms.Cursors]::Hand } `
                       else { [System.Windows.Forms.Cursors]::Default }
        Compose
    }
})

$form.Add_MouseLeave({
    if ($script:Hover -ne -1) {
        $script:Hover = -1
        $form.Cursor = [System.Windows.Forms.Cursors]::Default
        Compose
    }
})

$form.Add_MouseDown({
    param($s, $e)
    if ($e.Button -eq 'Left' -and (Hit-Test $e.X $e.Y) -eq -1) {
        [void][OKWin]::ReleaseCapture()
        [void][OKWin]::SendMessage($form.Handle, 0xA1, [IntPtr]2, [IntPtr]0)
    }
})

$form.Add_MouseClick({
    param($s, $e)
    switch (Hit-Test $e.X $e.Y) {
        0 { Start-Clear '--machine-id'                          'full clear' }
        1 { Start-Clear '--no-restart'                           'clear only' }
        2 { Start-Clear '--no-restart --no-network --keep-auth'  'caches only' }
        3 { $form.Close() }
        4 { Start-Process 'https://github.com/marcelafsar' }
        5 { $form.Close() }
    }
})

$form.Add_KeyDown({
    param($s, $e)
    if ($e.KeyCode -eq 'Escape') { $form.Close() }
})

$form.Add_HandleCreated({
    $pref = 2
    try { [void][OKWin]::DwmSetWindowAttribute($form.Handle, 33, [ref]$pref, 4) } catch { }
})

$script:timer             = New-Object System.Windows.Forms.Timer
$script:timer.Interval    = 250
$script:timer.Add_Tick({ Update-Job })

$script:tPulse             = New-Object System.Windows.Forms.Timer
$script:tPulse.Interval    = 140
$script:tPulse.Add_Tick({
    $script:Pulse++
    $form.Invalidate()
})

$script:resetTimer          = New-Object System.Windows.Forms.Timer
$script:resetTimer.Interval = 2600
$script:resetTimer.Add_Tick({
    $script:resetTimer.Stop()
    if (-not $script:Running) {
        $script:State  = 'ready'
        $script:Detail = 'pick an option'
        Compose
    }
})

$form.Add_Shown({
    $pref = 2
    try { [void][OKWin]::DwmSetWindowAttribute($form.Handle, 33, [ref]$pref, 4) } catch { }
    Compose
    $form.Activate()
})

[void]$form.ShowDialog()
