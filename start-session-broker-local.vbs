' local session broker launcher (session_broker.py local)
' Holds ConPTY sessions; restarting sessiond front does not affect them.
Dim shell, fso, appDir, pyPath, logPath
Set shell = CreateObject("Wscript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
appDir = fso.GetParentFolderName(WScript.ScriptFullName)
pyPath = appDir & "\.venv\Scripts\python.exe"
logPath = appDir & "\session-broker-local.log"

Sub RotateLog(path, maxBytes)
    On Error Resume Next
    If fso.FileExists(path) Then
        If fso.GetFile(path).Size > maxBytes Then
            If fso.FileExists(path & ".1") Then fso.DeleteFile path & ".1", True
            fso.MoveFile path, path & ".1"
        End If
    End If
    On Error Goto 0
End Sub

RotateLog logPath, 10485760
If Not fso.FileExists(pyPath) Then WScript.Quit 1
shell.CurrentDirectory = appDir
shell.Run "cmd /c """"" & pyPath & """ -u session_broker.py local >> """ & logPath & """ 2>&1""", 0, False
