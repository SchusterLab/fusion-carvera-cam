<#
Checks on Fusion, and starts it again after a crash or a hang (Windows only).

With -Status, it only reports Fusion's state: whether it runs, whether its window
responds, its CPU seconds and memory, and whether a "Fusion Error Report" window
(cer_dialog.exe) is open. Two reports a few seconds apart tell a busy Fusion (its
CPU seconds climb) from a stopped one; a window that does not respond only means
that a script or a toolpath is still running.

With -Wait <file>, it watches a long call: it waits until the call's log file
appears and prints "done", or until Fusion is gone or its error report opens and
prints "crashed", or for -TimeoutS seconds and prints "timeout" (a hang or a long
call: check -Status twice). It exits with 0 on "done" and 1 otherwise.

With -CloseRecovery alone, it presses Close on the Recovered Documents window of a
running Fusion, if one is open within -TimeoutS seconds (that window blocks every
MCP call). Closing it keeps the recovery files; it opens again at the next start.

With -Recover <name> alone, it opens the entry of that Recovered Documents window
whose file name starts with <name>, such as the user's document after a crash,
and waits until Fusion's title shows it. It prints the window's entries, each
with the time it was saved, and exits with 1 if no entry matched.

Otherwise it
  1. with -Stop, stops a Fusion that is still running (a hang: unsaved documents
     are lost apart from their crash recovery);
  2. closes the Fusion Error Report window, if any;
  3. with Fusion stopped, clears the crash-recovery entries of the documents whose
     creationId or name is in -Throwaway (a cloud document's entry may carry no
     creationId, only its name), each one's element in AutoSavedFileList.xml and its
     .backup file, so that the Recovered Documents window, which blocks every MCP
     call, does not open for them; it lists every other entry under "kept", and
     leaves those for the user to decide on;
  4. starts Fusion from its Start-menu shortcut (a FusionLauncher.exe from an older
     webdeploy folder fails with "Configuration file ... is missing or incomplete");
  5. waits until Fusion's window responds and its title, past "Initializing" and
     "Loading additional modules", stays the same for 5 s;
  6. with -Recover <name>, opens that entry of the Recovered Documents window,
     which opens for the entries it kept; with -CloseRecovery, closes the window;
and prints the result as JSON. It exits with 1 if Fusion has not started within
-TimeoutS seconds, or if it is still running and -Stop was not given.

  powershell -ExecutionPolicy Bypass -File fusion_restart.ps1 -Status
  powershell -ExecutionPolicy Bypass -File fusion_restart.ps1 -Wait <log file> [-TimeoutS 600]
  powershell -ExecutionPolicy Bypass -File fusion_restart.ps1 -CloseRecovery [-TimeoutS 60]
  powershell -ExecutionPolicy Bypass -File fusion_restart.ps1 -Recover <name> [-TimeoutS 60]
  powershell -ExecutionPolicy Bypass -File fusion_restart.ps1 [-Stop] [-Throwaway <id or name>,...] [-Recover <name>] [-CloseRecovery] [-TimeoutS 300]
#>
param([switch]$Status, [string]$Wait = '', [switch]$Stop, [string[]]$Throwaway = @(),
      [string]$Recover = '', [switch]$CloseRecovery, [int]$TimeoutS = 300)
$ErrorActionPreference = 'Stop'
$t0 = Get-Date
# run with -File, "-Throwaway a,b" arrives as the one string "a,b"
$Throwaway = @($Throwaway | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })

function State {
    $p = Get-Process Fusion360 -ErrorAction SilentlyContinue | Select-Object -First 1
    $d = Get-Process cer_dialog -ErrorAction SilentlyContinue
    if ($p) {
        [ordered]@{ running = $true; pid = $p.Id; responding = $p.Responding;
            title = $p.MainWindowTitle; cpu_s = [math]::Round($p.CPU, 1);
            memory_mb = [int]($p.WorkingSet64 / 1MB); error_dialog = [bool]$d }
    } else {
        [ordered]@{ running = $false; error_dialog = [bool]$d }
    }
}

