#!/bin/bash
# Installs Ubuntu Doctor for the current user. No administrator rights needed.
set -e
src=$(cd "$(dirname "$0")" && pwd)
app="$HOME/.local/share/ubuntu-doctor"
/usr/bin/python3 -c 'import gi; gi.require_version("Adw", "1")' 2>/dev/null || {
  echo "Needed first: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1"; exit 1; }
mkdir -p "$app" ~/.local/share/{applications,dbus-1/services,icons/hicolor/scalable/apps} ~/.config/systemd/user
[ "$src" = "$app" ] || cp "$src"/{app.py,doctor.py,errors.py,ubuntu-doctor.svg} "$app/"
cp "$src/ubuntu-doctor.svg" ~/.local/share/icons/hicolor/scalable/apps/

cat > ~/.local/share/applications/local.UbuntuDoctor.desktop <<X
[Desktop Entry]
Type=Application
Name=Ubuntu Doctor
Comment=Check, clean and fix this laptop in one click
Exec=/usr/bin/python3 $app/app.py
Icon=ubuntu-doctor
Terminal=false
Categories=System;
Keywords=clean;fix;battery;gaming;duplicates;update;
DBusActivatable=true
X
cat > ~/.local/share/dbus-1/services/local.UbuntuDoctor.service <<X
[D-BUS Service]
Name=local.UbuntuDoctor
Exec=/usr/bin/python3 $app/app.py --gapplication-service
X
cat > ~/.config/systemd/user/ubuntu-doctor.service <<X
[Unit]
Description=Ubuntu Doctor weekly check (reports only)
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -B $app/doctor.py --weekly
Nice=15
IOSchedulingClass=idle
TimeoutStartSec=2h
X
cat > ~/.config/systemd/user/ubuntu-doctor.timer <<X
[Unit]
Description=Run Ubuntu Doctor every week
[Timer]
OnCalendar=Sun 11:00
Persistent=true
[Install]
WantedBy=timers.target
X
systemctl --user daemon-reload
systemctl --user enable --now ubuntu-doctor.timer
echo "Installed. Open \"Ubuntu Doctor\" from your apps."
