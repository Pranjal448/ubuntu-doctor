#!/usr/bin/python3
"""Ubuntu Doctor engine: checks, fixes, modes, undo. No tokens, no telemetry.

  doctor.py            print a check-up (changes nothing)
  doctor.py --weekly   check-up + duplicate scan + desktop notification (changes nothing)

Fix kinds:  safe = runs with "Fix everything";  ask = runs only if ticked by the user.
Root commands are constants in this file, sent through one pkexec password prompt.
"""
import collections, glob, hashlib, json, logging, os, re, shlex, shutil, stat, subprocess, sys, time, traceback
from logging.handlers import RotatingFileHandler
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import errors

HOME = Path.home()
HDD = Path("/run/media") / HOME.name / "hdd"
STATE = HOME / ".local/state/ubuntu-doctor"
HISTORY, SCAN, MODE, WEEKLY = (STATE / f for f in ("history.json", "scan.json", "mode.json", "weekly.json"))
BACKUPS = HDD / "ubuntu-doctor-backups"
LOG = STATE / "doctor.log"          # plain text; 1 MB, plus two older copies

# ---------------------------------------------------------------- never touch
PROTECT_FILE = HOME / ".config/ubuntu-doctor/protected.txt"     # your own names, one per line


def protected_names():
    """Common names plus your own. An unreadable list stops the app rather than leaving files unprotected."""
    own = PROTECT_FILE.read_text().splitlines() if PROTECT_FILE.exists() else []
    names = ["thesis", "research", "reference", "papers", "ubuntu-doctor", "gpt-backup"]
    for l in (x.strip() for x in own):
        if l and not l.startswith("#"):
            try:
                re.compile(l)
            except re.error:
                l = re.escape(l)
            names.append(f"(?:{l})")
    return re.compile("|".join(names), re.I)


PROTECTED = protected_names()
SKIP_DIRS = {"games", "gaming", "tools", "lost+found", "node_modules", "venv", "site-packages", "__pycache__", "snap"}
PROJECT_MARKS = {".git", "package.json", "pyproject.toml", "setup.py", "manage.py", "CMakeLists.txt", "Makefile",
                 "requirements.txt", "Cargo.toml", "pyvenv.cfg", "manifest.json"}


def protected(path):
    """True for project/thesis files and for anything inside a code project."""
    p = Path(path)
    for base in (HOME, HDD):
        if p.is_relative_to(base):
            if PROTECTED.search(str(p.relative_to(base))):
                return True
            for d in [p, *p.parents]:
                if d == base:
                    break
                if d.is_dir() and any((d / m).exists() for m in PROJECT_MARKS):
                    return True
            return False
    return True  # outside home and the hard disk: never touch


# ---------------------------------------------------------------- helpers
def sh(cmd, timeout=30):
    try:
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout, errors="replace")
        return r.returncode, r.stdout.strip()
    except subprocess.TimeoutExpired:
        return 124, ""


def out(cmd, timeout=30):
    return sh(cmd, timeout)[1]


def has(c):
    return shutil.which(c) is not None


def read(path, default=""):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return default


