#!/usr/bin/python3
"""Ubuntu Doctor window. All real work is in doctor.py."""
import os, signal, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk
import doctor as d

ICONS = {"ok": ("object-select-symbolic", "success"), "info": ("dialog-information-symbolic", "accent"),
         "warn": ("dialog-warning-symbolic", "warning"), "bad": ("dialog-error-symbolic", "error")}


def row(title, sub="", icon=None, css=None):
    r = Adw.ActionRow(use_markup=False, title=title, subtitle=sub or "")
    r.set_subtitle_lines(3)
    if icon:
        i = Gtk.Image.new_from_icon_name(icon)
        if css:
            i.add_css_class(css)
        r.add_prefix(i)
    return r


def button(label, cb, *css):
    b = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
    for c in css:
        b.add_css_class(c)
    b.connect("clicked", lambda *_: cb())
    return b


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Ubuntu Doctor", default_width=1100, default_height=760)
        self.findings, self.ticks, self.busy, self.fixing = [], {}, False, False
        self.connect("close-request", self.on_close)
        self.stack = Adw.ViewStack()
        self.pages = {}
        for id_, title, icon in (("check", "Check-up", "emblem-ok-symbolic"), ("modes", "Modes", "power-profile-balanced-symbolic"),
                                 ("fix", "Repairs", "applications-utilities-symbolic"), ("errors", "Errors", "dialog-warning-symbolic"), ("files", "Files", "folder-symbolic"), ("backups", "Backups", "drive-harddisk-symbolic"),
                                 ("history", "History", "document-open-recent-symbolic")):
            bin_ = Adw.Bin()
            self.stack.add_titled_with_icon(bin_, id_, title, icon)
            self.pages[id_] = bin_
        header = Adw.HeaderBar(title_widget=Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE))
        self.bar = Gtk.ProgressBar(show_text=True)
        self.logview = Gtk.TextView(editable=False, cursor_visible=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                    left_margin=10, right_margin=10, top_margin=6, bottom_margin=6)
        self.scroll = Gtk.ScrolledWindow(child=self.logview, min_content_height=150)
        self.exp = Gtk.Expander(label="Details", child=self.scroll)
        foot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=10, margin_bottom=10, margin_start=16, margin_end=16)
        foot.append(self.bar)
        foot.append(self.exp)
        self.foot = Gtk.Revealer(child=foot, transition_type=Gtk.RevealerTransitionType.SLIDE_UP)
        self.toasts = Adw.ToastOverlay(child=self.stack)
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(header)
        view.add_bottom_bar(self.foot)
        self.set_content(view)
        self.build_modes()
        self.build_fix()
        self.build_files()
        self.build_history()
        self.build_backups()
        self.errors, self.days = None, 7
        self.build_errors()
        self.stack.connect("notify::visible-child-name", lambda *_: self.stack.get_visible_child_name() == "errors" and self.errors is None and self.load_errors())
        self.start_check()

    # ------------------------------------------------ plumbing
    def on_close(self, *_):
        """Closing mid-repair would cancel the rest without a word, so ask first."""
        if not self.fixing:
            return False

        def stop():
            d.note("STOPPED", "The window was closed before all fixes had finished. The remaining fixes did not run.")
            self.fixing = False
            self.close()
        self.confirm("Fixes are still running", "If you close now, the remaining fixes will not run, and an update could be cut off. You can minimise the window instead.", "Stop and close", stop, danger=True)
        return True

    def page(self, id_, *groups):
        p = Adw.PreferencesPage()
        for g in groups:
            p.add(g)
        self.pages[id_].set_child(p)

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=5))

    def log(self, line):
        def add():
            b = self.logview.get_buffer()
            b.insert(b.get_end_iter(), line + "\n")
            a = self.scroll.get_vadjustment()
            GLib.idle_add(lambda: a.set_value(a.get_upper()) and False)
        GLib.idle_add(add)

    def progress(self, frac, text):
        def upd():
            self.bar.set_fraction(min(frac, 1))
            self.bar.set_text(text)
        GLib.idle_add(upd)

    def work(self, job, then, details=False):
        """Run job() off the UI thread, then then(result) on it."""
        if self.busy:
            self.toast("Still working. Please wait.")
            return
        self.busy = True
        self.logview.get_buffer().set_text("")
        self.exp.set_expanded(details)
        self.exp.set_visible(True)
        self.foot.set_reveal_child(True)

        def finish(res, err):
            self.busy = False
            if err:
                self.fixing = False
                self.toast(f"Something went wrong: {err}")
                self.exp.set_expanded(True)
            else:
                then(res)

        def run():
            res = err = None
            try:
                res = job()
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                self.log(err)
                d.note("FAILED", "The doctor hit a bug in its own window")
                d.note("DETAIL", d.traceback.format_exc())
            GLib.idle_add(finish, res, err)
        threading.Thread(target=run, daemon=True).start()

    def confirm(self, title, body, label, cb, extra=None, danger=False):
        a = Adw.AlertDialog(heading=title, body=body, extra_child=extra)
        a.add_response("no", "Cancel")
        a.add_response("yes", label)
        a.set_response_appearance("yes", Adw.ResponseAppearance.DESTRUCTIVE if danger else Adw.ResponseAppearance.SUGGESTED)
        a.set_close_response("no")
        a.connect("response", lambda _, r: cb() if r == "yes" else None)
        a.present(self)

    # ------------------------------------------------ check-up
    def start_check(self, *_):
        def job():
            return d.checkup(lambda i, n, name: self.progress(i / n, f"Checking {name.lower()} ({i}/{n})" if i < n else "Check-up finished"))

        def done(res):
            self.findings = res
            self.build_check()
            self.foot.set_reveal_child(False)
            if self.stack.get_visible_child_name() == "errors" and self.errors is None:
                self.load_errors()
        self.pages["check"].set_child(Adw.StatusPage(icon_name="ubuntu-doctor", title="Checking your laptop…", description="This takes about 10 seconds and changes nothing."))
        self.work(job, done)

    def build_check(self):
        rank = {"bad": 0, "warn": 1, "info": 2, "ok": 3}
        fixes = [f.fix for f in self.findings if f.fix]
        safe = [f for f in fixes if f.kind == "safe"]
        issues = sum(f.level in ("bad", "warn") for f in self.findings)
        top = Adw.PreferencesGroup()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=6, margin_bottom=6)
        t = Gtk.Label(label=f"{issues} thing{'s' * (issues != 1)} to look at" if issues else "Your laptop looks healthy")
        t.add_css_class("title-1")
        box.append(t)
        line = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER)
        if fixes:
            line.append(button("Fix everything", self.fix_all, "suggested-action", "pill"))
        line.append(button("Check again", self.start_check, "pill"))
        box.append(line)
        s = Gtk.Label(label=f"{len(safe)} safe fixes ready. {len(fixes) - len(safe)} more need your OK." if fixes else "Nothing to fix.")
        s.add_css_class("dim-label")
        box.append(s)
        top.add(box)
        need, fine = Adw.PreferencesGroup(title="Needs attention"), Adw.PreferencesGroup()
        ok = Adw.ExpanderRow(title="All good", subtitle="Checks that passed")
        n_need = n_ok = 0
        for f in sorted(self.findings, key=lambda f: rank[f.level]):
            r = row(f.title, f.detail, *ICONS[f.level])
            if f.level == "ok":
                ok.add_row(r)
                n_ok += 1
                continue
            if f.fix:
                r.add_suffix(button("Fix" if f.fix.kind == "safe" else "Fix…", lambda x=f.fix: self.fix_one(x)))
            elif f.cat in ("Files", "Errors"):
                r.add_suffix(button("Open", lambda c=f.cat.lower(): self.stack.set_visible_child_name(c)))
            need.add(r)
            n_need += 1
        fine.add(ok)
        self.page("check", *[g for g, n in ((top, 1), (need, n_need), (fine, n_ok)) if n])

    def fix_all(self):
        safe = [f.fix for f in self.findings if f.fix and f.fix.kind == "safe"]
        ask = [f.fix for f in self.findings if f.fix and f.fix.kind == "ask"]
        boxes = []
        lst = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lst.add_css_class("boxed-list")
        for f in ask:
            c = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            r = row(f.label, f.note)
            r.add_prefix(c)
            r.set_activatable_widget(c)
            lst.append(r)
            boxes.append((c, f))
        body = f"{len(safe)} safe fixes will run" + (", with one password prompt." if any(f.root for f in safe) else ".")
        if ask:
            body += "\n\nThese are never run unless you tick them:"
        self.confirm("Fix everything?", body, "Fix everything", lambda: self.run(safe + [f for c, f in boxes if c.get_active()], True), lst if ask else None)

    def fix_one(self, f):
        if f.kind == "ask":
            self.confirm(f.label + "?", f.note, "Go ahead", lambda: self.run([f], True), danger=f.id == "trash")
        else:
            self.run([f], True)

    def run(self, fixes, recheck=False):
        if not fixes:
            self.toast("Nothing was ticked")
            return
        names, why = {f.id: f.label for f in fixes}, {}

        def job():
            return d.run_fixes(fixes, self.log, lambda i, n, label: self.progress(i / n, f"{label} ({i}/{n})"), why=why)

        def done(res):
            self.fixing = False
            self.build_backups()
            bad = [f"{names[i]}: {why.get(i, 'no reason was given')}" for i, ok in res.items() if not ok]
            self.build_history()
            text = f"{len(res) - len(bad)} of {len(res)} fixed." if len(res) > 1 else ("Done" if not bad else "That did not work")
            if bad:
                self.confirm("Some fixes did not finish" if len(res) > len(bad) else "That did not work",
                             "\n\n".join("• " + b for b in bad) + "\n\nThe full record is in the doctor's log, on the Errors page.", "OK", lambda: None)
                self.exp.set_expanded(True)
            else:
                self.toast(text)
                if recheck:
                    self.start_check()
        if not self.busy:
            self.fixing = True
        self.work(job, done, details=not recheck)

    # ------------------------------------------------ modes
    def build_modes(self):
        now = d.load(d.MODE, {}).get("mode", "Normal")
        g = Adw.PreferencesGroup(title="Modes", description="One click changes power, screen, notifications and sleep together. Normal puts everything back.")
        for name, (icon, desc, *_) in d.MODES.items():
            r = row(name, desc, icon)
            if name == now:
                l = Gtk.Label(label="On")
                l.add_css_class("success")
                l.add_css_class("heading")
                r.add_suffix(l)
            else:
                b = button("Turn on" if name != "Normal" else "Restore", lambda n=name: self.set_mode(n))
                r.add_suffix(b)
                r.set_activatable_widget(b)
            g.add(r)
        self.page("modes", g)

    def set_mode(self, name):
        def done(ok):
            self.progress(1, f"{name} mode is on")
            self.build_modes()
            self.toast(f"{name} mode is on" if ok else f"{name} mode is on, but some settings could not be changed")
        self.progress(0.3, f"Switching to {name}")
        self.work(lambda: d.apply_mode(name, self.log), done, details=name == "Gaming")

    # ------------------------------------------------ fix a problem
    def build_fix(self):
        groups = []
        for title, fixes in d.PROBLEMS.items():
            g = Adw.PreferencesGroup(title=title)
            for f in fixes:
                if d.CONSERVE in f.root and not os.path.exists(d.CONSERVE):
                    continue
                r = row(f.label, f.note)
                b = button("Run", lambda x=f: self.run([x]))
                r.add_suffix(b)
                r.set_activatable_widget(b)
                g.add(r)
            groups.append(g)
        apps = Adw.PreferencesGroup(title="Frozen or heavy apps", description="Your busiest apps right now. Ending one loses its unsaved work.")
        apps.set_header_suffix(button("Refresh", self.build_fix))
        for p in d.top_processes(6):
            r = row(p["name"], f"Processor {p['cpu']:.0f}%, memory {p['mem']:.0f}%")
            r.add_suffix(button("End…", lambda p=p: self.confirm(f"End {p['name']}?", "Unsaved work in it will be lost.", "End", lambda: self.end(p), danger=True)))
            apps.add(r)
        start = Adw.PreferencesGroup(title="Apps that start when you log in")
        entries = d.autostart()
        for f, name, on in entries:
            s = Adw.SwitchRow(use_markup=False, title=name, active=on)
            s.connect("notify::active", self.toggle_start, f, name)
            start.add(s)
        self.page("fix", *groups, apps, *([start] if entries else []))

    def end(self, p):
        try:
            if d.read(f"/proc/{p['pid']}/comm") == p["name"]:   # the number may now belong to another app
                os.kill(p["pid"], signal.SIGTERM)
                self.toast(f"Asked {p['name']} to close")
        except OSError as e:
            self.toast(str(e))
        GLib.timeout_add(1500, lambda: self.build_fix() and False)

    def toggle_start(self, s, _, f, name):
        d.set_autostart(f, s.get_active())
        d.remember("autostart", f"{name}: start at login {'on' if s.get_active() else 'off'}", [str(f), not s.get_active()])
        self.build_history()

    # ------------------------------------------------ errors
    def load_errors(self):
        def job():
            return d.errors.collect(self.days)

        def done(res):
            self.errors = res
            self.progress(1, f"Explained {len(res)} kinds of error")
            self.build_errors()
        if not self.busy:
            self.progress(0.4, "Reading and explaining the system log")
            self.work(job, done)

    def error_row(self, e):
        icon = {"unknown": ("dialog-question-symbolic", "dim-label")}.get(e.level) or ICONS[e.level]
        when = f"{e.count}×, last {time.strftime('%d %b, %H:%M', time.localtime(e.last))}" if e.last else ""
        x = Adw.ExpanderRow(use_markup=False, title=e.title, subtitle="  ·  ".join(t for t in (e.source, when) if t))
        i = Gtk.Image.new_from_icon_name(icon[0])
        i.add_css_class(icon[1])
        x.add_prefix(i)
        for t, s in (("What it means", e.meaning), ("What to do", e.todo)):
            r = row(t, s)
            r.set_subtitle_lines(0)
            if t == "What to do" and e.fix:
                r.add_suffix(button("Fix", lambda: self.fix_error(e)))
            x.add_row(r)
        raw = "\n".join(e.raw)[:3000]
        r = row("Original message" if raw else "Explained using", (raw + "\n\nExplained using: " if raw else "") + e.basis)
        r.set_subtitle_lines(0)
        r.set_subtitle_selectable(True)
        if raw:
            r.add_suffix(button("Copy", lambda: (self.get_clipboard().set(raw), self.toast("Copied")), "flat"))
        x.add_row(r)
        return x

    def fix_error(self, e):
        f = d.problem_fix(e.fix)
        if f:
            self.confirm(f.label + "?", f.note or e.todo, "Go ahead", lambda: self.run([f]))
        else:
            self.toast("This is already fixed. New errors like it should stop.")

    def build_errors(self):
        ask = Adw.PreferencesGroup(title="Explain an error", description="Type a code or paste a message, such as 139, EACCES or a whole line from the terminal.")
        entry = Adw.EntryRow(title="Code or message", show_apply_button=True)
        ask.add(entry)
        shown = []

        def look(*_):
            for r in shown:
                ask.remove(r)
            shown[:] = [self.error_row(e) for e in d.errors.lookup(entry.get_text())]
            for r in shown:
                ask.add(r)
                r.set_expanded(len(shown) == 1)
        entry.connect("apply", look)
        self.entry, self.look = entry, look
        groups = [ask]
        for title, desc, levels in (("Worth a look", "", ("bad", "warn")), ("Not recognised", "The doctor doesn't know these, so it shows the original text instead of guessing.", ("unknown",)),
                                    ("Harmless", "Normal background noise. No action needed if everything works.", ("info",))):
            es = [e for e in self.errors or [] if e.level in levels]
            if es:
                g = Adw.PreferencesGroup(title=f"{title} ({len(es)})", description=desc)
                for e in es[:100]:
                    g.add(self.error_row(e))
                groups.append(g)
        span = Adw.PreferencesGroup(title="Your computer's errors" if self.errors is not None else "Reading the log…")
        c = Adw.ComboRow(title="Show errors from", model=Gtk.StringList.new(["Today", "Last 7 days", "Last 30 days"]), selected={1: 0, 7: 1, 30: 2}[self.days])

        def pick(*_):
            self.days = [1, 7, 30][c.get_selected()]
            self.load_errors()
        c.connect("notify::selected", pick)
        span.add(c)
        if self.errors == []:
            span.add(row("No errors in this period", "", *ICONS["ok"]))
        groups.insert(1, span)
        own = Adw.PreferencesGroup(title="The doctor's own log", description="Everything the doctor checked, changed or failed to do, in plain text.")
        r = row("Search the log", "Kept on this laptop only, up to 3 MB")
        r.add_suffix(button("Open", self.show_log))
        own.add(r)
        self.page("errors", *groups, own)

    def show_log(self):
        lines = [l for p in (f"{d.LOG}.2", f"{d.LOG}.1", d.LOG) for l in d.read(p).splitlines()]
        dlg = Adw.Dialog(title="Doctor's log", content_width=860, content_height=600)
        find = Gtk.SearchEntry(placeholder_text="Search, for example: failed", hexpand=True)
        more = Gtk.ToggleButton(label="Technical details")
        view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR, left_margin=12, right_margin=12, top_margin=8)

        def show(*_):
            q = find.get_text().lower()
            hit = [l for l in lines if q in l.lower() and (more.get_active() or l[21:27] != "DETAIL")]
            view.get_buffer().set_text("\n".join(hit[::-1][:3000]) or "Nothing found")
        find.connect("search-changed", show)
        more.connect("toggled", show)
        show()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        bar = Gtk.Box(spacing=8, margin_start=12, margin_end=12)
        bar.append(find)
        bar.append(more)
        box.append(bar)
        box.append(Gtk.ScrolledWindow(child=view, vexpand=True))
        tv = Adw.ToolbarView(content=box)
        tv.add_top_bar(Adw.HeaderBar())
        dlg.set_child(tv)
        dlg.present(self)

    # ------------------------------------------------ files
    def build_files(self):
        s, self.ticks = d.load(d.SCAN, None), {}
        top = Adw.PreferencesGroup(title="Files", description="Project and thesis folders, code and games are always skipped. Removed files go to Trash, so you can restore them.")
        line = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER)
        line.append(button("Scan again" if s else "Scan", self.scan, "pill", *([] if s else ["suggested-action"])))
        groups = [top]
        if s:
            if s["dups"]:
                line.append(button("Tick extra copies", self.tick_extras, "pill"))
            line.append(button("Move ticked to Trash", self.trash, "pill", "destructive-action"))
            if s["dups"]:
                n = sum(g["size"] * (len(g["paths"]) - 1) for g in s["dups"])
                g = Adw.PreferencesGroup(title=f"Duplicates: {d.size(n)} to save", description="Files in a set are identical. One copy is always kept.")
                for k in s["dups"][:150]:
                    e = Adw.ExpanderRow(use_markup=False, title=os.path.basename(k["paths"][0]), subtitle=f"{len(k['paths'])} copies, {d.size(k['size'])} each")
                    for i, p in enumerate(k["paths"]):
                        e.add_row(self.tick_row(p, "Suggested to keep" if i == 0 else "Extra copy", i > 0))
                    g.add(e)
                groups.append(g)
            for key, title, desc in (("old", "Old downloads", "Not touched for over 90 days"), ("big", "Largest files", "Over 200 MB")):
                if s[key]:
                    g = Adw.PreferencesGroup(title=title, description=desc)
                    for f in s[key]:
                        if os.path.lexists(f["path"]):
                            g.add(self.tick_row(f["path"], d.size(f["size"]), False))
                    groups.append(g)
        top.add(line)
        org = Adw.PreferencesGroup(title="Tidy Downloads")
        plan = d.organise_plan()
        r = row(f"Sort {len(plan)} files into folders" if plan else "Downloads is already tidy", "PDFs, Slides, Images, Archives and so on. Undo from History.")
        if plan:
            r.add_suffix(button("Sort…", lambda: self.confirm(f"Sort {len(plan)} files?", "They move into folders inside Downloads. You can undo this from History.", "Sort", lambda: self.organise(plan))))
        org.add(r)
        self.page("files", *groups[:1], org, *groups[1:])

    def tick_row(self, path, note, extra):
        r = row(path.replace(str(d.HOME), "~").replace(str(d.HDD), "Hard disk"), note)
        c = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        r.add_prefix(c)
        r.add_suffix(button("Show", lambda: Gtk.FileLauncher(file=Gio.File.new_for_path(path)).open_containing_folder(self, None, None), "flat"))
        r.set_activatable_widget(c)
        self.ticks.setdefault(path, []).append((c, extra))
        return r

    def tick_extras(self):
        for boxes in self.ticks.values():
            for c, extra in boxes:
                if extra:
                    c.set_active(True)

    def trash(self):
        paths = [p for p, b in self.ticks.items() if any(c.get_active() for c, _ in b)]
        if not paths:
            self.toast("Tick some files first")
            return
        total = sum(os.path.getsize(p) for p in paths if os.path.isfile(p))

        def go():
            def job():
                s = d.load(d.SCAN, {})
                self.progress(0.3, f"Moving {len(paths)} items to Trash")
                n = d.trash_files(paths, self.log, s)
                left = lambda p: os.path.lexists(p)
                s["dups"] = [g for g in ({**g, "paths": [p for p in g["paths"] if left(p)]} for g in s["dups"]) if len(g["paths"]) > 1]
                for k in ("big", "old"):
                    s[k] = [f for f in s[k] if left(f["path"])]
                d.save(d.SCAN, s)
                return n

            def done(n):
                self.progress(1, f"Moved {n} of {len(paths)} to Trash")
                if n:
                    d.remember("trashed", f"Moved {n} files to Trash (restore them from Trash)")
                    self.build_history()
                self.build_files()
                self.toast(f"Moved {n} of {len(paths)} to Trash. Space is freed when Trash is emptied.")
            self.work(job, done)
        self.confirm(f"Move {len(paths)} items to Trash?", f"{d.size(total)} in total. You can restore them from Trash.", "Move to Trash", go, danger=True)

    def organise(self, plan):
        def done(n):
            self.progress(1, f"Sorted {n} files")
            self.build_files()
            self.build_history()
            self.toast(f"Sorted {n} files")
        self.work(lambda: d.organise(plan, self.log), done)

    def scan(self):
        def done(_):
            self.progress(1, "Scan finished")
            self.build_files()
        self.work(lambda: d.scan_files(self.progress), done)

    # ------------------------------------------------ backups
    def build_backups(self):
        there = os.path.ismount(d.HDD)
        have = d.backups() if there else []
        make = Adw.PreferencesGroup(title="Backups", description="Optional copies that use disk space, so they are never part of Fix everything. They are saved on your hard disk, not the main disk. Project files are not included.")
        if not there:
            make.add(row("Hard disk is not connected", "Connect it to make or see backups.", *ICONS["warn"]))
        for f in d.backup_fixes() if there else []:
            last = next((b for b in have if b[1] == ("settings" if f.id == "backup" else "boot")), None)
            r = row(f.label, f.note + (f"\nLast made {time.strftime('%d %b %Y', time.localtime(last[2]))}" if last else "\nNot made yet"))
            r.add_suffix(button("Back up now", lambda x=f: self.run([x])))
            make.add(r)
        groups = [make]
        if have:
            g = Adw.PreferencesGroup(title=f"Saved copies: {d.size(sum(b[3] for b in have))}")
            for p, kind, t, n in have:
                r = row("Settings and app list" if kind == "settings" else "Boot safety copy", f"{time.strftime('%d %b %Y, %H:%M', time.localtime(t))}, {d.size(n)}")
                r.add_suffix(button("Show", lambda p=p: Gtk.FileLauncher(file=Gio.File.new_for_path(str(p))).open_containing_folder(self, None, None), "flat"))
                r.add_suffix(button("Delete…", lambda p=p: self.confirm("Delete this backup?", f"{p.name} will be permanently deleted.", "Delete", lambda: self.drop_backup(p), danger=True)))
                g.add(r)
            groups.append(g)
        self.page("backups", *groups)

    def drop_backup(self, p):
        self.toast("Backup deleted" if d.delete_backup(p) else "That backup could not be deleted")
        self.build_backups()
        self.build_history()

    # ------------------------------------------------ history
    def build_history(self):
        h = d.load(d.HISTORY, [])[::-1][:100]
        g = Adw.PreferencesGroup(title="What the doctor changed", description="Settings, sorting and startup changes can be undone. Cleared caches and updates cannot.")
        for e in h:
            r = row(e["label"], time.strftime("%d %b %Y, %H:%M", time.localtime(e["time"])) + ("  (undone)" if e["undone"] else ""))
            if e["undo"] and not e["undone"]:
                r.add_suffix(button("Undo", lambda t=e["time"]: self.undo(t)))
            g.add(r)
        if not h:
            g.add(row("Nothing yet"))
        self.page("history", g)

    def undo(self, t):
        def done(ok):
            self.progress(1, "Undone" if ok else "Not fully undone")
            self.build_history()
            self.build_fix()
            self.build_files()
            self.toast("Undone" if ok else "Could not fully undo. See Details.")
        self.work(lambda: d.undo(t, self.log), done)


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id="local.UbuntuDoctor")

    def do_activate(self):
        w = self.props.active_window or Window(self)
        w.present()


if __name__ == "__main__":
    App().run(sys.argv)
