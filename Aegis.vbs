' Aegis launcher — starts the watchdog daemon completely hidden.
' The daemon itself makes sure Ollama is serving (hidden) before Aegis.
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = dir
sh.Run ".venv\Scripts\pythonw.exe aegis-daemon.py", 0, False