def size(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1000 or u == "GB":
            return f"{n:.0f} {u}" if u in ("B", "KB", "MB") else f"{n:.1f} {u}"
        n /= 1000


def du(*paths):
    ps = [shlex.quote(str(p)) for p in paths if Path(p).exists()]
    if not ps:
        return 0
    return sum(int(l.split()[0]) for l in out(f"du -sxB1 {' '.join(ps)} 2>/dev/null", 180).splitlines())


def note(kind, text):
    """Add a readable line to the doctor's own log. Logging must never break a repair."""
    try:
        lg = logging.getLogger("ubuntu-doctor")
        if not lg.handlers:
            STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
            h = RotatingFileHandler(LOG, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M:%S"))
            lg.addHandler(h)
            lg.setLevel(logging.INFO)
            lg.propagate = False
        for l in str(text).splitlines():
            if l.strip():
                lg.info("%-8s %s", kind, l.rstrip()[:600])
    except OSError:
        pass


def load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def save(path, data):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = Path(f"{path}.tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)


@dataclass
class Fix:
    id: str
    label: str
    kind: str = "safe"            # safe | ask
    user: str = ""                # bash, runs as you
    root: str = ""                # bash, runs as root
    func: object = None           # python callable(log) -> bool
    note: str = ""


@dataclass
class Finding:
    cat: str
    title: str
    detail: str = ""
    level: str = "ok"             # ok | info | warn | bad
    fix: Fix = None


# Undo commands live here, not in the history file, so nothing on disk can inject a root command.
UNDO = {
    "boot-wait": ("", "systemctl unmask systemd-networkd-wait-online.service"),
    "firewall": ("", "ufw disable"),
    "fstrim": ("", "systemctl disable --now fstrim.timer"),
    "charge-on": ("", "echo 0 > /sys/bus/platform/drivers/ideapad_acpi/VPC2004:00/conservation_mode"),
    "charge-off": ("", "echo 1 > /sys/bus/platform/drivers/ideapad_acpi/VPC2004:00/conservation_mode"),
    "extensions-off": ("gsettings set org.gnome.shell disable-user-extensions false", ""),
}


def remember(id_, label, data=None):
    h = load(HISTORY, [])
    h.append({"time": time.time(), "id": id_, "label": label, "data": data,
              "undo": id_ in UNDO or id_ in ("organise", "autostart"), "undone": False})
    save(HISTORY, h[-300:])
    note("CHANGED", label)


# ---------------------------------------------------------------- checks: cleanup
def running(name):
    return sh(f"pgrep -x {name}")[0] == 0


UV = Path(os.environ.get("UV_CACHE_DIR") or HOME / ".cache/uv")


def du_all(paths):
    """Size of many folders together, so files they share are counted once."""
    if not paths:
        return 0
    r = subprocess.run(["du", "-scxB1", "--files0-from=-"], input="\0".join(map(str, paths)), capture_output=True, text=True)
    return int(r.stdout.splitlines()[-1].split()[0]) if r.stdout else 0


def uv_unused(days=30):
    """(folders safe to delete, folders kept). `uv cache clean` is all or nothing and refuses while any uv tool
    runs, so this keeps every part a running program uses, or that was started in the last `days` days."""
    root = UV / "archive-v0"
    if not root.is_dir() or root.is_symlink():
        return [], []
    pat, keep, now = re.compile(re.escape(str(root)) + r"/([\w-]+)"), set(), time.time()
    entries = {p.name: p for p in root.iterdir() if p.is_dir() and not p.is_symlink()}
    for proc in Path("/proc").glob("[0-9]*"):
        for f in ("maps", "cmdline", "environ"):
            keep |= set(pat.findall(read(proc / f).replace("\0", "\n")))
        for f in ("exe", "cwd"):
            try:
                keep |= set(pat.findall(os.readlink(proc / f)))
            except OSError:
                pass
    for name, p in entries.items():
        try:
            cfg = p / "pyvenv.cfg"          # Python opens this each time the tool starts
            if now - p.stat().st_ctime < 86400 or (cfg.exists() and now - cfg.stat().st_atime < days * 86400):
                keep.add(name)
        except OSError:
            keep.add(name)
    todo = list(keep & entries.keys())
    while todo:                              # a kept tool may borrow parts from another folder
        p, found = entries[todo.pop()], set()
        for f in [p / "pyvenv.cfg", *p.glob("bin/*"), *p.glob("lib/python*/site-packages/*.pth"), *p.glob("lib/python*/site-packages/*")]:
            if f.is_symlink():
                found |= set(pat.findall(os.path.realpath(f))) | set(pat.findall(os.readlink(f)))
            elif f.is_file() and f.stat().st_size < 100_000:
                try:
                    found |= set(pat.findall(f.read_text(errors="replace")))
                except OSError:
                    pass
        todo += list((found & entries.keys()) - keep)
        keep |= found
    return [p for n, p in entries.items() if n not in keep], [p for n, p in entries.items() if n in keep]


def clear_uv(log):
    old, keep = uv_unused()                  # looked up again now, in case a tool has started since the check
    before, failed = shutil.disk_usage(UV).free, 0
    for i, p in enumerate(old):
        try:
            shutil.rmtree(p)
        except OSError as e:
            failed += 1
            log(f"Could not delete {p.name}: {e}")
        if i and i % 200 == 0:
            log(f"{i} of {len(old)} removed")
    for l in (UV / "environments-v2").rglob("*"):
        if l.is_symlink() and not l.exists():
            l.unlink()
    log(f"Removed {len(old) - failed} unused parts and freed {size(max(0, shutil.disk_usage(UV).free - before))}. Kept {len(keep)} that are in use or were used recently.")
    return failed == 0


def check_caches():
    r = []

    def cache(id_, name, paths, cmd, minimum=200e6, note="Downloads again when needed."):
        n = du(*paths)
        if n >= minimum:
            r.append(Finding("Cleanup", f"{name}: {size(n)}", note, "warn" if n > 2e9 else "info",
                             Fix(id_, f"Clear {name}", user=cmd)))

    c = HOME / ".cache"
    old, keep = uv_unused()
    n = du_all(old)
    if n >= 200e6:
        r.append(Finding("Cleanup", f"Python (uv) cache: {size(n)} not in use", f"Downloads again when needed. {len(keep)} parts used recently, such as Claude's tools, are kept.", "warn" if n > 2e9 else "info",
                         Fix("uv", "Clear unused uv Python cache", func=clear_uv)))
    if has("pip"):
        cache("pip", "pip cache", [c / "pip"], "pip cache purge")
    if has("npm"):
        cache("npm", "npm cache", [HOME / ".npm/_cacache"], "npm cache clean --force")
    cache("thumbs", "Thumbnail cache", [c / "thumbnails"], f"find {shlex.quote(str(c / 'thumbnails'))} -type f -delete")
    for id_, name, proc, path in (("firefox", "Firefox", "firefox", c / "mozilla"),
                                  ("firefox-snap", "Firefox (snap)", "firefox", HOME / "snap/firefox/common/.cache"),
                                  ("chrome", "Chrome", "chrome", c / "google-chrome")):
        n = du(path)
        if n < 200e6:
            continue
        if running(proc):
            r.append(Finding("Cleanup", f"{name} cache: {size(n)}", "Close the browser first, then check again.", "info"))
        else:
            r.append(Finding("Cleanup", f"{name} cache: {size(n)}", "Bookmarks, passwords, history and logins are not touched.",
                             "info", Fix(id_, f"Clear {name} cache", user=f"find {shlex.quote(str(path))} -mindepth 1 -delete")))
    return r or [Finding("Cleanup", "Caches are small")]


def old_trash(days=30):
    """(info file, item, size) for trash older than `days`. Project files are skipped."""
    res, cutoff = [], time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - days * 86400))
    for root, base in ((HOME / ".local/share/Trash", None), (HDD / f".Trash-{os.getuid()}", HDD)):
        for info in (root / "info").glob("*.trashinfo"):
            text = read(info)
            m, p = re.search(r"DeletionDate=(\S+)", text), re.search(r"^Path=(.+)$", text, re.M)
            item = root / "files" / info.name[:-len(".trashinfo")]
            if not m or not p or m[1] > cutoff or not os.path.lexists(item):
                continue
            orig = unquote(p[1])
            if PROTECTED.search(orig):
                continue
            res.append((str(info), str(item), orig))
    return res


def check_trash():
    items = old_trash()
    total = du(HOME / ".local/share/Trash/files", HDD / f".Trash-{os.getuid()}/files")
    if not items:
        return [Finding("Cleanup", f"Trash: {size(total)}, nothing older than 30 days", "", "ok")]
    n = du(*[i[1] for i in items])

    def empty(log):
        ok = True
        for info, item, orig in items:
            try:
                p = Path(item)
                shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
                Path(info).unlink(missing_ok=True)
            except OSError as e:
                ok = False
                log(f"Could not delete {orig}: {e}")
        return ok

    names = ", ".join(Path(i[2]).name for i in items[:4])
    return [Finding("Cleanup", f"Old trash: {len(items)} items, {size(n)}", f"In Trash for over 30 days: {names}"
                    + ("…" if len(items) > 4 else ""), "info",
                    Fix("trash", f"Permanently delete {len(items)} old Trash items ({size(n)})", "ask", func=empty,
                        note="Cannot be undone. Project files in Trash are kept."))]


UNUSED_DAYS = 90


def package_facts():
    """(apt's candidates, {installed package: (names it provides, names it wants)})"""
    cand = [l.split()[1] for l in out("LC_ALL=C apt-get -s autoremove 2>/dev/null").splitlines() if l.startswith("Remv")]
    cand = [c for c in cand if re.fullmatch(r"[a-z0-9][a-z0-9.+-]*(:[a-z0-9]+)?", c)]
    names = lambda t: {m[1] for m in re.finditer(r"(?:^|[,|])\s*([a-z0-9][a-z0-9.+-]*)", t)}
    rel = {}
    for l in out("dpkg-query -W -f='${db:Status-Abbrev}\\t${binary:Package}\\t${Package}\\t${Provides}\\t${Pre-Depends}, ${Depends}, ${Recommends}, ${Suggests}\\n'").splitlines():
        f = l.split("\t")
        if len(f) == 5 and f[0].startswith("ii"):
            rel[f[1]] = ({f[2]} | names(f[3]), names(f[4]))
    return cand, rel


def last_use(pkg):
    """(when it was installed or updated, when any of its files was last opened)"""
    info = [Path(f"/var/lib/dpkg/info/{n}.list") for n in (pkg, f"{pkg}:{out('dpkg --print-architecture')}")]
    since = next((p.stat().st_mtime for p in info if p.exists()), time.time())
    opened = 0
    for f in out(f"dpkg-query -L {shlex.quote(pkg)}").splitlines():
        try:
            st = os.lstat(f)
            if stat.S_ISREG(st.st_mode):
                opened = max(opened, st.st_atime)
        except OSError:
            pass
    return since, opened


def unused_packages(facts=package_facts, use=last_use):
    """(removable, {kept package: why}). A package is unused only if nothing installed needs, recommends
    or suggests it AND no file in it was opened for 90 days by anyone (you, a game, your own programs).
    When that can't be shown, it is kept."""
    cand, rel = facts()
    native = out("dpkg --print-architecture")
    kernel, cut, kept, free = os.uname().release, time.time() - UNUSED_DAYS * 86400, {}, []
    tracked = "noatime" not in out("findmnt -no OPTIONS /")
    for p in cand:
        arch = p.partition(":")[2]
        if p.startswith("linux-") and re.search(r"\d+\.\d+\.\d+-\d+", p):    # old kernels: apt already keeps the newest two
            if kernel.rsplit("-", 1)[0] in p:
                kept[p] = "part of the running kernel"
            else:
                free.append(p)
        elif arch and arch not in (native, "all"):
            kept[p] = "32-bit libraries that games may load"
        elif not tracked:
            kept[p] = "with no record of use"
        else:
            since, opened = use(p)
            if opened > cut:
                kept[p] = "opened recently"
            elif since > cut:
                kept[p] = "too new to judge"
            else:
                free.append(p)
    changed = True
    while changed:      # anything a remaining package wants must stay too
        changed = False
        wanted = set().union(*(w for q, (_, w) in rel.items() if q not in free)) if rel else set()
        for p in list(free):
            if p not in rel or rel[p][0] & wanted:
                free.remove(p)
                kept[p] = "useful to another package"
                changed = True
    return sorted(free), kept


def check_leftovers():
    r = []
    unused, kept = unused_packages()
    if unused:
        n = sum(int(x) for x in out("dpkg-query -W -f='${Installed-Size}\\n' " + " ".join(map(shlex.quote, unused))).split()) * 1024
        r.append(Finding("Cleanup", f"{len(unused)} packages nobody uses: {size(n)}", ", ".join(unused[:8]) + ("…" if len(unused) > 8 else ""), "info",
                         Fix("unused", f"Remove {len(unused)} packages nobody uses", "ask", root="dpkg --remove " + " ".join(map(shlex.quote, unused)),
                             note=f"No app needs or suggests them, and none of their files was opened in {UNUSED_DAYS} days: " + ", ".join(unused))))
    else:
        why = collections.Counter(kept.values())
        r.append(Finding("Cleanup", "No unused packages", (f"apt suggested {len(kept)}, but all were kept: " + "; ".join(f"{w} ({n})" for w, n in why.most_common()) + ".") if kept else ""))
    n = du("/var/cache/apt/archives")
    if n > 100e6:
        r.append(Finding("Cleanup", f"Downloaded installers: {size(n)}", "Already installed, no longer needed.", "info",
                         Fix("aptclean", "Clear downloaded installers", root="apt-get clean")))
    m = re.search(r"take up ([\d.]+)([MG])", out("journalctl --disk-usage 2>/dev/null"))
    if m and float(m[1]) * (1000 if m[2] == "G" else 1) > 400:
        r.append(Finding("Cleanup", f"System logs: {m[1]} {m[2]}B", "Keeps the newest 300 MB.", "info",
                         Fix("journal", "Trim old system logs", root="journalctl --rotate && journalctl --vacuum-size=300M")))
    snaps = [l.split()[:3] for l in out("LC_ALL=C snap list --all 2>/dev/null").splitlines() if "disabled" in l]
    snaps = [(s[0], s[2]) for s in snaps if re.fullmatch(r"[a-z0-9-]+", s[0]) and s[2].isalnum()]
    if snaps:
        r.append(Finding("Cleanup", f"{len(snaps)} old snap versions", ", ".join(s[0] for s in snaps[:8]), "info",
                         Fix("snaps", "Remove old snap versions", root="\n".join(f"snap remove {n} --revision={v}" for n, v in snaps))))
    crash = glob.glob("/var/crash/*.crash")
    if crash:
        r.append(Finding("Cleanup", f"{len(crash)} crash reports", "", "info",
                         Fix("crash", "Delete old crash reports", root="rm -f /var/crash/*.crash /var/crash/*.upload /var/crash/*.uploaded")))
    return r or [Finding("Cleanup", "No system leftovers")]


# ---------------------------------------------------------------- checks: repairs
def check_boot():
    r = []
    t = re.search(r"= (.+?)\s*$", out("systemd-analyze 2>/dev/null").split("\n")[0])
    slow = []
    for l in out("systemd-analyze blame --no-pager 2>/dev/null").splitlines():
        m = re.match(r"\s*(?:(\d+)min )?(?:([\d.]+)s|([\d.]+)ms) (\S+)", l)
        if m:
            s = int(m[1] or 0) * 60 + float(m[2] or 0) + float(m[3] or 0) / 1000
            if s >= 10 and "apt-daily" not in m[4]:
                slow.append((m[4], s))
    unit = "systemd-networkd-wait-online.service"
    masked = "masked" in out(f"systemctl is-enabled {unit} 2>&1")
    stuck = not masked and out(f"systemctl is-failed {unit}") == "failed" and out("systemctl is-active NetworkManager") == "active"
    if stuck:
        r.append(Finding("Startup", "Startup waits 2 minutes for nothing", "A network wait times out, although NetworkManager already handles your internet.",
                         "bad", Fix("boot-wait", "Remove the 2-minute startup wait", root=f"systemctl mask {unit} && systemctl reset-failed {unit}")))
    rest = [f"{u} ({s:.0f} s)" for u, s in slow if u != unit]
    r.append(Finding("Startup", f"Last startup took {t[1] if t else 'an unknown time'}", ("Slow steps: " + ", ".join(rest[:4])) if rest else "",
                     "info" if rest else "ok"))
    failed = [(s, l.split()[0]) for s in ("", "--user") for l in out(f"systemctl {s} --failed --no-legend --plain").splitlines() if l.strip()]
    failed = [(s, u) for s, u in failed if u != unit and re.fullmatch(r"[\w@.:\\-]+", u)]
    for s, u in failed:
        cmd = f"systemctl {s} reset-failed {shlex.quote(u)}; systemctl {s} restart {shlex.quote(u)}"
        r.append(Finding("Startup", f"Service failed: {u}", out(f"systemctl {s} show -p Description --value {shlex.quote(u)}"), "warn",
                         Fix(f"svc-{u}", f"Restart {u}", "ask", user=cmd if s else "", root="" if s else cmd)))
    if not failed and not stuck:
        r.append(Finding("Startup", "All services are running"))
    return r


APT = "DEBIAN_FRONTEND=noninteractive apt-get -y -o DPkg::Lock::Timeout=180 -o Dpkg::Options::=--force-confold "


def count(n, what):
    return f"{n} {what}" + ("" if n == 1 else "s")


def open_snaps():
    """Names of snap apps that are open now. Background services don't count: snap restarts those itself."""
    r = set()
    for c in Path("/proc").glob("[0-9]*/cgroup"):
        if re.search(r"^State:\s+[ZX]", read(c.with_name("status")), re.M):
            continue                        # finished, only waiting to be cleaned up
        r |= set(re.findall(r"/snap\.([a-z0-9_-]+)\.[^/\n]*\.scope", read(c)))
    return r


# apt and snap run even if the other fails; snap says "up to date" when it skipped an open app, so say so here.
UPDATE = f"""rc=0
apt-get -o DPkg::Lock::Timeout=180 update || rc=$?
{APT}upgrade || rc=$?
if command -v snap >/dev/null; then
  snap refresh || rc=$?
  left=$(timeout 25 snap refresh --list 2>/dev/null | awk 'NR>1{{print $1}}' | paste -sd' ' || true)
  if [ -n "$left" ]; then echo "Not updated, because it is open or on hold: $left"; fi
fi
exit $rc"""


def close_and_update(n, name):
    """Asks the app to quit the normal way, waits, then updates. Never force-closes."""
    return f"""pids() {{ grep -lsE '/snap\\.{n}\\.[^/]*\\.scope' /proc/[0-9]*/cgroup | cut -d/ -f3 | while read -r p; do grep -qs '^State:.*[ZX] ' /proc/$p/status || echo $p; done || true; }}
asked=" "
for i in $(seq 40); do
  all=" $(pids | tr '\\n' ' ')"
  [ -z "${{all// /}}" ] && break
  for p in $all; do     # ask the main process first, then any helper it leaves behind, once each
    parent=$(awk '/^PPid:/{{print $2}}' /proc/$p/status 2>/dev/null || true)
    case "$all" in *" $parent "*) continue ;; esac
    case "$asked" in *" $p "*) ;; *) asked="$asked$p "; kill -TERM "$p" 2>/dev/null || true ;; esac
  done
  sleep 0.5
done
if [ -n "$(pids)" ]; then echo "{name} is still open. Close it yourself, then try again."; exit 1; fi
echo "{name} is closed. Updating it now."
snap refresh {n}
if timeout 25 snap refresh --list 2>/dev/null | awk 'NR>1{{print $1}}' | grep -qx {n}; then echo "{name} is still waiting for its update."; exit 1; fi"""


def check_packages():
    r = []
    if out("dpkg --audit 2>&1") or sh("apt-get -o Debug::NoLocking=1 check 2>&1")[0]:
        r.append(Finding("Software", "Broken or half-installed packages", "", "bad",
                         Fix("dpkg", "Repair half-installed packages", root="dpkg --configure -a; apt-get check")))
        r.append(Finding("Software", "Missing dependencies may need fixing", "Use this if the first repair is not enough.", "warn",
                         Fix("aptfix", "Repair missing dependencies", "ask", root=APT + "-f install", note="May add or remove packages.")))
    else:
        r.append(Finding("Software", "No broken packages"))
    up = [l for l in out("LC_ALL=C apt list --upgradable 2>/dev/null", 60).splitlines() if "/" in l]
    sec = [l for l in up if "-security" in l]
    pending = [l.split()[0] for l in out("LC_ALL=C timeout 25 snap refresh --list 2>/dev/null").splitlines()[1:] if re.match(r"[a-z0-9-]+(_[a-z0-9]+)?\s", l)]
    opened = open_snaps()
    snaps = [n for n in pending if n not in opened]
    if up or snaps:
        parts = ([count(len(up), "system package") + (f" ({len(sec)} security)" if sec else "")] if up else []) + ([count(len(snaps), "snap app")] if snaps else [])
        r.append(Finding("Software", "Updates: " + ", ".join(parts), ", ".join([l.split("/")[0] for l in (sec or up)[:6]] + snaps[:6]), "bad" if sec else "warn",
                         Fix("updates", "Install all updates", root=UPDATE, note="Can take several minutes.")))
    for n in pending:
        if n in opened:
            name = n.replace("-", " ").title()
            r.append(Finding("Software", f"{name} update is waiting", f"{name} is open, and snap apps can't update while they are open.", "info",
                             Fix(f"snap-{n}", f"Close {name} and update it", "ask", root=close_and_update(n, name),
                                 note=f"Save your work in {name} first: anything unsaved there will be lost. Open it again yourself afterwards.")))
    if not up and not pending:
        r.append(Finding("Software", "Everything is up to date"))
    if has("flatpak") and out("flatpak list --app --columns=application 2>/dev/null"):
        n = len(out("timeout 25 flatpak remote-ls --updates --columns=application 2>/dev/null").splitlines())
        if n:
            r.append(Finding("Software", f"{n} Flatpak updates", "", "info", Fix("flatpak", "Update Flatpak apps", root="flatpak update -y --noninteractive")))
    if has("fwupdmgr"):
        fw = load_json(out("timeout 25 fwupdmgr get-updates --json 2>/dev/null"))
        names = [d.get("Name", "device") for d in (fw or {}).get("Devices", [])]
        if names:
            r.append(Finding("Software", f"Firmware updates for: {', '.join(names)}", "Not installed automatically. Plug in the charger, then use the Firmware Updater app.", "info"))
    if Path("/run/reboot-required").exists():
        r.append(Finding("Software", "A restart is needed to finish updates", "", "warn"))
    return r


def load_json(s):
    try:
        return json.loads(s)
    except ValueError:
        return None


def prop(path, iface, name):
    v = out(f"busctl get-property org.freedesktop.UDisks2 {path} org.freedesktop.UDisks2.{iface} {name} 2>/dev/null").split()
    return v[1] if len(v) > 1 else None


def battery():
    b = next(iter(glob.glob("/sys/class/power_supply/BAT*")), None)
    if not b:
        return None
    g = lambda *n: next((int(read(f"{b}/{x}")) for x in n if read(f"{b}/{x}").isdigit()), 0)
    full, design = g("energy_full", "charge_full"), g("energy_full_design", "charge_full_design")
    return {"pct": g("capacity"), "status": read(f"{b}/status"), "watts": g("power_now") / 1e6, "cycles": g("cycle_count"),
            "health": round(100 * full / design) if design else None, "wh": g("energy_full") / 1e6}


CONSERVE = "/sys/bus/platform/drivers/ideapad_acpi/VPC2004:00/conservation_mode"


def check_hardware():
    r = []
    for name, mp in (("Main disk", "/"), ("Hard disk", HDD)):
        if not Path(mp).exists() or (mp != "/" and not os.path.ismount(mp)):
            continue
        d = shutil.disk_usage(mp)
        p = 100 * d.used / (d.used + d.free)
        r.append(Finding("Hardware", f"{name}: {p:.0f}% full, {size(d.free)} free", "", "bad" if p > 92 else "warn" if p > 80 else "ok"))
    for d in [l for l in out("busctl tree org.freedesktop.UDisks2 --list 2>/dev/null").splitlines() if "/drives/" in l]:
        name = d.rsplit("/", 1)[1].split("_")[0]
        crit = out(f"busctl get-property org.freedesktop.UDisks2 {d} org.freedesktop.UDisks2.NVMe.Controller SmartCriticalWarning 2>/dev/null")
        failing, bad = prop(d, "Drive.Ata", "SmartFailing"), prop(d, "Drive.Ata", "SmartNumBadSectors")
        if crit:
            ok, extra = crit == "as 0", ""
        elif failing:
            ok, extra = failing == "false" and int(bad or 0) <= 0, f"{bad} bad sectors"
        else:
            continue
        r.append(Finding("Hardware", f"{name} drive: {'healthy' if ok else 'FAILING, back up your files now'}", extra, "ok" if ok else "bad"))
    b = battery()
    if b and b["health"]:
        lim = read(CONSERVE)
        r.append(Finding("Hardware", f"Battery holds {b['health']}% of its original charge",
                         ("Worn out: plan to replace it. " if b["health"] < 50 else "") + ("The 60% charge limit is on, which slows wear." if lim == "1" else ""),
                         "warn" if b["health"] < 60 else "ok"))
        if lim == "0":
            r.append(Finding("Hardware", "Battery charge limit is off", "If you are mostly plugged in, limiting charge to about 60% slows wear.", "info",
                             Fix("charge-on", "Limit battery charge to about 60%", "ask", root=f"echo 1 > {CONSERVE}", note="Turn off again before a long day away from a charger.")))
    t = [(int(read(x, "0") or 0) / 1000) for h in glob.glob("/sys/class/hwmon/*") if read(f"{h}/name") in ("coretemp", "k10temp") for x in glob.glob(f"{h}/temp1_input")]
    if t:
        r.append(Finding("Hardware", f"Processor temperature: {t[0]:.0f} °C", "Very hot: clean the fan vents and avoid soft surfaces." if t[0] > 90 else "", "warn" if t[0] > 90 else "ok"))
    if out("systemctl is-enabled fstrim.timer") != "enabled":
        r.append(Finding("Hardware", "Weekly SSD upkeep is off", "Keeps the SSD fast.", "info", Fix("fstrim", "Turn on weekly SSD upkeep", root="systemctl enable --now fstrim.timer")))
    return r


# ---------------------------------------------------------------- checks: extras
def check_security():
    r = []
    if has("ufw") and "ENABLED=yes" not in read("/etc/ufw/ufw.conf"):
        r.append(Finding("Security", "Firewall is off", "Blocks uninvited connections, mostly useful on college or public Wi-Fi.", "warn",
                         Fix("firewall", "Turn on the firewall", "ask", root="ufw default deny incoming && ufw default allow outgoing && ufw --force enable",
                             note="Can block phone file sharing, casting or your 5G lab setup. Undo is one click.")))
    elif has("ufw"):
        r.append(Finding("Security", "Firewall is on"))
    ports = sorted({l.split()[3] for l in out("ss -tlnH").splitlines() if len(l.split()) > 3 and not re.match(r"(127\.|\[::1\]|\[::ffff:127\.)", l.split()[3])})
    r.append(Finding("Security", f"{len(ports)} port(s) open to the network" if ports else "No ports open to the network", ", ".join(ports), "info" if ports else "ok"))
    s = HOME / ".ssh"
    loose = [p for p in [s, *s.glob("*")] if p.exists() and not p.is_symlink() and p.suffix != ".pub" and p.stat().st_mode & 0o077
             and p.name not in ("known_hosts", "known_hosts.old", "config")] if s.exists() else []
    if loose:
        r.append(Finding("Security", "SSH keys are readable by other users", "", "bad", Fix("ssh", "Lock down SSH keys",
                         user=" && ".join(f"chmod {'700' if p.is_dir() else '600'} {shlex.quote(str(p))}" for p in loose))))
    return r


def check_crashes():
    log = out("journalctl _TRANSPORT=kernel --since '7 days ago' -p warning -o cat --no-pager 2>/dev/null | tail -n 40000", 60)
    rules = ((r"Out of memory: Killed process \d+ \((.+?)\)", "bad", "Ran out of memory and closed: {}", "Close heavy tabs and apps, or see Speed for what uses the most."),
             (r"NVRM: Xid", "warn", "The NVIDIA graphics driver had errors", "Install updates and restart. If it repeats while gaming, check for overheating."),
             (r"(?:I/O error, dev|critical medium error, dev) (\w+)", "bad", "Disk read or write errors on {}", "Back up now. This can mean a failing disk or cable."),
             (r"EXT4-fs error \(device (\w+)\)", "bad", "File system errors on {}", "Back up, then check the disk from a live USB."),
             (r"temperature above threshold", "warn", "The processor overheated and slowed down", "Clean the vents, raise the laptop, or use Quiet mode."))
    r = []
    for pat, lvl, title, tip in rules:
        m = re.findall(pat, log)
        if m:
            who = ", ".join(sorted(set(x for x in m if isinstance(x, str)))[:4])
            r.append(Finding("Crashes", title.format(who) + (f" ({len(m)}×)" if len(m) > 1 else ""), tip, lvl))
    apps = collections.Counter(Path(p).name.split(".")[0].split("_")[-1] for p in glob.glob("/var/crash/*.crash"))
    if has("coredumpctl"):
        for c in load_json(out("coredumpctl list --since '7 days ago' --json=short 2>/dev/null")) or []:
            apps[Path(c.get("exe") or "?").name] += 1
    for a, n in apps.most_common(4):
        r.append(Finding("Crashes", f"{a} crashed" + (f" {n}×" if n > 1 else ""), "Update it first. If it keeps crashing, reinstall it.", "info"))
    return r or [Finding("Crashes", "No serious crashes in the last 7 days")]


def top_processes(n=8):
    r = []
    for l in out("top -bn2 -d0.6 -w200 | awk '/^ *PID/{k++} k==2' | tail -n +2").splitlines():
        f = l.split(None, 11)
        if len(f) == 12 and f[1] == HOME.name[:len(f[1].rstrip('+'))]:
            r.append({"pid": int(f[0]), "cpu": float(f[8].replace(",", ".")), "mem": float(f[9].replace(",", ".")), "name": f[11]})
    return sorted(r, key=lambda p: -(p["cpu"] + 2 * p["mem"]))[:n]


def autostart():
    r = []
    for f in sorted((HOME / ".config/autostart").glob("*.desktop")):
        t = read(f)
        on = "Hidden=true" not in t and "X-GNOME-Autostart-enabled=false" not in t
        m = re.search(r"^Name=(.+)$", t, re.M)
        r.append((f, m[1] if m else f.stem, on))
    return r


def set_autostart(f, on):
    t = [l for l in read(f).splitlines() if not l.startswith("X-GNOME-Autostart-enabled=") and l != "Hidden=true"]
    i = t.index("[Desktop Entry]") + 1
    t.insert(i, f"X-GNOME-Autostart-enabled={'true' if on else 'false'}")
    Path(f).write_text("\n".join(t) + "\n")


def check_speed():
    r = []
    m = dict(re.findall(r"^(\w+):\s+(\d+)", read("/proc/meminfo"), re.M))
    used = 100 - 100 * int(m["MemAvailable"]) / int(m["MemTotal"])
    r.append(Finding("Speed", f"Memory: {used:.0f}% used", "Close some apps or tabs." if used > 85 else "", "warn" if used > 85 else "ok"))
    hogs = [p for p in top_processes() if p["cpu"] > 80]
    if hogs:
        r.append(Finding("Speed", "Busy right now: " + ", ".join(f"{p['name']} ({p['cpu']:.0f}%)" for p in hogs[:3]), "You can end frozen apps on the Repairs page.", "info"))
    n = sum(on for *_, on in autostart())
    r.append(Finding("Speed", f"{n} app(s) start when you log in", "", "info" if n > 5 else "ok"))
    return r


# Backups use disk space, so they live on their own page and never run with "Fix everything".
def backup_fixes():
    q, u = shlex.quote(str(BACKUPS)), f"{os.getuid()}:{os.getgid()}"
    return [Fix("backup", "Settings and app list", func=backup_settings, note="App list, desktop settings and shell config. Keeps the newest 8."),
            Fix("bootcopy", "Boot safety copy", note="Partition tables and boot files, for recovery after a boot failure. Keeps the newest 4.", root=f'''D={q}/boot-$(date +%Y%m%d-%H%M%S)
mkdir -p "$D"
chown {u} {q}
chmod 700 {q}
DISK=/dev/$(lsblk -no PKNAME "$(findmnt -no SOURCE /)" | head -1)
sfdisk -d "$DISK" > "$D/partitions.txt" || true
lsblk -o NAME,SIZE,FSTYPE,UUID,PARTUUID,MOUNTPOINT > "$D/disks.txt"
S=$(blockdev --getsz "$DISK")
dd if="$DISK" of="$D/first-1MiB.bin" bs=512 count=2048 status=none
dd if="$DISK" of="$D/last-1MiB.bin" bs=512 skip=$((S-2048)) count=2048 status=none
cp /etc/fstab /etc/default/grub "$D/"
efibootmgr -v > "$D/efi-entries.txt" 2>/dev/null || true
tar -C /boot -czf "$D/efi-files.tar.gz" efi
chown -R {u} "$D"
chmod -R go-rwx "$D"
ls -1d {q}/boot-* | head -n -4 | while read -r old; do rm -rf -- "$old"; done''')]


BACKUP_NAME = re.compile(r"(settings|boot)-\d{8}-\d{6}")


def backups():
    """[(path, kind, time, size)] newest first"""
    r = [(p, m[1], p.stat().st_mtime, du(p)) for p in (BACKUPS.iterdir() if BACKUPS.is_dir() else []) if (m := BACKUP_NAME.fullmatch(p.name)) and p.is_dir() and not p.is_symlink()]
    return sorted(r, key=lambda b: -b[2])


def delete_backup(path):
    p = Path(path)
    if p.parent != BACKUPS or not BACKUP_NAME.fullmatch(p.name) or p.is_symlink():
        return False
    shutil.rmtree(p)
    remember("backup-deleted", f"Deleted backup {p.name}")
    return True


def backup_settings(log):
    d = BACKUPS / time.strftime("settings-%Y%m%d-%H%M%S")
    d.mkdir(parents=True, mode=0o700)
    BACKUPS.chmod(0o700)
    for f, c in (("apt-packages.txt", "apt-mark showmanual"), ("snaps.txt", "snap list"), ("flatpaks.txt", "flatpak list --app"),
                 ("desktop-settings.dconf", "dconf dump /"), ("gnome-extensions.txt", "gnome-extensions list --enabled"),
                 ("vscode-extensions.txt", "code --list-extensions")):
        (d / f).write_text(out(c + " 2>/dev/null", 40) + "\n")
    for f in (".bashrc", ".profile", ".bash_aliases", ".gitconfig", ".config/mimeapps.list", ".config/monitors.xml"):
        if (HOME / f).is_file():
            shutil.copy2(HOME / f, d / Path(f).name.lstrip("."))
    (d / "RESTORE.txt").write_text("Desktop settings:  dconf load / < desktop-settings.dconf\n"
                                   "Apps:              sudo apt install $(cat apt-packages.txt)\n")
    for old in sorted(BACKUPS.glob("settings-*"))[:-8]:
        shutil.rmtree(old)
    log(f"Saved to {d}")
    return (d / "apt-packages.txt").stat().st_size > 10


def check_files():
    s = load(SCAN, None)
    if not s:
        return [Finding("Files", "Files not scanned yet", "Open the Files page and press Scan.", "info")]
    n = sum(g["size"] * (len(g["paths"]) - 1) for g in s["dups"])
    return [Finding("Files", f"{len(s['dups'])} sets of duplicate files, {size(n)} to save" if s["dups"] else "No duplicate files",
                    "Review them on the Files page." if s["dups"] else "", "info" if n > 1e8 else "ok")]


def check_errors():
    found = errors.collect(7)
    look = [e for e in found if e.level in ("bad", "warn")]
    if not look:
        return [Finding("Errors", "No errors need attention", f"{len(found)} harmless or unknown messages in the last 7 days.")]
    return [Finding("Errors", f"{len(look)} kind(s) of error worth a look", "; ".join(e.title for e in look[:3]), "bad" if any(e.level == "bad" for e in look) else "info")]


CHECKS = [("Startup", check_boot), ("Software", check_packages), ("Hardware", check_hardware), ("Security", check_security),
          ("Crashes", check_crashes), ("Speed", check_speed), ("Caches", check_caches),
          ("Trash", check_trash), ("Leftovers", check_leftovers), ("Files", check_files), ("Errors", check_errors)]


def problem_fix(id_):
    """The repair an explained error points to, or None if it no longer applies."""
    if id_ == "boot-wait":
        return next((f.fix for f in check_boot() if f.fix and f.fix.id == id_), None)
    return next((f for fs in PROBLEMS.values() for f in fs if f.id == id_), None)


def checkup(progress=lambda i, n, name: None):
    res = []
    note("START", "Check-up")
    for i, (name, f) in enumerate(CHECKS):
        progress(i, len(CHECKS), name)
        try:
            res += f()
        except Exception as e:
            x = errors.explain(str(e))
            res.append(Finding(name, f"{name} check could not finish", (x.meaning if x.level != "unknown" else "The doctor itself hit a bug here.") + " Details are in the doctor's log.", "info"))
            note("FAILED", f"{name} check could not finish. {x.meaning}")
            note("DETAIL", traceback.format_exc())
    for f in res:
        if f.level in ("warn", "bad"):
            note("FOUND", f.title + (f". {f.detail}" if f.detail else ""))
    note("OK", f"Check-up finished: {sum(f.level in ('warn', 'bad') for f in res)} thing(s) to look at")
    progress(len(CHECKS), len(CHECKS), "Done")
    return res


# ---------------------------------------------------------------- running fixes
def stream(argv, log):
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, errors="replace")
    for l in p.stdout:
        log(l.rstrip())
    return p.wait()


