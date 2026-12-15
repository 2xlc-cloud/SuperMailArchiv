"""Window for the Windows service (runs in its own process with administrator rights)."""
import getpass
import os
import tkinter as tk
from queue import Empty, Queue
from threading import Thread
from tkinter import messagebox, ttk

import service_management as service
from app_info import APP_NAME, VERSION_TEXT
from service_accounts import grant_service_logon

STATUS = {
    "Missing": "Dienst ist nicht installiert",
    "Stopped": "Dienst ist gestoppt",
    "Running": "Dienst läuft",
    "StartPending": "Dienst wird gestartet",
    "StopPending": "Dienst wird beendet",
    "ContinuePending": "Dienst wird fortgesetzt",
    "PausePending": "Dienst wird angehalten",
    "Paused": "Dienst ist angehalten",
    "MarkedForDelete": "Windows schließt die Deinstallation ab",
    "Unknown": "Dienststatus unbekannt",
}


class ServiceDialog:
    def __init__(self, window, data):
        self.window, self.data = window, data
        window.title(f"{APP_NAME} {VERSION_TEXT} – Windows-Dienst")
        window.minsize(640, 420)
        window.protocol("WM_DELETE_WINDOW", self.close)
        self.status, self.error = tk.StringVar(window), tk.StringVar(window)
        domain = os.environ.get("USERDOMAIN") or "."
        self.account = tk.StringVar(window, value=f"{domain}\\{getpass.getuser()}")
        self.password = tk.StringVar(window)
        self.minutes = tk.StringVar(window, value="30")
        self.automatic = tk.BooleanVar(window, value=True)
        self.web = tk.BooleanVar(window, value=False)
        self.inputs, self.credentials, self.actions = [], [], {}
        self.results = Queue()
        self.current = service.ServiceInfo("Unknown", False)
        self.busy = False
        self.timer = None
        self.build()
        self.perform()

    def build(self):
        body = ttk.Frame(self.window, padding=10)
        body.pack(fill="both", expand=True)
        ttk.Label(body, textvariable=self.status).pack(anchor="w")
        ttk.Label(body, textvariable=self.error, style="Muted.TLabel", wraplength=600).pack(anchor="w")
        form = ttk.LabelFrame(body, text=" Dienst einrichten ", padding=8)
        form.pack(fill="both", expand=True, pady=8)
        form.columnconfigure(1, weight=1)
        note = ttk.Label(form, style="Muted.TLabel", wraplength=580, justify="left",
                         text="Der Dienst ruft die Konten mit gespeichertem Passwort ab, auch wenn niemand angemeldet "
                              "ist. Er muss unter dem Windows-Konto laufen, mit dem SuperNMail eingerichtet wurde: "
                              "Nur dieses Konto kann die gespeicherten Passwörter lesen. Das Konto braucht ein "
                              "Windows-Kennwort.")
        note.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        for row, label, variable, mask in ((1, "Windows-Dienstkonto", self.account, ""),
                                            (2, "Kennwort", self.password, "•")):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=2, padx=(0, 8))
            entry = ttk.Entry(form, textvariable=variable, show=mask)
            entry.grid(row=row, column=1, sticky="ew", pady=2)
            self.credentials.append(entry)
        options = ttk.Frame(form)
        options.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(options, text="Abrufen alle").pack(side="left")
        spin = ttk.Spinbox(options, textvariable=self.minutes, from_=1, to=1440, width=6)
        spin.pack(side="left", padx=(6, 6))
        ttk.Label(options, text="Minuten").pack(side="left", padx=(0, 16))
        self.inputs.append(spin)
        for label, variable in (("Beim Windows-Start ausführen", self.automatic),
                                ("Webzugriff im Dienst bereitstellen", self.web)):
            check = ttk.Checkbutton(options, text=label, variable=variable)
            check.pack(side="left", padx=(0, 14))
            self.inputs.append(check)
        account_actions = ttk.Frame(form)
        account_actions.grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))
        for key, label, command in (("grant_logon", "Anmelden als Dienst erlauben…", self.grant_logon),
                                    ("save_account", "Dienstkonto speichern", self.save_account),
                                    ("apply", "Änderungen übernehmen", self.apply_changes)):
            button = ttk.Button(account_actions, text=label, command=command)
            button.pack(side="left", padx=(0, 6))
            self.actions[key] = button
        buttons = ttk.Frame(body)
        buttons.pack(fill="x")
        for key, label, command in (("install", "Installieren", self.install),
                                    ("restart", "Neu starten", self.restart),
                                    ("start", "Starten", lambda: self.perform(service.start_service)),
                                    ("stop", "Stoppen", lambda: self.perform(service.stop_service)),
                                    ("remove", "Deinstallieren…", self.uninstall),
                                    ("refresh", "Aktualisieren", self.perform)):
            button = ttk.Button(buttons, text=label, command=command)
            button.pack(side="left", padx=(0, 6))
            self.actions[key] = button
        ttk.Button(buttons, text="Schließen", command=self.close).pack(side="right")

    def read_minutes(self):
        try:
            minutes = int(self.minutes.get())
        except ValueError:
            minutes = 0
        if not 1 <= minutes <= 1440:
            self.error.set("Bitte ganze Minuten von 1 bis 1440 eingeben.")
            return None
        return minutes

    def install(self):
        minutes = self.read_minutes()
        account, password = self.account.get(), self.password.get()
        if minutes is None:
            return
        if not account.strip() or not password:
            self.error.set("Bitte Dienstkonto und Kennwort angeben.")
            return
        automatic, web = self.automatic.get(), self.web.get()
        self.password.set("")
        self.perform(lambda: service.install_service(self.data, account, password, minutes,
                                                     automatic=automatic, web=web), "Dienst installiert.")

    def grant_logon(self):
        account = self.account.get().strip()
        if not account:
            self.error.set("Bitte das Windows-Dienstkonto angeben.")
            return
        if messagebox.askyesno("Dienstanmelderecht erteilen",
                               f"Dem Konto „{account}“ auf diesem Rechner das Recht „Anmelden als Dienst“ erteilen?",
                               parent=self.window, default="no", icon="warning"):
            self.perform(lambda: grant_service_logon(account), "Anmelderecht erteilt.")

    def save_account(self):
        account, password = self.account.get().strip(), self.password.get()
        if not account or not password:
            self.error.set("Bitte Windows-Dienstkonto und Kennwort angeben.")
            return
        self.password.set("")
        self.perform(lambda: service.change_service_account(account, password, progress=self.progress),
                     "Dienstkonto gespeichert.")

    def apply_changes(self):
        minutes = self.read_minutes()
        if minutes is None:
            return
        automatic, web = self.automatic.get(), self.web.get()
        self.perform(lambda: service.update_service(self.data, minutes, automatic=automatic, web=web,
                                                    progress=self.progress), "Änderungen übernommen.")

    def restart(self):
        self.perform(lambda: service.restart_service(progress=self.progress), "Dienst neu gestartet.")

    def uninstall(self):
        if messagebox.askyesno("Windows-Dienst deinstallieren", f"{APP_NAME}-Dienst stoppen und aus Windows entfernen?",
                               parent=self.window, icon="warning", default="no"):
            self.perform(service.uninstall_service, "Dienst entfernt.")

    def progress(self, message):
        self.results.put(("progress", message))

    def perform(self, operation=None, success=""):
        if self.busy:
            return
        if self.timer is not None:
            self.window.after_cancel(self.timer)
            self.timer = None
        self.busy = True
        self.status.set("Dienstverwaltung läuft …")
        self.error.set("")
        self.update_buttons()

        def worker():
            error = ""
            try:
                if operation is not None:
                    operation()
            except Exception as failure:
                error = str(failure) or type(failure).__name__
                success_text = ""
            else:
                success_text = success
            try:
                info = service.service_info()
            except Exception as failure:
                info = service.ServiceInfo("Unknown", False)
                error = error or str(failure)
            self.results.put((info, error or success_text))

        Thread(target=worker, daemon=True).start()
        self.window.after(50, self.read_result)

    def read_result(self):
        if not self.window.winfo_exists():
            return
        try:
            result = self.results.get_nowait()
        except Empty:
            self.window.after(50, self.read_result)
            return
        if result[0] == "progress":
            self.status.set(result[1])
            self.window.after(50, self.read_result)
            return
        self.current, message = result
        self.busy = False
        text = STATUS[self.current.state]
        if not self.current.own and self.current.state not in ("Unknown", "Missing", "MarkedForDelete"):
            text += " · andere Installation"
        elif self.current.account:
            text += f" · {self.current.account} · {'Automatischer' if self.current.automatic else 'Manueller'} Start"
            if self.current.state != "Missing":
                self.minutes.set(str(self.current.interval))
                self.automatic.set(self.current.automatic)
                self.web.set(self.current.web)
                self.account.set(self.current.account)
        self.status.set(text)
        self.error.set(message)
        self.update_buttons()
        if self.current.state in {"StartPending", "StopPending", "MarkedForDelete"}:
            self.timer = self.window.after(1000, self.perform)

    def update_buttons(self):
        state, active = self.current.state, not self.busy and self.current.own
        enabled = {
            "install": active and state == "Missing",
            "apply": active and state in {"Stopped", "Running"},
            "restart": active and state == "Running",
            "grant_logon": active and state in {"Missing", "Stopped", "Running"},
            "save_account": active and state in {"Stopped", "Running"},
            "start": active and state == "Stopped",
            "stop": active and state in {"Running", "Paused"},
            "remove": active and state in {"Stopped", "Running", "Paused", "StopPending"},
            "refresh": not self.busy,
        }
        for name, button in self.actions.items():
            button.configure(state="normal" if enabled[name] else "disabled")
        for widget in self.inputs:
            widget.configure(state="normal" if enabled["install"] or enabled["apply"] else "disabled")
        for widget in self.credentials:
            widget.configure(state="normal" if enabled["grant_logon"] else "disabled")

    def close(self):
        if not self.busy:
            self.window.destroy()


def manage(data, settings_theme, font):
    """Entry of the elevated process: show the window until it is closed."""
    import appearance
    appearance.set_font(font)
    root = tk.Tk()
    appearance.apply_theme(root, settings_theme)
    ServiceDialog(root, data)
    appearance.style_native_widgets(root, settings_theme)
    root.mainloop()
