"""Turns Linux errors into plain language.

Sources, most specific first:
  1. RULES: hand-written explanations of known messages
  2. the systemd message catalog on this computer (official explanations)
  3. standard codes: errno, signals, exit statuses, NVIDIA Xid, HTTP, curl
  4. nothing matched: said openly as "Not recognised", never a guessed cause
"""
import errno, functools, glob, json, os, re, shlex, signal, subprocess, time
from dataclasses import dataclass, field

# ------------------------------------------------------------ standard codes
# name: (what it means, what to do). Codes missing here use Linux's own short text.
ERRNO = {
    "EPERM": ("The system refused because this needs administrator rights.", "Run it as administrator, if you trust it."),
    "ENOENT": ("A file or folder it needed does not exist.", "Check the name and location. If a program's own file is missing, reinstall the program."),
    "ESRCH": ("The program it was looking for is no longer running.", "Usually nothing to do."),
    "EINTR": ("The action was interrupted before it finished.", "Try again."),
    "EIO": ("Reading from or writing to a device failed. This can mean a failing disk, USB stick or cable.", "Back up that device now, then check the cable and disk health."),
    "ENXIO": ("The device or service it wanted is not there.", "Check it is plugged in, or that the program is running."),
    "E2BIG": ("The command was given too much text or too many files at once.", "Split it into smaller batches."),
    "ENOEXEC": ("The file is not a program this computer can run.", "Get the version made for 64-bit Linux."),
    "ECHILD": ("A program looked for a helper it had not started.", "A bug in that program. Usually nothing to do."),
    "EAGAIN": ("Something it needed was busy at that moment.", "Try again shortly. If it repeats, close some programs."),
    "ENOMEM": ("There was not enough free memory.", "Close heavy apps or browser tabs and try again."),
    "EACCES": ("You don't have permission to open or change this.", "Check who owns the file. Use administrator rights only if you trust the action."),
    "EFAULT": ("The program used memory wrongly. This is a bug in it.", "Update or reinstall that program."),
    "EBUSY": ("The file or device is being used by something else.", "Close whatever is using it and try again."),
    "EEXIST": ("A file or folder with that name already exists.", "Rename or remove the old one."),
    "EXDEV": ("It tried to link or move a file directly between two disks.", "Copy the file instead."),
    "ENODEV": ("The hardware is missing or has no driver.", "Check it is connected, then restart."),
    "ENOTDIR": ("It expected a folder but found a file.", "Check the path."),
    "EISDIR": ("It expected a file but found a folder.", "Check the path."),
    "EINVAL": ("The program was given a setting or value it does not accept.", "Check recent settings changes, or update the program."),
    "ENFILE": ("The whole system has too many files open.", "Restart the computer."),
    "EMFILE": ("The program opened too many files at once.", "Restart that program."),
    "ENOTTY": ("The program sent a request the device does not understand.", "Usually harmless."),
    "ETXTBSY": ("The program file is running, so it can't be changed.", "Close the program first."),
    "EFBIG": ("The file is too big for this disk format.", "USB sticks in FAT32 format stop at 4 GB. Use exFAT or ext4."),
    "ENOSPC": ("The disk is full, or a system limit on watched files was reached.", "Free some space using Check-up and Files."),
    "EROFS": ("The disk is read-only. Linux does this to protect a disk with errors.", "Back up now, then restart. If it returns, check the disk."),
    "EPIPE": ("The program it was sending data to had already closed.", "Usually harmless."),
    "EDEADLK": ("Two parts of a program were waiting for each other.", "Restart that program."),
    "ENAMETOOLONG": ("The file name or path is too long.", "Shorten it."),
    "ENOSYS": ("The program asked for something this Linux version lacks.", "Update the program or the system."),
    "ENOTEMPTY": ("The folder is not empty, so it can't be removed.", "Empty it first."),
    "ELOOP": ("Shortcuts (links) point at each other in a circle.", "Fix or remove the broken link."),
    "EPROTO": ("The two sides did not follow the same communication rules.", "Reconnect the device or update both sides."),
    "EADDRINUSE": ("Another program already uses that network port.", "Close the other program or choose another port."),
    "EADDRNOTAVAIL": ("That network address does not belong to this computer.", "Check the address in the program's settings."),
    "ENETDOWN": ("The network connection is off.", "Turn on Wi-Fi or plug in the cable."),
    "ENETUNREACH": ("There was no route to that network. Often seen for IPv6 on networks that only offer IPv4.", "If the internet works, ignore it. Otherwise reconnect Wi-Fi."),
    "ECONNABORTED": ("The connection was cancelled before it finished.", "Try again."),
    "ECONNRESET": ("The other side cut the connection suddenly.", "Try again. If it repeats, check your network or VPN."),
    "ENOTCONN": ("The other side had already disconnected.", "Usually harmless. Reconnect if something stopped working."),
    "ETIMEDOUT": ("The other side did not answer in time.", "Check your internet, then try again."),
    "ECONNREFUSED": ("The other side refused the connection. The service is off, or a firewall blocks it.", "Check the service is running."),
    "EHOSTDOWN": ("The other device appears to be off.", "Turn it on and check it is on the same network."),
    "EHOSTUNREACH": ("The other computer could not be reached.", "Check your network, VPN and the address."),
    "ESTALE": ("A network folder disconnected.", "Reconnect to it."),
    "EDQUOT": ("Your storage allowance is used up.", "Delete some files."),
    "ENOMEDIUM": ("No disk or card is inserted.", "Insert it and try again."),
    "ECANCELED": ("The action was cancelled.", "Nothing to do."),
    "EKEYREJECTED": ("A security signature was rejected, often a driver blocked by Secure Boot.", "Reinstall the driver, or enrol its key when asked at startup."),
    "ERFKILL": ("Wi-Fi or Bluetooth is switched off by airplane mode or a key.", "Turn airplane mode off."),
}
SIGNALS = {
    "SIGHUP": ("Its window or session was closed.", "Usually normal."),
    "SIGINT": ("It was stopped with Ctrl+C.", "Normal."),
    "SIGQUIT": ("It was told to quit and save debugging details.", "Usually normal."),
    "SIGILL": ("It used an instruction this processor doesn't have.", "Get a version built for your processor."),
    "SIGTRAP": ("It stopped at a debugging trap, often after an internal check failed.", "Update the program."),
    "SIGABRT": ("It noticed an internal problem and stopped itself.", "Update or reinstall it. The lines just before this usually say why."),
    "SIGBUS": ("It read memory or a file in an impossible way. A full or failing disk can cause this.", "Check free space and disk health, then update it."),
    "SIGFPE": ("It attempted impossible maths, such as dividing by zero.", "A bug in the program. Update it."),
    "SIGKILL": ("It was forced to stop, by the user, by the system, or because memory ran out.", "If you didn't do this, check for a memory error at the same time."),
    "SIGSEGV": ("It crashed by using memory that wasn't its own (a segmentation fault).", "Update or reinstall it. If many programs do this, test your memory."),
    "SIGPIPE": ("The program it was sending data to had already closed.", "Usually harmless."),
    "SIGALRM": ("Its timer ran out.", "Try again."),
    "SIGTERM": ("It was asked to close.", "Usually normal, for example at shutdown."),
    "SIGXCPU": ("It used more processor time than allowed.", "Raise its limit or give it less work."),
    "SIGXFSZ": ("It tried to make a file bigger than allowed.", "Raise its limit."),
    "SIGSYS": ("It was blocked from a system action by its security sandbox.", "Update the program."),
}
EXITS = {
    0: ("It finished successfully.", "Nothing to do."),
    1: ("It failed, but the code gives no reason.", "Look at the message printed just before it."),
    2: ("It was used wrongly, or given a wrong option.", "Check the spelling of the command and options."),
    126: ("The file was found, but may not be run.", "Allow running it with chmod +x, if you trust it."),
    127: ("The command was not found.", "Check the spelling, or install the program."),
    124: ("It took too long and was stopped by a time limit.", "Try again when the computer or network is less busy."),
    200: ("The service's working folder does not exist or can't be opened.", "Reinstall the program that owns the service."),
    203: ("The service's program is missing or can't be run.", "Reinstall the program that owns the service."),
    217: ("The user account the service runs as does not exist.", "Reinstall the program that owns the service."),
    226: ("The service's private sandbox could not be set up, often because a folder is missing.", "Reinstall the program that owns the service."),
}
XID = {
    "13": ("A game or program sent the graphics chip a bad instruction.", "Usually an app bug. Update the app and driver."),
    "31": ("A program used graphics memory wrongly.", "Usually an app bug. Update the app and driver."),
    "43": ("The graphics chip stopped working on one program.", "Restart that program."),
    "45": ("Graphics work was cancelled, usually after another error or because the app closed.", "Look for another graphics error just before it."),
    "61": ("The graphics chip's internal controller had a fault.", "Restart. If it repeats, update the driver."),
    "62": ("The graphics chip's internal controller stopped.", "Restart. If it repeats, check cooling."),
    "79": ("The graphics chip disappeared from the system. Causes include overheating, power trouble or a hardware fault.", "Restart, clean the vents, and use the original charger."),
    "119": ("The graphics chip's helper processor did not answer.", "Restart and update the driver."),
}
HTTP = {
    "400": ("The website didn't understand the request.", "Reload the page."), "401": ("You need to sign in first.", "Sign in again."),
    "403": ("The website refused access.", "Sign in, or turn off the VPN."), "404": ("That page or file no longer exists there.", "Check the address. For software sources, refresh or remove the old source."),
    "407": ("Your network needs a proxy login.", "Check your proxy settings."), "408": ("The website waited too long for you.", "Check your internet."),
    "429": ("You made too many requests.", "Wait a few minutes."), "500": ("The website itself has a fault.", "Try later."),
    "502": ("The website's own servers can't reach each other.", "Try later."), "503": ("The website is overloaded or under maintenance.", "Try later."),
    "504": ("The website's own servers were too slow.", "Try later."),
}
CURL = {"6": "The website name could not be found.", "7": "The website could not be reached.", "22": "The website answered with an error.", "28": "The download timed out.",
        "35": "A secure connection could not be set up.", "56": "The connection broke during the download.", "60": "The website's security certificate is not trusted."}