def run_fixes(fixes, log, progress=lambda done, total, label: None, elevate=("pkexec",), why=None):
    """Runs fixes; returns {id: True/False}. All root work shares one password prompt.
    `why`, if given, receives {id: plain-language reason} for each failure."""
    res, done, total = {}, 0, len(fixes)
    why = {} if why is None else why

    def finish(f, rc, lines):
        res[f.id] = rc == 0
        for l in lines:
            note("DETAIL", l)
        if rc == 0:
            note("OK", f"Finished: {f.label}")
        else:
            why[f.id] = errors.explain_failure(rc, lines)
            note("FAILED", f"{f.label}. {why[f.id]} (code {rc})")

    for f in [f for f in fixes if not f.root]:
        progress(done, total, f.label)
        log(f"▶ {f.label}")
        note("START", f.label)
        lines = []

        def tee(l):
            lines.append(l)
            log(l)
        try:
            rc = (0 if f.func(tee) else 1) if f.func else stream(["bash", "-c", f.user], tee)
        except Exception as e:
            tee(f"{type(e).__name__}: {e}")
            note("DETAIL", traceback.format_exc())
            rc = 1
        finish(f, rc, lines)
        done += 1
    roots = [f for f in fixes if f.root]
    if roots:
        script = "export LC_ALL=C.UTF-8\n" + "\n".join(
            f"echo '@@START {i}'\n(set -e\n{f.root}\n)\necho \"@@END {i} $?\"" for i, f in enumerate(roots))
        progress(done, total, "Waiting for your password")
        count, lines = [done], []

        def parse(l):
            if m := re.fullmatch(r"@@START (\d+)", l):
                f = roots[int(m[1])]
                progress(count[0], total, f.label)
                log(f"▶ {f.label}")
                note("START", f.label + " (as administrator)")
                lines.clear()
            elif m := re.fullmatch(r"@@END (\d+) (\d+)", l):
                finish(roots[int(m[1])], int(m[2]), lines)
                count[0] += 1
            else:
                lines.append(l)
                log(l)

        rc = stream([*elevate, "/bin/bash", "-c", script], parse)
        for f in roots:
            if f.id not in res:
                res[f.id] = False
                why[f.id] = ("Skipped, because the password was not entered or was refused." if rc in (126, 127) else
                             "It was cut off before it finished. " + errors.explain_exit(rc)[1])
                note("SKIPPED" if rc in (126, 127) else "FAILED", f"{f.label}. {why[f.id]}")
    for f in fixes:
        if res[f.id]:
            remember(f.id, f.label)
    progress(total, total, "Finished")
    return res