# presses Close on the Recovered Documents window (Qt, automation id
# QTApplication.QTFileRecovery) if it opens within $seconds; true if it did
function Close-Recovery([int]$seconds) {
    Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
    $A = [System.Windows.Automation.AutomationElement]
    $t = Get-Date
    while (((Get-Date) - $t).TotalSeconds -lt $seconds) {
        $p = Get-Process Fusion360 -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $p) { return $false }
        $c1 = New-Object System.Windows.Automation.PropertyCondition($A::ProcessIdProperty, $p.Id)
        $c2 = New-Object System.Windows.Automation.PropertyCondition($A::AutomationIdProperty,
            'QTApplication.QTFileRecovery.Content.Footer.CloseButton2')
        $btn = $A::RootElement.FindFirst([System.Windows.Automation.TreeScope]::Descendants,
            (New-Object System.Windows.Automation.AndCondition($c1, $c2)))
        if ($btn) {
            $btn.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
            return $true
        }
        Start-Sleep 2
    }
    return $false
}

# opens the entry of the Recovered Documents window whose file name starts with
# $name, if the window opens within $seconds: selects its row and presses Open,
# then waits until Fusion's title names the document. Returns the window's
# entries ("file name | saved at") and the one it opened, if any.
function Open-Recovery([string]$name, [int]$seconds) {
    Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
    $A = [System.Windows.Automation.AutomationElement]
    $scope = [System.Windows.Automation.TreeScope]::Descendants
    $res = [ordered]@{ entries = @(); opened = $null }
    $t = Get-Date
    $dlg = $null
    while (-not $dlg -and ((Get-Date) - $t).TotalSeconds -lt $seconds) {
        $p = Get-Process Fusion360 -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $p) { return $res }
        $c1 = New-Object System.Windows.Automation.PropertyCondition($A::ProcessIdProperty, $p.Id)
        $c2 = New-Object System.Windows.Automation.PropertyCondition($A::AutomationIdProperty,
            'QTApplication.QTFileRecovery')
        $dlg = $A::RootElement.FindFirst($scope, (New-Object System.Windows.Automation.AndCondition($c1, $c2)))
        if (-not $dlg) { Start-Sleep 2 }
    }
    if (-not $dlg) { return $res }
    # the list's cells, row by row: file name, saved at, hub
    $cells = @($dlg.FindAll($scope, (New-Object System.Windows.Automation.PropertyCondition(
        $A::ControlTypeProperty, [System.Windows.Automation.ControlType]::DataItem))))
    $rows = @()
    for ($i = 0; $i + 1 -lt $cells.Count; $i += 3) {
        $rows += ,@($cells[$i], $cells[$i + 1].Current.Name)
        $res.entries += ('{0} | {1}' -f $cells[$i].Current.Name, $cells[$i + 1].Current.Name)
    }
    $row = $rows | Where-Object { $_[0].Current.Name.StartsWith($name) } | Select-Object -First 1
    if (-not $row) { return $res }
    $row[0].GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select()
    Start-Sleep -Milliseconds 500
    $open = $dlg.FindFirst($scope, (New-Object System.Windows.Automation.PropertyCondition(
        $A::AutomationIdProperty, 'QTApplication.QTFileRecovery.Content.Actions.OpenButton')))
    $open.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
    $doc = $row[0].Current.Name -replace '\.f3d$', ''
    $t = Get-Date
    while (((Get-Date) - $t).TotalSeconds -lt [Math]::Max($seconds, 90)) {
        $p = Get-Process Fusion360 -ErrorAction SilentlyContinue |
            Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
        if ($p -and $p.MainWindowTitle.StartsWith($doc.Replace(' (~recovered)', ''))) {
            $res.opened = $p.MainWindowTitle
            break
        }
        Start-Sleep 2
    }
    return $res
}

if ($Status) {
    State | ConvertTo-Json
    exit 0
}

if ($Wait) {
    $result = 'timeout'
    while (((Get-Date) - $t0).TotalSeconds -lt $TimeoutS) {
        if (Test-Path $Wait) { $result = 'done'; break }
        $s = State
        # the log may land just before Fusion goes
        if (-not $s.running -or $s.error_dialog) {
            Start-Sleep 2
            $result = if (Test-Path $Wait) { 'done' } else { 'crashed' }
            break
        }
        Start-Sleep 5
    }
    [ordered]@{ result = $result; seconds = [int]((Get-Date) - $t0).TotalSeconds; state = State } | ConvertTo-Json
    if ($result -ne 'done') { exit 1 }
    exit 0
}

