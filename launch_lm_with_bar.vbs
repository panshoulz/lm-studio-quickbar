Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
barPy = fso.BuildPath(appDir, "lm_quick_bar.py")
cfgJson = fso.BuildPath(appDir, "config.json")
lmExe = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\LM Studio\LM Studio.exe")

Function FindPythonw()
    Dim p, re, matches, content, f, pyRoot, subDir, cand
    FindPythonw = ""

    ' 1. Check optional pythonw_path in config.json
    If fso.FileExists(cfgJson) Then
        On Error Resume Next
        Set f = fso.OpenTextFile(cfgJson, 1, False)
        content = f.ReadAll
        f.Close
        On Error GoTo 0
        Set re = New RegExp
        re.Pattern = """pythonw_path""\s*:\s*""([^""]+)"""
        re.IgnoreCase = True
        Set matches = re.Execute(content)
        If matches.Count > 0 Then
            p = Replace(matches(0).SubMatches(0), "\\", "\")
            p = shell.ExpandEnvironmentStrings(p)
            If fso.FileExists(p) Then
                FindPythonw = p
                Exit Function
            End If
        End If
    End If

    ' 2. Check PATH via where.exe
    On Error Resume Next
    Dim execObj, line
    Set execObj = shell.Exec("where.exe pythonw.exe")
    If Not execObj Is Nothing Then
        If Not execObj.StdOut.AtEndOfStream Then
            line = Trim(execObj.StdOut.ReadLine())
            If fso.FileExists(line) And InStr(1, line, "WindowsApps", 1) = 0 Then
                FindPythonw = line
                Exit Function
            End If
        End If
    End If
    On Error GoTo 0

    ' 3. Check standard %LOCALAPPDATA%\Programs\Python\Python3*\pythonw.exe
    pyRoot = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python")
    If fso.FolderExists(pyRoot) Then
        For Each subDir In fso.GetFolder(pyRoot).SubFolders
            cand = fso.BuildPath(subDir.Path, "pythonw.exe")
            If fso.FileExists(cand) Then
                FindPythonw = cand
                Exit Function
            End If
        Next
    End If
End Function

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
pywExe = FindPythonw()
If pywExe = "" Then
    MsgBox "Could not find pythonw.exe." & vbCrLf & "Please install Python 3.8+ (Add to PATH) or set ""pythonw_path"" in config.json.", vbExclamation, "LM Studio QuickBar"
ElseIf fso.FileExists(barPy) Then
    shell.Run """" & pywExe & """ """ & barPy & """ --follow", 0, False
End If
