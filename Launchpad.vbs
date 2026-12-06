' Double-click to open the native window without a console.
Option Explicit
Dim shell, fso, folder, script, result
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
script = Chr(34) & fso.BuildPath(folder, "Launchpad.pyw") & Chr(34)
shell.CurrentDirectory = folder
On Error Resume Next
result = shell.Run("pythonw.exe " & script, 1, False)
If Err.Number <> 0 Then
    Err.Clear
    result = shell.Run("pyw.exe -3 " & script, 1, False)
End If
If Err.Number <> 0 Then
    MsgBox "Install Python 3.11+ with Tcl/Tk and add Python to PATH, then try again.", vbExclamation, "Repo Launchpad"
End If