# ------------------------------------------------------------ known messages
# (pattern on "program: message", title, meaning, level, what to do, fix id).  {1} = matched part.
# levels: bad = act on it, warn = worth a look, info = harmless
R = [
    # memory, disk, heat, hardware
    (r"Out of memory: Killed process \d+ \((.+?)\)|Killed process \d+ \((.+?)\)", "Memory ran out, so {1} was closed", "Linux closed the biggest program to keep the computer alive.", "bad", "Close heavy apps and tabs. Big simulations may need more memory than you have.", None),
    (r"systemd-oomd.*[Kk]illed (\S+)", "Memory was nearly full, so an app was closed", "Ubuntu's memory guard closed {1} before the computer froze.", "bad", "Close heavy apps and tabs.", None),
    (r"(?:I/O error|critical medium error|critical target error), dev (\w+)", "Disk {1} failed to read or write", "The disk could not complete a request. It may be failing, or the cable or USB connection is loose.", "bad", "Back up that disk now, then look at disk health on Check-up.", None),
    (r"EXT4-fs error \(device (\w+)\)", "The file system on {1} has errors", "The disk's index of files is damaged, for example after a sudden power loss.", "bad", "Back up now, then run a disk check from a live USB.", None),
    (r"Remounting filesystem read-only", "A disk was locked to protect your files", "Linux found errors and stopped all writing to that disk.", "bad", "Back up now and restart. If it returns, check the disk.", None),
    (r"No space left on device", "The disk is full", "A program could not save because no space was left.", "bad", "Use Fix everything and the Files page to free space.", None),
    (r"nvme.*(?:timeout|controller is down|reset controller)", "The main SSD stopped answering for a moment", "The SSD had to be reset. Once can be a power-saving glitch, often is a warning sign.", "bad", "Back up. If it repeats, update the SSD firmware or replace it.", None),
    (r"\b(ata\d+)\S*: .*(?:failed command|hard resetting link|exception Emask)", "The hard disk connection had a fault", "The link to a hard disk failed and was reset.", "bad", "Back up. A loose cable or a failing disk can cause this.", None),
    (r"(?:Machine check|Hardware Error|mce:.*error)", "The processor reported a hardware error", "The processor or memory noticed a fault. One corrected error is usually not serious.", "warn", "If it repeats, check cooling and run a memory test.", None),
    (r"temperature above threshold|thermal.*critical", "The computer overheated and slowed down", "It reduced its speed to protect itself.", "warn", "Clean the vents, raise the laptop, or use Quiet mode.", None),
    (r"watchdog: BUG: soft lockup|rcu.*detected stall|blocked for more than \d+ seconds", "Part of the system froze for a while", "Something kept the processor or disk busy too long.", "warn", "If it happens often, install updates and check disk health.", None),
    (r"kernel BUG at|Oops:|general protection fault|Kernel panic", "The core of Linux hit a bug", "Usually caused by a driver, sometimes by bad memory.", "bad", "Restart and install updates. If it repeats, test your memory.", None),
    (r"(\S+)\[\d+\]: segfault at", "{1} crashed", "It used memory that wasn't its own. This is a bug in the program.", "warn", "Update or reinstall {1}.", None),
    (r"NVRM: Xid.*?: (\d+),", "The graphics chip reported a problem", "@xid", "warn", "@xid", None),
    (r"NVRM: API mismatch|NVML: Driver/library version mismatch", "The graphics driver was updated but not restarted", "Two parts of the NVIDIA driver have different versions.", "warn", "Restart the computer.", None),
    (r"usb \S+: (?:device descriptor read|device not accepting address|unable to enumerate)", "A USB device could not be recognised", "Linux noticed the device but could not talk to it.", "warn", "Unplug it, try another port or cable, then use the USB repair.", "usb"),
    (r"usb \S+: over-current", "A USB device drew too much power", "The port was switched off to protect the laptop.", "warn", "Unplug the device. Use a powered hub for it.", None),
    (r"(?:Direct firmware load for|firmware: failed to load) (\S+)", "A driver file is missing: {1}", "A device asked for a file that isn't installed. Many drivers then use an older version and work normally.", "info", "Ignore it if everything works. Otherwise install updates.", None),
    (r"iwlwifi.*(?:Microcode SW error|firmware error|Failed to)", "The Wi-Fi chip had a hiccup", "Its internal software crashed. It normally restarts by itself.", "warn", "If Wi-Fi drops, reconnect it.", "wifi"),
    # harmless kernel noise
    (r"ACPI (?:BIOS )?(?:Error|Warning)", "Your laptop's BIOS has a small mistake", "Lenovo's built-in software mentions a part that does not exist. Linux skips it.", "info", "Nothing to do. Only a BIOS update could remove it.", None),
    (r"SGX disabled", "A security feature (SGX) is off in the BIOS", "Almost no desktop program uses it.", "info", "Nothing to do.", None),
    (r"KHO: Failed to reserve", "An optional quick-restart feature is unavailable", "Linux could not set memory aside for it. Normal restarts are not affected.", "info", "Nothing to do.", None),
    (r"kernel: Bluetooth: .*(?:unknown connection handle|unexpected event)", "Bluetooth received data from a device that had just left", "A timing mix-up while disconnecting.", "info", "Nothing to do.", None),
    # network and time
    (r"networkctl: Interface \"?([\w.-]+?)\"? not found", "Something looked for the {1} network while it was off", "A program asked about a connection that did not exist at that moment. For WARP this happens whenever it is disconnected.", "info", "Nothing to do.", None),
    (r"networkd-wait-online.*(?:Timeout|timed out)|Failed to start systemd-networkd-wait-online", "Startup waited 2 minutes for a network check", "This check waits for a network tool your laptop doesn't use for the internet, so it always times out.", "warn", "Remove the wait with this fix.", "boot-wait"),
    (r"chronyd: .*(?:NTS-KE|Could not connect)", "The secure clock service could not be reached", "Ubuntu checks the time over a special port. College, office and some mobile networks block it.", "info", "Only matters if your clock is wrong. Then use this repair.", "clock"),
    (r"chronyd: .*System clock wrong by ([\d.]+) seconds", "The clock was wrong by {1} seconds", "It is being corrected.", "info", "Nothing to do.", None),
    (r"(?:Temporary failure in name resolution|Could not resolve host|Name or service not known)", "A website name could not be looked up", "The internet's address book (DNS) did not answer.", "warn", "Check your internet, then use this repair.", "dns"),
    (r"NetworkManager.*(?:no-secrets|802-1x.*fail|4-Way Handshake failed)|WRONG_KEY", "Wi-Fi sign-in failed", "The password was wrong or the router refused it.", "warn", "Forget the network in Settings and enter the password again.", None),
    (r"certificate (?:has expired|verify failed|is not yet valid)", "A security certificate was not accepted", "The website's identity could not be confirmed. A wrong clock also causes this.", "warn", "Check your date and time first. Don't bypass this for banking or logins.", "clock"),
    (r"warp-svc.*(?:error|fail)", "Cloudflare WARP had a problem", "The WARP service reported a fault.", "info", "If the internet is slow or blocked, turn WARP off and on.", "warp"),
    # desktop and sign-in
    (r"gkr-pam: unable to locate daemon", "The password keyring started a little late", "It wasn't ready at the moment you signed in. It starts right after.", "info", "Nothing to do.", None),
    (r"gdm.*(?:Failed to list cached users|Source ID \d+ was not found)", "The login screen had a small hiccup", "A harmless timing problem while signing in or shutting down.", "info", "Nothing to do.", None),
    (r"(?:sudo|pkexec|gdm-password|polkit).*(?:authentication failure|incorrect password|conversation failed|auth could not identify)", "A wrong or empty password was entered", "A sign-in or administrator request was refused.", "info", "Fine if it was you. If you see many you didn't make, change your password.", None),
    (r"sshd.*(?:Failed password|Invalid user) .*?from (\S+)", "Someone tried to sign in from {1}", "A remote sign-in attempt was refused.", "warn", "If this wasn't you, turn on the firewall on Check-up.", None),
    (r"Failed to start app-gnome-(\S+?)-\d+\.scope", "{1} was already running when the desktop tried to start it", "The desktop tried to track a startup app that had finished or was already running.", "info", "Nothing to do.", None),
    (r"gnome-shell.*(?:JS ERROR|Extension .* error)", "A desktop add-on had an error", "One of your GNOME extensions has a bug.", "info", "If the desktop misbehaves, turn add-ons off with this repair.", "extensions-off"),
    (r"steam.*Steam is not running", "Steam's helper started without Steam", "The remote-play helper found Steam closed.", "info", "Nothing to do.", None),
    # sound, Bluetooth, printing
    (r"bluetoothd: .*(?:Unable to get io data|Transport endpoint is not connected|Write output report failed)", "A Bluetooth device disconnected mid-conversation", "It was switched off or went out of range.", "info", "Nothing to do, unless it won't reconnect.", "bt"),
    (r"bluetoothd: .*(?:Failed to set mode|Failed to (?:start|connect|set))", "Bluetooth could not change its state", "Often because it was being switched on or off.", "info", "If Bluetooth is not working, use this repair.", "bt"),
    (r"(?:pipewire|wireplumber|pulseaudio).*(?:error|fail|suspend)", "The sound system had a problem", "A sound device or app stopped answering.", "info", "If you have no sound, use this repair.", "sound"),
    (r"cupsd?.*(?:error|stopped|fail)", "Printing had a problem", "A print job or printer failed.", "warn", "Check the printer is on, then use this repair.", "printer"),
    # software
    (r"(\S+): (?:command )?not found$", "The command {1} was not found", "It is misspelled or not installed.", "info", "Check the spelling, or install the program.", None),
    (r"is still open\. Close it yourself", "The app did not close, so it was not updated", "It may be asking you something, such as whether to close your tabs.", "info", "Close it yourself, then try again.", None),
    (r"Not updated, because it is open", "Some snap apps were not updated", "Snap apps can't update while they are open.", "info", "Close the app, then check again.", None),
    (r"Cache is currently in-use", "The Python cache is being used", "Programs such as Claude's tools are running from it, so uv won't clear it.", "info", "Use Check-up instead. It clears only the unused parts.", None),
    (r"dpkg was interrupted", "An installation was cut off", "Software setup stopped halfway.", "bad", "Use this repair to finish it.", "pkgs"),
    (r"Could not get lock|Unable to acquire the dpkg.*lock", "Another installer is already running", "Only one program can install software at a time. Ubuntu often updates in the background.", "info", "Wait a few minutes and try again.", None),
    (r"dpkg: error processing (?:package|archive) (\S+)", "{1} could not be installed", "Its setup step failed.", "bad", "Use this repair, then try again.", "pkgs"),
    (r"(?:unmet dependencies|held broken packages|dependency problems)", "Some software needs parts that are missing", "A package needs another one that can't be installed.", "bad", "Use this repair first. If it isn't enough, run Check-up.", "pkgs"),
    (r"Unable to locate package (\S+)", "Ubuntu has no app called {1}", "The name is wrong, or its software source isn't added.", "info", "Check the spelling.", None),
    (r"(?:NO_PUBKEY|is not signed|GPG error)", "A software source is not trusted", "Its security key is missing or expired, so updates from it are skipped.", "warn", "Get the current key from that software's own website.", None),
    (r"does not have a Release file", "A software source doesn't support your Ubuntu version", "It has no files for this release.", "warn", "Remove it in Software & Updates, or wait for support.", None),
    (r"Hash Sum mismatch", "A download was damaged", "The file didn't match its fingerprint.", "warn", "Use this repair to download it again.", "pkgs"),
    (r"snapd?.*(?:has running apps|refresh.*inhibited)", "A snap app couldn't update because it was open", "It updates after you close it.", "info", "Close the app when convenient.", None),
    (r"apparmor=\"DENIED\".*?profile=\"([^\"]+)\"", "Security rules blocked something {1} tried", "Its sandbox stopped an action it isn't allowed.", "info", "Normal. Only matters if that app is not working.", None),
    (r"error while loading shared libraries: (\S+?):", "A program is missing a part: {1}", "It needs a library that isn't installed.", "warn", "Reinstall that program.", None),
    (r"ModuleNotFoundError: No module named '([^']+)'", "A Python program is missing {1}", "It needs a Python package that isn't installed.", "warn", "Install {1} in that program's Python environment.", None),
]
RULES = [(re.compile(p, re.I | re.S), *rest) for p, *rest in R]
RANK = {"bad": 0, "warn": 1, "unknown": 2, "info": 3}