def undo(entry_time, log, elevate=("pkexec",)):
    h = load(HISTORY, [])
    e = next((x for x in h if x["time"] == entry_time and x["undo"] and not x["undone"]), None)
    if not e:
        return False
    ok = True
    if e["id"] == "organise":
        for src, dst in e["data"]:
            if os.path.lexists(dst) and not os.path.lexists(src):
                shutil.move(dst, src)
            else:
                ok = False
                log(f"Skipped {dst}: it was moved, or something is already at {src}")
        for d in {os.path.dirname(dst) for _, dst in e["data"]}:
            if os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
        e["undone"] = True
    elif e["id"] == "autostart":
        set_autostart(e["data"][0], e["data"][1])
        e["undone"] = True
    else:
        user, root = UNDO[e["id"]]
        lines = []
        rc = stream(["bash", "-c", user] if user else [*elevate, "/bin/bash", "-c", root], lambda l: (lines.append(l), log(l)))
        ok = e["undone"] = rc == 0
        if not ok:
            log("The password was not entered or was refused." if rc in (126, 127) else errors.explain_failure(rc, lines))
    save(HISTORY, h)
    note("OK" if ok else "FAILED", f"Undo: {e['label']}")
    return ok


# ---------------------------------------------------------------- files
SCAN_ROOTS = [HOME / d for d in ("Downloads", "Documents", "Desktop", "Pictures", "Videos", "Music")] + [HDD]


