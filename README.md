# SlopSweeper (Python / VS Code edition)

A modern uninstaller that never asks for admin for itself.

- Lists desktop apps (registry) + Store apps (Appx), with sizes and search.
- Per-user and Store apps uninstall with **zero** UAC prompts.
- Machine-wide apps are flagged **ADMIN NEEDED** — Windows itself requires
  elevation to remove those; their own uninstaller shows the prompt, once.
- After an uninstall it scans for leftovers (AppData, LocalAppData, ProgramData,
  install folder, HKCU/HKLM Software keys) and deletes the user-scope ones.
  Admin-scope leftovers are shown but never touched.

## Run

```
pip install -r requirements.txt
python slopsweeper.py
```

## Make it a single .exe (optional, later)

```
pip install pyinstaller
pyinstaller --noconfirm --windowed --name SlopSweeper slopsweeper.py
```