if ($Recover -and (Get-Process Fusion360 -ErrorAction SilentlyContinue) -and -not $Stop) {
    $r = Open-Recovery $Recover $TimeoutS
    $r | ConvertTo-Json -Depth 3
    if (-not $r.opened) { exit 1 }
    exit 0
}

if ($CloseRecovery -and (Get-Process Fusion360 -ErrorAction SilentlyContinue) -and -not $Stop) {
    [ordered]@{ recovery_closed = (Close-Recovery $TimeoutS) } | ConvertTo-Json
    exit 0
}

$out = [ordered]@{ stopped = $false; dialog_closed = $false; cleared = @(); kept = @() }
$p = Get-Process Fusion360 -ErrorAction SilentlyContinue
if ($p) {
    if (-not $Stop) {
        $out.error = 'Fusion is still running: pass -Stop to stop it'
        $out.state = State
        $out | ConvertTo-Json -Depth 4
        exit 1
    }
    $p | Stop-Process -Force
    $p | Wait-Process -Timeout 60 -ErrorAction SilentlyContinue
    $out.stopped = $true
}
$d = Get-Process cer_dialog -ErrorAction SilentlyContinue
if ($d) {
    $d | Stop-Process -Force
    $out.dialog_closed = $true
}

# the crash-recovery list: one element per document, with its Name, its DocGuid
# (the document's creationId) and its RecoveryPath, a .backup file, read either
# as attributes or as child elements
$root = Join-Path $env:LOCALAPPDATA 'Autodesk\Autodesk Fusion 360'
foreach ($f in Get-ChildItem $root -Directory -ErrorAction SilentlyContinue) {
    $list = Join-Path $f.FullName 'CrashRecovery\AutoSavedFileList.xml'
    if (-not (Test-Path $list)) { continue }
    $xml = New-Object System.Xml.XmlDocument
    $xml.PreserveWhitespace = $true
    $xml.Load($list)
    $changed = $false
    foreach ($e in @($xml.DocumentElement.ChildNodes | Where-Object { $_.NodeType -eq 'Element' })) {
        $get = { param($n) if ($e.HasAttribute($n)) { $e.GetAttribute($n) } elseif ($e[$n]) { $e[$n].InnerText } else { '' } }
        $entry = [ordered]@{ name = (& $get 'Name'); creationId = (& $get 'DocGuid') }
        $backup = & $get 'RecoveryPath'
        if (($entry.creationId -and $Throwaway -contains $entry.creationId) -or
            ($entry.name -and $Throwaway -contains $entry.name)) {
            if ($backup -and (Test-Path $backup)) { Remove-Item $backup -Force }
            [void]$e.ParentNode.RemoveChild($e)
            $changed = $true
            $out.cleared += $entry
        } else {
            $out.kept += $entry
        }
    }
    if ($changed) { $xml.Save($list) }
}

$lnk = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Autodesk\Autodesk Fusion.lnk'
Start-Process $lnk
$ready = $false
$last = ''
while (((Get-Date) - $t0).TotalSeconds -lt $TimeoutS) {
    Start-Sleep 5
    $p = Get-Process Fusion360 -ErrorAction SilentlyContinue | Select-Object -First 1
    $title = if ($p -and $p.Responding) { $p.MainWindowTitle } else { '' }
    # starting up, the title goes "Initializing...", "Loading additional modules";
    # ready, it names the open document, and stays so
    if ($title -and $title -notmatch '^(Initializing|Loading)' -and $title -eq $last) {
        $ready = $true
        break
    }
    $last = $title
}
$out.started = $ready
if ($ready -and $Recover) {
    $out.recovered = Open-Recovery $Recover 60
}
if ($ready -and $CloseRecovery) {
    # the window opens only when entries are left, a few seconds after the title settles
    $out.recovery_closed = Close-Recovery $(if ($out.kept.Count) { 60 } else { 10 })
}
$out.state = State
$out.seconds = [int]((Get-Date) - $t0).TotalSeconds
$out | ConvertTo-Json -Depth 4
if (-not $ready) { exit 1 }