def walk(roots):
    for root in roots:
        if not Path(root).is_dir():
            continue
        dev = os.stat(root).st_dev
        for d, dirs, files in os.walk(root):
            if PROJECT_MARKS & (set(files) | set(dirs)) and Path(d) not in SCAN_ROOTS:
                dirs[:] = []
                continue
            dirs[:] = [x for x in dirs if not x.startswith(".") and x.lower() not in SKIP_DIRS and not PROTECTED.search(x)
                       and not os.path.islink(f"{d}/{x}") and os.stat(f"{d}/{x}").st_dev == dev]
            for f in files:
                p = f"{d}/{f}"
                if f.startswith(".") or PROTECTED.search(f) or os.path.islink(p):
                    continue
                try:
                    yield p, os.stat(p)
                except OSError:
                    pass


def digest(p, head=False):
    h = hashlib.blake2b()
    with open(p, "rb") as f:
        if head:
            h.update(f.read(65536))
        else:
            while b := f.read(1 << 20):
                h.update(b)
    return h.hexdigest()


def scan_files(progress=lambda frac, text: None, roots=None, min_size=100_000):
    by_size, seen, big = collections.defaultdict(list), set(), []
    progress(0, "Listing files")
    for p, st in walk(roots or SCAN_ROOTS):
        if (st.st_dev, st.st_ino) in seen:      # hard links are not duplicates
            continue
        seen.add((st.st_dev, st.st_ino))
        if st.st_size >= min_size:
            by_size[st.st_size].append(p)
        if st.st_size >= 200e6:
            big.append({"path": p, "size": st.st_size})

    def group(paths, key):
        g = collections.defaultdict(list)
        for p in paths:
            try:
                g[key(p)].append(p)
            except OSError:
                pass
        return [v for v in g.values() if len(v) > 1]

    cand = [(s, g) for s, ps in by_size.items() if len(ps) > 1 for g in group(ps, lambda p: digest(p, True))]
    total, done, dups = sum(s * len(g) for s, g in cand) or 1, 0, []
    for s, g in cand:
        for same in group(g, digest):
            # Keep the copy outside Downloads, then the shortest path, as the original.
            same.sort(key=lambda p: ("/Downloads/" in p or "/downloads/" in p, len(p), p))
            dups.append({"size": s, "paths": same})
        done += s * len(g)
        progress(done / total, f"Comparing files, {size(done)} of {size(total)}")
    old, now = [], time.time()
    dl = HOME / "Downloads"
    for p in (dl.iterdir() if dl.is_dir() and not roots else []):
        st = p.lstat()
        if now - max(st.st_mtime, st.st_ctime) > 90 * 86400 and not p.name.startswith(".") and not protected(p):
            old.append({"path": str(p), "size": du(p)})
    res = {"time": now, "dups": sorted(dups, key=lambda g: -g["size"] * (len(g["paths"]) - 1)),
           "big": sorted(big, key=lambda b: -b["size"])[:40], "old": sorted(old, key=lambda b: -b["size"])}
    if not roots:
        save(SCAN, res)
    return res