@dataclass
class Error:
    title: str
    meaning: str
    todo: str
    level: str = "unknown"
    fix: str = None
    source: str = ""
    basis: str = ""          # where the explanation comes from
    raw: list = field(default_factory=list)
    count: int = 1
    first: float = 0
    last: float = 0


def run(cmd, timeout=40):
    try:
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, errors="replace", timeout=timeout).stdout
    except subprocess.TimeoutExpired:
        return ""


# ------------------------------------------------------------ official tables
@functools.cache
def catalog():
    res = {}
    for block in re.split(r"^-- (?=[0-9a-f]{32})", run("LC_ALL=C.UTF-8 journalctl --dump-catalog 2>/dev/null"), flags=re.M)[1:]:
        head, _, body = block.partition("\n\n")
        m = re.search(r"^Subject: (.+)$", head, re.M)
        if m:
            res.setdefault(head[:32], (m[1], " ".join(body.split())))
    return res


@functools.cache
def exit_table():
    """{number: official name} from systemd itself."""
    res = {}
    for l in run("systemd-analyze exit-status --no-pager 2>/dev/null").splitlines()[1:]:
        f = l.split()
        if len(f) >= 2 and f[1].isdigit():
            res[int(f[1])] = f[0]
    return res


@functools.cache
def strerrors():
    """[(message, symbol)] longest first, so the most exact text wins."""
    return sorted(((os.strerror(n), s) for n, s in errno.errorcode.items() if len(os.strerror(n)) > 7), key=lambda x: -len(x[0]))


