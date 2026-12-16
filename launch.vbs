Option Explicit
' PhotoSorter hidden desktop launcher (keep this file inside the project root).
'
' Starts the "photo sorter" desktop client with no console window:
'   - window style 0: no black console box, no error dialog
'   - single instance: client_app.py grabs a named mutex keyed by the app home;
'     a second launch just brings the existing window to the front
'   - every outcome is appended to %LOCALAPPDATA%\PhotoSorter\logs\client-boot.log
'   - ASCII only on purpose: wscript reads .vbs as ANSI, Chinese would be garbled
'
' Requires Python 3.11+ (pythonw.exe / pyw.exe on PATH or PHOTO_SORTER_PYTHON).

Dim fso, sh, here, py, logfile, logdir, appdir

Sub WriteLog(msg)
  On Error Resume Next
  Dim f
  Set f = fso.OpenTextFile(logfile, 8, True)
  f.WriteLine Now & "  " & msg
  f.Close
End Sub

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
here = fso.GetParentFolderName(WScript.ScriptFullName)

py = ""
If Len(sh.ExpandEnvironmentStrings("%PHOTO_SORTER_PYTHON%")) > 0 And sh.ExpandEnvironmentStrings("%PHOTO_SORTER_PYTHON%") <> "%PHOTO_SORTER_PYTHON%" Then
  py = sh.ExpandEnvironmentStrings("%PHOTO_SORTER_PYTHON%")
End If
If py = "" Or Not fso.FileExists(py) Then
  py = "pythonw.exe"
End If

appdir = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\PhotoSorter"
If Not fso.FolderExists(appdir) Then fso.CreateFolder appdir
logdir = appdir & "\logs"
If Not fso.FolderExists(logdir) Then fso.CreateFolder logdir
logfile = logdir & "\client-boot.log"

If Not fso.FileExists(here & "\client_app.py") Then
    WriteLog "ERROR client_app.py not found in " & here
    WScript.Quit 1
End If

' Public free beacon channel (ntfy.sh) is built in; no private IP is hardcoded.
' Optional arg --background (passed by the autostart entry when background startup is on):
' forwards --no-open to client_app.py (tray only, no window popped up).
Dim extraArgs, arg, bg
bg = False
For Each arg In WScript.Arguments
  If LCase(CStr(arg)) = "--background" Or LCase(CStr(arg)) = "/background" Then bg = True
Next
extraArgs = ""
If bg Then extraArgs = " --no-open"

sh.CurrentDirectory = here
sh.Run """" & py & """ client_app.py --lan --bridge-url https://ntfy.sh/photosorter-v1" & extraArgs, 0, False
WriteLog "photo-sorter client_app launch requested (hidden, background=" & CStr(bg) & ")"
WScript.Quit 0
