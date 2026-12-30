Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
barPy = fso.BuildPath(appDir, "lm_quick_bar.py")
lmExe = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\LM Studio\LM Studio.exe")

' Find pythonw.exe on PATH
pywExe = "pythonw.exe"

Set wmi = GetObject("winmgmts:\\.\root\cimv2")

' Start LM Studio if not already running
Set lmProcs = wmi.ExecQuery("Select ProcessId from Win32_Process where Name='LM Studio.exe'")
If lmProcs.Count = 0 And fso.FileExists(lmExe) Then
    shell.Run """" & lmExe & """", 1, False
End If

' Stop any previous quick bar instance to avoid duplicates
Set barProcs = wmi.ExecQuery("Select ProcessId, CommandLine from Win32_Process where Name='pythonw.exe' or Name='python.exe'")
For Each p In barProcs
    If Not IsNull(p.CommandLine) Then
        If InStr(1, p.CommandLine, "lm_quick_bar.py", 1) > 0 Then
            On Error Resume Next
            p.Terminate
            On Error GoTo 0
        End If
    End If
Next

' Launch quick bar silently linked to LM Studio
If fso.FileExists(barPy) Then
    shell.Run """" & pywExe & """ """ & barPy & """ --follow", 0, False
End If