def explain_errno(sym):
    text = os.strerror(getattr(errno, sym))
    return ERRNO.get(sym, (f'Linux describes this as "{text}".', "Look at which program reported it and what it was doing."))


def explain_signal(n):
    try:
        name = signal.Signals(n).name
    except ValueError:
        return (f"signal {n}", "A special signal used between programs.", "Usually harmless.")
    return (name, *SIGNALS.get(name, (f'Linux describes this as "{signal.strsignal(n)}".', "Usually only meaningful to that program.")))


def explain_exit(n):
    """(official name, meaning, what to do) for a program's exit code."""
    if n in EXITS:
        return (exit_table().get(n, ""), *EXITS[n])
    if 128 < n <= 128 + 64:
        name, mean, todo = explain_signal(n - 128)
        return (name, mean, todo)
    if n in exit_table():
        name = exit_table()[n]
        return (name, f'Linux calls this exit code "{name.replace("_", " ").lower()}".', "Look at the message printed just before it.")
    return ("", "This number is chosen by the program itself, so its meaning is in that program's manual.", "Look at the message printed just before it.")


# ------------------------------------------------------------ explaining
def fill(t, m):
    part = next((g for g in m.groups() if g), "") if m.groups() else ""
    return t.replace("{1}", part.replace("\\x2d", "-"))


