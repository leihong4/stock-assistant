' 启动盘中信号引擎（Windows）。优先使用环境变量 SA_PYTHONW，否则使用 PATH 中的 pythonw.exe
Dim sh, base, py
Set sh = CreateObject("WScript.Shell")
base = Left(WScript.ScriptFullName, InStrRev(WScript.ScriptFullName, "\") - 1)
sh.CurrentDirectory = base
py = sh.ExpandEnvironmentStrings("%SA_PYTHONW%")
If InStr(py, "%") > 0 Then py = "pythonw.exe"
sh.Run """" & py & """ """ & base & "\scripts\signal_engine.py""", 0, False
