@echo off
title Aegis Console
powershell -NoProfile -Command "Get-Content '%~dp0aegis.log' -Wait -Tail 80"