def trash_files(paths, log, scan=None):
    """Moves files to Trash. A duplicate goes only if an identical copy still remains."""
    n, chosen = 0, set(paths)
    groups = {p: g["paths"] for g in (scan or {}).get("dups", []) for p in g["paths"]}
    for p in paths:
        if protected(p):
            log(f"Protected, kept: {p}")
            continue
        if p in groups:
            keep = [q for q in groups[p] if q not in chosen and os.path.isfile(q)]
            if not keep or not os.path.isfile(p) or digest(keep[0]) != digest(p):
                log(f"No identical copy left, kept: {p}")
                continue
        if subprocess.run(["gio", "trash", "--", p], capture_output=True).returncode == 0:
            n += 1
            log(f"Moved to Trash: {p}")
        else:
            log(f"Could not move: {p}")
    return n


TYPES = {"PDFs": "pdf", "Slides": "ppt pptx odp key", "Documents": "doc docx odt txt md rtf epub tex", "Spreadsheets": "xls xlsx csv ods",
         "Images": "jpg jpeg png gif webp svg heic bmp", "Videos": "mp4 mkv mov avi webm", "Audio": "mp3 wav flac m4a ogg opus",
         "Archives": "zip tar gz xz bz2 7z rar tgz", "Installers": "deb appimage run rpm flatpakref iso exe msi"}
