# Ubuntu Doctor

A desktop app that checks, cleans and fixes an Ubuntu laptop, and explains errors in plain language.

Built for Ubuntu 26.04 with GNOME, on a Lenovo IdeaPad with NVIDIA graphics. Other setups are untested.

## Pages

- **Check-up:** startup, updates, broken packages, hardware health, security, crashes, caches and leftovers. Safe fixes run together with **Fix everything**; the rest ask first.
- **Modes:** battery saver, gaming, study, quiet, night and more. Switching back restores your settings.
- **Repairs:** fixes for internet, sound, Bluetooth, screen and similar problems.
- **Errors:** explains this computer's recent errors, or any code or message you paste. Unknown messages are labelled as unknown, not guessed.
- **Files:** exact duplicates, large files, old downloads, and sorting Downloads.
- **Backups:** optional copies of settings and boot files. Never part of Fix everything.
- **History:** what was changed, with undo where possible.

## Install

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
```

```bash
git clone https://github.com/Pranjal448/ubuntu-doctor.git && ./ubuntu-doctor/install.sh
```

A weekly check runs on Sundays at 11:00. It only reports and changes nothing.

## What it will not touch

Code projects, and anything whose name contains `thesis`, `research`, `reference` or `papers`, are skipped by the file tools. Add your own names, one per line, to `~/.config/ubuntu-doctor/protected.txt`.

A second disk is looked for at `/run/media/<your user name>/hdd` (`HDD` in `doctor.py`). Backups are saved there.

## Safety

- Administrator fixes share one system password prompt. The app never sees your password.
- Files go to Trash, not straight to deletion. Caches and old packages are removed for good.
- No telemetry. The log stays in `~/.local/state/ubuntu-doctor/`.
- Many repairs change system settings, and not all have been run on real hardware. Read what a fix does before you run it.