def service_state(rec, text):
    m = re.match(r"systemd: Failed to start ([\w@.:\\-]+)", text)
    if not m:
        return None
    unit = m[1].rstrip(".")
    scope = "--user" if rec.get("_SYSTEMD_USER_UNIT") or rec.get("USER_UNIT") else ""
    st = dict(l.split("=", 1) for l in run(f"systemctl {scope} show {shlex.quote(unit)} -p Description,ActiveState,Result,ExecMainStatus,LoadState,Type").splitlines() if "=" in l)
    if st.get("LoadState") != "loaded":
        return Error(f"A background task failed to start: {unit}", "It no longer exists, so this was temporary.", "Nothing to do.", "info", basis="live service status")
    code = int(st.get("ExecMainStatus") or 0)
    if st.get("ActiveState") == "failed" or st.get("Result") not in ("success", ""):
        why = "It took too long. " if st.get("Result") == "timeout" else (explain_exit(code)[1] + f" (code {code}) " if code else "")
        return Error(f"Not working: {st.get('Description') or unit}", f"This background service could not start. {why}".strip(), "Run Check-up and restart it there. If it keeps failing, reinstall the program it belongs to.", "warn", basis="live service status")
    return Error(f"Failed earlier, fine now: {st.get('Description') or unit}", "This background service failed to start at that time, but its latest run had no error.", "Nothing to do.", "info", basis="live service status")