EXT = {e: k for k, v in TYPES.items() for e in v.split()}


def organise_plan(folder=None):
    d = Path(folder or HOME / "Downloads")
    r = []
    for p in sorted(d.iterdir()) if d.is_dir() else []:
        k = EXT.get(p.suffix.lower().lstrip("."))
        if k and p.is_file() and not p.is_symlink() and not p.name.startswith(".") and not PROTECTED.search(p.name) and time.time() - p.stat().st_mtime > 3600:
            r.append((str(p), str(d / k / p.name)))
    return r


def organise(plan, log):
    moved = []
    for src, dst in plan:
        if os.path.lexists(dst) or not os.path.isfile(src):
            log(f"Skipped {os.path.basename(src)}: already there")
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        moved.append([src, dst])
    if moved:
        remember("organise", f"Sorted {len(moved)} files in Downloads", moved)
    log(f"Sorted {len(moved)} files")
    return len(moved)


# ---------------------------------------------------------------- modes
G = "org.gnome.desktop."
KEYS = {"banners": (G + "notifications", "show-banners"), "anim": (G + "interface", "enable-animations"), "scheme": (G + "interface", "color-scheme"),
        "idle": (G + "session", "idle-delay"), "ac_sleep": ("org.gnome.settings-daemon.plugins.power", "sleep-inactive-ac-type"),
        "bat_sleep": ("org.gnome.settings-daemon.plugins.power", "sleep-inactive-battery-type"),
        "night": ("org.gnome.settings-daemon.plugins.color", "night-light-enabled"),
        "night_auto": ("org.gnome.settings-daemon.plugins.color", "night-light-schedule-automatic"),
        "night_from": ("org.gnome.settings-daemon.plugins.color", "night-light-schedule-from"),
        "night_to": ("org.gnome.settings-daemon.plugins.color", "night-light-schedule-to")}
WARM = {"night": "true", "night_auto": "false", "night_from": "0.0", "night_to": "23.99"}
AWAKE = {"idle": "uint32 0", "ac_sleep": "'nothing'"}
# name: (icon, description, profile, brightness %, keyboard light, bluetooth off, settings)
MODES = {
    "Normal": ("emblem-default-symbolic", "Your usual settings, as they were before any mode", None, None, None, False, {}),
    "Battery saver": ("battery-level-50-symbolic", "Slower processor, dimmer screen, no animations, keyboard light off", "power-saver", 35, 0, True, {"anim": "false", "idle": "uint32 120"}),
    "Last drop": ("battery-level-10-symbolic", "When you are nearly empty: everything minimal, very dim, quick screen-off", "power-saver", 12, 0, True, {"anim": "false", "idle": "uint32 60", "banners": "false", "scheme": "'prefer-dark'", "bat_sleep": "'suspend'"}),
    "Gaming": ("input-gaming-symbolic", "Full power, no notifications, no animations, never sleeps while plugged in", "performance", 85, None, False, {"banners": "false", "anim": "false", **AWAKE}),
    "Study": ("accessories-dictionary-symbolic", "No notifications, warmer screen, normal speed", "balanced", 50, None, False, {"banners": "false", **WARM}),
    "Presentation": ("x-office-presentation-symbolic", "Bright screen, no pop-ups, never sleeps or locks", "balanced", 100, None, False, {"banners": "false", **AWAKE, "bat_sleep": "'nothing'"}),
    "Movie": ("video-x-generic-symbolic", "True colours, no pop-ups, screen stays on", "balanced", 75, 0, False, {"banners": "false", "night": "false", **AWAKE}),
    "Night": ("weather-clear-night-symbolic", "Dark theme, warm and dim screen, no notifications", "balanced", 15, None, False, {"banners": "false", "scheme": "'prefer-dark'", **WARM}),
    "Quiet": ("audio-volume-muted-symbolic", "Cooler and quieter fans, for class or the library", "power-saver", None, 0, False, {"banners": "false"}),
    "Heavy work": ("applications-engineering-symbolic", "Full power and no sleep, for long simulations and builds", "performance", None, None, False, {**AWAKE}),
}
PP = "org.freedesktop.UPower.PowerProfiles /org/freedesktop/UPower/PowerProfiles org.freedesktop.UPower.PowerProfiles ActiveProfile"
KBD = "platform::kbd_backlight"


def backlight():
    return next(iter(glob.glob("/sys/class/backlight/*")), None)


def set_light(kind, name, value):
    return sh(f"busctl call org.freedesktop.login1 /org/freedesktop/login1/session/auto org.freedesktop.login1.Session SetBrightness ssu {kind} {shlex.quote(name)} {int(value)}")[0] == 0


def snapshot():
    b = backlight()
    return {"keys": {k: out(f"gsettings get {s} {n}") for k, (s, n) in KEYS.items()}, "profile": out(f"busctl get-property {PP}").split('"')[1:2],
            "light": int(read(f"{b}/brightness", "0")) if b else None, "kbd": int(read(f"/sys/class/leds/{KBD}/brightness", "0") or 0),
            "bt_on": "yes" not in out("rfkill list bluetooth | grep 'Soft blocked'")}


def apply_mode(name, log):
    """Each mode starts from your saved normal settings, so modes never pile up."""
    st = load(MODE, {"mode": "Normal", "base": None})
    if st["mode"] == "Normal" or not st["base"]:
        if name == "Normal":
            log("Already using your normal settings")
            return True
        st["base"] = snapshot()
    base = st["base"]
    _, _, profile, light, kbd, bt_off, keys = MODES[name]
    st["mode"] = name
    save(MODE, st)           # saved first, so Normal can always restore
    ok = True
    for k, (s, n) in KEYS.items():
        v = keys.get(k, base["keys"][k])
        if v and out(f"gsettings get {s} {n}") != v:
            ok &= sh(f"gsettings set {s} {n} {shlex.quote(v)}")[0] == 0
    p = profile or (base["profile"] or ["balanced"])[0]
    if p in ("power-saver", "balanced", "performance"):
        good = sh(f"busctl set-property {PP} s {p}")[0] == 0
        ok &= good
        log(f"Power: {p}" if good else "Could not change the power profile")
    b = backlight()
    if b:
        top = int(read(f"{b}/max_brightness", "1"))
        want = max(top * light // 100, top // 50) if light else base["light"]
        if name in ("Battery saver", "Last drop", "Night"):
            want = min(want, base["light"])      # saving modes never brighten the screen
        ok &= set_light("backlight", os.path.basename(b), want)
    if Path(f"/sys/class/leds/{KBD}").exists():
        set_light("leds", KBD, base["kbd"] if kbd is None else kbd)
    if bt_off and base["bt_on"] and not out("timeout 5 bluetoothctl devices Connected"):
        sh("rfkill block bluetooth")
        log("Bluetooth off (nothing was connected)")
    elif not bt_off and base["bt_on"]:
        sh("rfkill unblock bluetooth")
    if name == "Gaming" and has("gamemoderun"):
        log("Tip for Steam, in the game's Launch Options:  __NV_PRIME_RENDER_OFFLOAD=1 __GLX_VENDOR_LIBRARY_NAME=nvidia gamemoderun %command%")
    log(f"{name} mode is on")
    note("OK" if ok else "FAILED", f"{name} mode is on" + ("" if ok else ", but some settings could not be changed"))
    return bool(ok)


# ---------------------------------------------------------------- fix a problem
def net_test(log):
    gw = out("ip route show default | awk '{print $3; exit}'")
    sig = out("nmcli -t -f ACTIVE,SIGNAL,SSID dev wifi 2>/dev/null | grep '^yes' | head -1").split(":")
    if len(sig) > 2:
        log(f"Wi-Fi signal: {sig[1]}%" + (" (weak: move closer to the router)" if int(sig[1]) < 45 else ""))
    router = bool(gw) and sh(f"ping -c2 -W2 {shlex.quote(gw)}")[0] == 0
    net = sh("ping -c2 -W2 1.1.1.1")[0] == 0 or sh("curl -sm6 -o /dev/null https://1.1.1.1")[0] == 0
    dns = sh("timeout 6 getent hosts ubuntu.com")[0] == 0
    log(f"Router replies: {'yes' if router else 'no (some routers never reply)'}")
    log(f"Internet reachable: {'yes' if net else 'NO'}")
    log(f"Website names work (DNS): {'yes' if dns else 'NO'}")
    if has("warp-cli"):
        log("Cloudflare " + (out("timeout 5 warp-cli status 2>/dev/null").splitlines() or ["WARP: unknown"])[0])
    if net and dns:
        v = out("curl -sm15 -o /dev/null -w '%{speed_download}' 'https://speed.cloudflare.com/__down?bytes=10000000'")
        if v and float(v) > 0:
            log(f"Download speed: {float(v) * 8 / 1e6:.0f} Mbit/s (10 MB test)")
        log("Your internet looks fine.")
    elif net:
        log("Try: Website names not loading")
    else:
        log("Try: Reconnect Wi-Fi. If it still fails, restart the router.")
    return net and dns


def drain(log):
    b = battery()
    if b:
        log(f"Battery {b['pct']}%, {b['status'].lower()}" + (f", using {b['watts']:.1f} W (about {b['wh'] * b['pct'] / 100 / b['watts']:.1f} h left)" if b["status"] == "Discharging" and b["watts"] > 1 else ""))
        if b["status"] != "Discharging":
            log("Unplug the charger and run this again to see the real power use.")
    for d in glob.glob("/sys/bus/pci/devices/*"):
        if read(d + "/vendor") == "0x10de" and read(d + "/class").startswith("0x03"):
            on = read(d + "/power/runtime_status") == "active"
            log("NVIDIA graphics chip: " + ("AWAKE, a common cause of drain" if on else "asleep, good"))
            if on and (u := out("timeout 6 nvidia-smi --query-compute-apps=name --format=csv,noheader 2>/dev/null")):
                log("  Used by: " + ", ".join(Path(x.strip()).name for x in u.splitlines()[:5]))
    for p in top_processes(5):
        log(f"  {p['name']}: processor {p['cpu']:.0f}%, memory {p['mem']:.0f}%")
    return True


PROBLEMS = {
    "Internet": [
        Fix("nettest", "Test my internet", func=net_test, note="Signal, router, DNS, WARP and speed (uses 10 MB)"),
        Fix("wifi", "Reconnect Wi-Fi", user="nmcli radio wifi off; sleep 2; nmcli radio wifi on; for i in $(seq 20); do sleep 1; nmcli -t -f STATE g | grep -q '^connected$' && echo Connected && exit 0; done; echo 'Not connected yet'; exit 1", note="Turns Wi-Fi off and on"),
        Fix("dns", "Website names not loading", user="resolvectl flush-caches && resolvectl reset-server-features && echo 'DNS cache cleared'", note="Clears the DNS cache"),
        Fix("warp", "Turn off Cloudflare WARP", user="warp-cli disconnect", note="If sites are blocked or slow. Turn it on again from the WARP app"),
        Fix("netrestart", "Restart networking", root="systemctl restart systemd-resolved NetworkManager", note="The stronger fix. Disconnects for a few seconds"),
    ],
    "Sound, Bluetooth and devices": [
        Fix("sound", "No sound or wrong output", user="systemctl --user restart wireplumber pipewire pipewire-pulse && sleep 2 && wpctl set-mute @DEFAULT_AUDIO_SINK@ 0 && wpctl get-volume @DEFAULT_AUDIO_SINK@", note="Restarts sound and unmutes"),
        Fix("bt", "Bluetooth won't connect", root="rfkill unblock bluetooth; systemctl restart bluetooth; sleep 2; systemctl is-active bluetooth", note="Resets Bluetooth"),
        Fix("camera", "Webcam not working", root="modprobe -r uvcvideo && sleep 1 && modprobe uvcvideo && echo 'Webcam driver reloaded'", note="Close apps using the camera first"),
        Fix("touchpad", "Touchpad stuck", root="modprobe -r i2c_hid_acpi && sleep 1; modprobe i2c_hid_acpi && echo 'Touchpad driver reloaded'", note="Reloads the touchpad driver"),
        Fix("usb", "USB device not noticed", root="udevadm control --reload && udevadm trigger --action=add --subsystem-match=usb && udevadm settle -t 15 && lsusb", note="Asks Linux to look again"),
        Fix("printer", "Printer stuck", root="systemctl restart cups && echo 'Printing service restarted'", note="Restarts printing"),
        Fix("gpu", "Graphics odd after sleep", root="modprobe -r nvidia_uvm && modprobe nvidia_uvm && echo 'NVIDIA compute driver reloaded'", note="For CUDA or video errors. Close apps using the NVIDIA chip first"),
    ],
    "Battery": [
        Fix("drain", "What is draining my battery?", func=drain, note="Power use, graphics chip and busy apps"),
        Fix("charge-off", "Charge to 100% (travel day)", root=f"echo 0 > {CONSERVE} && echo 'Limit off: will charge to 100%'", note="Turns the 60% limit off"),
        Fix("charge-on", "Limit charge to about 60%", root=f"echo 1 > {CONSERVE} && echo 'Limit on'", note="Slows battery wear when mostly plugged in"),
    ],
    "Desktop and software": [
        Fix("pkgs", "Software won't install", root="dpkg --configure -a && apt-get -o DPkg::Lock::Timeout=60 update && apt-get check", note="Repairs interrupted installs and refreshes sources"),
        Fix("extensions-off", "Desktop glitchy or slow", user="gsettings set org.gnome.shell disable-user-extensions true && echo 'Add-ons are off. If that helped, one of them is the cause. Undo is on the History page.'", note="Turns off add-on desktop extensions"),
        Fix("fonts", "Broken text or missing icons", user="fc-cache -f && find ~/.cache/thumbnails -type f -delete; echo 'Font and thumbnail caches rebuilt'", note="Rebuilds font and thumbnail caches"),
        Fix("clock", "Wrong date or time", root="timedatectl set-ntp true; systemctl restart chrony 2>/dev/null || systemctl restart systemd-timesyncd; timedatectl", note="Syncs the clock with the internet"),
        Fix("store", "App Center stuck", user="pkill -x snap-store; sleep 1; echo 'App Center closed. Open it again.'", note="Closes the store so it can restart"),
    ],
}


# ---------------------------------------------------------------- command line
def weekly():
    res = checkup()
    try:
        scan_files()
        res = [f for f in res if f.cat != "Files"] + check_files()
    except Exception as e:
        print("scan failed:", e)
        note("FAILED", f"Duplicate scan. {errors.explain(str(e)).meaning}")
        note("DETAIL", traceback.format_exc())
    issues = [f for f in res if f.level in ("warn", "bad")]
    save(WEEKLY, {"time": time.time(), "issues": [f.title for f in issues]})
    body = "\n".join("• " + f.title for f in sorted(issues, key=lambda f: f.level != "bad")[:4]) + "\nClick to open and fix." if issues else "Everything looks good."
    title = f"{len(issues)} thing(s) to look at" if issues else "Your laptop is healthy"
    try:                        # native GNOME notification: clicking it opens the app
        from gi.repository import Gio, GLib
        Gio.bus_get_sync(Gio.BusType.SESSION).call_sync(
            "org.gtk.Notifications", "/org/gtk/Notifications", "org.gtk.Notifications", "AddNotification",
            GLib.Variant("(ssa{sv})", ("local.UbuntuDoctor", "weekly", {"title": GLib.Variant("s", title), "body": GLib.Variant("s", body)})),
            None, Gio.DBusCallFlags.NONE, 10000, None)
        print("notified")
    except Exception as e:
        print("native notification failed:", e)
        sh(f"notify-send -a 'Ubuntu Doctor' -i ubuntu-doctor {shlex.quote(title)} {shlex.quote(body)}")


if __name__ == "__main__":
    if "--weekly" in sys.argv:
        weekly()
    else:
        for f in checkup(lambda i, n, name: print(f"\r[{'#' * (30 * i // n):-<30}] {i}/{n} {name:<12}", end="", file=sys.stderr, flush=True)):
            print(f"{ {'ok': ' ok ', 'info': 'info', 'warn': 'WARN', 'bad': 'BAD '}[f.level]} {f.cat:<9} {f.title}" + (f"  — {f.detail}" if f.detail else "")
                  + (f"\n               → {f.fix.label} [{f.fix.kind}{', admin' if f.fix.root else ''}]" if f.fix else ""))