def explain(message, source="", rec=None):
    """Best plain-language explanation of one message."""
    rec = rec or {}
    text = f"{source}: {message}" if source else message
    for pat, title, mean, level, todo, fix in RULES:
        if m := pat.search(text):
            if mean == "@xid":
                mean, todo = XID.get(m[1], (f"NVIDIA calls this Xid {m[1]}. The doctor has no explanation for that number.", "Update the graphics driver. NVIDIA's website lists all Xid numbers."))
                title += f" (Xid {m[1]})"
            return Error(fill(title, m), fill(mean, m), fill(todo, m), level, fix, source, "doctor's own explanations")
    if e := service_state(rec, text):
        e.source = source
        return e
    if c := catalog().get(rec.get("MESSAGE_ID", "")):
        sub = lambda t: re.sub(r"@(\w+)@", lambda m: str(rec.get(m[1], "")) or "?", t)
        return Error(sub(c[0]), sub(c[1]) or "No further details are given.", "If something isn't working, restart the program it mentions.", "warn", None, source, "Ubuntu's official message catalog")
    who = source or "A program"
    if m := re.search(r"(?:status|exit(?:ed)?(?: with)?(?: code| status)?)[ =:]+(\d{1,3})\b", message, re.I):
        n = int(m[1])
        if 0 < n < 256:
            name, mean, todo = explain_exit(n)
            return Error(f"{who} stopped with code {n}", mean, todo, "warn", None, source, f"standard exit codes{f' ({name})' if name else ''}")
    for s, sym in strerrors():
        if re.search(rf"(?<!\w){re.escape(s)}(?!\w)", message, re.I):
            mean, todo = explain_errno(sym)
            return Error(f"{who}: {s[0].lower() + s[1:]}", mean, todo, "warn" if sym in ("EIO", "ENOSPC", "EROFS", "ENOMEM") else "info", None, source,
                         f"standard Linux error {sym} ({getattr(errno, sym)}). It explains the code, not why {who} ran into it")
    if m := re.search(r"\b(E[A-Z0-9]{3,})\b", message):
        if hasattr(errno, m[1]):
            mean, todo = explain_errno(m[1])
            return Error(f"{who}: {os.strerror(getattr(errno, m[1])).lower()}", mean, todo, "info", None, source, f"standard Linux error {m[1]}")
    if m := re.search(r"\b(SIG[A-Z]{2,6}[12]?)\b", message):
        if hasattr(signal, m[1]):
            name, mean, todo = explain_signal(int(getattr(signal, m[1])))
            return Error(f"{who} was stopped ({name})", mean, todo, "warn", None, source, f"standard Linux signal {name}")
    return Error(f"Not recognised: a message from {who}", "The doctor doesn't know this message, so it won't guess. The original text is below.",
                 "If everything works, you can ignore it. If not, search the web for the original text.", "unknown", None, source, "no match")


def lookup(q):
    """Explain a code or message typed by the user. A bare number can mean several things."""
    q = q.strip()
    res = []
    if not q:
        return res
    if m := re.fullmatch(r"(?:error|errno|code|exit(?: code| status)?|status|signal|http)?\s*#?-?(\d{1,10})", q, re.I):
        n, word = int(m[1]), q.lower()
        any_ = word[0].isdigit() or word[0] in "-#" or word.startswith(("error", "code"))
        if (any_ or "exit" in word or "status" in word) and n < 256:
            name, mean, todo = explain_exit(n)
            res.append(Error(f"As a program's exit code: {n}" + (f" ({name})" if name else ""), mean, todo, "info", basis="standard exit codes"))
        if (any_ or "errno" in word) and n in errno.errorcode:
            s = errno.errorcode[n]
            res.append(Error(f"As a Linux error number: {os.strerror(n)} ({s})", *explain_errno(s), "info", basis="standard Linux errors"))
        if (any_ or "signal" in word) and 0 < n < 65:
            name, mean, todo = explain_signal(n)
            res.append(Error(f"As a stop signal: {name}", mean, todo, "info", basis="standard Linux signals"))
        if (any_ or "http" in word) and str(n) in HTTP:
            res.append(Error(f"As a website error: {n}", *HTTP[str(n)], "info", basis="standard web errors"))
        if not res:
            res.append(Error(f"{n} is not a standard Linux code", "It was made up by one program, so only that program's manual can explain it.", "Paste the whole error message here instead, or search for the number with the program's name.", "unknown", basis="no match"))
        return res
    if m := re.search(r"curl: \((\d+)\)", q):
        if m[1] in CURL:
            return [Error("Download problem", CURL[m[1]], "Check your internet and the address, then try again.", "info", basis=f"curl error {m[1]}")]
    if m := re.fullmatch(r"xid\s*(\d+)", q, re.I):
        q = f"NVRM: Xid (PCI): {m[1]}, "
    up = q.upper()
    if up in errno.errorcode.values():
        return [Error(f"{os.strerror(getattr(errno, up))} ({up})", *explain_errno(up), "info", basis="standard Linux errors")]
    if re.fullmatch(r"(SIG)?[A-Z]{2,6}[12]?", up) and hasattr(signal, "SIG" + up.removeprefix("SIG")):
        name, mean, todo = explain_signal(int(getattr(signal, "SIG" + up.removeprefix("SIG"))))
        return [Error(name, mean, todo, "info", basis="standard Linux signals")]
    m = re.match(r"([\w.-]+)(?:\[\d+\])?: (.+)", q, re.S)
    e = explain(m[2], m[1]) if m else explain(q)
    e.raw = [q]
    return [e]


def explain_failure(rc, lines):
    """Why one of the doctor's own fixes failed: its output first, then its exit code."""
    for l in reversed([l for l in lines if l.strip()][-25:]):
        e = explain(l)
        if e.level != "unknown" and "exit codes" not in e.basis:
            return f"{e.title.removeprefix('A program: ').capitalize() if e.title.startswith('A program: ') else e.title}. {e.meaning} {e.todo}"
    said = next((l.strip() for l in reversed(lines) if l.strip()), "")
    mean = explain_exit(rc)[1] if rc else "It did not report a reason."
    return mean + (f' It said: "{said[:200]}"' if said else "")


# ------------------------------------------------------------ collecting
def normal(m):
    return re.sub(r"0x[0-9a-f]+|[0-9a-f]{8,}|\d+", "#", m)[:160]


def collect(days=7):
    """All errors from the system log and the installer log, grouped and explained."""
    kinds, since = {}, time.time() - days * 86400

    def add(src, msg, t, rec):
        k = (src, normal(msg))
        g = kinds.setdefault(k, {"n": 0, "first": t, "last": t, "msg": msg, "rec": rec, "src": src})
        g["n"] += 1
        g["first"] = min(g["first"], t)
        if t >= g["last"]:
            g.update(last=t, msg=msg, rec=rec)

    for l in run(f"journalctl --since '{int(days)} days ago' -p err -o json --no-pager 2>/dev/null | tail -n 20000").splitlines():
        try:
            r = json.loads(l)
        except ValueError:
            continue
        m = r.get("MESSAGE")
        if isinstance(m, list):
            m = bytes(m).decode(errors="replace")
        if m and m.strip():
            add((r.get("SYSLOG_IDENTIFIER") or r.get("_COMM") or "unknown program").strip("[]"), m.strip(), int(r.get("__REALTIME_TIMESTAMP", 0)) / 1e6, r)
    # serious kernel messages that Linux files only as warnings
    for l in run(f"journalctl _TRANSPORT=kernel --since '{int(days)} days ago' -p warning..warning -o json --no-pager 2>/dev/null | grep -E 'segfault|NVRM: Xid|above threshold|over-current|blocked for more|soft lockup' | tail -n 5000").splitlines():
        try:
            r = json.loads(l)
            add("kernel", r["MESSAGE"], int(r["__REALTIME_TIMESTAMP"]) / 1e6, r)
        except (ValueError, KeyError, TypeError):
            pass
    t = 0
    try:
        for l in open("/var/log/apt/term.log", errors="replace"):
            if m := re.match(r"Log started: (\S+)\s+(\S+)", l):
                t = time.mktime(time.strptime(f"{m[1]} {m[2]}", "%Y-%m-%d %H:%M:%S"))
            elif t > since and re.match(r"(E: |dpkg: error)", l):
                add("software installer", l.strip(), t, {})
    except (OSError, ValueError):
        pass
    merged = {}
    for g in kinds.values():
        e = explain(g["msg"], g["src"], g["rec"])
        k = (e.title, "" if e.level != "unknown" else normal(g["msg"]))
        o = merged.setdefault(k, e)
        if o is e:
            e.count, e.first, e.last, e.raw = g["n"], g["first"], g["last"], [g["msg"]]
        else:
            o.count += g["n"]
            if g["src"] not in o.source.split(", "):
                o.source += ", " + g["src"]
            o.first, o.last = min(o.first, g["first"]), max(o.last, g["last"])
            if len(o.raw) < 5:
                o.raw.append(g["msg"])
    return sorted(merged.values(), key=lambda e: (RANK[e.level], -e.last))
